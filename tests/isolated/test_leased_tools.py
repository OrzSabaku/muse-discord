"""Live SQLite leases, CLI authorization and app policy with offline transports."""

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from muse_discord import work_tools
from muse_discord.discord_tools.session import ToolSession
from muse_discord.external_apps.policy import Refused as AppRefused
from muse_discord.instance import Instance
from muse_discord.settings import database
from muse_discord.work_socket import ToolSlots, _tool
from muse_discord.work_store import MAX_TOOL_READS, Refused, ToolError, WorkStore

OWNER, MID, CID, OTHER = (str(100000000000000001 + i) for i in range(4))
ROOT = Path(__file__).resolve().parents[2]


class Tools(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.config = self.state / "etc" / "config.yaml"
        self.config.parent.mkdir()
        env = patch.dict(
            os.environ,
            MUSE_DISCORD_INSTANCE="fixture",
            MUSE_DISCORD_STATE_DIR=temp.name,
            MUSE_DISCORD_RUNTIME_DIR=temp.name,
            MUSE_DISCORD_CONFIG=str(self.config),
            FIXTURE_APP_TOKEN="fixture-app-token",
            DISCORD_BOT_TOKEN="fixture-bot-token",
            TEST_BOT_TOKEN="test-only",
        )
        env.start()
        self.addCleanup(env.stop)
        self.instance = Instance.configured()
        self.config.write_text(
            yaml.safe_dump(
                {
                    "owners": [OWNER],
                    "token_from": "env:TEST_BOT_TOKEN",
                    "everywhere": {"abilities": {"external_apps": "write", "owner_commands": "on"}},
                }
            )
        )
        database.initialize(self.state / "settings.sqlite", lambda: {"values": {}, "history": []})
        (self.state / "owner_dm_nonces.json").write_text(json.dumps({MID: "a" * 32}))
        (self.state / "owner_items.json").write_text(
            json.dumps({MID: {"nonce": "a" * 32, "channel_id": CID}})
        )
        tool = {"effect": "read", "constraints": {"calendar_id": ["personal"]}}
        policy = {
            "apps": {
                "calendar": {
                    "command": [
                        sys.executable,
                        str(ROOT / "tests/externalapps/fixtures/app_server.py"),
                    ],
                    "level": "write",
                    "env": {"APP_TOKEN": "FIXTURE_APP_TOKEN"},
                    "tools": {"list_events": tool, "change": {"effect": "write"}},
                }
            },
            "version": 1,
        }
        (self.config.parent / "external-apps.yaml").write_text(yaml.safe_dump(policy))
        self.store = WorkStore(self.state / "work.sqlite")
        self.q = {
            "message_id": MID,
            "channel_id": CID,
            "kind": "dm",
            "author_id": OWNER,
            "from_bot": False,
            "owner_command": True,
            "external_apps": {"eligible": True, "level": "write"},
        }
        self.app = {
            "app": "calendar",
            "tool": "list_events",
            "arguments": {"calendar_id": "personal"},
        }

    def claim(self):
        self.store.edit(add=[self.q])
        self.token = self.store.claim(1)["lease"]

    def call(self, call, **kw):
        return work_tools.execute(
            self.instance, self.store, 1, {"id": MID, "lease": self.token, "call": call, **kw}
        )

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "optional MCP SDK")
    def test_calendar_via_trusted_subprocess_and_real_stdio_server(self):
        self.claim()
        result = work_tools.run_helper(1, {"id": MID, "lease": self.token, "call": self.app})
        self.assertTrue(result["untrusted"])
        event = json.loads(result["result"]["content"][0]["text"])
        self.assertEqual(event["calendar_id"], "personal")
        self.assertTrue(event["app_credential_received"])
        self.assertFalse(event["bot_token_received"])
        with self.assertRaises(Refused):
            self.call({"command": "post", "args": [CID, "private event"]})

    def test_app_requires_eligible_dm_allowed_target_and_read_effect(self):
        self.claim()
        for call in [
            {**self.app, "tool": "change"},
            {**self.app, "arguments": {"calendar_id": "other"}},
        ]:
            with self.assertRaises(AppRefused):
                self.call(call)
        with self.assertRaises(Refused):
            self.call(self.app, lease="0" * 64)
        self.store.submit(1, MID, self.token, "done")
        with self.assertRaises(Refused):
            self.call(self.app)

    def test_non_owner_and_ineligible_dm_cannot_call_tools(self):
        self.q.update(author_id=OTHER, external_apps={"eligible": False})
        self.claim()
        with self.assertRaises(AppRefused):
            self.call(self.app)
        with self.assertRaises(Refused):
            self.call({"command": "send-message", "args": [CID, "bad"]})

    def test_current_owner_command_setting_can_revoke_an_open_lease(self):
        self.claim()
        config = yaml.safe_load(self.config.read_text())
        config["everywhere"]["abilities"]["owner_commands"] = "off"
        self.config.write_text(yaml.safe_dump(config))
        with patch.object(ToolSession, "api") as api, self.assertRaises(Refused):
            self.call({"command": "get-messages", "args": [CID]})
        api.assert_not_called()

    def test_owner_command_cannot_select_unbound_channel_or_repeat_mutation(self):
        self.claim()
        with patch.object(ToolSession, "api", return_value={"id": MID, "type": 0}) as api:
            with self.assertRaises(Refused):
                self.call({"command": "get-messages", "args": [OTHER]})
            self.assertTrue(all("/messages" not in call.args[1] for call in api.call_args_list))
            call = {"command": "send-message", "args": [CID, "hello"]}
            result = self.call(call)
            self.assertEqual(result["result"]["message_ids"], [MID])
            with self.assertRaises(Refused):
                self.call(call)
            # A fresh process and a reissued lease cannot replay the POST.
            self.store = WorkStore(self.store.path, lambda: 10**11)
            self.token = self.store.claim(1)["lease"]
            with self.assertRaises(Refused):
                self.call(call)
            self.assertEqual(sum(c.args[0] == "POST" for c in api.call_args_list), 1)

    def test_invalid_input_keeps_write_available_and_uncertain_send_spends_it(self):
        self.claim()
        with self.assertRaisesRegex(ToolError, "invalid_arguments"):
            work_tools.run_helper(
                1,
                {"id": MID, "lease": self.token, "call": {"command": "pin", "args": [CID, "typo"]}},
            )
        with self.assertRaisesRegex(ToolError, "invalid_arguments"):
            self.call({"command": "thread", "args": [CID, "title", "body", "/file"]})

        def api(method, path, data=None):
            if method == "POST":
                raise TimeoutError()
            return {"id": CID, "type": 0}

        with patch.object(ToolSession, "api", side_effect=api):
            send = {"command": "post", "args": [CID, "text"]}
            with self.assertRaisesRegex(ToolError, "execution_failed"):
                self.call(send)
            with self.assertRaisesRegex(ToolError, "write_spent"):
                self.call(send)

    def check_author_before_spending_write(self, command, method, *extra_args):
        self.claim()
        other_path = f"/channels/{CID}/messages/{OTHER}"
        own_path = f"/channels/{CID}/messages/{MID}"

        def api(verb, path, data=None):
            if verb == method:
                self.assertEqual(path, own_path)
                # The reservation must already be durable when Discord is called.
                with self.assertRaisesRegex(ToolError, "write_spent"):
                    self.store.reserve_tool(1, MID, self.token, "discord", "check_write")
                raise TimeoutError()
            if path == other_path:
                return {"author": {"id": OWNER}}
            if path == own_path:
                return {"author": {"id": CID}}
            return {"id": CID, "type": 0}

        with patch.object(ToolSession, "api", side_effect=api) as transport:
            with self.assertRaises(Refused) as refused:
                self.call({"command": command, "args": [CID, OTHER, *extra_args]})
            self.assertNotIsInstance(refused.exception, ToolError)
            self.assertTrue(all(c.args[0] == "GET" for c in transport.call_args_list))

            call = {"command": command, "args": [CID, MID, *extra_args]}
            with self.assertRaisesRegex(ToolError, "execution_failed"):
                self.call(call)
            with self.assertRaisesRegex(ToolError, "write_spent"):
                self.call(call)
            self.assertEqual(sum(c.args[0] == method for c in transport.call_args_list), 1)

    def test_edit_authorization_precedes_write_reservation(self):
        self.check_author_before_spending_write("edit", "PATCH", "changed")

    def test_delete_own_authorization_precedes_write_reservation(self):
        self.check_author_before_spending_write("delete-own", "DELETE")

    def test_read_quota_survives_reassignment_and_restart(self):
        self.claim()
        with patch.object(
            ToolSession,
            "api",
            side_effect=lambda method, path, data=None: (
                [] if "messages?" in path else {"id": CID, "type": 0}
            ),
        ) as api:
            read = {"command": "get-messages", "args": [CID]}
            for _ in range(MAX_TOOL_READS):
                self.call(read)
            self.store = WorkStore(self.store.path, lambda: 10**11)
            self.token = self.store.claim(1)["lease"]
            api.reset_mock()
            with self.assertRaisesRegex(ToolError, "read_limit"):
                self.call(read)
            api.assert_not_called()

    def test_busy_job_does_not_block_another_assignment(self):
        self.claim()
        self.store.edit(add=[{**self.q, "message_id": OTHER}])
        first = {"id": MID, "lease": self.token}
        other = self.store.claim(1)
        slots = ToolSlots()
        started, release = Event(), Event()

        def run(uid, req):
            if req["id"] == MID:
                started.set()
                self.assertTrue(release.wait(5))
            return req["id"]

        with patch.object(work_tools, "run_helper", side_effect=run), ThreadPoolExecutor(1) as pool:
            future = pool.submit(_tool, self.store, slots, 1, first)
            try:
                self.assertTrue(started.wait(5))
                with self.assertRaisesRegex(ToolError, "busy"):
                    _tool(self.store, slots, 1, first)
                self.assertEqual(_tool(self.store, slots, 1, other), OTHER)
            finally:
                release.set()
            self.assertEqual(future.result(), MID)

    def test_native_stdout_is_not_the_result_channel(self):
        helper = self.state / "bin/assignment-tool.py"
        helper.parent.mkdir()
        helper.write_text(
            "import sys,os\nos.write(1,b'noise on fd 1')\n"
            'os.write(int(sys.argv[1]),b\'{"untrusted":true,"result":42}\')\n'
        )
        with patch.object(
            work_tools, "__file__", str(self.state / "src/muse_discord/work_tools.py")
        ):
            self.assertEqual(work_tools.run_helper(1, {}), {"untrusted": True, "result": 42})


if __name__ == "__main__":
    unittest.main()
