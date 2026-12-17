import os
import sys
import tempfile
import unittest
from datetime import datetime
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import scheduler


class SchedulerTests(unittest.TestCase):
    def test_jobs_at_full_and_retry_slots(self):
        self.assertEqual([j[0] for j in scheduler.jobs_at(datetime(2026, 1, 1, 7, 0))], ["full"])
        self.assertEqual([j[0] for j in scheduler.jobs_at(datetime(2026, 1, 1, 12, 0))], ["full"])
        self.assertEqual([j[0] for j in scheduler.jobs_at(datetime(2026, 1, 1, 23, 30))], ["full"])
        jobs = scheduler.jobs_at(datetime(2026, 1, 1, 7, 10))
        self.assertEqual(jobs[0][0], "retry")
        self.assertEqual(jobs[0][2], ["--sign-retry-only"])
        # Buddy 轻量巡检：每小时 :05 / :25 / :45，不与整点全流程或 10 分钟补签撞车
        buddy = scheduler.jobs_at(datetime(2026, 1, 1, 7, 5))
        self.assertEqual(buddy[0][0], "buddy")
        self.assertEqual(buddy[0][2], ["--buddy-tick"])
        self.assertEqual(scheduler.jobs_at(datetime(2026, 1, 1, 13, 25))[0][0], "buddy")
        self.assertEqual(scheduler.jobs_at(datetime(2026, 1, 1, 12, 50))[0][0], "retry")
        self.assertEqual(scheduler.jobs_at(datetime(2026, 1, 1, 13, 10)), [])
        self.assertEqual(scheduler.jobs_at(datetime(2026, 1, 1, 13, 45))[0][0], "buddy")

    def test_retry_times_skip_full_slots(self):
        self.assertNotIn((7, 0), scheduler.RETRY_TIMES)
        self.assertNotIn((12, 0), scheduler.RETRY_TIMES)
        self.assertIn((7, 10), scheduler.RETRY_TIMES)
        self.assertIn((12, 50), scheduler.RETRY_TIMES)
        self.assertEqual(len(scheduler.RETRY_TIMES), 34)

    def test_upcoming_runs_sorted_and_rolls_to_next_day(self):
        rows = scheduler.upcoming_runs(datetime(2026, 1, 1, 23, 45), limit=8)
        times = [row["time"] for row in rows]
        self.assertEqual(times, sorted(times))
        self.assertEqual(rows[0]["time"], "2026-01-02 00:05")
        self.assertEqual(rows[0]["kind"], "buddy")
        self.assertIn("2026-01-02 07:00", times)

    def test_watchdog_limits_defined(self):
        self.assertIn("full", scheduler.MAX_RUNTIME)
        self.assertIn("retry", scheduler.MAX_RUNTIME)
        self.assertIn("buddy", scheduler.MAX_RUNTIME)
        self.assertGreater(scheduler.MAX_RUNTIME["full"], scheduler.MAX_RUNTIME["retry"])
        # 3 账号全流程实测约 25-30 分钟，上限不能低于 30 分钟，否则会把正常全流程误杀
        self.assertGreaterEqual(scheduler.MAX_RUNTIME["full"], 30 * 60)
        # 并发占用的宽限期：整点全流程被手动查询撞上时继续重试，而不是直接放弃
        self.assertGreaterEqual(scheduler.LAUNCH_GRACE_SECONDS, 60)

    def test_launch_skips_when_external_task_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(scheduler, "LOG_DIR", tmp), \
                 mock.patch.object(scheduler, "TASK_LOG", os.path.join(tmp, "cron.log")), \
                 mock.patch.object(scheduler, "SCHED_LOG", os.path.join(tmp, "scheduler.log")), \
                 mock.patch.object(scheduler, "external_task_running", return_value=True):
                started = scheduler.launch("retry", "签到补签", ["--sign-retry-only"], {})
        self.assertFalse(started)

    def test_external_task_running_reads_proc_cmdline(self):
        with mock.patch.object(scheduler.os, "listdir", return_value=["999999"]):
            fake_open = mock.mock_open(read_data=b"python3\0workbuddy_daily.py\0")
            with mock.patch("builtins.open", fake_open):
                self.assertTrue(scheduler.external_task_running())
            fake_open = mock.mock_open(read_data=b"python3\0dashboard_server.py\0")
            with mock.patch("builtins.open", fake_open):
                self.assertFalse(scheduler.external_task_running())


if __name__ == "__main__":
    unittest.main()
