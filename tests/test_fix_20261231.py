# -*- coding: utf-8 -*-
"""2026-12-31 全面 debug 修复的回归测试（前端静态断言 + 后端逻辑/并发/边界）。"""
import datetime as dt
import re
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import doubao_bridge as db
import doubao_core as dc
import scheduler
import token_renewal as tr


def _fake_dc(tmp_home, cfg, ledger_map, panel=None, **overrides):
    panel_obj = panel if panel is not None else {}

    def load_ledger(day):
        return ledger_map.get(day, {"date": day, "accounts": {}})

    def save_config(c):
        (Path(tmp_home) / "config.json").write_text(json.dumps(c, ensure_ascii=False), encoding="utf-8")

    def save_ledger(led):
        ledger_map[led["date"]] = json.loads(json.dumps(led, ensure_ascii=False))

    def load_config():
        p = Path(tmp_home) / "config.json"
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8"))
        return json.loads(json.dumps(cfg, ensure_ascii=False))

    ns = SimpleNamespace(
        STATE_LABELS={"risk_fused": "领取被拒(710010702)", "ready": "今日未签", "already": "今日已签"},
        TERMINAL_STATES={"claimed", "already", "no_task", "auth_expired"},
        TIMEOUT_DEFAULT=20,
        home_dir=lambda: tmp_home,
        data_dir=lambda: str(Path(tmp_home) / "data"),
        today_key=lambda: "2026-12-31",
        load_config=load_config,
        save_config=save_config,
        load_ledger=load_ledger,
        save_ledger=save_ledger,
        seed_for=lambda a: "seed",
        query_detail=lambda cookie, seed, timeout=20: {"state": "ready", "continuous_days": 0, "total_amount": 0, "reward_amount": 200},
        query_reward_panel=lambda c, s, t=20: json.loads(json.dumps(panel_obj)),
        pop_refreshed_cookie=lambda: "",
        pop_refreshed_cookie_exp=lambda: None,
        append_event=lambda ev: None,
        read_events=lambda **kw: [],
    )
    for k, v in overrides.items():
        setattr(ns, k, v)
    return ns


