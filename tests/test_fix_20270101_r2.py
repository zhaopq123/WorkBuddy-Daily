# -*- coding: utf-8 -*-
"""2027-01-01 豆包可靠性升级回归测试：auth_expired 自愈、自动补签轮询、调度展示。"""
import contextlib
import io
import sys
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import doubao_bridge as db
import doubao_core as dc
import scheduler


def run_cmd(cfg, ledger, *, query_side_effect, post_return=None, retry_pending=False, refresh_checked=False, account=None):
    args = SimpleNamespace(dry=False, refresh_checked=refresh_checked, interval=0,
                           account=account, retry_pending=retry_pending)
    post_mock = mock.Mock(return_value=post_return or {"state": "claimed", "reward": 200})
    events = []
    with mock.patch.object(dc, "load_config", return_value=cfg), \
         mock.patch.object(dc, "load_ledger", side_effect=lambda day: ledger), \
         mock.patch.object(dc, "save_ledger", return_value=None), \
         mock.patch.object(dc, "append_event", side_effect=lambda ev: events.append(ev)), \
         mock.patch.object(dc, "update_config", return_value=None), \
         mock.patch.object(dc, "prune_old_ledgers", return_value=None), \
         mock.patch.object(dc, "query_detail", side_effect=query_side_effect), \
         mock.patch.object(dc, "post_checkin", post_mock):
        rc = dc.cmd_run(args)
    return rc, post_mock, events


class SelfHealTests(unittest.TestCase):
    def test_1_stale_auth_expired_with_http_ready_heals_and_signs(self):
        cfg = {"accounts": [{"name": "A", "cookie": "c", "seed": "s"}], "settings": {}}
        ledger = {"date": "2027-01-01", "accounts": {"A": {"status": "auth_expired", "attempts": 1, "terminal": True}}}
        rc, post_mock, events = run_cmd(cfg, ledger, query_side_effect=lambda c, s, t=20: {"state": "ready", "reward_amount": 200})
        self.assertEqual(0, rc)
        self.assertEqual(1, post_mock.call_count, "误判 auth_expired 经 HTTP 复核 ready 后应允许签到")
        self.assertEqual("claimed", ledger["accounts"]["A"]["status"])
        self.assertEqual(1, ledger["accounts"]["A"]["attempts"], "自愈后从干净账本重新记录")
        self.assertTrue(any(e.get("result") == "ready" and "纠正" in e.get("msg", "") for e in events))

    def test_2_stale_auth_expired_with_http_already_maps_to_already_no_write(self):
        cfg = {"accounts": [{"name": "A", "cookie": "c", "seed": "s"}], "settings": {}}
        ledger = {"date": "2027-01-01", "accounts": {"A": {"status": "auth_expired", "attempts": 1, "terminal": True}}}
        rc, post_mock, _ = run_cmd(cfg, ledger, query_side_effect=lambda c, s, t=20: {
            "state": "already", "continuous_days": 3, "total_amount": 900, "reward_amount": 200})
        self.assertEqual(0, rc)
        self.assertEqual(0, post_mock.call_count)
        self.assertEqual("already", ledger["accounts"]["A"]["status"])
        self.assertEqual(200, ledger["accounts"]["A"]["reward"])

    def test_3_true_auth_expired_stays_terminal_and_no_write(self):
        cfg = {"accounts": [{"name": "A", "cookie": "c", "seed": "s"}], "settings": {}}
        ledger = {"date": "2027-01-01", "accounts": {"A": {"status": "auth_expired", "attempts": 1, "terminal": True}}}
        rc, post_mock, _ = run_cmd(cfg, ledger, query_side_effect=lambda c, s, t=20: {"state": "auth_expired", "msg": "710012001"})
        self.assertEqual(0, rc)
        self.assertEqual(0, post_mock.call_count)
        self.assertEqual("auth_expired", ledger["accounts"]["A"]["status"])


