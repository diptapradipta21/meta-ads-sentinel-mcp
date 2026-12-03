import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import server

REPO = Path(__file__).resolve().parent.parent


class TestCLI(unittest.TestCase):
    def test_version_flag(self):
        res = subprocess.run([sys.executable, str(REPO / "server.py"), "--version"], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout.strip(), f"meta-ads-sentinel-mcp {server.__version__}")

    def test_missing_meta_config_exits_cleanly_without_traceback(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("META_")}
        res = subprocess.run(
            [sys.executable, str(REPO / "server.py"), "--insights"],
            capture_output=True, text=True, env=env, timeout=60,
        )
        self.assertEqual(res.returncode, 2)
        self.assertIn("Configuration error", res.stderr)
        self.assertNotIn("Traceback", res.stderr)

    def test_insights_honours_level_and_preset(self):
        with patch.object(sys, "argv", ["server.py", "--insights", "--level", "adset", "--date-preset", "last_30d"]), \
             patch.object(server, "get_campaign_insights", return_value="ok") as mocked:
            with self.assertRaises(SystemExit) as ctx:
                server.main()
            self.assertEqual(ctx.exception.code, 0)
            mocked.assert_called_once_with(date_preset="last_30d", level="adset")

    def test_invalid_level_rejected(self):
        res = subprocess.run([sys.executable, str(REPO / "server.py"), "--insights", "--level", "bogus"], capture_output=True, text=True)
        self.assertEqual(res.returncode, 2)


if __name__ == "__main__":
    unittest.main()