class BridgeFixTests(unittest.TestCase):
    def test_1_overview_unchecked_face_reward_not_exposed_as_earned(self):
        cfg = {"accounts": [{"name": "未签号", "cookie": "c", "seed": "s",
                             "live_panel": {"today_reward": 200, "available_total": 0}}], "settings": {}}
        ledger = {"2026-12-31": {"date": "2026-12-31", "accounts": {"未签号": {"status": "ready", "reward": None}}}}
        with tempfile.TemporaryDirectory() as tmp:
            fake = _fake_dc(tmp, cfg, ledger)
            with mock.patch.object(db, "load_dc", return_value=fake):
                row = db.build_overview()["accounts"][0]
        self.assertIsNone(row["reward"], "未签账号不得把今日可领面额显示为已入账奖励")
        self.assertEqual(200, fake.load_config()["accounts"][0]["live_panel"]["today_reward"])

    def test_2_overview_done_account_keeps_face_reward_as_earned(self):
        cfg = {"accounts": [{"name": "已签号", "cookie": "c", "seed": "s",
                             "live_panel": {"today_reward": 200}}], "settings": {}}
        ledger = {"2026-12-31": {"date": "2026-12-31", "accounts": {"已签号": {"status": "already"}}}}
        with tempfile.TemporaryDirectory() as tmp:
            fake = _fake_dc(tmp, cfg, ledger)
            with mock.patch.object(db, "load_dc", return_value=fake):
                row = db.build_overview()["accounts"][0]
        self.assertEqual(200, row["reward"])

    def test_3_account_detail_unchecked_reward_not_marked_earned(self):
        cfg = {"accounts": [{"name": "A", "cookie": "c", "seed": "s"}], "settings": {}}
        ledger = {"2026-12-31": {"date": "2026-12-31", "accounts": {"A": {"status": "risk_fused", "reward": None}}}}
        panel = {"ok": True, "detail_state": "ready", "checked_in_today": False, "today_reward": 200,
                 "continuous_days": 0, "progress_total": 0, "total_days": 0, "available_total": 0, "buckets": []}
        with tempfile.TemporaryDirectory() as tmp:
            fake = _fake_dc(tmp, cfg, ledger, panel)
            with mock.patch.object(db, "load_dc", return_value=fake):
                code, res = db.account_detail({"name": "A", "local_only": False, "refresh": False})
        self.assertEqual(200, code, res)
        self.assertIsNone(res["row"]["reward"])
        self.assertEqual("risk_fused", res["row"]["status"])

    def test_4_account_detail_persists_refreshed_cookie_and_expiry(self):
        cfg = {"accounts": [{"name": "A", "cookie": "sessionid=old", "seed": "s"}], "settings": {}}
        ledger = {"2026-12-31": {"date": "2026-12-31", "accounts": {"A": {"status": "ready", "reward": None}}}}
        panel = {"ok": True, "detail_state": "already", "checked_in_today": True, "today_reward": 200,
                 "continuous_days": 1, "progress_total": 200, "total_days": 1, "available_total": 200,
                 "buckets": [], "milestones": [], "plan_name": "免费体验"}
        with tempfile.TemporaryDirectory() as tmp:
            fake = _fake_dc(tmp, cfg, ledger, panel,
                            pop_refreshed_cookie=lambda: "sessionid=new-value; sid_tt=new-value",
                            pop_refreshed_cookie_exp=lambda: 1900000000000)
            with mock.patch.object(db, "load_dc", return_value=fake), \
                 mock.patch.object(db, "_config_file_lock", return_value=__import__("contextlib").nullcontext()):
                code, res = db.account_detail({"name": "A", "local_only": False, "refresh": False})
            saved = json.loads((Path(tmp) / "config.json").read_text(encoding="utf-8"))["accounts"][0]
        self.assertEqual(200, code, res)
        self.assertIn("sessionid=new-value", saved["cookie"], "面板请求捕获的滑动续期 Cookie 必须回写配置")
        self.assertEqual(1900000000000, saved.get("cookie_expires_at"), "cookie 过期时间必须持久化供续期页展示")
        self.assertTrue(saved.get("cookie_updated_at"))
        self.assertNotIn("new-value", json.dumps(res, ensure_ascii=False), "刷新后的 Cookie 值不得回显前端")

    def test_5_account_detail_panel_auth_expired_marks_account(self):
        cfg = {"accounts": [{"name": "A", "cookie": "sessionid=old", "seed": "s"}], "settings": {}}
        ledger = {"2026-12-31": {"date": "2026-12-31", "accounts": {"A": {"status": "ready"}}}}
        panel = {"ok": False, "detail_state": "auth_expired", "msg": "登录失效（710012001）"}
        with tempfile.TemporaryDirectory() as tmp:
            fake = _fake_dc(tmp, cfg, ledger, panel)
            with mock.patch.object(db, "load_dc", return_value=fake), \
                 mock.patch.object(db, "_config_file_lock", return_value=__import__("contextlib").nullcontext()):
                code, res = db.account_detail({"name": "A", "local_only": False, "refresh": False})
            saved = json.loads((Path(tmp) / "config.json").read_text(encoding="utf-8"))["accounts"][0]
        self.assertEqual(200, code, res)
        self.assertEqual("auth_expired", saved.get("last_state"), "面板返回登录失效必须落盘，总览才能标红")
        self.assertTrue(res.get("panel_error"))

    def test_6_rename_merges_existing_ledger_key_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cfg = {"accounts": [{"name": "旧名", "cookie": "sessionid=x", "seed": "s1"}], "settings": {}}
            (home / "config.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            ldir = home / "data" / "ledger"
            ldir.mkdir(parents=True)
            both_led = {"date": "2026-12-29", "accounts": {
                "旧名": {
                    "status": "claimed", "attempts": 2, "last_at": "2026-12-29T10:00:00",
                    "history": [{"at": "2026-12-29T10:00:00", "state": "claimed"}]},
                "新名": {
                    "status": "claimed", "attempts": 1, "last_at": "2026-12-28T09:00:00",
                    "history": [{"at": "2026-12-28T09:00:00", "state": "claimed"}]},
            }}
            (ldir / "2026-12-29.json").write_text(json.dumps(both_led, ensure_ascii=False), encoding="utf-8")
            new_led = {"date": "2026-12-28", "accounts": {"新名": {
                "status": "claimed", "attempts": 1, "last_at": "2026-12-28T09:00:00",
                "history": [{"at": "2026-12-28T09:00:00", "state": "claimed"}]}}}
            (ldir / "2026-12-28.json").write_text(json.dumps(new_led, ensure_ascii=False), encoding="utf-8")
            fake = _fake_dc(tmp, cfg, {})
            fake.dc_load_config = lambda: json.loads((home / "config.json").read_text(encoding="utf-8"))
            fake.load_config = fake.dc_load_config
            with mock.patch.object(db, "load_dc", return_value=fake), \
                 mock.patch.object(db, "_config_file_lock", return_value=__import__("contextlib").nullcontext()):
                code, res = db.rename_account({"old_name": "旧名", "new_name": "新名"})
            self.assertEqual(200, code, res)
            led29 = json.loads((ldir / "2026-12-29.json").read_text(encoding="utf-8"))
            self.assertNotIn("旧名", led29["accounts"])
            merged = led29["accounts"]["新名"]
            self.assertEqual(2, len(merged["history"]), "合并同名账本键时不能丢掉历史流水")
            self.assertEqual(2, merged["attempts"])
            self.assertEqual("2026-12-29T10:00:00", merged.get("last_at"))
            led28 = json.loads((ldir / "2026-12-28.json").read_text(encoding="utf-8"))
            self.assertNotIn("旧名", led28["accounts"])

    def test_7_live_check_unexpected_error_only_marks_one_account(self):
        cfg = {"accounts": [{"name": "Boom", "cookie": "c1", "seed": "s1"},
                            {"name": "Good", "cookie": "c2", "seed": "s2"}], "settings": {}}
        ledger = {"2026-12-31": {"date": "2026-12-31", "accounts": {}}}

        def qd(cookie, seed, timeout=20):
            if cookie == "c1":
                raise ValueError("unexpected payload shape")
            return {"state": "already", "continuous_days": 2, "total_amount": 400, "reward_amount": 200}

        with tempfile.TemporaryDirectory() as tmp:
            fake = _fake_dc(tmp, cfg, ledger, query_detail=qd)
            with mock.patch.object(db, "load_dc", return_value=fake):
                code, res = db.live_check({})
        self.assertEqual(200, code, res)
        by_name = {x["name"]: x for x in res["live"]}
        self.assertEqual("read_failed", by_name["Boom"]["state"])
        self.assertEqual("already", by_name["Good"]["state"])

    def test_8_list_events_invalid_limit_uses_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = _fake_dc(tmp, {"accounts": [], "settings": {}}, {})
            with mock.patch.object(db, "load_dc", return_value=fake):
                code, res = db.list_events({"limit": "not-a-number"})
        self.assertEqual(200, code, res)
        self.assertTrue(res.get("ok"))


class CoreFixTests(unittest.TestCase):
    def test_1_no_serverchan_push_code_remains(self):
        self.assertFalse(hasattr(dc, "serverchan_send"))
        src = (ROOT / "doubao_core.py").read_text(encoding="utf-8")
        self.assertNotIn("sctapi.ftqq.com", src)
        self.assertNotIn("serverchan_key", src)

    def test_2_cron_command_uses_real_script_and_home(self):
        import contextlib as _cl
        import io as _io
        captured = {}
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(dc, "_cron_read", return_value=""), \
                 mock.patch.object(dc, "_cron_write", side_effect=lambda text: captured.setdefault("text", text)), \
                 mock.patch.object(dc, "home_dir", return_value=Path(tmp)), \
                 _cl.redirect_stdout(_io.StringIO()):
                rc = dc.cmd_cron(SimpleNamespace(action="install"))
        self.assertEqual(0, rc)
        text = captured.get("text", "")
        self.assertIn("doubao_core.py", text)
        self.assertNotIn("doubao_checkin.py", text)
        self.assertIn("DOUBAO_CHECKIN_HOME=", text)

    def test_3_prune_old_ledgers_also_cleans_old_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "ledger").mkdir()
            (base / "events").mkdir()
            (base / "ledger" / "2025-12-01.json").write_text("{}", encoding="utf-8")
            (base / "ledger" / "2026-03-01.json").write_text("{}", encoding="utf-8")
            (base / "events" / "2025-12-01.jsonl").write_text("{}\n", encoding="utf-8")
            (base / "events" / "2026-03-01.jsonl").write_text("{}\n", encoding="utf-8")
            (base / "events" / "keep-me.txt").write_text("x", encoding="utf-8")
            with mock.patch.object(dc, "data_dir", return_value=base), \
                 mock.patch.object(dc, "now", return_value=dt.datetime(2026, 3, 1, 12, 0, tzinfo=dc.TZ8)):
                dc.prune_old_ledgers(keep_days=60)
            self.assertFalse((base / "ledger" / "2025-12-01.json").exists())
            self.assertTrue((base / "ledger" / "2026-03-01.json").exists())
            self.assertFalse((base / "events" / "2025-12-01.jsonl").exists())
            self.assertTrue((base / "events" / "2026-03-01.jsonl").exists())
            self.assertTrue((base / "events" / "keep-me.txt").exists())

    def test_4_quota_buckets_bad_end_time_does_not_crash(self):
        buckets, avail = dc._parse_quota_buckets({
            "total_remaining_amount": 200,
            "groups": [{"items": [{"display_name": "赠送", "total_amount": "200", "used_amount": "0", "end_time": "not-a-timestamp"}]}],
        })
        self.assertEqual(200, avail)
        self.assertEqual(1, len(buckets))
        self.assertIsNone(buckets[0]["end_ms"])
        self.assertIsNone(buckets[0]["days_left"])


