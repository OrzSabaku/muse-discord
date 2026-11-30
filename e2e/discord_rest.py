"""discord_rest.py -- the e2e harness's minimal Discord REST client.

The driver bots (playing users) and the harness itself talk to Discord
through this module only: aiohttp, no gateway. The driver stays independent
of the product's Discord client so it can observe transport regressions.

    bot = Bot(token)
    me = bot.me()
    msg = bot.send(channel_id, "hello", reply_to=None, files=["cat.png"])
    msgs = bot.history(channel_id)          # every message, oldest first
    bot.delete_message(channel_id, msg["id"])
    th = bot.start_thread(channel_id, msg["id"], "side chat")
    bot.send(th["id"], "in the thread")     # a thread is a channel
    ch = bot.create_channel(guild_id, "e2e-123-mention_burst")
    bot.delete_channel(ch["id"])

A 429 is waited out (Retry-After) and retried; a 5xx or a network error
is retried a few times with growing gaps. Anything else raises
DiscordError. Error messages never contain the token.
"""

import asyncio
import contextlib
import json
import time
from http import HTTPStatus
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import getproxies, proxy_bypass

import aiohttp

MESSAGE_PAGE_SIZE = 100

API = "https://discord.com/api/v10"
USER_AGENT = "DiscordBot (https://github.com/cszach/muse-discord, e2e)"
MAX_429_RETRIES = 8
MAX_5XX_RETRIES = 4
TIMEOUT = 30


class DiscordError(Exception):
    """A Discord REST failure. status is the HTTP status (None for a
    network error); transient is True for failures that are Discord's or
    the network's fault (5xx, timeouts, retries exhausted), which the
    runner reports as a flake rather than a test failure."""

    def __init__(self, message, status=None, transient=False):
        super().__init__(message)
        self.status = status
        self.transient = transient


