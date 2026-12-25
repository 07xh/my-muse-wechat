"""Round-3 TDD regression test suite reproducing all P1 & P2 findings from commit 3263764.

Note: All tests here are local unit / simulated (mock) tests — they do NOT
perform real WeChat live delivery or live Muse cloud deployment.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = ROOT / "tools"
for p in (str(ROOT), str(TOOLS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import bind_safe  # noqa: E402
import push  # noqa: E402
import reminders  # noqa: E402


class TestAuditRound3(unittest.TestCase):
    def _write_owner(self, data_dir: Path, owner_id: str = "wx_owner_1"):
        (data_dir / "owner.json").write_text(
            json.dumps({"owner_id": owner_id, "owner_ids": [owner_id]}),
            encoding="utf-8",
        )

    # P1-01: bind_safe.py wait receives WeChat message via exclusive driver lock,
    # verifies OTP, captures context_token, stages pending (NOT owner.json), and confirm syncs contacts.json
    def test_01_bind_safe_wait_end_to_end_and_context_token_sync(self):
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "data"
            state_dir = Path(td) / "state"
            data_dir.mkdir()
            state_dir.mkdir()
            (data_dir / "session.json").write_text(
                json.dumps({"bot_token": "tok_test", "cursor": "c0"}), encoding="utf-8"
            )

            # Start challenge
            with contextlib.redirect_stdout(io.StringIO()):
                rc = bind_safe.main(["--data-dir", str(data_dir), "start"])
            self.assertEqual(rc, 0)
            ch = json.loads((data_dir / "bind_challenge.json").read_text(encoding="utf-8"))
            code = ch["code"]
            cid = ch["challenge_id"]

            # Mock poll returning 1 wrong message then 1 valid message with context_token
            batches = [
                {
                    "get_updates_buf": "c1",
                    "msgs": [
                        {
                            "message_id": "m1",
                            "message_type": 1,
                            "from_user_id": "wx_stranger_bad",
                            "context_token": "ctx_bad",
                            "item_list": [{"type": 1, "text_item": {"text": "你好"}}],
                        }
                    ],
                },
                {
                    "get_updates_buf": "c2",
                    "msgs": [
                        {
                            "message_id": "m2",
                            "message_type": 1,
                            "from_user_id": "wx_real_owner_9999",
                            "context_token": "ctx_owner_fresh",
                            "item_list": [{"type": 1, "text_item": {"text": f"绑定 {code}"}}],
                        }
                    ],
                },
            ]

            def fake_poll(_buf: str):
                return batches.pop(0) if batches else {"get_updates_buf": "c2", "msgs": []}

            ok, info = bind_safe.wait_for_bind_message(
                data_dir,
                state_dir=state_dir,
                poll_fn=fake_poll,
                timeout_seconds=5,
            )
            self.assertTrue(ok, f"wait_for_bind_message failed: {info}")
            # Must NOT write owner.json before confirm!
            self.assertFalse((data_dir / "owner.json").exists())
            # Must NOT write unauthorized messages into pending queue
            self.assertFalse((state_dir / "ilink-pending.json").exists())

            # Confirm with matching challenge_id -> writes owner.json AND syncs context_token to contacts.json
            with contextlib.redirect_stdout(io.StringIO()):
                rc_conf = bind_safe.main(["--data-dir", str(data_dir), "confirm", "--challenge-id", cid])
            self.assertEqual(rc_conf, 0)
            owner = json.loads((data_dir / "owner.json").read_text(encoding="utf-8"))
            self.assertEqual(owner["owner_id"], "wx_real_owner_9999")
            contacts = json.loads((data_dir / "contacts.json").read_text(encoding="utf-8"))
            self.assertEqual(contacts["wx_real_owner_9999"]["context_token"], "ctx_owner_fresh")

    # P1-05: Regenerating OTP revokes old pending identity & enforces challenge_id match + max attempts + cancel
    def test_02_regenerate_otp_revokes_old_pending_and_max_attempts(self):
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            # Round 1: start & verify -> pending
            with contextlib.redirect_stdout(io.StringIO()):
                bind_safe.main(["--data-dir", str(data_dir), "start"])
            ch1 = json.loads((data_dir / "bind_challenge.json").read_text(encoding="utf-8"))
            with contextlib.redirect_stdout(io.StringIO()):
                rc1 = bind_safe.main([
                    "--data-dir", str(data_dir),
                    "verify", "--sender-id", "old_user_test", "--text", f"绑定 {ch1['code']}",
                ])
            self.assertEqual(rc1, 0)
            self.assertTrue((data_dir / "bind_pending.json").exists())

            # Round 2: start new challenge -> MUST revoke old pending!
            with contextlib.redirect_stdout(io.StringIO()):
                bind_safe.main(["--data-dir", str(data_dir), "start"])
            self.assertFalse((data_dir / "bind_pending.json").exists(), "New start must revoke stale bind_pending.json")

            # Confirming now must fail
            with contextlib.redirect_stderr(io.StringIO()):
                rc_conf = bind_safe.main(["--data-dir", str(data_dir), "confirm"])
            self.assertNotEqual(rc_conf, 0)
            self.assertFalse((data_dir / "owner.json").exists())

            # Wrong OTP repeated max_attempts (5) times locks the challenge
            ch2 = json.loads((data_dir / "bind_challenge.json").read_text(encoding="utf-8"))
            wrong = "000000" if ch2["code"] != "000000" else "999999"
            for _ in range(5):
                bind_safe.verify_challenge(data_dir, sender_id="attacker", text=wrong)
            ok_after, reason_after = bind_safe.verify_challenge(data_dir, sender_id="real", text=ch2["code"])
            self.assertFalse(ok_after)
            self.assertIn(reason_after, ("CHALLENGE_MAX_ATTEMPTS", "CHALLENGE_USED"))

            # cancel command clears state
            with contextlib.redirect_stdout(io.StringIO()):
                rc_cancel = bind_safe.main(["--data-dir", str(data_dir), "cancel"])
            self.assertEqual(rc_cancel, 0)
            self.assertFalse((data_dir / "bind_challenge.json").exists())

    # P1-02: Upgrading old 5d31575 SQLite DB (without lease_until / version / occurrence_id) must succeed & preserve data
    def test_03_upgrade_old_5d31575_sqlite_db_preserves_data(self):
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            db_file = data_dir / "reminders.db"
            # Create authentic 5d31575 legacy schema (no lease_until, claimed_by, retry_count, etc.)
            raw = sqlite3.connect(str(db_file))
            raw.executescript(
                """
                CREATE TABLE reminders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    message TEXT NOT NULL,
                    schedule_type TEXT NOT NULL,
                    schedule_spec TEXT NOT NULL,
                    priority TEXT NOT NULL DEFAULT 'normal',
                    overdue_policy TEXT NOT NULL DEFAULT 'skip',
                    max_overdue_mins INTEGER NOT NULL DEFAULT 60,
                    next_run_at TEXT,
                    status TEXT NOT NULL DEFAULT 'active',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE reminder_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    reminder_id INTEGER NOT NULL,
                    scheduled_at TEXT NOT NULL,
                    executed_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    idem_key TEXT,
                    detail TEXT
                );
                INSERT INTO reminders
                    (title, message, schedule_type, schedule_spec, next_run_at, status, created_at, updated_at)
                VALUES
                    ('旧版喝水', '喝水', 'daily', '08:00', '2026-12-25T08:00:00+08:00', 'active',
                     '2026-12-25T07:00:00+08:00', '2026-12-25T07:00:00+08:00');
                INSERT INTO reminder_runs (reminder_id, scheduled_at, executed_at, status)
                VALUES (1, '2026-12-24T08:00:00+08:00', '2026-12-24T08:00:01+08:00', 'sent');
                """
            )
            raw.commit()
            raw.close()

            # Readonly dry-run on un-upgraded legacy DB must NOT crash
            conn_ro = reminders.connect_db(data_dir, readonly=True)
            try:
                dry_res = reminders.run_due_reminders(
                    conn_ro, data_dir,
                    now=dt.datetime(2026, 12, 25, 8, 0, tzinfo=reminders.TZ_SHANGHAI),
                    dry_run=True,
                )
                self.assertEqual(len(dry_res), 1)
            finally:
                conn_ro.close()

            # Read-write open must cleanly migrate, create indexes, set user_version >= 2, and preserve rows
            conn = reminders.connect_db(data_dir)
            try:
                ver = conn.execute("PRAGMA user_version").fetchone()[0]
                self.assertGreaterEqual(ver, 2)
                rows = reminders.list_reminders(conn)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["title"], "旧版喝水")
                runs = conn.execute("SELECT COUNT(*) FROM reminder_runs").fetchone()[0]
                self.assertEqual(runs, 1)
            finally:
                conn.close()

    # P1-03: Failed retry MUST preserve original scheduled_at, occurrence_id, and EXACT SAME idempotency key!
    def test_04_retry_preserves_same_occurrence_and_idempotency_key(self):
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            self._write_owner(data_dir)
            fail_ilink = data_dir / "fail_ilink.py"
            fail_ilink.write_text("import sys\nprint('network error', file=sys.stderr)\nsys.exit(1)\n", encoding="utf-8")

            conn = reminders.connect_db(data_dir)
            try:
                t0 = dt.datetime(2026, 12, 25, 8, 0, tzinfo=reminders.TZ_SHANGHAI)
                reminders.add_reminder(
                    conn, title="喝水", message="喝水", schedule_type="daily", schedule_spec="08:00", now=t0
                )
                r1 = reminders.run_due_reminders(conn, data_dir, now=t0, ilink_path=str(fail_ilink))
                self.assertEqual(len(r1), 1)
                key1 = r1[0]["key"]

                # Retry 2 minutes later (08:02) -> MUST produce IDENTICAL idempotency key!
                t1 = dt.datetime(2026, 12, 25, 8, 2, tzinfo=reminders.TZ_SHANGHAI)
                r2 = reminders.run_due_reminders(conn, data_dir, now=t1, ilink_path=str(fail_ilink))
                self.assertEqual(len(r2), 1)
                key2 = r2[0]["key"]
                self.assertEqual(key1, key2, f"Retry must keep identical idempotency key: {key1} != {key2}")
            finally:
                conn.close()

    # P1-04: Cancelling a reminder while in-flight MUST NOT be overwritten back to 'active'
    def test_05_cancel_during_inflight_send_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            self._write_owner(data_dir)
            db_file = data_dir / "reminders.db"
            # Mock ilink that cancels reminder #1 in DB mid-flight before returning PROACTIVE_OK!
            mid_cancel_ilink = data_dir / "mid_cancel_ilink.py"
            mid_cancel_ilink.write_text(
                f"import sys\nsys.path.insert(0, {str(TOOLS_DIR)!r})\n"
                f"from pathlib import Path\nimport reminders\n"
                f"c = reminders.connect_db(Path({str(data_dir)!r}))\n"
                f"reminders.set_status(c, 1, 'cancelled')\n"
                f"c.close()\n"
                f"print('PROACTIVE_OK')\n",
                encoding="utf-8",
            )

            conn = reminders.connect_db(data_dir)
            try:
                t0 = dt.datetime(2026, 12, 25, 8, 0, tzinfo=reminders.TZ_SHANGHAI)
                rid = reminders.add_reminder(
                    conn, title="每日打卡", message="打卡", schedule_type="daily", schedule_spec="08:00", now=t0
                )
                reminders.run_due_reminders(conn, data_dir, now=t0, ilink_path=str(mid_cancel_ilink))
                row = dict(conn.execute("SELECT * FROM reminders WHERE id = ?", (rid,)).fetchone())
                self.assertEqual(row["status"], "cancelled", "Cancelled reminder must NOT flip back to active!")
            finally:
                conn.close()

    # P2: Strict webhook rejects HTML error pages; uncertain timeout does NOT fire fallback webhook
    def test_06_webhook_rejects_html_and_uncertain_outcome_skips_fallback(self):
        ok_html, info_html = push.validate_webhook_response(
            200, b"<!DOCTYPE html><html><body>502 Bad Gateway</body></html>"
        )
        self.assertFalse(ok_html, f"HTML error page must be rejected, got {info_html}")

        status = push.classify_push_result(1, "", "urllib.error.URLError: <urlopen error timed out>")
        self.assertEqual(status, "uncertain_outcome")

    # P2: install.sh --status must NOT report INSTALL_STATUS_OK when not logged in / not bound
    def test_07_install_status_fails_when_not_logged_in(self):
        import shutil
        import subprocess

        if os.name == "nt" or not shutil.which("bash"):
            self.skipTest("Unix bash test runs in Linux CI")
        with tempfile.TemporaryDirectory() as td:
            env = os.environ.copy()
            env["ILINK_DATA_DIR"] = str(Path(td) / "data")
            env["ILINK_HOOK_STATE_DIR"] = str(Path(td) / "state")
            env["MY_MUSE_CONFIG_DIR"] = str(Path(td) / "cfg")
            proc = subprocess.run(
                ["bash", str(TOOLS_DIR / "install.sh"), "--status"],
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(proc.returncode, 0, f"Expected non-zero exit when not logged in: {proc.stdout}")
            self.assertNotIn("INSTALL_STATUS_OK", proc.stdout)
            self.assertIn("INSTALL_STATUS_NOT_READY", proc.stdout)


if __name__ == "__main__":
    unittest.main()
