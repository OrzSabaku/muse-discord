"""Drive the file relay through a real Unix socket and the Muse hook runtime stub."""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from muse_discord.muse_relay import handle, respond

ROOT = Path(__file__).resolve().parents[2]


class Relay(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.runtime = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.turns = self.runtime / "turns"
        self.turns.mkdir(mode=0o700)
        self.path = self.runtime / "session.sock"
        self.uid = os.geteuid()
        server = await asyncio.start_unix_server(
            lambda r, w: handle(self.turns, self.uid, r, w), self.path
        )
        await self.enterAsyncContext(server)

    async def command(self, *args, data=None, runtime=None, status=0):
        cmd = (
            [sys.executable, ROOT / "bin/muse-relay.py", self.runtime, *args]
            if args
            else ["bash", ROOT / "hooks/muse-relay.sh"]
        )
        process = await asyncio.create_subprocess_exec(
            *cmd,
            env=dict(
                os.environ,
                MUSE_DISCORD_DIR=str(ROOT),
                MUSE_RELAY_DIR=str(self.runtime),
                MUSE_RELAY_PYTHON=sys.executable,
                HATCH_HOOK_RUNTIME=str(runtime or ROOT / "tests/_lib/hook_runtime.sh"),
            ),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await process.communicate(data)
        self.assertEqual(process.returncode, status, err)
        return err if status else out

    async def wake(self):
        async with asyncio.timeout(5):
            while not list(self.turns.glob("turn-*/pending")):
                await asyncio.sleep(0.01)
        wake = await self.command()
        self.assertNotIn(b"private", wake)
        token = json.loads(wake.splitlines()[1])["turn"]
        self.assertTrue((await self.command()).startswith(b"SILENT:"))
        return token, json.loads(await self.command("show", token))

    async def test_tool_and_final_reply_on_fresh_wakes(self):
        reader, writer = await asyncio.open_unix_connection(self.path)
        self.addCleanup(writer.close)
        context = {"memory_instruction": "use only public facts", "content": "private"}
        writer.write(json.dumps({"context": context}).encode() + b"\n")
        first, initial = await self.wake()
        self.assertEqual(initial, {"context": context, "tool_exchanges": []})
        call = {"tool": {"command": "get-messages", "args": ["456", "5"]}}
        await self.command("reply", first, data=json.dumps(call).encode())
        self.assertEqual(json.loads(await asyncio.wait_for(reader.readline(), 5)), call)
        self.assertFalse((self.turns / first).exists())
        result = {"tool_result": {"untrusted": True, "result": "recent messages"}}
        writer.write(json.dumps(result).encode() + b"\n")
        second, followup = await self.wake()
        self.assertNotEqual(first, second)
        self.assertEqual(followup, {"context": context, "tool_exchanges": [call | result]})
        with self.assertRaises(ValueError):
            respond(self.turns / first, b'{"text":"late"}')
        await self.command("reply", second, data=b'{"text":"done"}\n\n')
        self.assertEqual(await asyncio.wait_for(reader.read(), 5), b'{"text": "done"}\n')
        self.assertFalse(list(self.turns.iterdir()))

    async def test_disconnect_removes_claimed_files(self):
        _, writer = await asyncio.open_unix_connection(self.path)
        writer.write(b'{"context":{"memory_instruction":"no memory"}}\n')
        turn, _ = await self.wake()
        writer.close()
        await writer.wait_closed()
        async with asyncio.timeout(3):
            while (self.turns / turn).exists():
                await asyncio.sleep(0.01)

    async def test_wrong_uid_is_disconnected_before_wake(self):
        self.uid += 1
        reader, writer = await asyncio.open_unix_connection(self.path)
        self.addCleanup(writer.close)
        self.assertEqual(await asyncio.wait_for(reader.read(), 3), b"")
        self.assertFalse(list(self.turns.iterdir()))

    async def test_missing_memory_instruction_prevents_wake(self):
        reader, writer = await asyncio.open_unix_connection(self.path)
        self.addCleanup(writer.close)
        writer.write(b'{"context":{"content":"hello"}}\n')
        self.assertEqual(await asyncio.wait_for(reader.read(), 3), b"")
        self.assertFalse(list(self.turns.iterdir()))

    async def test_timeout_removes_pending_turn(self):
        with patch("muse_discord.muse_relay.DEADLINE_SECONDS", 0.5):
            reader, writer = await asyncio.open_unix_connection(self.path)
            self.addCleanup(writer.close)
            writer.write(b'{"context":{"memory_instruction":"no memory"}}\n')
            async with asyncio.timeout(3):
                while not list(self.turns.glob("turn-*/pending")):
                    await asyncio.sleep(0.01)
                self.assertEqual(await reader.read(), b"")
            self.assertFalse(list(self.turns.iterdir()))

    async def test_failed_wake_retries_only_before_dispatch(self):
        reader, writer = await asyncio.open_unix_connection(self.path)
        self.addCleanup(writer.close)
        writer.write(b'{"context":{"memory_instruction":"no memory"}}\n')
        async with asyncio.timeout(5):
            while not list(self.turns.glob("turn-*/pending")):
                await asyncio.sleep(0.01)
        folder = next(self.turns.iterdir())
        runtime = self.runtime / "failed.sh"
        runtime.write_text("wake() { exit 1; }\n")
        self.assertIn(b"requeued", await self.command(runtime=runtime, status=1))
        turn, _ = await self.wake()
        self.assertEqual(turn, folder.name)
        await self.command("release", turn, status=1)
        self.assertTrue((await self.command()).startswith(b"SILENT:"))
        await self.command("reply", turn, data=b'{"text":null}')
        self.assertEqual(json.loads(await asyncio.wait_for(reader.readline(), 5)), {"text": None})

    async def test_uncertain_wake_is_not_replayed(self):
        folder = self.turns / "turn-123"
        folder.mkdir(mode=0o700)
        (folder / "pending").write_bytes(b"{}")
        runtime = self.runtime / "uncertain.sh"
        runtime.write_text("wake() { echo partial; return 1; }\n")
        self.assertIn(b"outcome unknown", await self.command(runtime=runtime, status=1))
        self.assertTrue((await self.command()).startswith(b"SILENT:"))

    async def test_invalid_text_can_be_corrected_before_publication(self):
        reader, writer = await asyncio.open_unix_connection(self.path)
        self.addCleanup(writer.close)
        writer.write(b'{"context":{"memory_instruction":"no memory"}}\n')
        turn, _ = await self.wake()
        text = "あ" * 10922 + "ab"
        for invalid in (" \t\n", text + "x"):
            data = json.dumps({"text": invalid}, ensure_ascii=False).encode()
            await self.command("reply", turn, data=data, status=3)
            self.assertFalse((self.turns / turn / "response").exists())
        data = json.dumps({"text": text}, ensure_ascii=False).encode()
        await self.command("reply", turn, data=data)
        self.assertEqual(json.loads(await asyncio.wait_for(reader.readline(), 5)), {"text": text})

    async def test_concurrent_polls_and_duplicate_answer(self):
        folder = self.turns / "turn-123"
        folder.mkdir(mode=0o700)
        (folder / "pending").write_bytes(b"{}")
        outputs = await asyncio.gather(self.command(), self.command())
        self.assertEqual(sum(out.startswith(b"WAKE:") for out in outputs), 1)
        await self.command("show", folder.name)
        respond(folder, b'{"text":"first"}')
        with self.assertRaises(FileExistsError):
            respond(folder, b'{"text":"second"}')
        self.assertEqual(json.loads((folder / "response").read_bytes()), {"text": "first"})


if __name__ == "__main__":
    unittest.main()