class Bot:
    """One bot account's REST session."""

    def __init__(self, token, api=API, sleep=time.sleep):
        self._token = token
        self.api = api.rstrip("/")
        self._sleep = sleep  # injectable for offline tests

    def __repr__(self):
        return "<discord_rest.Bot>"  # never the token

    # --- transport ---

    async def _exchange(self, method, path, body, files):
        # aiohttp's trust_env also imports origin credentials from .netrc.
        # Consult only the proxy settings so Bot is the sole origin auth.
        url = urlsplit(self.api)
        proxy = None if proxy_bypass(url.netloc) else getproxies().get(url.scheme)
        form = None
        if files:
            form = aiohttp.FormData()
            form.add_field("payload_json", json.dumps(body or {}), content_type="application/json")
            for i, filename in enumerate(files):
                file = Path(filename)
                form.add_field(
                    f"files[{i}]",
                    file.read_bytes(),
                    filename=file.name,
                    content_type="application/octet-stream",
                )
        async with (
            aiohttp.ClientSession(
                headers={"Authorization": f"Bot {self._token}", "User-Agent": USER_AGENT},
                trust_env=False,
                timeout=aiohttp.ClientTimeout(total=TIMEOUT),
            ) as session,
            session.request(
                method,
                self.api + path,
                proxy=proxy,
                allow_redirects=False,
                data=form,
                json=None if files else body,
            ) as response,
        ):
            return response.status, response.headers, await response.read()

    def request(self, method, path, body=None, files=None):
        """One API call, with 429 / 5xx retries. Returns parsed JSON, or
        None for an empty (204) response."""
        n429 = n5xx = 0
        while True:
            try:
                status, headers, raw = asyncio.run(self._exchange(method, path, body, files))
            except (aiohttp.ClientError, TimeoutError) as e:
                if n5xx < MAX_5XX_RETRIES:
                    n5xx += 1
                    self._sleep(2 * n5xx)
                    continue
                raise DiscordError(
                    f"{method} {path} -> network error: {type(e).__name__}", transient=True
                ) from None
            if HTTPStatus.OK <= status < HTTPStatus.MULTIPLE_CHOICES:
                return json.loads(raw) if raw else None
            if status == HTTPStatus.TOO_MANY_REQUESTS and n429 < MAX_429_RETRIES:
                n429 += 1
                self._sleep(_retry_after(headers, raw))
                continue
            if status >= HTTPStatus.INTERNAL_SERVER_ERROR and n5xx < MAX_5XX_RETRIES:
                n5xx += 1
                self._sleep(2 * n5xx)
                continue
            detail = raw[:300].decode("utf-8", "replace")
            raise DiscordError(
                f"{method} {path} -> HTTP {status}: {detail}",
                status=status,
                transient=status >= HTTPStatus.INTERNAL_SERVER_ERROR
                or status == HTTPStatus.TOO_MANY_REQUESTS,
            )

    # --- API ---

    def me(self):
        """The bot's own user object ({id, username, ...})."""
        return self.request("GET", "/users/@me")

    def send(self, channel_id, content, reply_to=None, files=None):
        """Post a message; returns the created message object. reply_to
        makes it a Discord reply. files are local paths. Only explicit
        <@id> user mentions ping: a reply does not ping (or list in
        `mentions`) the replied-to author, so a reply to the SUT
        exercises its reply path, not its mention path."""
        body = {"content": content, "allowed_mentions": {"parse": ["users"], "replied_user": False}}
        if reply_to:
            body["message_reference"] = {"message_id": str(reply_to), "fail_if_not_exists": False}
        return self.request(
            "POST", f"/channels/{channel_id}/messages", body=body, files=list(files or [])
        )

    def typing(self, channel_id):
        """Show "typing..." in the channel, as a person does before they
        post (the SUT holds a burst open while its author types)."""
        return self.request("POST", f"/channels/{channel_id}/typing")

    def history(self, channel_id, after=None):
        """Every message in the channel newer than `after` (an id; None =
        all), oldest first. Paginates 100 at a time."""
        cursor = str(after or 0)
        out = {}
        while True:
            page = self.request("GET", f"/channels/{channel_id}/messages?after={cursor}&limit=100")
            if not page:
                break
            for m in page:
                out[m["id"]] = m
            cursor = max((m["id"] for m in page), key=int)
            if len(page) < MESSAGE_PAGE_SIZE:
                break
        return sorted(out.values(), key=lambda m: int(m["id"]))

    def delete_message(self, channel_id, message_id):
        """Delete a message (a bot may always delete its own). One that
        is already gone is fine."""
        try:
            return self.request("DELETE", f"/channels/{channel_id}/messages/{message_id}")
        except DiscordError as e:
            if e.status == HTTPStatus.NOT_FOUND:
                return None
            raise

    def start_thread(self, channel_id, message_id, name):
        """Start a public thread on a message; returns the thread (a
        channel object whose id also works with send / history). Needs
        Create Public Threads in the channel (and Send Messages in
        Threads to post in it): a 403 means the bot's role lacks it."""
        return self.request(
            "POST",
            f"/channels/{channel_id}/messages/{message_id}/threads",
            body={"name": str(name)[:100], "auto_archive_duration": 60},
        )

    def create_channel(self, guild_id, name):
        """Create a text channel; returns the channel object."""
        return self.request(
            "POST", f"/guilds/{guild_id}/channels", body={"name": name[:100], "type": 0}
        )

    def delete_channel(self, channel_id):
        """Delete a channel. A channel that is already gone is fine."""
        try:
            return self.request("DELETE", f"/channels/{channel_id}")
        except DiscordError as e:
            if e.status == HTTPStatus.NOT_FOUND:
                return None
            raise

    def guild_channels(self, guild_id):
        """Every channel in the guild (for stale-channel cleanup)."""
        return self.request("GET", f"/guilds/{guild_id}/channels") or []


def _retry_after(headers, raw):
    """Seconds to wait on a 429: the JSON retry_after, else the header,
    else 2; capped so a bad value cannot hang the run."""
    secs = None
    with contextlib.suppress(ValueError, TypeError, AttributeError):
        secs = float(json.loads(raw or b"{}").get("retry_after"))
    if secs is None:
        try:
            secs = float(headers.get("Retry-After"))
        except TypeError, ValueError, AttributeError:
            secs = 2.0
    return min(max(secs, 0.1), 60.0) + 0.1
