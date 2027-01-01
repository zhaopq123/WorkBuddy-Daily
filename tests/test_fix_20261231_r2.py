# -*- coding: utf-8 -*-
"""2026-12-31 第二轮全面排查修复回归测试。"""
import contextlib
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import dashboard_server as ds
import doubao_bridge as db
import doubao_core as dc
import token_renewal as tr


def _jwt(payload):
    import base64
    def enc(o):
        return base64.urlsafe_b64encode(json.dumps(o).encode()).decode().rstrip("=")
    return enc({"alg": "HS256", "typ": "JWT"}) + "." + enc(payload) + ".sig"


def _make_dc(tmp_home, cfg, ledger_map=None, **overrides):
    ledger_map = ledger_map if ledger_map is not None else {}

    def load_config():
        p = Path(tmp_home) / "config.json"
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8"))
        return json.loads(json.dumps(cfg, ensure_ascii=False))

    def save_config(c):
        (Path(tmp_home) / "config.json").write_text(json.dumps(c, ensure_ascii=False), encoding="utf-8")

    def load_ledger(day):
        return json.loads(json.dumps(ledger_map.get(day, {"date": day, "accounts": {}}), ensure_ascii=False))

    def save_ledger(led):
        ledger_map[led["date"]] = json.loads(json.dumps(led, ensure_ascii=False))

    ns = SimpleNamespace(
        STATE_LABELS={"claimed": "已领取", "already": "今日已签", "ready": "今日未签", "risk_fused": "领取被拒"},
        TERMINAL_STATES={"claimed", "already", "no_task", "auth_expired"},
        TIMEOUT_DEFAULT=20,
        home_dir=lambda: tmp_home,
        data_dir=lambda: str(Path(tmp_home) / "data"),
        today_key=lambda: "2026-12-31",
        load_config=load_config, save_config=save_config,
        load_ledger=load_ledger, save_ledger=save_ledger,
        seed_for=lambda a: "seed",
        query_detail=lambda c, s, t=20: {"state": "already", "continuous_days": 1, "total_amount": 100, "reward_amount": 200},
        query_quota_balance=lambda c, s, t=8: {"available_total": 300, "buckets": [], "earliest_expiry_text": ""},
        query_reward_panel=lambda c, s, t=20: {"ok": True, "detail_state": "already", "checked_in_today": True,
                                               "today_reward": 200, "continuous_days": 1, "total_days": 2,
                                               "progress_total": 200, "available_total": 300, "buckets": [],
                                               "milestones": [], "plan_name": "免费体验"},
        pop_refreshed_cookie=lambda: "",
        pop_refreshed_cookie_exp=lambda: None,
        append_event=lambda ev: None,
        read_events=lambda **kw: [],
    )
    for k, v in overrides.items():
        setattr(ns, k, v)
    return ns


class RewardPanelCookieTests(unittest.TestCase):
    def test_panel_accumulates_rotated_cookie_and_expiry_across_three_calls(self):
        seen = []

        def fake_post(path, cookie, payload, seed, timeout, **kw):
            # 模拟 _http_post：每次请求开始都会清空线程本地，只有本次响应带 Set-Cookie 才写入
            dc._record_refreshed_cookie("")
            dc._record_refreshed_cookie_exp(None)
            seen.append((path, cookie))
            if path == dc.DETAIL_PATH:
                dc._record_refreshed_cookie("sessionid=fresh-1; sid_tt=fresh-1")
                dc._record_refreshed_cookie_exp(1900000000000)
                return 200, {"code": 0, "data": {
                    "tasks": [{"task_kind": "daily_signin", "daily_checkin": {
                        "checked_in_today": False, "continuous_days": 2, "total_days": 5,
                        "reward": {"reward_amount": 200}}}],
                    "progress": {"total_amount": 800}, "milestones": []}}
            if path == dc.QUOTA_DETAIL_PATH:
                return 200, {"data": {"total_remaining_amount": 500, "groups": []}}
            if path == dc.QUOTA_SUMMARY_PATH:
                dc._record_refreshed_cookie("sessionid=fresh-2; sid_tt=fresh-2")
                return 200, {"data": {"current_subscription": {"display": {"short_name": "免费体验"}}}}
            return 200, {}

        with mock.patch.object(dc, "_http_post", side_effect=fake_post):
            out = dc.query_reward_panel("sessionid=old", "seed")
        self.assertTrue(out["ok"])
        self.assertEqual(500, out["available_total"])
        # 第 2/3 次请求必须携带 detail 轮换后的新 Cookie，而不是旧值或丢失
        self.assertEqual("sessionid=fresh-1; sid_tt=fresh-1", seen[1][1])
        self.assertEqual("sessionid=fresh-1; sid_tt=fresh-1", seen[2][1])
        self.assertEqual("sessionid=fresh-2; sid_tt=fresh-2", dc.pop_refreshed_cookie())
        self.assertEqual(1900000000000, dc.pop_refreshed_cookie_exp())

    def test_panel_publishes_rotated_cookie_even_on_early_auth_expired(self):
        def fake_post(path, cookie, payload, seed, timeout, **kw):
            dc._record_refreshed_cookie("")
            dc._record_refreshed_cookie_exp(None)
            dc._record_refreshed_cookie("sessionid=rotated-on-401")
            return 200, {"code": dc.CODE_LOGIN_INVALID, "msg": "登录失效"}

        with mock.patch.object(dc, "_http_post", side_effect=fake_post):
            out = dc.query_reward_panel("sessionid=old", "seed")
        self.assertFalse(out["ok"])
        self.assertEqual("auth_expired", out["detail_state"])
        self.assertEqual("sessionid=rotated-on-401", dc.pop_refreshed_cookie())