class RetryPendingTests(unittest.TestCase):
    def test_1_retry_skips_claimed_risk_fused_write_failed_and_processes_read_failed(self):
        cfg = {"accounts": [{"name": n, "cookie": "c-" + n, "seed": "s-" + n} for n in ("A", "B", "C", "D")], "settings": {}}
        ledger = {"date": "2027-01-01", "accounts": {
            "A": {"status": "claimed", "attempts": 1, "terminal": True},
            "B": {"status": "risk_fused", "attempts": 1, "terminal": False},
            "C": {"status": "write_failed", "attempts": 1, "terminal": False},
            "D": {"status": "read_failed", "attempts": 1, "terminal": False},
        }}
        rc, post_mock, _ = run_cmd(cfg, ledger, query_side_effect=lambda c, s, t=20: {"state": "ready", "reward_amount": 200},
                                   retry_pending=True)
        self.assertEqual(0, rc)
        self.assertEqual(1, post_mock.call_count, "只应补签未发过写的 read_failed 账号")
        self.assertEqual("claimed", ledger["accounts"]["D"]["status"])
        self.assertEqual("risk_fused", ledger["accounts"]["B"]["status"])
        self.assertEqual("write_failed", ledger["accounts"]["C"]["status"])
        self.assertEqual("claimed", ledger["accounts"]["A"]["status"])

    def test_2_retry_heals_auth_expired_ready_and_signs(self):
        cfg = {"accounts": [{"name": "E", "cookie": "c", "seed": "s"}], "settings": {}}
        ledger = {"date": "2027-01-01", "accounts": {"E": {"status": "auth_expired", "attempts": 1, "terminal": True}}}
        rc, post_mock, _ = run_cmd(cfg, ledger, query_side_effect=lambda c, s, t=20: {"state": "ready", "reward_amount": 200},
                                   retry_pending=True)
        self.assertEqual(0, rc)
        self.assertEqual(1, post_mock.call_count)
        self.assertEqual("claimed", ledger["accounts"]["E"]["status"])

    def test_3_retry_auth_expired_still_expired_no_write_no_event_spam(self):
        cfg = {"accounts": [{"name": "E", "cookie": "c", "seed": "s"}], "settings": {}}
        ledger = {"date": "2027-01-01", "accounts": {"E": {"status": "auth_expired", "attempts": 1, "terminal": True}}}
        rc, post_mock, events = run_cmd(cfg, ledger, query_side_effect=lambda c, s, t=20: {"state": "auth_expired"},
                                        retry_pending=True)
        self.assertEqual(0, rc)
        self.assertEqual(0, post_mock.call_count)
        self.assertEqual([], events, "补签轮询跳过已终态账号不得重复写事件刷屏")

    def test_4_retry_mode_processes_missing_account(self):
        cfg = {"accounts": [{"name": "F", "cookie": "c", "seed": "s"}], "settings": {}}
        ledger = {"date": "2027-01-01", "accounts": {}}
        rc, post_mock, _ = run_cmd(cfg, ledger, query_side_effect=lambda c, s, t=20: {"state": "ready", "reward_amount": 200},
                                   retry_pending=True)
        self.assertEqual(0, rc)
        self.assertEqual(1, post_mock.call_count)
        self.assertEqual("claimed", ledger["accounts"]["F"]["status"])


class OverviewProgressAndWorkerTests(unittest.TestCase):
    def test_1_overview_prefers_today_ledger_progress_over_stale_live_panel(self):
        import json, tempfile
        from pathlib import Path as _P
        cfg = {"accounts": [{"name": "A", "cookie": "c", "seed": "s",
                             "live_panel": {"continuous_days": 4, "progress_total": 1700, "available_total": 900,
                                            "total_days": 4, "today_reward": 200},
                             "live_panel_at": "2026-12-31T17:28:09+08:00"}],
               "settings": {}}
        ledger = {"2027-01-01": {"date": "2027-01-01", "accounts": {"A": {
            "status": "claimed", "continuous_days": 5, "total_amount": 1900, "available_total": 1100,
            "total_days": 5, "reward": 200, "last_at": "2027-01-01T10:17:27+08:00"}}}}
        with tempfile.TemporaryDirectory() as tmp:
            fake = SimpleNamespace(
                STATE_LABELS={"claimed": "已领取", "ready": "未签"},
                TERMINAL_STATES={"claimed", "already", "no_task", "auth_expired"},
                TIMEOUT_DEFAULT=20,
                home_dir=lambda: tmp,
                data_dir=lambda: str(_P(tmp) / "data"),
                today_key=lambda: "2027-01-01",
                load_config=lambda: json.loads(json.dumps(cfg, ensure_ascii=False)),
                save_config=lambda c: None,
                load_ledger=lambda day: ledger.get(day, {}),
                save_ledger=lambda led: None,
                seed_for=lambda a: "seed",
            )
            import datetime as _dt
            with mock.patch.object(db, "load_dc", return_value=fake), \
                 mock.patch.object(db, "beijing_now", return_value=_dt.datetime(2027, 1, 1, 10, 0, tzinfo=db.TZ8)):
                ov = db.build_overview()
        row = ov["accounts"][0]
        self.assertEqual(5, row["continuous_days"])
        self.assertEqual(1900, row["total_amount"])
        self.assertEqual(1100, row["available_total"])
        self.assertEqual(5, row["total_days"])

    def test_2_worker_single_chrome_and_bounded_warm(self):
        js = (ROOT / "doubao_sign_worker.mjs").read_text(encoding="utf-8")
        self.assertIn("const MAX_CHROME = 1;", js)
        core = (ROOT / "doubao_core.py").read_text(encoding="utf-8")
        self.assertIn("warm_sign_accounts(_first, settings)", core)


