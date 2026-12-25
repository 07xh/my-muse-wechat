import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent.parent / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import reminders  # noqa: E402


class TestRemindersEngine(unittest.TestCase):
    def _setup_env(self, tmp_path: Path):
        (tmp_path / "owner.json").write_text(
            json.dumps({"owner_id": "wx_owner_1", "owner_ids": ["wx_owner_1"]}),
            encoding="utf-8",
        )
        fake_ilink = tmp_path / "fake_ilink.py"
        fake_ilink.write_text(
            "import sys\n"
            "print('PROACTIVE_OK')\n",
            encoding="utf-8",
        )
        return fake_ilink

    def test_add_list_snooze_done_cancel(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            conn = reminders.connect_db(tmp_path)
            try:
                now = dt.datetime(2026, 12, 25, 7, 30, tzinfo=reminders.TZ_SHANGHAI)
                rid = reminders.add_reminder(
                    conn,
                    title="喝水",
                    message="喝一杯温水",
                    schedule_type="daily",
                    schedule_spec="08:00",
                    now=now,
                )
                active = reminders.list_reminders(conn)
                self.assertEqual(len(active), 1)
                self.assertEqual(active[0]["next_run_at"], "2026-12-25T08:00:00+08:00")

                snoozed = reminders.snooze_reminder(conn, rid, 10, now=now)
                self.assertEqual(snoozed, "2026-12-25T07:40:00+08:00")

                reminders.set_status(conn, rid, "done", now=now)
                self.assertEqual(len(reminders.list_reminders(conn)), 0)
                self.assertEqual(len(reminders.list_reminders(conn, include_all=True)), 1)
            finally:
                conn.close()

    def test_run_due_daily_and_same_day_repeated_content(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            fake_ilink = self._setup_env(tmp_path)
            conn = reminders.connect_db(tmp_path)
            try:
                t0 = dt.datetime(2026, 12, 25, 7, 50, tzinfo=reminders.TZ_SHANGHAI)
                reminders.add_reminder(
                    conn, title="喝水", message="喝水", schedule_type="daily", schedule_spec="08:00", now=t0
                )
                reminders.add_reminder(
                    conn, title="喝水", message="喝水", schedule_type="daily", schedule_spec="14:00", now=t0
                )

                # At 08:00 -> only first fires
                r1 = reminders.run_due_reminders(
                    conn,
                    tmp_path,
                    now=dt.datetime(2026, 12, 25, 8, 0, tzinfo=reminders.TZ_SHANGHAI),
                    ilink_path=str(fake_ilink),
                )
                self.assertEqual(len(r1), 1)
                self.assertEqual(r1[0]["status"], "sent")

                # At 14:00 -> second fires with distinct key
                r2 = reminders.run_due_reminders(
                    conn,
                    tmp_path,
                    now=dt.datetime(2026, 12, 25, 14, 0, tzinfo=reminders.TZ_SHANGHAI),
                    ilink_path=str(fake_ilink),
                )
                self.assertEqual(len(r2), 1)
                self.assertEqual(r2[0]["status"], "sent")
                self.assertNotEqual(r1[0]["key"], r2[0]["key"])
            finally:
                conn.close()

    def test_quiet_hours_and_critical_bypass(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            fake_ilink = self._setup_env(tmp_path)
            conn = reminders.connect_db(tmp_path)
            try:
                night = dt.datetime(2026, 12, 25, 23, 30, tzinfo=reminders.TZ_SHANGHAI)
                reminders.add_reminder(
                    conn,
                    title="普通提醒",
                    message="整理笔记",
                    schedule_type="once",
                    schedule_spec="2026-12-25 23:30",
                    priority="normal",
                    now=night,
                )
                reminders.add_reminder(
                    conn,
                    title="紧急告警",
                    message="考试报名截止",
                    schedule_type="once",
                    schedule_spec="2026-12-25 23:30",
                    priority="critical",
                    now=night,
                )
                res = reminders.run_due_reminders(
                    conn,
                    tmp_path,
                    now=night,
                    quiet_start="23:00",
                    quiet_end="07:00",
                    ilink_path=str(fake_ilink),
                )
                by_title = {r.get("title", "normal"): r["status"] for r in res}
                self.assertEqual(len(res), 2)
                self.assertIn("quiet_deferred", [r["status"] for r in res])
                self.assertEqual(by_title.get("紧急告警"), "sent")
            finally:
                conn.close()

    def test_overdue_skip_policy(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            fake_ilink = self._setup_env(tmp_path)
            conn = reminders.connect_db(tmp_path)
            try:
                t0 = dt.datetime(2026, 12, 25, 7, 0, tzinfo=reminders.TZ_SHANGHAI)
                reminders.add_reminder(
                    conn,
                    title="早报",
                    message="每日早报",
                    schedule_type="daily",
                    schedule_spec="07:00",
                    overdue_policy="skip",
                    max_overdue_mins=30,
                    now=t0,
                )
                # Run 2 hours late -> skipped & advanced to next day
                res = reminders.run_due_reminders(
                    conn,
                    tmp_path,
                    now=dt.datetime(2026, 12, 25, 9, 0, tzinfo=reminders.TZ_SHANGHAI),
                    ilink_path=str(fake_ilink),
                )
                self.assertEqual(res[0]["status"], "expired_skipped")
                active = reminders.list_reminders(conn)
                self.assertEqual(active[0]["next_run_at"], "2026-12-26T07:00:00+08:00")
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
