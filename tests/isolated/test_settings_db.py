import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from muse_discord import muse_settings as MS
from muse_discord.settings import database
from muse_discord.settings.overlay import overlay_lock


class SettingsStore(unittest.TestCase):
    def test_undo_and_failed_edit_keep_values_and_history_consistent(self):
        with (
            tempfile.TemporaryDirectory() as d,
            patch.dict(
                os.environ,
                {
                    "MUSE_DISCORD_INSTANCE": "demo",
                    "MUSE_DISCORD_STATE_DIR": d,
                    "MUSE_DISCORD_RUNTIME_DIR": d,
                    "MUSE_DISCORD_CONFIG": d + "/config.yaml",
                },
            ),
        ):
            path = Path(d) / "settings.sqlite"
            config = Path(d) / "config.yaml"
            config.write_text('owners: ["123"]\n')
            initial = {"values": {}, "history": []}
            database.initialize(path, lambda: initial)
            actor = MS.WriteActor(by="123")
            key = "everywhere.style.length"
            watcher = MS.Watcher(str(config))
            with self.assertRaises(RuntimeError), overlay_lock(path):
                MS.set_value(str(config), key, "detailed", actor=actor)
                raise RuntimeError("aborted outer change")
            self.assertFalse(database.read(path)["history"])
            MS.set_value(str(config), key, "detailed", actor=actor)
            self.assertTrue(watcher.poll()[0])
            current = database.read(path)
            self.assertEqual(current["values"][key]["value"], "detailed")
            self.assertEqual(current["history"][-1]["key"], key)
            database.initialize(path, lambda: self.fail("must not reimport after restart"))
            MS.undo(str(config), "everywhere", actor=actor)
            self.assertNotEqual(database.read(path)["values"].get(key, {}).get("value"), "detailed")
            self.assertFalse((Path(d) / "config.discord.yaml").exists())


if __name__ == "__main__":
    unittest.main()
