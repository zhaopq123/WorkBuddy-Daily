# -*- coding: utf-8 -*-
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

import doubao_core as dc
import doubao_bridge as db


class SignWorkerRoutingTests(unittest.TestCase):
    def test_1_worker_used_by_default(self):
        fake = ({"state": "claimed", "reward": 200}, True)
        with mock.patch.object(dc, "_sign_via_worker", return_value=fake) as w, \
             mock.patch.object(dc, "_run_browser_signer_cold") as cold:
            res, disp = dc._run_browser_signer("sessionid=abc", expected_uid="u1", settings={})
        self.assertEqual("claimed", res["state"])
        self.assertTrue(disp)
        self.assertEqual(1, w.call_count)
        self.assertEqual(0, cold.call_count)

    def test_2_fallback_to_cold_only_when_worker_unavailable(self):
        fake = ({"state": "read_failed", "code": -1}, False)
        with mock.patch.object(dc, "_sign_via_worker", side_effect=dc._WorkerUnavailable("down")) as w, \
             mock.patch.object(dc, "_run_browser_signer_cold", return_value=fake) as cold:
            res, disp = dc._run_browser_signer("sessionid=abc", expected_uid="u1", settings={})
        self.assertEqual("read_failed", res["state"])
        self.assertEqual(1, w.call_count)
        self.assertEqual(1, cold.call_count)

    def test_3_timeout_after_connect_never_blind_retries_write(self):
        # Worker 连接后超时返回 (None, True)：post_checkin 必须判 write_unknown，且绝不回退冷脚本再发一次
        with mock.patch.object(dc, "_sign_via_worker", return_value=(None, True)) as w, \
             mock.patch.object(dc, "_run_browser_signer_cold") as cold:
            r = dc.post_checkin("sessionid=abc", "seed", settings={})
        self.assertEqual("write_unknown", r["state"])
        self.assertEqual(1, w.call_count)
        self.assertEqual(0, cold.call_count)

    def test_4_worker_can_be_disabled_by_settings(self):
        fake = ({"state": "already"}, False)
        with mock.patch.object(dc, "_sign_via_worker") as w, \
             mock.patch.object(dc, "_run_browser_signer_cold", return_value=fake) as cold:
            res, _ = dc._run_browser_signer("sessionid=abc", settings={"browser_sign_worker_enabled": False})
        self.assertEqual("already", res["state"])
        self.assertEqual(0, w.call_count)
        self.assertEqual(1, cold.call_count)

    def test_6_timeout_cancel_and_zero_dispatch_reconciles_to_read_failed(self):
        calls = []
        def fake_http(port, token, method, path, payload=None, timeout=5.0):
            calls.append((method, path))
            if method == "GET" and path == "/health":
                return {"ok": True, "dispatched_total": 0}
            if method == "POST" and path == "/cancel":
                return {"ok": True}
            raise TimeoutError("client timeout")
        with mock.patch.object(dc, "_ensure_sign_worker", return_value={"port": 1, "token": "x"}), \
             mock.patch.object(dc, "_sign_worker_http", side_effect=fake_http):
            r = dc.post_checkin("sessionid=abc", "seed", settings={})
        self.assertEqual("read_failed", r["state"])
        self.assertIn("/cancel", [c[1] for c in calls])

    def test_7_sign_via_worker_builds_key_and_calls_worker(self):
        import hashlib
        with mock.patch.object(dc, "_ensure_sign_worker", return_value={"port": 123, "token": "tok"}), \
             mock.patch.object(dc, "_sign_worker_http", return_value={"state": "already", "code": 0, "dispatched": False}) as h:
            res, disp = dc._sign_via_worker("sessionid=abc123; msToken=x", "u1", {}, "", 30.0)
        self.assertEqual("already", res["state"])
        self.assertFalse(disp)
        sign_calls = [c[0] for c in h.call_args_list if c[0][3] == "/sign"]
        self.assertEqual(1, len(sign_calls))
        payload = sign_calls[0][4]
        self.assertEqual(hashlib.sha256("abc123".encode()).hexdigest()[:16], payload["account_key"])
        self.assertEqual("u1", payload["expected_uid"])

    def test_5_worker_mjs_syntax_and_guard_self_test(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        script = Path(dc.__file__).resolve().parent / "doubao_sign_worker.mjs"
        r = subprocess.run([node, "--check", str(script)], capture_output=True, text=True, timeout=20)
        self.assertEqual(0, r.returncode, r.stderr)
        r2 = subprocess.run([node, str(script), "--self-test-guard"], capture_output=True, text=True, timeout=20)
        self.assertEqual(0, r2.returncode, r2.stderr)
        self.assertIn("GUARD_SELF_TEST_OK", r2.stdout)


class BridgeConsistencyTests(unittest.TestCase):
    def test_1_readonly_intercept_label_and_flag(self):
        evs = [
            {"result": "risk_fused", "action": "manual", "msg": "今日风控保护中（已记录 710010702），当天自动与手动写请求均熔断停写；本次仅只读核实，未发送签到写请求（明日自动恢复）"},
            {"result": "risk_fused", "action": "manual", "msg": "领取被拒（710010702）（返回 710010702 系统错误）"},
        ]
        db._enrich_event_labels(evs)
        self.assertTrue(evs[0]["no_write_sent"])
        self.assertEqual("未发请求·仅核实", evs[0]["result_label"])
        self.assertFalse(evs[1]["no_write_sent"])
        self.assertNotEqual("未发请求·仅核实", evs[1]["result_label"])


if __name__ == "__main__":
    unittest.main()