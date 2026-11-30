import json
import os
import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]


class WorkerStart(unittest.TestCase):
    def test_delayed_handoff_does_not_start_adapter(self):
        main = runpy.run_path(str(ROOT / "bin/run-assignment.py"))["main"]
        submit = Mock()
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.dict(os.environ, CREDENTIALS_DIRECTORY=temp),
            patch.dict(main.__globals__, exchange=submit),
        ):
            credential = Path(temp) / "assignment"
            credential.write_text(
                json.dumps({"id": "123", "lease": "test", "context": {}, "expires": 1600})
            )
            with patch("time.time", return_value=1051), patch("subprocess.Popen") as adapter:
                self.assertEqual(main("socket", ["adapter"]), 1)
                adapter.assert_not_called()
                submit.assert_not_called()
            with patch("time.time", return_value=1000):
                self.assertEqual(
                    main(
                        "socket",
                        [
                            sys.executable,
                            "-c",
                            "import sys; sys.stdin.read(); print('{\"text\":null}')",
                        ],
                    ),
                    0,
                )
                submit.assert_called_once_with(
                    "socket", {"op": "submit", "id": "123", "lease": "test", "text": None}
                )


if __name__ == "__main__":
    unittest.main()
