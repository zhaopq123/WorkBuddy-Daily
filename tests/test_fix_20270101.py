# -*- coding: utf-8 -*-
"""2027-01-01 豆包误判登录失效修复的回归测试。"""
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import doubao_core as dc


class AuthExpiredCrossCheckTests(unittest.TestCase):
    def _run(self, browser_res, dispatched, detail_side_effect):
        with mock.patch.object(dc, "_run_browser_signer", return_value=(browser_res, dispatched)), \
             mock.patch.object(dc, "query_detail", side_effect=detail_side_effect) as qd:
            r = dc.post_checkin("sessionid=abc", "seed", settings={})
        return r, qd

    def test_1_browser_auth_expired_but_http_ready_is_transient_read_failed(self):
        r, qd = self._run({"state": "auth_expired", "code": 710012001, "msg": "浏览器内登录态查询未完成"}, False,
                          lambda c, s, t=20: {"state": "ready"})
        self.assertEqual(1, qd.call_count)
        self.assertEqual("read_failed", r["state"], "HTTP 复核正常时不得判为登录失效终态")
        self.assertIn("可重试", r["msg"])

    def test_2_browser_auth_expired_but_http_already_maps_to_already(self):
        r, qd = self._run({"state": "auth_expired", "code": 710012001}, False,
                          lambda c, s, t=20: {"state": "already"})
        self.assertEqual("already", r["state"])
        self.assertEqual(1, qd.call_count)

    def test_3_browser_auth_expired_but_http_no_task_maps_to_no_task(self):
        r, _ = self._run({"state": "auth_expired", "code": 710012001}, False,
                         lambda c, s, t=20: {"state": "no_task"})
        self.assertEqual("no_task", r["state"])

    def test_4_both_browser_and_http_auth_expired_keeps_auth_expired(self):
        r, qd = self._run({"state": "auth_expired", "code": 710012001, "msg": "真失效"}, False,
                          lambda c, s, t=20: {"state": "auth_expired"})
        self.assertEqual(1, qd.call_count)
        self.assertEqual("auth_expired", r["state"])

    def test_5_http_check_unreachable_is_transient_read_failed(self):
        def _boom(c, s, t=20):
            raise dc.ApiError("network down")
        r, qd = self._run({"state": "auth_expired", "code": 710012001}, False, _boom)
        self.assertEqual(1, qd.call_count)
        self.assertEqual("read_failed", r["state"])

    def test_6_dispatched_auth_expired_not_overridden(self):
        r, qd = self._run({"state": "auth_expired", "code": 710012001, "msg": "写请求返回登录失效"}, True,
                          lambda c, s, t=20: {"state": "ready"})
        self.assertEqual(0, qd.call_count, "已真实发出写请求并返回 710012001 时以服务端结果为准")
        self.assertEqual("auth_expired", r["state"])


class WorkerStaticTests(unittest.TestCase):
    def test_worker_separates_transient_from_explicit_logged_out(self):
        js = (ROOT / "doubao_sign_worker.mjs").read_text(encoding="utf-8")
        self.assertIn("explicitLoggedOut >= 2", js)
        self.assertIn("瞬时失败，未发送写请求，可重试", js)
        self.assertIn("浏览器内复查任务面板无响应", js)
        self.assertIn("document.readyState", js)
        core = (ROOT / "doubao_core.py").read_text(encoding="utf-8")
        self.assertIn("HTTP 只读复核正常", core)
        self.assertIn('chk_st != "auth_expired"', core)

    def test_versions_bumped_at_least_3_2_1(self):
        ver_line = [ln for ln in (ROOT / "dashboard_server.py").read_text(encoding="utf-8").splitlines() if '"version":' in ln][0]
        ver = ver_line.split('"version": "')[1].split('"')[0]
        self.assertGreaterEqual(tuple(int(x) for x in ver.split(".")), (3, 2, 1))
        self.assertIn(ver, (ROOT / "dashboard.html").read_text(encoding="utf-8"))
        self.assertIn("v" + ver, (ROOT / "README.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