class BridgeRound2Tests(unittest.TestCase):
    def test_live_check_captures_cookie_rotated_by_quota_call(self):
        cfg = {"accounts": [{"name": "A", "cookie": "sessionid=old", "seed": "s"}], "settings": {}}
        ledger = {"2026-12-31": {"date": "2026-12-31", "accounts": {}}}
        pops = iter(["", "sessionid=after-quota; sid_tt=after-quota"])

        def pop():
            try:
                return next(pops)
            except StopIteration:
                return ""

        with tempfile.TemporaryDirectory() as tmp:
            fake = _make_dc(tmp, cfg, ledger, pop_refreshed_cookie=pop)
            with mock.patch.object(db, "load_dc", return_value=fake), \
                 mock.patch.object(db, "_config_file_lock", return_value=contextlib.nullcontext()):
                code, res = db.live_check({})
            saved = json.loads((Path(tmp) / "config.json").read_text(encoding="utf-8"))["accounts"][0]
        self.assertEqual(200, code, res)
        self.assertTrue(res["live"][0]["state"] == "already")
        self.assertEqual("sessionid=after-quota; sid_tt=after-quota", saved["cookie"])

    def test_rename_migrates_event_jsonl_and_keeps_unrelated_and_bad_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cfg = {"accounts": [{"name": "旧名", "cookie": "sessionid=x", "seed": "s1"}], "settings": {}}
            (home / "config.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            edir = home / "data" / "events"
            edir.mkdir(parents=True)
            ef = edir / "2026-12-30.jsonl"
            ef.write_text("\n".join([
                json.dumps({"ts": "2026-12-30T09:00:00+08:00", "name": "旧名", "result": "claimed", "msg": "ok"}, ensure_ascii=False),
                "{broken json line",
                json.dumps({"ts": "2026-12-30T09:00:01+08:00", "name": "别名", "result": "already", "msg": "keep"}, ensure_ascii=False),
            ]) + "\n", encoding="utf-8")
            fake = _make_dc(tmp, cfg)
            with mock.patch.object(db, "load_dc", return_value=fake), \
                 mock.patch.object(db, "_config_file_lock", return_value=contextlib.nullcontext()):
                code, res = db.rename_account({"old_name": "旧名", "new_name": "新名"})
            self.assertEqual(200, code, res)
            lines = ef.read_text(encoding="utf-8").splitlines()
            self.assertEqual(3, len(lines))
            self.assertEqual("新名", json.loads(lines[0])["name"])
            self.assertEqual("{broken json line", lines[1])
            self.assertEqual("别名", json.loads(lines[2])["name"])

    def test_rename_delete_toggle_refuse_when_checkin_lock_busy(self):
        @contextlib.contextmanager
        def fake_busy_lock(home=None):
            yield False

        with tempfile.TemporaryDirectory() as tmp:
            cfg = {"accounts": [{"name": "A", "cookie": "c", "seed": "s", "enabled": True}], "settings": {}}
            (Path(tmp) / "config.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            fake = _make_dc(tmp, cfg)
            with mock.patch.object(db, "load_dc", return_value=fake), \
                 mock.patch.object(db, "_run_file_lock", fake_busy_lock):
                self.assertEqual(409, db.rename_account({"old_name": "A", "new_name": "B"})[0])
                self.assertEqual(409, db.delete_account({"name": "A"})[0])
                self.assertEqual(409, db.toggle_account({"name": "A", "enabled": False})[0])
            saved = json.loads((Path(tmp) / "config.json").read_text(encoding="utf-8"))["accounts"]
        self.assertEqual(1, len(saved))
        self.assertEqual("A", saved[0]["name"])
        self.assertTrue(saved[0]["enabled"])

    def test_overview_calendar_keeps_disabled_account_history_but_counts_enabled_only(self):
        cfg = {"accounts": [
            {"name": "启用号", "cookie": "c1", "seed": "s1", "enabled": True},
            {"name": "停用号", "cookie": "c2", "seed": "s2", "enabled": False},
        ], "settings": {}}
        ledger = {"2026-12-31": {"date": "2026-12-31", "accounts": {
            "启用号": {"status": "claimed", "total_amount": 200},
            "停用号": {"status": "claimed", "total_amount": 300},
        }}}
        fixed_now = dt.datetime(2026, 12, 31, 23, 0, tzinfo=db.TZ8)
        with tempfile.TemporaryDirectory() as tmp:
            fake = _make_dc(tmp, cfg, ledger)
            with mock.patch.object(db, "load_dc", return_value=fake), \
                 mock.patch.object(db, "beijing_now", return_value=fixed_now):
                ov = db.build_overview()
                code, detail = db.account_detail({"name": "停用号", "local_only": True})
        today = [c for c in ov["calendar"] if c["date"] == "2026-12-31"][0]
        self.assertEqual("claimed", today["items"]["停用号"])
        self.assertEqual("claimed", today["items"]["启用号"])
        self.assertEqual(1, today["done"])
        self.assertEqual(1, today["total"])
        trend_day = [t for t in ov["trend"] if t["full_date"] == "2026-12-31"][0]
        self.assertEqual(300, trend_day["totals"]["停用号"])
        self.assertEqual(200, code)
        cal_day = [c for c in detail["calendar"] if c["date"] == "2026-12-31"][0]
        self.assertEqual("claimed", cal_day["status"])
        self.assertEqual("lv3", cal_day["cls"])

    def test_overview_row_exposes_last_state_for_detail_cookie_status(self):
        cfg = {"accounts": [{"name": "过期号", "cookie": "c", "seed": "s", "last_state": "auth_expired"}], "settings": {}}
        with tempfile.TemporaryDirectory() as tmp:
            fake = _make_dc(tmp, cfg, {})
            with mock.patch.object(db, "load_dc", return_value=fake):
                ov = db.build_overview()
        row = ov["accounts"][0]
        self.assertEqual("auth_expired", row["last_state"])
        self.assertEqual("auth_expired", row["status"])

    def test_sms_send_surfaces_worker_error_dict_without_crash(self):
        with db._STATE_LOCK:
            db._SMS_LAST_SENT.clear()
        with mock.patch.object(db, "_worker_sms_send", return_value={"ok": False, "error": "chrome 启动失败"}):
            code, res = db.sms_send({"mobile": "13800000000"})
        self.assertEqual(200, code)
        self.assertFalse(res["ok"])
        self.assertIn("chrome 启动失败", res["error"])
        with mock.patch.object(db, "_worker_sms_send", return_value=None):
            code2, res2 = db.sms_send({"mobile": "13800138000"})
        self.assertEqual(200, code2)
        self.assertFalse(res2["ok"])


class CoreAndPlatformRound2Tests(unittest.TestCase):
    def test_post_checkin_unknown_message_does_not_claim_no_retry_today(self):
        with mock.patch.object(dc, "_run_browser_signer", return_value=(None, True)):
            r = dc.post_checkin("sessionid=x", "seed")
        self.assertEqual("write_unknown", r["state"])
        self.assertNotIn("今日不再重试", r["msg"])

    def test_doubao_cookie_overview_tolerates_bad_expiry_types(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            dhome = state / "doubao"
            dhome.mkdir()
            cfg = {"accounts": [
                {"name": "坏值", "cookie_expires_at": "not-a-number", "last_state": "already"},
                {"name": "正常", "cookie_expires_at": 1900000000000},
            ], "settings": {}}
            (dhome / "config.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            with mock.patch.dict(os.environ, {"WORKBUDDY_STATE_DIR": str(state), "DOUBAO_CHECKIN_HOME": str(dhome)}):
                summ = tr.summary()
        rows = {r["name"]: r for r in summ["doubao_cookies"]}
        self.assertIsNone(rows["坏值"]["cookie_expires_at"])
        self.assertIsNone(rows["坏值"]["days_left"])
        self.assertEqual("", rows["坏值"]["expires_text"])
        self.assertEqual(1900000000000, rows["正常"]["cookie_expires_at"])
        self.assertTrue(rows["正常"]["expires_text"])

    def test_save_account_tokens_tolerates_non_dict_store_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            store = state / "wb_refresh_tokens.json"
            at_file = state / "WORKBUDDY_ACCESS_TOKEN.txt"
            old_at = _jwt({"sub": "old", "typ": "Bearer", "exp": 2000000000})
            old_rt = _jwt({"sub": "old", "typ": "Offline", "exp": 2000000000})
            at = _jwt({"sub": "u-new", "preferred_username": "13800000000", "nickname": "新号", "typ": "Bearer", "exp": 2000000000})
            rt = _jwt({"sub": "u-new", "typ": "Offline", "exp": 2000000000})
            store.write_text(json.dumps({"old": {"access_token": old_at, "refresh_token": old_rt}, "broken": "not-a-dict"}), encoding="utf-8")
            with mock.patch.object(ds, "STATE_DIR", str(state)), mock.patch.object(ds, "STORE_FILE", str(store)), \
                 mock.patch.object(ds, "AT_FILE", str(at_file)):
                out = ds.save_account_tokens("13800000000", at, rt)
            saved = json.loads(store.read_text(encoding="utf-8"))
            tokens = at_file.read_text(encoding="utf-8").split("@")
        self.assertEqual("13800000000", out["key"])
        self.assertTrue(out["is_new"])
        self.assertIn("13800000000", saved)
        self.assertEqual(2, len(tokens))  # old + new；坏值条目被跳过且不崩溃
        self.assertIn(at, tokens)

    def test_scheduler_status_returns_full_9_slot_plan_including_retry_and_token_renew(self):
        with mock.patch.object(ds, "PID_FILE", "/nonexistent/scheduler.pid"):
            st = ds.scheduler_status()
        kinds = [x["kind"] for x in st["schedule"]]
        self.assertEqual(9, len(st["schedule"]))
        self.assertEqual(3, kinds.count("full"))
        self.assertEqual({"full", "retry", "buddy", "doubao", "doubao_retry", "doubao_beat", "token_renew"}, set(kinds))

    def test_run_sh_is_self_locating_and_not_hardcoded(self):
        txt = (ROOT / "run.sh").read_text(encoding="utf-8")
        self.assertTrue(txt.startswith("#!/data/data/com.termux/files/usr/bin/bash\n"),
                        "Termux 上不存在 /usr/bin/env，shebang 必须保留 Termux 绝对路径")
        self.assertIn('BASE="$(cd "$(dirname "$0")" && pwd)"', txt)
        self.assertNotIn("/home/apps/ai-checkin", txt)
        self.assertIn('${WORKBUDDY_STATE_DIR:-$BASE/state}', txt)
        if os.name != "nt":
            p = subprocess.run(["bash", "-n", str(ROOT / "run.sh")], capture_output=True, text=True)
            self.assertEqual(0, p.returncode, p.stderr)


class FrontendRound2StaticTests(unittest.TestCase):
    def test_frontend_refresh_failure_and_lock_regressions(self):
        html = (ROOT / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn('if (["overview", "doubao", "doubao_account"].includes(this.route.name)) this.loadDoubao(true);', html)
        self.assertIn('else if (!this.dbData) this.loadDoubao(true);', html)
        self.assertIn('if (!silent) this.loading = false;', html)
        self.assertIn("badge = \"部分成功\"", html)
        self.assertIn("data.ok === false", html)
        self.assertIn('badge: "加载失败"', html)
        self.assertNotIn("      </nav>\n      </nav>", html)


if __name__ == "__main__":
    unittest.main()
