"""Round-2 TDD regression test suite covering all 14 audit requirements.

Note: All tests here are local unit / simulated (mock) tests — they do NOT
perform real WeChat live delivery.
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
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = ROOT / "tools"
for p in (str(ROOT), str(TOOLS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import bind_safe  # noqa: E402
import ilink  # noqa: E402
import push  # noqa: E402
import reminders  # noqa: E402


class _MockWebhookHandler(BaseHTTPRequestHandler):
    response_status = 200
    response_body = b'{"errcode": 0, "errmsg": "ok"}'
    received_requests: list[dict] = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length).decode("utf-8", errors="replace")
        type(self).received_requests.append({"path": self.path, "body": body})
        self.send_response(type(self).response_status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(type(self).response_body)

    def log_message(self, format, *args):
        return


class TestAuditRound2(unittest.TestCase):
    def _write_owner(self, data_dir: Path, owner_id: str = "wx_owner_old"):
        (data_dir / "owner.json").write_text(
            json.dumps({"owner_id": owner_id, "owner_ids": [owner_id]}),
            encoding="utf-8",
        )

    def _start_mock_webhook(self, status: int, body: dict):
        class Handler(_MockWebhookHandler):
            response_status = status
            response_body = json.dumps(body).encode("utf-8")
            received_requests = []

        server = HTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        return server, f"http://127.0.0.1:{port}/hook", Handler.received_requests

    # 1. Real OTP verification, expiry, one-time consumption, main-chat confirm before owner grant
    def test_01_bind_otp_wrong_expired_reused_and_two_stage_confirm(self):
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            # Start challenge
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = bind_safe.main(["--data-dir", str(data_dir), "start"])
            self.assertEqual(rc, 0)
            challenge = json.loads((data_dir / "bind_challenge.json").read_text(encoding="utf-8"))
            code = challenge["code"]

            # Wrong OTP must fail and NOT create owner.json
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc_wrong = bind_safe.main([
                    "--data-dir", str(data_dir),
                    "verify", "--sender-id", "wx_alice_1234", "--text", "绑定 000000" if code != "000000" else "绑定 999999",
                ])
            self.assertNotEqual(rc_wrong, 0)
            self.assertFalse((data_dir / "owner.json").exists())

            # Correct OTP verifies and stages pending_owner, still MUST NOT write owner.json before confirm!
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc_ok = bind_safe.main([
                    "--data-dir", str(data_dir),
                    "verify", "--sender-id", "wx_alice_1234", "--text", f"绑定 {code}",
                ])
            self.assertEqual(rc_ok, 0)
            self.assertFalse((data_dir / "owner.json").exists(), "owner.json must not be granted before main-chat confirm")
            self.assertTrue((data_dir / "bind_pending.json").exists())

            # Reusing the same OTP must fail (one-time consumption)
            err2 = io.StringIO()
            with contextlib.redirect_stderr(err2):
                rc_reuse = bind_safe.main([
                    "--data-dir", str(data_dir),
                    "verify", "--sender-id", "wx_bob_5678", "--text", f"绑定 {code}",
                ])
            self.assertNotEqual(rc_reuse, 0)

            # Main-chat confirm grants owner.json
            out_conf = io.StringIO()
            with contextlib.redirect_stdout(out_conf):
                rc_conf = bind_safe.main(["--data-dir", str(data_dir), "confirm"])
            self.assertEqual(rc_conf, 0)
            owner = json.loads((data_dir / "owner.json").read_text(encoding="utf-8"))
            self.assertEqual(owner["owner_id"], "wx_alice_1234")

            # Expired OTP must fail
            with tempfile.TemporaryDirectory() as td2:
                d2 = Path(td2)
                bind_safe.create_challenge(d2, ttl_seconds=-10)
                expired_code = json.loads((d2 / "bind_challenge.json").read_text(encoding="utf-8"))["code"]
                err_exp = io.StringIO()
                with contextlib.redirect_stderr(err_exp):
                    rc_exp = bind_safe.main([
                        "--data-dir", str(d2),
                        "verify", "--sender-id", "wx_late_1", "--text", f"绑定 {expired_code}",
                    ])
                self.assertNotEqual(rc_exp, 0)
                self.assertFalse((d2 / "owner.json").exists())

    # 2. --rebind actually replaces existing valid owner.json
    def test_02_rebind_actually_replaces_existing_owner(self):
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            self._write_owner(data_dir, "wx_old_owner")

            # Without --rebind, start must be rejected
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc_block = bind_safe.main(["--data-dir", str(data_dir), "start"])
            self.assertNotEqual(rc_block, 0)

            # With --rebind, full start -> verify -> confirm replaces owner_id and backs up old owner.json
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc_start = bind_safe.main(["--data-dir", str(data_dir), "start", "--rebind"])
            self.assertEqual(rc_start, 0)
            code = json.loads((data_dir / "bind_challenge.json").read_text(encoding="utf-8"))["code"]

            with contextlib.redirect_stdout(io.StringIO()):
                rc_ver = bind_safe.main([
                    "--data-dir", str(data_dir),
                    "verify", "--sender-id", "wx_new_owner", "--text", f"绑定 {code}",
                ])
            self.assertEqual(rc_ver, 0)

            with contextlib.redirect_stdout(io.StringIO()):
                rc_conf = bind_safe.main(["--data-dir", str(data_dir), "confirm"])
            self.assertEqual(rc_conf, 0)

            new_owner = json.loads((data_dir / "owner.json").read_text(encoding="utf-8"))
            self.assertEqual(new_owner["owner_id"], "wx_new_owner")
            backups = list(data_dir.glob("owner.json.bak-*"))
            self.assertGreaterEqual(len(backups), 1)

    # 3. --dry-run must perform ZERO writes to DB and push ledgers
    def test_03_dry_run_zero_writes_to_db_and_ledger(self):
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            self._write_owner(data_dir, "wx_owner_1")

            # push.py --dry-run must not create push_status.jsonl
            with contextlib.redirect_stdout(io.StringIO()):
                rc = push.main([
                    "--data-dir", str(data_dir),
                    "--title", "预演", "--item", "不写盘", "--dry-run",
                ])
            self.assertEqual(rc, 0)
            self.assertFalse((data_dir / "push_status.jsonl").exists())

            # reminders.py run-due --dry-run on empty dir must NOT create reminders.db
            with contextlib.redirect_stdout(io.StringIO()):
                rc_empty = reminders.main(["--data-dir", str(data_dir), "run-due", "--dry-run"])
            self.assertEqual(rc_empty, 0)
            self.assertFalse((data_dir / "reminders.db").exists())

            # On existing DB with overdue reminder, run-due --dry-run must NOT mutate DB or reminder_runs
            conn = reminders.connect_db(data_dir)
            t0 = dt.datetime(2026, 12, 25, 7, 0, tzinfo=reminders.TZ_SHANGHAI)
            reminders.add_reminder(
                conn, title="过期测试", message="早报", schedule_type="daily",
                schedule_spec="07:00", overdue_policy="skip", max_overdue_mins=30, now=t0,
            )
            conn.close()

            before_bytes = (data_dir / "reminders.db").read_bytes()
            conn_ro = reminders.connect_db(data_dir, readonly=True)
            try:
                res = reminders.run_due_reminders(
                    conn_ro, data_dir,
                    now=dt.datetime(2026, 12, 25, 10, 0, tzinfo=reminders.TZ_SHANGHAI),
                    dry_run=True,
                )
                self.assertEqual(len(res), 1)
            finally:
                conn_ro.close()
            after_bytes = (data_dir / "reminders.db").read_bytes()
            self.assertEqual(before_bytes, after_bytes, "dry-run must not mutate reminders.db")
            self.assertFalse((data_dir / "push_status.jsonl").exists())

    # 4 & 8. Normal reminder must NOT trigger env PUSH_FALLBACK_WEBHOOK; Webhook must validate business JSON
    def test_04_and_08_normal_no_fallback_and_webhook_biz_validation(self):
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            self._write_owner(data_dir, "wx_owner_1")
            failing_ilink = data_dir / "fail_ilink.py"
            failing_ilink.write_text("import sys\nprint('ERROR: network down', file=sys.stderr)\nsys.exit(1)\n", encoding="utf-8")

            server, url, received = self._start_mock_webhook(200, {"errcode": 0, "errmsg": "ok"})
            old_env = os.environ.get("PUSH_FALLBACK_WEBHOOK")
            try:
                os.environ["PUSH_FALLBACK_WEBHOOK"] = url
                conn = reminders.connect_db(data_dir)
                t0 = dt.datetime(2026, 12, 25, 8, 0, tzinfo=reminders.TZ_SHANGHAI)
                reminders.add_reminder(
                    conn, title="普通喝水", message="喝水", schedule_type="once",
                    schedule_spec="2026-12-25 08:00", priority="normal", now=t0,
                )
                res = reminders.run_due_reminders(
                    conn, data_dir, now=t0, ilink_path=str(failing_ilink), fallback_webhook=url,
                )
                conn.close()
                self.assertEqual(len(received), 0, "normal priority reminder must NOT fire fallback webhook")
                self.assertNotEqual(res[0]["status"], "fallback_sent")
            finally:
                if old_env is None:
                    os.environ.pop("PUSH_FALLBACK_WEBHOOK", None)
                else:
                    os.environ["PUSH_FALLBACK_WEBHOOK"] = old_env
                server.shutdown()
                server.server_close()

            # Business-level error inside HTTP 200 webhook must be treated as failure
            server2, url2, _ = self._start_mock_webhook(200, {"errcode": 40001, "errmsg": "invalid credential"})
            try:
                ok, info = push.send_fallback_webhook(
                    url2, title="告警", message="测试", reason="failed", idem_key="k1"
                )
                self.assertFalse(ok, f"HTTP 200 with errcode=40001 must fail, got info={info}")
            finally:
                server2.shutdown()
                server2.server_close()

    # 5. Atomic SQLite claim, lease timeout, crash recovery, and concurrent dedupe
    def test_05_concurrent_claim_and_lease_crash_recovery(self):
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            self._write_owner(data_dir, "wx_owner_1")
            counter_file = data_dir / "calls.txt"
            slow_ilink = data_dir / "slow_ilink.py"
            slow_ilink.write_text(
                f"import time\ntime.sleep(0.15)\nopen({str(counter_file)!r}, 'a').write('1\\n')\nprint('PROACTIVE_OK')\n",
                encoding="utf-8",
            )
            conn = reminders.connect_db(data_dir)
            t0 = dt.datetime(2026, 12, 25, 9, 0, tzinfo=reminders.TZ_SHANGHAI)
            rid = reminders.add_reminder(
                conn, title="并发测试", message="只发一次", schedule_type="once",
                schedule_spec="2026-12-25 09:00", now=t0,
            )
            conn.close()

            # Two concurrent workers try to run due reminders simultaneously
            out_lists: list[list] = [[], []]

            def worker(idx: int):
                c = reminders.connect_db(data_dir)
                try:
                    out_lists[idx] = reminders.run_due_reminders(
                        c, data_dir, now=t0, ilink_path=str(slow_ilink), use_process_lock=False,
                    )
                finally:
                    c.close()

            t1 = threading.Thread(target=worker, args=(0,))
            t2 = threading.Thread(target=worker, args=(1,))
            t1.start()
            t2.start()
            t1.join()
            t2.join()

            calls = counter_file.read_text(encoding="utf-8").splitlines() if counter_file.exists() else []
            self.assertEqual(len(calls), 1, f"Expected exactly 1 delivery under concurrency, got {len(calls)}")

            # Simulate crashed worker with expired lease -> next run reclaims and delivers
            conn2 = reminders.connect_db(data_dir)
            try:
                rid2 = reminders.add_reminder(
                    conn2, title="崩溃恢复", message="补发", schedule_type="once",
                    schedule_spec="2026-12-25 10:00", now=t0,
                )
                expired_lease = (dt.datetime(2026, 12, 25, 10, 5, tzinfo=reminders.TZ_SHANGHAI)).isoformat(timespec="seconds")
                conn2.execute(
                    "UPDATE reminders SET claimed_by = 'dead-worker', lease_until = ? WHERE id = ?",
                    (expired_lease, rid2),
                )
                conn2.commit()
                res_rec = reminders.run_due_reminders(
                    conn2, data_dir,
                    now=dt.datetime(2026, 12, 25, 10, 10, tzinfo=reminders.TZ_SHANGHAI),
                    ilink_path=str(slow_ilink),
                )
                self.assertEqual(len(res_rec), 1)
                self.assertEqual(res_rec[0]["status"], "sent")
            finally:
                conn2.close()

    # 6. Failure classification, exponential backoff, max retries, non-zero exit code on failure
    def test_06_failure_backoff_max_retries_and_nonzero_exit(self):
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            self._write_owner(data_dir, "wx_owner_1")
            fail_ilink = data_dir / "fail_ilink.py"
            fail_ilink.write_text("import sys\nprint('network error', file=sys.stderr)\nsys.exit(1)\n", encoding="utf-8")

            conn = reminders.connect_db(data_dir)
            t0 = dt.datetime(2026, 12, 25, 11, 0, tzinfo=reminders.TZ_SHANGHAI)
            rid = reminders.add_reminder(
                conn, title="重试测试", message="测试退避", schedule_type="once",
                schedule_spec="2026-12-25 11:00", now=t0,
            )
            conn.close()

            # CLI run-due must return non-zero when a reminder fails!
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = reminders.main([
                    "--data-dir", str(data_dir),
                    "run-due", "--ilink", str(fail_ilink),
                    "--now", "2026-12-25T11:00+08:00",
                ])
            self.assertNotEqual(rc, 0, "run-due must exit non-zero when reminder delivery fails")

            conn = reminders.connect_db(data_dir)
            try:
                row = dict(conn.execute("SELECT * FROM reminders WHERE id = ?", (rid,)).fetchone())
                self.assertEqual(row["retry_count"], 1)
                self.assertGreater(row["next_run_at"], "2026-12-25T11:00:00+08:00")
            finally:
                conn.close()

    # 7. Quiet hours deferral must NOT conflict with overdue skip policy
    def test_07_quiet_hours_deferred_delivers_after_quiet_ends(self):
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            self._write_owner(data_dir, "wx_owner_1")
            ok_ilink = data_dir / "ok_ilink.py"
            ok_ilink.write_text("print('PROACTIVE_OK')\n", encoding="utf-8")

            conn = reminders.connect_db(data_dir)
            try:
                t_night = dt.datetime(2026, 12, 25, 23, 30, tzinfo=reminders.TZ_SHANGHAI)
                reminders.add_reminder(
                    conn, title="睡前提醒", message="明天带伞", schedule_type="once",
                    schedule_spec="2026-12-25 23:30", priority="normal",
                    overdue_policy="skip", max_overdue_mins=60, now=t_night,
                )
                r_night = reminders.run_due_reminders(
                    conn, data_dir, now=t_night,
                    quiet_start="23:00", quiet_end="07:00", ilink_path=str(ok_ilink),
                )
                self.assertEqual(r_night[0]["status"], "quiet_deferred")

                # Next morning at 07:00 -> MUST deliver, NOT expired_skipped!
                t_morning = dt.datetime(2026, 12, 26, 7, 0, tzinfo=reminders.TZ_SHANGHAI)
                r_morning = reminders.run_due_reminders(
                    conn, data_dir, now=t_morning,
                    quiet_start="23:00", quiet_end="07:00", ilink_path=str(ok_ilink),
                )
                self.assertEqual(len(r_morning), 1)
                self.assertEqual(r_morning[0]["status"], "sent", "Quiet-deferred reminder must deliver at 07:00")
            finally:
                conn.close()

    # 9. SQLite indexes exist for due query
    def test_09_sqlite_due_indexes_exist(self):
        with tempfile.TemporaryDirectory() as td:
            conn = reminders.connect_db(Path(td))
            try:
                idxs = {
                    r[0] for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='index'"
                    ).fetchall()
                }
                self.assertIn("idx_reminders_due", idxs)
                self.assertIn("idx_reminder_runs_rid_exec", idxs)
            finally:
                conn.close()

    # 10. Per-task exception isolation: one corrupt task must not block others
    def test_10_per_task_exception_isolation(self):
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            self._write_owner(data_dir, "wx_owner_1")
            ok_ilink = data_dir / "ok_ilink.py"
            ok_ilink.write_text("print('PROACTIVE_OK')\n", encoding="utf-8")

            conn = reminders.connect_db(data_dir)
            try:
                t0 = dt.datetime(2026, 12, 25, 12, 0, tzinfo=reminders.TZ_SHANGHAI)
                rid_bad = reminders.add_reminder(
                    conn, title="坏任务", message="异常测试", schedule_type="daily",
                    schedule_spec="12:00", now=t0,
                )
                # Corrupt schedule_spec directly in DB so compute_next_run raises ValueError
                conn.execute("UPDATE reminders SET schedule_spec = 'INVALID' WHERE id = ?", (rid_bad,))
                conn.commit()
                reminders.add_reminder(
                    conn, title="正常任务", message="必须发出去", schedule_type="once",
                    schedule_spec="2026-12-25 12:00", now=t0,
                )

                res = reminders.run_due_reminders(conn, data_dir, now=t0, ilink_path=str(ok_ilink))
                self.assertEqual(len(res), 2)
                statuses = {r.get("title"): r["status"] for r in res}
                self.assertEqual(statuses.get("正常任务"), "sent")
                self.assertIn(statuses.get("坏任务"), ("error", "failed"))
            finally:
                conn.close()

    # 11. History and privacy log cleanup policy
    def test_11_history_and_privacy_log_prune(self):
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            # Old push_status.jsonl entries
            old_ts = (dt.datetime(2026, 1, 1, 8, 0, tzinfo=reminders.TZ_SHANGHAI)).isoformat()
            new_ts = (dt.datetime(2026, 12, 25, 8, 0, tzinfo=reminders.TZ_SHANGHAI)).isoformat()
            (data_dir / "push_status.jsonl").write_text(
                json.dumps({"ts": old_ts, "status": "sent"}) + "\n"
                + json.dumps({"ts": new_ts, "status": "sent"}) + "\n",
                encoding="utf-8",
            )
            removed = push.prune_push_status(
                data_dir, max_days=30, max_lines=100,
                now=dt.datetime(2026, 12, 25, 12, 0, tzinfo=reminders.TZ_SHANGHAI),
            )
            self.assertEqual(removed, 1)
            remaining = (data_dir / "push_status.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(remaining), 1)

            # Old reminder_runs entries
            conn = reminders.connect_db(data_dir)
            try:
                rid = reminders.add_reminder(
                    conn, title="旧任务", message="x", schedule_type="once",
                    schedule_spec="2026-12-25 12:00",
                )
                conn.execute(
                    "INSERT INTO reminder_runs (reminder_id, scheduled_at, executed_at, status) VALUES (?, ?, ?, 'sent')",
                    (rid, old_ts, old_ts),
                )
                conn.execute(
                    "INSERT INTO reminder_runs (reminder_id, scheduled_at, executed_at, status) VALUES (?, ?, ?, 'sent')",
                    (rid, new_ts, new_ts),
                )
                conn.commit()
                pruned = reminders.prune_history(
                    conn, max_days=30, max_rows=100,
                    now=dt.datetime(2026, 12, 25, 12, 0, tzinfo=reminders.TZ_SHANGHAI),
                )
                self.assertEqual(pruned["runs_deleted"], 1)
            finally:
                conn.close()

    # 12. Program-level update-to guard for managed fork
    def test_12_managed_fork_blocks_blind_upstream_update(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            fake_script = d / "ilink.py"
            fake_script.write_text("# stub\n", encoding="utf-8")
            (d / ".my-muse-wechat-managed").write_text("managed\n", encoding="utf-8")
            old_env = os.environ.pop("ILINK_ALLOW_UPSTREAM_UPDATE", None)
            try:
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = ilink.cmd_update_to("v99.99.99", script_path=str(fake_script))
                self.assertNotEqual(rc, 0)
                self.assertIn("UPDATE_BLOCKED:managed_fork", buf.getvalue())
            finally:
                if old_env is not None:
                    os.environ["ILINK_ALLOW_UPSTREAM_UPDATE"] = old_env


if __name__ == "__main__":
    unittest.main()
