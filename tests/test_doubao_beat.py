#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""豆包 security_token_beat 会话心跳与排程单元测试（全隔离，0 外网请求）。"""
import json
import os
import sys
import tempfile
import unittest
import urllib.parse
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import token_renewal as tr
import scheduler


class DoubaoBeatTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        home = Path(self._tmp.name)
        self.wb_state = home / "state"
        self.db_home = self.wb_state / "doubao"
        self.db_home.mkdir(parents=True, exist_ok=True)
        self._env = mock.patch.dict(os.environ, {
            "WORKBUDDY_STATE_DIR": str(self.wb_state),
            "DOUBAO_CHECKIN_HOME": str(self.db_home),
        }, clear=False)
        self._env.start()
        # 清掉可能继承到的推送 key，保证测试默认不外发推送
        os.environ.pop("SERVERCHAN_SENDKEY", None)
        self.cfg_path = self.db_home / "config.json"

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def _write_cfg(self, accounts, settings=None):
        cfg = {"accounts": accounts, "settings": settings or {}}
        self.cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        return cfg

    def _read_cfg(self):
        return json.loads(self.cfg_path.read_text(encoding="utf-8"))

    @staticmethod
    def _acct(name, **kw):
        d = {
            "name": name,
            "cookie": f"sessionid=SECRET_SESS_{name}; passport_csrf_token=CSRF_{name}; ttwid=TT_{name}",
            "seed": "seed_" + name,
            "account_key": "uid:" + name,
            "enabled": True,
            "last_state": "already",
        }
        d.update(kw)
        return d

    def test_beat_request_contract(self):
        captured = {}

        def fake_post(url, body, headers, timeout):
            captured.update(url=url, body=body, headers=headers, timeout=timeout)
            return 200, '{"data":null,"message":"success"}'

        ck = "sessionid=abc123; passport_csrf_token=csrf_xyz; ttwid=t1"
        acct = {"account_key": "uid:12345", "seed": "s1"}
        with mock.patch.object(tr, "_post_beat_raw", side_effect=fake_post):
            res = tr.doubao_security_token_beat(ck, acct)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["kind"], "ok")
        self.assertTrue(captured["url"].startswith(tr.BEAT_URL + "?"))
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(captured["url"]).query))
        self.assertEqual(q["aid"], "582478")
        self.assertEqual(len(q["device_id"]), 16)
        self.assertTrue(q["device_id"].isdigit())
        self.assertTrue(q["device_id"].startswith("19"))
        self.assertEqual(len(q["iid"]), 10)
        self.assertTrue(q["iid"].isdigit())
        self.assertEqual(q["version_code"], "2.39.2")
        self.assertEqual(q["sdk_version"], "2.2.11-doubao.0")
        self.assertEqual(q["terminal_type"], "pc")
        self.assertEqual(captured["body"], b"{}")
        self.assertEqual(captured["headers"]["cookie"], ck)
        self.assertEqual(captured["headers"]["x-tt-passport-csrf-token"], "csrf_xyz")
        self.assertIn("SamanthaDoubao/2.39.2", captured["headers"]["user-agent"])
        self.assertNotIn("Authorization", captured["headers"])

    def test_beat_classification_and_no_leak_on_error(self):
        with mock.patch.object(tr, "_post_beat_raw", return_value=(200, '{"data":null,"message":"error"}')):
            r = tr.doubao_security_token_beat("sessionid=bad")
            self.assertFalse(r["ok"])
            self.assertEqual(r["kind"], "beat_rejected")
        with mock.patch.object(tr, "_post_beat_raw", return_value=(429, "too many")):
            r = tr.doubao_security_token_beat("sessionid=x")
            self.assertEqual(r["kind"], "rate_limited")
        with mock.patch.object(tr, "_post_beat_raw", return_value=(200, '{"code":710022002,"message":"访问频繁"}')):
            r = tr.doubao_security_token_beat("sessionid=x")
            self.assertEqual(r["kind"], "rate_limited")
        with mock.patch.object(tr, "_post_beat_raw", side_effect=OSError("SECRET_SESS_leakme")):
            r = tr.doubao_security_token_beat("sessionid=SECRET_SESS_leakme")
            self.assertEqual(r["kind"], "transport_error")
            self.assertNotIn("SECRET_SESS", json.dumps(r))

    def test_run_success_writes_meta_log_and_skips_dead_disabled(self):
        self._write_cfg([
            self._acct("A"),
            self._acct("B"),
            self._acct("C"),
            self._acct("Dead", last_state="auth_expired"),
            self._acct("Off", enabled=False),
        ])
        calls = []
        sleeps = []

        def fake_beat(cookie, a, timeout):
            calls.append(a["name"])
            return {"ok": True, "kind": "ok", "message": "success", "http_status": 200}

        res = tr.run_doubao_heartbeat(force=False, source="auto", sleep_fn=lambda s: sleeps.append(s), beat_fn=fake_beat)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["attempted"], 3)
        self.assertEqual(res["succeeded"], 3)
        self.assertEqual(calls, ["A", "B", "C"])
        self.assertEqual(len(sleeps), 2)
        for s in sleeps:
            self.assertTrue(20.0 <= s <= 60.0, s)

        saved = self._read_cfg()["accounts"]
        for item in saved[:3]:
            self.assertIs(item["last_beat_ok"], True)
            self.assertTrue(item["last_beat_at"])
            self.assertTrue(item["last_beat_ok_at"])
            self.assertEqual(item["beat_fail_streak"], 0)
        self.assertNotIn("last_beat_at", saved[3])
        self.assertNotIn("last_beat_at", saved[4])

        raw_log = tr.log_path().read_text(encoding="utf-8")
        self.assertNotIn("SECRET_SESS", raw_log)
        logs = tr.read_renewal_log()
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["platform"], "doubao")
        self.assertEqual(logs[0]["kind"], "beat_auto")
        self.assertTrue(logs[0]["ok"])

        # 紧接着再手动强制触发：10 分钟最小间隔硬闸拦住，0 新发请求
        res2 = tr.run_doubao_heartbeat(force=True, source="manual", sleep_fn=lambda s: None, beat_fn=fake_beat)
        self.assertFalse(res2["executed"])
        self.assertEqual(res2["attempted"], 0)
        self.assertEqual(len(calls), 3)
        # 且空轮不写续期流水，保持清爽
        self.assertEqual(len(tr.read_renewal_log()), 1)

    def test_rate_limit_stops_round_and_cools_down_24h_even_manual(self):
        self._write_cfg([self._acct("A"), self._acct("B"), self._acct("C")])
        calls = []

        def fake_beat(cookie, a, timeout):
            calls.append(a["name"])
            return {"ok": False, "kind": "rate_limited", "message": "HTTP 429 请求过于频繁", "http_status": 429}

        res = tr.run_doubao_heartbeat(force=False, source="auto", sleep_fn=lambda s: None, beat_fn=fake_beat)
        self.assertEqual(calls, ["A"], "限流必须立即停本轮后续账号")
        self.assertFalse(res["ok"])

        # 手动 force 也不允许绕过 24h 限流冷却（纯本地护栏保留）
        res2 = tr.run_doubao_heartbeat(force=True, source="manual", sleep_fn=lambda s: None, beat_fn=fake_beat)
        self.assertFalse(res2["executed"])
        self.assertTrue(res2.get("cooldown"))
        self.assertEqual(calls, ["A"])

        st = json.loads((self.wb_state / "doubao_beat_state.json").read_text(encoding="utf-8"))
        self.assertGreater(st["backoff_until"], tr.time.time() + 23 * 3600)
        self.assertNotIn("alert_ts", st)
        # 看板 summary 仍能看到冷却提示
        s = tr.summary()
        self.assertIsNotNone(s["beat_cooldown_until"])
        self.assertTrue(s["beat_cooldown_text"])

    def test_rejected_backoff_without_push(self):
        self._write_cfg([self._acct("A"), self._acct("B")])

        def fake_beat(cookie, a, timeout):
            if a["name"] == "A":
                return {"ok": False, "kind": "beat_rejected", "message": "服务端返回 error", "http_status": 200}
            return {"ok": True, "kind": "ok", "message": "success", "http_status": 200}

        res = tr.run_doubao_heartbeat(force=False, source="auto", sleep_fn=lambda s: None, beat_fn=fake_beat)
        self.assertFalse(res["ok"])
        self.assertEqual(res["succeeded"], 1)

        saved = {a["name"]: a for a in self._read_cfg()["accounts"]}
        self.assertFalse(saved["A"]["last_beat_ok"])
        self.assertEqual(saved["A"]["beat_fail_streak"], 1)
        self.assertTrue(saved["A"]["beat_next_allowed_at"])
        self.assertTrue(saved["B"]["last_beat_ok"])

        # 模拟 20 分钟后进入下一轮自动检查：A 仍在 12h 拒绝退避期被跳过，B 在 6 天间隔内也已新鲜被跳过
        cfg = self._read_cfg()
        for item in cfg["accounts"]:
            item["last_beat_at"] = (tr.beijing_now() - tr.timedelta(minutes=20)).isoformat(timespec="seconds")
        self._write_cfg(cfg["accounts"])
        res2 = tr.run_doubao_heartbeat(force=False, source="auto", sleep_fn=lambda s: None, beat_fn=fake_beat)
        self.assertFalse(res2["executed"])

    def test_transport_failure_recovers_and_no_push_code_exists(self):
        self._write_cfg([self._acct("A")])

        def fail_beat(cookie, a, timeout):
            return {"ok": False, "kind": "transport_error", "message": "网络异常（TimeoutError）", "http_status": 0}

        for rnd in (1, 2, 3):
            cfg = self._read_cfg()
            cfg["accounts"][0]["last_beat_at"] = (tr.beijing_now() - tr.timedelta(minutes=30)).isoformat(timespec="seconds")
            self._write_cfg(cfg["accounts"])
            r = tr.run_doubao_heartbeat(force=False, source="auto", sleep_fn=lambda s: None, beat_fn=fail_beat)
            self.assertEqual(r["attempted"], 1)
            self.assertFalse(r["ok"])

        saved = self._read_cfg()["accounts"][0]
        self.assertIs(saved["last_beat_ok"], False)
        self.assertGreaterEqual(saved["beat_fail_streak"], 3)

        # 恢复一轮成功后连续失败计数清零
        cfg = self._read_cfg()
        cfg["accounts"][0]["last_beat_at"] = (tr.beijing_now() - tr.timedelta(minutes=30)).isoformat(timespec="seconds")
        self._write_cfg(cfg["accounts"])
        tr.run_doubao_heartbeat(
            force=False, source="auto", sleep_fn=lambda s: None,
            beat_fn=lambda c, a, t: {"ok": True, "kind": "ok", "message": "success", "http_status": 200},
        )
        self.assertEqual(self._read_cfg()["accounts"][0]["beat_fail_streak"], 0)

        # 硬性断言：心跳模块里不再存在任何 Server酱/微信推送函数或域名
        self.assertFalse(hasattr(tr, "_push_wechat"))
        self.assertFalse(hasattr(tr, "_serverchan_raw"))
        self.assertFalse(hasattr(tr, "_should_alert"))
        src_text = Path(tr.__file__).read_text(encoding="utf-8")
        self.assertNotIn("sctapi.ftqq.com", src_text)
        self.assertNotIn("SERVERCHAN_SENDKEY", src_text)

    def test_48h_interval_freshness_and_due(self):
        tr.save_settings({"db_beat_interval_hours": 48})
        now_iso_20h = (tr.beijing_now() - tr.timedelta(hours=20)).isoformat(timespec="seconds")
        now_iso_50h = (tr.beijing_now() - tr.timedelta(hours=50)).isoformat(timespec="seconds")
        self._write_cfg([
            self._acct("Fresh20h", last_beat_ok=True, last_beat_ok_at=now_iso_20h, last_beat_at=now_iso_20h),
            self._acct("Due50h", last_beat_ok=True, last_beat_ok_at=now_iso_50h, last_beat_at=now_iso_50h),
        ])
        calls = []

        def fake_beat(c, a, t):
            calls.append(a["name"])
            return {"ok": True, "kind": "ok", "message": "success", "http_status": 200}

        res = tr.run_doubao_heartbeat(force=False, source="auto", sleep_fn=lambda s: None, beat_fn=fake_beat)
        self.assertTrue(res["executed"])
        self.assertEqual(res["attempted"], 1)
        self.assertEqual(calls, ["Due50h"], "20 小时前刚保活的在 48h 间隔内必须跳过，50 小时前的到期才发")

    def test_default_6_days_freshness_and_due(self):
        # 全新隔离环境未保存任何设置 -> 默认 144h（6 天）
        self.assertEqual(tr.load_settings()["db_beat_interval_hours"], 144)
        iso_3d = (tr.beijing_now() - tr.timedelta(days=3)).isoformat(timespec="seconds")
        iso_7d = (tr.beijing_now() - tr.timedelta(days=7)).isoformat(timespec="seconds")
        self._write_cfg([
            self._acct("D3", last_beat_ok=True, last_beat_ok_at=iso_3d, last_beat_at=iso_3d),
            self._acct("D7", last_beat_ok=True, last_beat_ok_at=iso_7d, last_beat_at=iso_7d),
        ])
        calls = []

        def fake_beat(c, a, t):
            calls.append(a["name"])
            return {"ok": True, "kind": "ok", "message": "success", "http_status": 200}

        res = tr.run_doubao_heartbeat(force=False, source="auto", sleep_fn=lambda s: None, beat_fn=fake_beat)
        self.assertTrue(res["executed"])
        self.assertEqual(res["attempted"], 1)
        self.assertEqual(calls, ["D7"], "默认 6 天间隔下，3 天前刚成功的跳过，7 天前的才发")

    def test_settings_validation_and_disabled_gate(self):
        for bad in (1, 0, 169, "abc"):
            with self.assertRaises(ValueError):
                tr.save_settings({"db_beat_interval_hours": bad})
        st = tr.save_settings({"db_beat_interval_hours": 48, "db_beat_enabled": False})
        self.assertEqual(st["db_beat_interval_hours"], 48)
        self.assertFalse(st["db_beat_enabled"])
        st2 = tr.save_settings({"db_beat_interval_hours": 144})
        self.assertEqual(st2["db_beat_interval_hours"], 144)
        self.assertFalse(st2["db_beat_enabled"])

        self._write_cfg([self._acct("A")])
        calls = []
        res = tr.run_doubao_heartbeat(force=False, source="auto", sleep_fn=lambda s: None,
                                      beat_fn=lambda *a: calls.append(1))
        self.assertFalse(res["executed"])
        self.assertEqual(calls, [])
        # 手动 force 可绕过自动开关，但需未过 10 分钟硬闸
        res2 = tr.run_doubao_heartbeat(force=True, source="manual", sleep_fn=lambda s: None,
                                       beat_fn=lambda c, a, t: {"ok": True, "kind": "ok", "message": "success", "http_status": 200})
        self.assertTrue(res2["executed"])
        self.assertEqual(res2["succeeded"], 1)

    def test_empty_precheck_never_sleeps_jitter(self):
        iso_1d = (tr.beijing_now() - tr.timedelta(days=1)).isoformat(timespec="seconds")
        self._write_cfg([self._acct("Fresh", last_beat_ok=True, last_beat_ok_at=iso_1d, last_beat_at=iso_1d)])
        sleeps = []
        calls = []
        res = tr.run_doubao_heartbeat(
            force=False, source="auto", jitter_max=600,
            sleep_fn=lambda s: sleeps.append(s),
            beat_fn=lambda *a: calls.append(1),
        )
        self.assertFalse(res["executed"])
        self.assertEqual(sleeps, [], "无号到期时连抖动都不应睡，必须毫秒级退出")
        self.assertEqual(calls, [])

    def test_auto_jitter_unlocked_and_post_jitter_recheck(self):
        self._write_cfg([self._acct("A")])
        beat_calls = []
        manual_holder = {}

        def beat_ok(c, a, t):
            beat_calls.append(1)
            return {"ok": True, "kind": "ok", "message": "success", "http_status": 200}

        def sleep_during_jitter(sec):
            # 模拟自动轮在抖动 sleep 期间，用户在网页点了「立即心跳保活」
            self.assertGreater(sec, 20)
            manual_holder["lock_held_during_jitter"] = tr._BEAT_THREAD_LOCK.locked()
            manual_holder["res"] = tr.run_doubao_heartbeat(
                force=True, source="manual", sleep_fn=lambda _: None, beat_fn=beat_ok
            )

        auto_res = tr.run_doubao_heartbeat(
            force=False, source="auto", jitter_max=600, sleep_fn=sleep_during_jitter, beat_fn=beat_ok
        )
        self.assertFalse(manual_holder.get("lock_held_during_jitter"), "自动抖动期间绝不能持有互斥锁")
        self.assertTrue(manual_holder["res"].get("executed"), "自动抖动期间手动点击必须能立即执行，不被 busy 挡住")
        self.assertFalse(auto_res.get("executed"), "自动抖动醒来后应复筛发现已被手动跑过，直接跳过")
        self.assertEqual(len(beat_calls), 1, "全过程中同一个号外发心跳总次数必须恰好是 1（零重复）")

    def test_non_dict_beat_return_and_summary_cooldown(self):
        self._write_cfg([self._acct("A")])
        res = tr.run_doubao_heartbeat(
            force=True, source="manual", sleep_fn=lambda _: None,
            beat_fn=lambda *a: None,  # 模拟异常返回非 dict
        )
        self.assertTrue(res["executed"])
        self.assertFalse(res["ok"])
        self.assertEqual(res["attempted"], 1)
        saved = self._read_cfg()["accounts"][0]
        self.assertIs(saved["last_beat_ok"], False)

        # summary 冷却期展示：生效中给文案，过期自动清空
        st_path = self.wb_state / "doubao_beat_state.json"
        st_path.write_text(json.dumps({"backoff_until": tr.time.time() + 3600}), encoding="utf-8")
        s1 = tr.summary()
        self.assertIsNotNone(s1["beat_cooldown_until"])
        self.assertTrue(s1["beat_cooldown_text"])
        st_path.write_text(json.dumps({"backoff_until": tr.time.time() - 10}), encoding="utf-8")
        s2 = tr.summary()
        self.assertIsNone(s2["beat_cooldown_until"])

    def test_settings_concurrent_writes_keep_valid_json(self):
        from concurrent.futures import ThreadPoolExecutor

        payloads = [
            {"wb_renew_days": 7},
            {"db_beat_interval_hours": 72},
            {"db_beat_enabled": False},
            {"db_beat_interval_hours": 144},
            {"db_beat_enabled": True},
        ]
        with ThreadPoolExecutor(max_workers=8) as ex:
            futs = [ex.submit(tr.save_settings, payloads[i % len(payloads)]) for i in range(40)]
            for f in futs:
                f.result(timeout=10)  # 死锁会超时抛错
        final = tr.load_settings()
        self.assertIn(final["db_beat_interval_hours"], (72, 144))
        self.assertIsInstance(final["db_beat_enabled"], bool)
        raw = json.loads(tr.settings_path().read_text(encoding="utf-8"))
        self.assertIn("wb_renew_days", raw)

    def test_no_redirect_blocks_cookie_forwarding(self):
        import http.server
        import threading

        hits_b = []

        class HandlerA(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                # 读取请求体避免连接异常
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{srv_b.server_address[1]}/redirect_target")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        class HandlerB(http.server.BaseHTTPRequestHandler):
            def _rec(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                hits_b.append(dict(self.headers))
                payload = b'{"data":null,"message":"success"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_POST = _rec
            do_GET = _rec

            def log_message(self, *args):
                pass

        srv_a = http.server.HTTPServer(("127.0.0.1", 0), HandlerA)
        srv_b = http.server.HTTPServer(("127.0.0.1", 0), HandlerB)
        ta = threading.Thread(target=srv_a.serve_forever, daemon=True)
        tb = threading.Thread(target=srv_b.serve_forever, daemon=True)
        ta.start()
        tb.start()
        try:
            with mock.patch.object(tr, "BEAT_URL", f"http://127.0.0.1:{srv_a.server_address[1]}/passport/doubao/security_token_beat/"):
                res = tr.doubao_security_token_beat("sessionid=TOP_SECRET_COOKIE_XYZ; passport_csrf_token=c1", {"account_key": "uid:1"})
            self.assertFalse(res["ok"])
            self.assertEqual(res["http_status"], 302)
            self.assertEqual(hits_b, [], "302 跳转目标绝不能收到任何带 Cookie 的请求")
        finally:
            srv_a.shutdown()
            srv_a.server_close()
            srv_b.shutdown()
            srv_b.server_close()

    def test_checkpoint_persisted_before_next_account(self):
        self._write_cfg([self._acct("A"), self._acct("B"), self._acct("C")])
        seen_during_b = {}

        def beat_fn(cookie, a, timeout):
            if a["name"] == "B":
                disk = {x["name"]: x for x in self._read_cfg()["accounts"]}
                seen_during_b["A_saved"] = disk["A"].get("last_beat_ok")
                seen_during_b["C_untouched"] = ("last_beat_at" not in disk["C"])
            return {"ok": True, "kind": "ok", "message": "success", "http_status": 200}

        res = tr.run_doubao_heartbeat(
            force=True, source="manual", inter_gap=(0, 0), sleep_fn=lambda _: None, beat_fn=beat_fn
        )
        self.assertTrue(res["ok"])
        self.assertEqual(seen_during_b.get("A_saved"), True, "第 2 个号发送前，第 1 个号的结果必须已经落盘（checkpoint）")
        self.assertTrue(seen_during_b.get("C_untouched"))

    def test_round_budget_defers_and_partial_flag(self):
        self._write_cfg([self._acct("A"), self._acct("B"), self._acct("C")])
        calls = []

        def beat_ok(c, a, t):
            calls.append(a["name"])
            return {"ok": True, "kind": "ok", "message": "success", "http_status": 200}

        # 极小的预算：第 1 个号照常执行，后续号全部顺延不超时
        res = tr.run_doubao_heartbeat(
            force=True, source="manual", round_budget_sec=0.000001,
            sleep_fn=lambda _: None, beat_fn=beat_ok,
        )
        self.assertTrue(res["executed"])
        self.assertTrue(res["ok"], "顺延不是失败，不应返回 ok=False")
        self.assertEqual(res["attempted"], 1)
        self.assertEqual(res["deferred"], 2)
        self.assertEqual(calls, ["A"])
        self.assertIn("留待下个检查点", res["message"])
        logs = tr.read_renewal_log()
        self.assertTrue(logs[0]["ok"])
        self.assertFalse(logs[0]["partial"])

        # 混合结果：1 成 1 败 -> partial=True 且 ok=False，前端据此显示「部分成功」
        self._write_cfg([self._acct("X"), self._acct("Y")])

        def mixed(c, a, t):
            if a["name"] == "X":
                return {"ok": True, "kind": "ok", "message": "success", "http_status": 200}
            return {"ok": False, "kind": "beat_rejected", "message": "error", "http_status": 200}

        r2 = tr.run_doubao_heartbeat(force=True, source="manual", sleep_fn=lambda _: None, beat_fn=mixed)
        self.assertFalse(r2["ok"])
        self.assertTrue(r2["partial"])
        self.assertTrue(tr.read_renewal_log()[0]["partial"])

    def test_missing_sessionid_skipped_locally(self):
        self._write_cfg([self._acct("NoSid", cookie="ttwid=abc; odin_tt=def")])
        calls = []
        for force in (False, True):
            r = tr.run_doubao_heartbeat(force=force, source="manual" if force else "auto",
                                        sleep_fn=lambda _: None, beat_fn=lambda *a: calls.append(1))
            self.assertFalse(r["executed"])
        self.assertEqual(calls, [], "缺 sessionid 的 Cookie 必须在本地直接跳过，0 网络请求")

    def test_scheduler_beat_slots_and_independence(self):
        # 本地到期检查固定每 4h 一次 :23（与业务间隔设置解耦，0 外网本地检查）
        bt = scheduler.beat_times()
        self.assertEqual(bt, ((0, 23), (4, 23), (8, 23), (12, 23), (16, 23), (20, 23)))
        self.assertIn("doubao_beat", [j[0] for j in scheduler.jobs_at(datetime(2026, 1, 1, 4, 23))])
        self.assertEqual(scheduler.jobs_at(datetime(2026, 1, 1, 13, 10)), [])
        rows = scheduler.upcoming_runs(datetime(2026, 1, 1, 23, 45), limit=8)
        self.assertEqual(rows[0]["kind"], "buddy")
        self.assertIn("doubao_beat", [r["kind"] for r in rows])

        # 设为 48h 后本地检查时点不变，间隔由 run_doubao_heartbeat 内判断
        tr.save_settings({"db_beat_interval_hours": 48})
        self.assertEqual(tr.load_settings()["db_beat_interval_hours"], 48)
        self.assertEqual(scheduler.beat_times(), bt)

        # launch：外部 workbuddy_daily.py 在跑时 doubao_beat 照常启动，retry 仍被跳过
        with mock.patch.object(scheduler, "LOG_DIR", str(self.wb_state)), \
             mock.patch.object(scheduler, "TASK_LOG", str(self.wb_state / "cron.log")), \
             mock.patch.object(scheduler, "external_task_running", return_value=True), \
             mock.patch.object(scheduler.subprocess, "Popen") as popen:
            popen.return_value.pid = 424242
            popen.return_value.poll.return_value = None
            ok_beat = scheduler.launch("doubao_beat", "豆包心跳保活", [], {})
            self.assertTrue(ok_beat)
            args = popen.call_args[0][0]
            self.assertTrue(any("token_renewal.py" in str(x) for x in args))
            self.assertIn("--run-beat", args)
            ok_retry = scheduler.launch("retry", "签到补签", ["--sign-retry-only"], {})
            self.assertFalse(ok_retry)


if __name__ == "__main__":
    unittest.main()