class RenewalFixTests(unittest.TestCase):
    def test_budget_exhausted_breaks_before_gap_sleep(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            cfg_home = state / "doubao"
            cfg_home.mkdir()
            cfg = {"accounts": [
                {"name": "A", "cookie": "sessionid=a", "seed": "s1", "account_key": "k1"},
                {"name": "B", "cookie": "sessionid=b", "seed": "s2", "account_key": "k2"},
                {"name": "C", "cookie": "sessionid=c", "seed": "s3", "account_key": "k3"},
            ], "settings": {}}
            (cfg_home / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
            sleeps = []
            calls = []

            def beat_ok(cookie, acct, timeout):
                calls.append(acct["name"])
                return {"ok": True, "kind": "ok", "message": "success", "http_status": 200}

            with mock.patch.dict(os.environ, {"WORKBUDDY_STATE_DIR": str(state), "DOUBAO_CHECKIN_HOME": str(cfg_home)}):
                res = tr.run_doubao_heartbeat(
                    force=True, source="manual", round_budget_sec=0.000001,
                    sleep_fn=lambda s: sleeps.append(s), beat_fn=beat_ok,
                )
        self.assertTrue(res["executed"])
        self.assertEqual(["A"], calls)
        self.assertEqual(2, res["deferred"])
        self.assertEqual([], sleeps, "预算已耗尽时不得再为空等的号间随机间隔睡觉")


class SchedulerAndFrontendFixTests(unittest.TestCase):
    def test_1_upcoming_runs_includes_token_renew(self):
        rows = scheduler.upcoming_runs(dt.datetime(2026, 1, 1, 7, 30), limit=20)
        kinds = [r["kind"] for r in rows]
        self.assertIn("token_renew", kinds)
        row = [r for r in rows if r["kind"] == "token_renew"][0]
        self.assertEqual("08:55", row["time"][-5:])
        self.assertEqual("Token 自动续期检查", row["label"])

    def test_2_dashboard_frontend_regressions(self):
        html = (ROOT / "dashboard.html").read_text(encoding="utf-8")
        self.assertNotIn('route.name === "ops"', html, "ops 不是有效路由名，自动刷新日志分支曾恒为假")
        self.assertIn('this.dbScheduleInput = ["08:00"]', html, "恢复默认排程应为当前默认 08:00")
        self.assertIn("async copyCookieExtractSnippet()", html, "模板引用了复制提取代码处理器，必须有对应实现")
        self.assertIn("schedKindLabel(row.kind)", html)
        self.assertIn("schedKindIsDoubao(it.kind)", html)
        self.assertIn("!this.dbQr.loading", html, "二维码过期自动刷新需防并发重复请求")
        self.assertIn("dbSms.countdown = 0", html, "关闭登录弹窗需归零短信倒计时")
        self.assertIn('kind: badCount ? "warn" : "ok"', html)
        self.assertIn("renewSavePending", html)
        self.assertEqual(1, html.count("      onDbRowClick(row) {"), "重复方法定义应清理")
        self.assertNotIn("      </nav>\n      </nav>", html)
        self.assertIsNone(re.search(r"<el-[a-z-]+[^>]*/>", html),
                          "in-DOM 模板里自定义组件自闭合会吞掉后续兄弟节点（曾导致排程按钮/设置文字不渲染）")
        self.assertIn("></el-input>", html)
        self.assertIn("></el-switch>", html)
        self.assertIn("></el-input-number>", html)


if __name__ == "__main__":
    unittest.main()