class SchedulerRetryTests(unittest.TestCase):
    def test_1_retry_times_derived_from_configured_slot(self):
        with mock.patch.object(scheduler, "doubao_times", return_value=((8, 0),)):
            self.assertEqual(((8, 30), (9, 30), (11, 0)), scheduler.doubao_retry_times())
        with mock.patch.object(scheduler, "doubao_times", return_value=((23, 40),)):
            # 跨午夜的补签时点属于次日账本，无意义，直接不生成
            self.assertEqual((), scheduler.doubao_retry_times())

    def test_2_jobs_at_includes_doubao_retry(self):
        with mock.patch.object(scheduler, "doubao_times", return_value=((8, 0),)):
            jobs = scheduler.jobs_at(datetime(2027, 1, 1, 8, 30))
            kr = [j for j in jobs if j[0] == "doubao_retry"]
            self.assertEqual(1, len(kr))
            self.assertEqual("豆包补签检查", kr[0][1])
            self.assertEqual([], [j for j in scheduler.jobs_at(datetime(2027, 1, 1, 8, 30)) if j[0] == "doubao"])

    def test_3_upcoming_runs_and_runtime(self):
        with mock.patch.object(scheduler, "doubao_times", return_value=((8, 0),)):
            rows = scheduler.upcoming_runs(datetime(2027, 1, 1, 7, 30), limit=12)
        self.assertIn("doubao_retry", [r["kind"] for r in rows])
        self.assertIn("doubao_retry", scheduler.MAX_RUNTIME)
        self.assertIn("doubao_retry", scheduler.MAX_RUNTIME)

    def test_4_launch_doubao_retry_skips_when_doubao_running(self):
        class AliveProc:
            pid = 999
            def poll(self): return None
        with mock.patch.object(scheduler, "_log") as lg:
            started = scheduler.launch("doubao_retry", "豆包补签检查", ["--doubao-retry"], {"doubao": AliveProc()})
        self.assertFalse(started)
        self.assertTrue(any("另一豆包任务仍在运行" in str(c.args[0]) for c in lg.call_args_list))


class BridgeRetryFlagAndFrontendTests(unittest.TestCase):
    def test_1_run_checkin_retry_only_passes_flag_no_refresh_checked(self):
        captured = []
        fake = SimpleNamespace(returncode=0, stdout="ok", stderr="")
        dc_fake = SimpleNamespace(read_events=lambda **kw: [], load_config=lambda: {"accounts": [{"name": "X"}], "settings": {}})
        with mock.patch.object(db, "load_dc", return_value=dc_fake), \
             mock.patch.object(db, "doubao_script", return_value=Path("doubao_core.py")), \
             mock.patch.object(db.subprocess, "run", side_effect=lambda args, **kw: (captured.append(args), fake)[1]):
            code, res = db.run_checkin({"manual": False, "retry_only": True})
        self.assertEqual(200, code)
        self.assertIn("--retry-pending", captured[0])
        self.assertNotIn("--refresh-checked", captured[0])

    def test_2_main_cli_run_scheduled_retry(self):
        calls = []
        def fake_run(body):
            calls.append(body)
            return 200, {"ok": True, "out": "", "message": "done"}
        buf = io.StringIO()
        with mock.patch.object(db, "run_checkin", side_effect=fake_run), contextlib.redirect_stdout(buf):
            rc = db.main_cli(["--run-scheduled-retry"])
        self.assertEqual(0, rc)
        self.assertEqual(1, len(calls))
        self.assertTrue(calls[0].get("retry_only"))
        self.assertFalse(calls[0].get("manual"))

    def test_3_frontend_and_server_labels(self):
        html = (ROOT / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn('doubao_retry: "豆包补签检查"', html)
        self.assertIn('kind === "doubao_retry"', html)
        self.assertIn("meta.version || '3.3.0'", html)
        self.assertIn('"version": "3.3.0"', (ROOT / "dashboard_server.py").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
