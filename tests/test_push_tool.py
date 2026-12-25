import contextlib
import datetime as dt
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent.parent / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import push  # noqa: E402


class TestPushTool(unittest.TestCase):
    def test_compose_message_merges_title_and_items(self):
        text = push.compose_message(
            title="早安日程",
            items=["08:00 线代", "14:00 实验"],
            append_renew_hint=False,
        )
        self.assertIn("**早安日程**", text)
        self.assertIn("- 08:00 线代", text)
        self.assertIn("- 14:00 实验", text)

    def test_compose_message_rejects_empty_and_flag_prefix(self):
        with self.assertRaises(ValueError):
            push.compose_message(body="   ")
        with self.assertRaises(ValueError):
            push.compose_message(body="--key leaked")

    def test_estimate_token_age_hours_and_renew_hint(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            now = dt.datetime(2026, 12, 25, 22, 0, tzinfo=push.TZ_SHANGHAI)
            old_ts = (now - dt.timedelta(hours=21)).timestamp()
            (tmp_path / "contacts.json").write_text(
                json.dumps({"owner-1": {"updated_at": old_ts}}),
                encoding="utf-8",
            )
            age = push.estimate_token_age_hours(tmp_path, "owner-1", now_ts=now.timestamp())
            self.assertIsNotNone(age)
            self.assertGreaterEqual(age, 20.9)
            self.assertLessEqual(age, 21.1)

            text = push.compose_message(body="记得复习", append_renew_hint=True)
            self.assertIn(push.DEFAULT_RENEW_HINT, text)

    def test_dry_run_reads_owner_and_generates_deterministic_key(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            (tmp_path / "owner.json").write_text(
                json.dumps({"owner_id": "wx_owner_123", "owner_ids": ["wx_owner_123"]}),
                encoding="utf-8",
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = push.main(
                    [
                        "--data-dir",
                        str(tmp_path),
                        "--title",
                        "测试提醒",
                        "--item",
                        "任务 A",
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertEqual(out["to"], "wx_owner_123")
            self.assertTrue(out["key"].startswith("push-"))
            self.assertIn("- 任务 A", out["message"])


if __name__ == "__main__":
    unittest.main()
