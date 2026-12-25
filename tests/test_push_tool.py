import contextlib
import datetime as dt
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent.parent / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import bind_safe  # noqa: E402
import push  # noqa: E402


class TestPushTool(unittest.TestCase):
    def _write_owner(self, tmp_path: Path, owner_id: str = "wx_owner_123"):
        (tmp_path / "owner.json").write_text(
            json.dumps({"owner_id": owner_id, "owner_ids": [owner_id]}),
            encoding="utf-8",
        )

    def test_same_day_different_times_generate_distinct_keys(self):
        k1 = push.build_idempotency_key(
            None,
            "喝水",
            recipient="wx_owner_123",
            task_id="water",
            scheduled_at="2026-12-25T08:00+08:00",
        )
        k2 = push.build_idempotency_key(
            None,
            "喝水",
            recipient="wx_owner_123",
            task_id="water",
            scheduled_at="2026-12-25T14:00+08:00",
        )
        k1_retry = push.build_idempotency_key(
            None,
            "喝水",
            recipient="wx_owner_123",
            task_id="water",
            scheduled_at="2026-12-25T08:00+08:00",
        )
        self.assertNotEqual(k1, k2)
        self.assertEqual(k1, k1_retry)

    def test_compose_message_merges_and_rejects_bad_input(self):
        text = push.compose_message(
            title="早安日程",
            items=["08:00 线代", "14:00 实验"],
            append_renew_hint=False,
        )
        self.assertIn("**早安日程**", text)
        self.assertIn("- 08:00 线代", text)
        with self.assertRaises(ValueError):
            push.compose_message(body="   ")
        with self.assertRaises(ValueError):
            push.compose_message(body="--key leaked")

    def test_owner_whitelist_enforced_by_default(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            self._write_owner(tmp_path, "wx_owner_123")
            with self.assertRaises(ValueError):
                push.resolve_and_validate_recipient(tmp_path, "wx_stranger_999")
            allowed = push.resolve_and_validate_recipient(
                tmp_path, "wx_stranger_999", allow_non_owner=True
            )
            self.assertEqual(allowed, "wx_stranger_999")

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

    def test_push_records_status_and_handles_duplicate(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            self._write_owner(tmp_path, "wx_owner_123")
            fake_ilink = tmp_path / "fake_ilink.py"
            fake_ilink.write_text(
                "import sys\n"
                "seen = set()\n"
                "key = sys.argv[sys.argv.index('--key') + 1]\n"
                "log = sys.argv[0] + '.seen'\n"
                "import os\n"
                "if os.path.exists(log):\n"
                "    seen = set(open(log).read().splitlines())\n"
                "if key in seen:\n"
                "    print('SEND_ALREADY_SENT')\n"
                "    sys.exit(0)\n"
                "open(log, 'a').write(key + '\\n')\n"
                "print('PROACTIVE_OK')\n",
                encoding="utf-8",
            )

            # 08:00 喝水 -> sent
            buf1 = io.StringIO()
            with contextlib.redirect_stdout(buf1):
                rc1 = push.main([
                    "--data-dir", str(tmp_path),
                    "--ilink", str(fake_ilink),
                    "--task-id", "water",
                    "--scheduled-at", "2026-12-25T08:00+08:00",
                    "--item", "喝水",
                    "--json",
                ])
            self.assertEqual(rc1, 0)
            self.assertEqual(json.loads(buf1.getvalue())["status"], "sent")

            # 14:00 喝水 -> sent (NOT swallowed!)
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = push.main([
                    "--data-dir", str(tmp_path),
                    "--ilink", str(fake_ilink),
                    "--task-id", "water",
                    "--scheduled-at", "2026-12-25T14:00+08:00",
                    "--item", "喝水",
                    "--json",
                ])
            self.assertEqual(rc2, 0)
            self.assertEqual(json.loads(buf2.getvalue())["status"], "sent")

            # 08:00 retry with --fail-on-duplicate -> skipped_already_sent (rc=3)
            buf3 = io.StringIO()
            with contextlib.redirect_stdout(buf3):
                rc3 = push.main([
                    "--data-dir", str(tmp_path),
                    "--ilink", str(fake_ilink),
                    "--task-id", "water",
                    "--scheduled-at", "2026-12-25T08:00+08:00",
                    "--item", "喝水",
                    "--fail-on-duplicate",
                    "--json",
                ])
            self.assertEqual(rc3, 3)
            self.assertEqual(json.loads(buf3.getvalue())["status"], "skipped_already_sent")

            lines = (tmp_path / "push_status.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 3)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(os.stat(tmp_path / "push_status.jsonl").st_mode), 0o600)

    def test_bind_safe_challenge_and_rebind_guard(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = bind_safe.main(["--data-dir", str(tmp_path), "--challenge-only"])
            self.assertEqual(rc, 0)
            self.assertIn("BIND_CHALLENGE_CODE:", buf.getvalue())
            self.assertTrue((tmp_path / "bind_challenge.json").is_file())

            # Existing owner blocks without --rebind
            self._write_owner(tmp_path, "wx_owner_123456")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc2 = bind_safe.main(["--data-dir", str(tmp_path), "--challenge-only"])
            self.assertEqual(rc2, 4)
            self.assertIn("BIND_ALREADY_CONFIGURED", err.getvalue())


if __name__ == "__main__":
    unittest.main()
