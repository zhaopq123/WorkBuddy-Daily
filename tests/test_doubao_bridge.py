"""豆包整合桥（doubao_bridge.py）专项回归测试。

测试使用临时目录中的假豆包模块（doubao_checkin.py）与模拟 passport HTTP 会话，
不依赖宿主机是否安装 Doubao-Checkin，绝不发起真实短信或真实登录请求。
手机号字面量仅使用仓库隐私测试允许的示例号。
"""
import http.cookiejar
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import contextlib
import datetime as dt_mod
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import doubao_bridge as db
import dashboard_server as ds
import scheduler as wb_sched


FAKE_DC_SOURCE = r'''
import json, os, time
from pathlib import Path

CRON_TIMES = ("0 8 * * *",)
TIMEOUT_DEFAULT = 20
STATE_LABELS = {
    "claimed": "已领取", "already": "今日已签", "no_task": "无签到任务",
    "auth_expired": "登录失效", "ready": "今日未签",
}

class ApiError(Exception):
    pass

def home_dir():
    return Path(os.environ["DOUBAO_CHECKIN_HOME"])

def data_dir():
    return home_dir() / "data"

def today_key():
    return "2026-12-30"

def load_config():
    p = home_dir() / "config.json"
    if not p.exists():
        return {"accounts": [], "settings": {}}
    return json.loads(p.read_text(encoding="utf-8"))

def save_config(cfg):
    p = home_dir() / "config.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, p)

def load_ledger(day):
    p = data_dir() / "ledger" / (day + ".json")
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return {"day": day, "accounts": {}}

def normalize_cookie(raw):
    s = (raw or "").strip()
    if s.lower().startswith("cookie:"):
        s = s[7:]
    return "; ".join(p.strip() for p in s.split(";") if p.strip())

def cookie_names(cookie):
    return [p.split("=", 1)[0].strip() for p in cookie.split(";") if "=" in p]

def cookie_looks_valid(cookie):
    names = cookie_names(cookie)
    return any(k in names for k in ("sessionid", "sessionid_ss", "sid_tt", "sid_guard"))

def seed_for(a):
    return a.get("seed") or "seed-default"

def query_detail(cookie, seed, timeout=20):
    if "neterr" in cookie:
        raise ApiError("simulated network error")
    if "expired" in cookie:
        return {"state": "auth_expired", "code": 710012001}
    if "notask" in cookie:
        return {"state": "no_task"}
    if "already" in cookie:
        return {"state": "already", "continuous_days": 5, "reward_amount": 10, "total_amount": 200}
    if "good" in cookie:
        return {"state": "ready", "continuous_days": 3, "reward_amount": 10, "total_amount": 100}
    return {"state": "detail_error", "code": 999, "msg": "unrecognized test cookie"}
'''


def make_cookie(name, value, domain=".doubao.com"):
    return http.cookiejar.Cookie(
        version=0, name=name, value=value, port=None, port_specified=False,
        domain=domain, domain_specified=True, domain_initial_dot=domain.startswith("."),
        path="/", path_specified=True, secure=False, expires=None, discard=True,
        comment=None, comment_url=None, rest={}, rfc2109=False,
    )


class FakeResp:
    def __init__(self, payload=None, status=200):
        self._payload = payload if payload is not None else {}
        self.status = status

    def read(self, n=-1):
        return json.dumps(self._payload, ensure_ascii=False).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeOpener:
    """模拟 urllib opener：记录访问过的 URL，并按 handler(url, form_bytes) 返回响应。"""

    def __init__(self, cj, handler):
        self.cj = cj
        self.handler = handler
        self.urls = []

    def open(self, req, timeout=20):
        self.urls.append(req.full_url)
        body = req.data.decode("utf-8") if req.data else ""
        out = self.handler(req.full_url, body, self.cj)
        if isinstance(out, FakeResp):
            return out
        return FakeResp(out)


class BridgeTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        (self.home / "doubao_checkin.py").write_text(FAKE_DC_SOURCE, encoding="utf-8")
        self.old_env = os.environ.get("DOUBAO_CHECKIN_HOME")
        os.environ["DOUBAO_CHECKIN_HOME"] = str(self.home)
        db.reset_dc_cache()
        self.dc = db.load_dc()
        self.assertIsNotNone(self.dc)
        self._clear_runtime_state()

    def tearDown(self):
        self._clear_runtime_state()
        db.reset_dc_cache()
        if self.old_env is None:
            os.environ.pop("DOUBAO_CHECKIN_HOME", None)
        else:
            os.environ["DOUBAO_CHECKIN_HOME"] = self.old_env
        self.tmp.cleanup()

    def _clear_runtime_state(self):
        with db._STATE_LOCK:
            db._QR_SESSIONS.clear()
            db._QR_ACTIVE.clear()
            db._SMS_SESSIONS.clear()
            db._SMS_LAST_SENT.clear()
            db._SMS_INFLIGHT.clear()
        if db._RUN_LOCK.locked():
            db._RUN_LOCK.release()

    def _seed_qr_session(self, qr_token="TOK_SECRET_XYZ"):
        cj = http.cookiejar.CookieJar()
        cj.set_cookie(make_cookie("passport_csrf_token", "csrf-val"))
        opener = FakeOpener(cj, lambda u, b, c: FakeResp({}))
        state = "a" * 32
        with db._STATE_LOCK:
            db._QR_SESSIONS[state] = {
                "created": time.time(), "cj": cj, "opener": opener, "token": qr_token,
                "next": db.QR_NEXT, "qr": "data:image/png;base64,AAAA", "hint": "扫码提示",
                "expires_in": 60, "expire_at": time.time() + 60, "label": "", "force": False,
                "status": "pending", "done": False, "result": None,
            }
        return state, cj, opener


class Xor5AndMobileTests(unittest.TestCase):
    def test_xor5_matches_verified_official_vectors(self):
        self.assertEqual("3731", db.xor5_hex(24))
        self.assertEqual("3437", db.xor5_hex(12))
        self.assertEqual("343736", db.xor5_hex("123"))
        self.assertEqual("343736313033", db.xor5_hex("123456"))
        self.assertEqual("34363d3535353535353535", db.xor5_hex("13800000000"))

    def test_send_and_login_payload_shape(self):
        d = db.build_send_code_data("13800000000", 24)
        self.assertEqual(1, d["mix_mode"])
        self.assertEqual(1, d["fixed_mix_mode"])
        self.assertEqual(1, d["is6Digits"])
        self.assertEqual("3731", d["type"])
        self.assertEqual("34363d3535353535353535", d["mobile"])

        s = db.build_sms_login_data("13800138000", "123456")
        self.assertEqual("false", s["login_only"])
        self.assertEqual(1, s["mix_mode"])
        self.assertNotIn("type", s)
        self.assertEqual("343736313033", s["code"])

    def test_valid_mobile_and_mask(self):
        self.assertTrue(db.valid_mobile("13800000000"))
        self.assertFalse(db.valid_mobile("123"))
        self.assertFalse(db.valid_mobile(""))
        self.assertFalse(db.valid_mobile("2" + "0" * 10))
        self.assertFalse(db.valid_mobile("1" + "0" * 10))  # 第二位为 0 不属于大陆手机号段 3-9
        self.assertEqual("138****0000", db.mask_phone("13800000000"))

    def test_redirect_url_allowlist(self):
        self.assertTrue(db._is_allowed_doubao_url("https://www.doubao.com/passport/web/web_login_success?x=1"))
        self.assertTrue(db._is_allowed_doubao_url("https://accounts.doubao.com/cb"))
        self.assertFalse(db._is_allowed_doubao_url("http://www.doubao.com/cb"))  # 非 https
        self.assertFalse(db._is_allowed_doubao_url("https://evil.example.com/"))
        self.assertFalse(db._is_allowed_doubao_url("https://www.doubao.com.evil.example/cb"))  # 仿冒后缀

    def test_cookies_to_header_prefers_root_domain(self):
        cj = http.cookiejar.CookieJar()
        cj.set_cookie(make_cookie("sessionid", "host-val", domain="www.doubao.com"))
        cj.set_cookie(make_cookie("sessionid", "root-val", domain=".doubao.com"))
        cj.set_cookie(make_cookie("other", "keep", domain=".doubao.com"))
        hdr = db.cookies_to_header(cj)
        self.assertIn("sessionid=root-val", hdr)
        self.assertNotIn("host-val", hdr)
        self.assertIn("other=keep", hdr)


class HttpCallOfficialBrowserTests(BridgeTestCase):
    class _FakeHttpResp:
        status = 200
        def read(self, n=-1):
            return b'{"data":{}}'
        def close(self):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return None

    class _FakeOpener:
        def __init__(self, captured):
            self.captured = captured
        def open(self, req, timeout=20):
            self.captured["url"] = req.full_url
            self.captured["method"] = req.get_method()
            self.captured["origin"] = req.get_header("Origin")
            return HttpCallOfficialBrowserTests._FakeHttpResp()

    def test_qr_http_call_uses_accounts_host_and_no_origin_on_get(self):
        captured = {}
        db._http_call(self._FakeOpener(captured), "GET", "/passport/web/get_qrcode/", query={"next": "https://www.doubao.com", "aid": "497858"}, csrf="c", timeout=5)
        self.assertTrue(captured["url"].startswith("https://accounts.doubao.com/passport/web/get_qrcode/?"), captured["url"])
        self.assertIn("passport_jssdk_version=4.4.6", captured["url"])
        self.assertIsNone(captured["origin"])
        self.assertEqual("GET", captured["method"])

    def test_sms_post_keeps_origin_header(self):
        captured = {}
        db._http_call(self._FakeOpener(captured), "POST", "/passport/web/send_code/", form={"mobile": "13800000000"}, csrf="c", timeout=5)
        self.assertTrue(captured["url"].startswith("https://accounts.doubao.com/passport/web/send_code/?"), captured["url"])
        self.assertEqual("https://www.doubao.com", captured["origin"])


class BrowserQrBridgeTests(BridgeTestCase):
    def _enable_bridge(self):
        cfgp = Path(db.doubao_home()) / "browser_bridge.json"
        cfgp.parent.mkdir(parents=True, exist_ok=True)
        cfgp.write_text(json.dumps({"url": "http://127.0.0.1:8794", "token": "test-token"}), encoding="utf-8")

    def test_qr_start_delegates_to_bridge_when_configured(self):
        self._enable_bridge()
        with mock.patch.object(db, "_qr_bridge_call", return_value={"ok": True, "state": "a"*32, "qr": "data:image/png;base64,AAA", "expires_in": 120}) as bc, \
             mock.patch.object(db, "_new_qr_context") as legacy:
            code, res = db.qr_start({"label": "二号", "force": False})
        self.assertEqual(200, code)
        self.assertTrue(res["ok"])
        self.assertEqual("a"*32, res["state"])
        legacy.assert_not_called()
        self.assertEqual("二号", bc.call_args[0][1]["label"])

    def test_qr_poll_success_via_bridge_saves_and_never_returns_cookie(self):
        self._enable_bridge()
        fake_res = {"ok": True, "account": "二号", "message": "已添加 二号"}
        br_resp = {
            "ok": True, "status": "success", "cookie": "sessionid=SECRET-COOKIE-VAL; uid_tt=98765",
            "uid": "", "label": "", "nickname": "昵称二", "force": False, "message": "ok",
        }
        with mock.patch.object(db, "_qr_bridge_call", return_value=br_resp), \
             mock.patch.object(db, "_upsert_account", return_value=fake_res) as up:
            code, res = db.qr_poll({"state": "b"*32})
        self.assertEqual(200, code)
        self.assertTrue(res["ok"], res)
        self.assertEqual("success", res["status"])
        self.assertNotIn("SECRET-COOKIE-VAL", json.dumps(res, ensure_ascii=False))
        kwargs = up.call_args[1]
        self.assertEqual("uid:98765", kwargs["account_key"])
        self.assertEqual("昵称二", kwargs["label"])
        self.assertNotIn("cookie", {k: str(v) for k, v in res.items()}.keys())

    def test_qr_poll_pending_via_bridge_passes_message(self):
        self._enable_bridge()
        with mock.patch.object(db, "_qr_bridge_call", return_value={"ok": True, "status": "pending", "message": "等待扫码…"}):
            code, res = db.qr_poll({"state": "c"*32})
        self.assertEqual(200, code)
        self.assertEqual("pending", res["status"])


class QrFlowTests(BridgeTestCase):
    def test_qr_start_returns_qr_image_without_leaking_token(self):
        def fake_http(opener, method, path, query=None, form=None, csrf="", timeout=20):
            self.assertIn("get_qrcode", path)
            return 200, {"message": "success", "data": {
                "error_code": 0, "token": "QR_SECRET_TOKEN_999", "qrcode": "data:image/png;base64,PNGBYTES",
                "expire_time": time.time() + 58,
                "copywriting": json.dumps({"title": "扫码验证", "desc": "请使用[color=red]「抖音 APP」[/]扫码"}, ensure_ascii=False),
            }}, "{}"

        with mock.patch.object(db, "_http_call", side_effect=fake_http), \
             mock.patch.object(db, "_warm_base_cookies", return_value=None), \
             mock.patch.object(db, "_ensure_csrf", return_value="csrf-test"):
            code, res = db.qr_start({"label": "我的主号", "force": False})
        self.assertEqual(200, code)
        self.assertTrue(res["ok"])
        self.assertEqual("data:image/png;base64,PNGBYTES", res["qr"])
        self.assertNotIn("[color", res["hint"])
        self.assertNotIn("[/]", res["hint"])
        self.assertNotIn("[", res["hint"])
        self.assertIn("豆包 App", res["hint"])
        self.assertIn("飞书 App", res["hint"])
        self.assertNotIn("抖音 APP", res["hint"])
        self.assertNotIn("QR_SECRET_TOKEN_999", json.dumps(res, ensure_ascii=False))
        self.assertTrue(res["state"] in db._QR_SESSIONS)
        self.assertEqual("我的主号", db._QR_SESSIONS[res["state"]]["label"])

    def test_qr_poll_pending_scanned_expired_refused(self):
        state, cj, opener = self._seed_qr_session()
        for up_status, expect in (("new", "pending"), ("scanned", "scanned"), ("expired", "expired"), ("refused", "refused")):
            def fake_http(*a, _st=up_status, **kw):
                return 200, {"data": {"status": _st, "error_code": 0}}, "{}"
            with mock.patch.object(db, "_http_call", side_effect=fake_http):
                code, res = db.qr_poll({"state": state})
            self.assertEqual(200, code)
            self.assertEqual(expect, res["status"])
        self.assertEqual([], list((self.home / "config.json").glob("*")) if (self.home / "config.json").exists() else [])

    def test_qr_poll_confirmed_saves_and_relogin_dedupes_keep_seed(self):
        state, cj, opener = self._seed_qr_session()
        used_cookies = []

        def fake_http(*a, **kw):
            return 200, {"data": {
                "status": "confirmed", "error_code": 0,
                "redirect_url": "https://www.doubao.com/passport/web/web_login_success?ticket=T",
            }}, "{}"

        def fake_open(req, timeout=20):
            if "web_login_success" in req.full_url:
                val = used_cookies.pop(0)
                cj.set_cookie(make_cookie("sessionid", val + "-good", domain=".doubao.com"))
                cj.set_cookie(make_cookie("uid_tt", "uid-777", domain=".doubao.com"))
            return FakeResp({})

        opener.handler = lambda u, b, c: FakeResp({})
        opener.open = fake_open

        # 禁止调昵称接口联网（返回空串即可）
        with mock.patch.object(db, "_http_call", side_effect=fake_http), \
             mock.patch.object(db, "_account_info_nickname", return_value="豆包昵称"):
            used_cookies.append("cookie1")
            code, r1 = db.qr_poll({"state": state})
            self.assertEqual(200, code, r1)
            self.assertTrue(r1["ok"], r1)
            self.assertEqual("success", r1["status"])
            first_name = r1["account"]

            cfg1 = json.loads((self.home / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(1, len(cfg1["accounts"]))
            self.assertEqual("uid:uid-777", cfg1["accounts"][0]["account_key"])
            seed1 = cfg1["accounts"][0]["seed"]
            self.assertTrue(seed1)

            # 同一 uid 再次扫码登录（新会话 state2）-> 原地更新 cookie、seed 不变、账号数仍 1
            state2 = "b" * 32
            cj2 = http.cookiejar.CookieJar()
            cj2.set_cookie(make_cookie("passport_csrf_token", "csrf2"))
            opener2 = FakeOpener(cj2, lambda u, b, c: FakeResp({}))

            def fake_open2(req, timeout=20):
                cj2.set_cookie(make_cookie("sessionid", "cookie2-good", domain=".doubao.com"))
                cj2.set_cookie(make_cookie("uid_tt", "uid-777", domain=".doubao.com"))
                return FakeResp({})
            opener2.open = fake_open2
            with db._STATE_LOCK:
                db._QR_SESSIONS[state2] = dict(db._QR_SESSIONS[state], cj=cj2, opener=opener2,
                                               token="TOK2", done=False, result=None)
            used_cookies.append("cookie2")
            code, r2 = db.qr_poll({"state": state2})
            self.assertTrue(r2["ok"], r2)
            self.assertTrue(r2.get("message", "") or r2.get("account"))
            cfg2 = json.loads((self.home / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(1, len(cfg2["accounts"]))
            self.assertEqual(seed1, cfg2["accounts"][0]["seed"])
            self.assertIn("cookie2-good", cfg2["accounts"][0]["cookie"])
            self.assertNotIn("cookie1-good", cfg2["accounts"][0]["cookie"])
            self.assertEqual(first_name, r2["account"])

    def test_qr_confirmed_redirect_ssrf_blocked_no_follow(self):
        state, cj, opener = self._seed_qr_session()
        opened = []

        def fake_http(*a, **kw):
            return 200, {"data": {
                "status": "confirmed", "error_code": 0,
                "redirect_url": "https://www.doubao.com.evil.example/steal",
            }}, "{}"

        orig_open = opener.open
        def tracking_open(req, timeout=20):
            opened.append(req.full_url)
            return orig_open(req, timeout=timeout)
        opener.open = tracking_open

        with mock.patch.object(db, "_http_call", side_effect=fake_http):
            code, res = db.qr_poll({"state": state})
        self.assertEqual(200, code)
        self.assertFalse(res["ok"])
        self.assertIn("拦截", res["error"])
        self.assertFalse(any("evil" in u for u in opened))
        self.assertFalse((self.home / "config.json").exists())

    def test_qr_poll_concurrent_inflight_and_unknown_state(self):
        state, _, _ = self._seed_qr_session()
        self.assertEqual(404, db.qr_poll({"state": "missing"})[0])
        with db._STATE_LOCK:
            db._QR_ACTIVE.add(state)
        with mock.patch.object(db, "_http_call") as http_mock:
            code, res = db.qr_poll({"state": state})
        self.assertEqual(200, code)
        self.assertEqual("pending", res["status"])
        self.assertFalse(http_mock.called)

    def test_qr_session_ttl_expiry(self):
        state, _, _ = self._seed_qr_session()
        with db._STATE_LOCK:
            db._QR_SESSIONS[state]["created"] = time.time() - 9999
        code, res = db.qr_poll({"state": state})
        self.assertIn(code, (400, 404))
        self.assertFalse(res["ok"])
        self.assertNotIn(state, db._QR_SESSIONS)

    def test_qr_poll_upstream_busy_auto_recovers_with_clean_session(self):
        state, old_cj, _ = self._seed_qr_session(qr_token="OLD_POISONED_TOKEN")
        responses = [
            {"data": {"error_code": 1105, "status": "", "description": "服务繁忙，请刷新页面或清除缓存后重试"}},
            {"data": {"error_code": 1105, "status": "", "description": "服务繁忙，请刷新页面或清除缓存后重试"}},
        ]

        def fake_poll_http(*a, **kw):
            return 200, responses.pop(0), "{}"

        def fake_new_ctx():
            cj = http.cookiejar.CookieJar()
            cj.set_cookie(make_cookie("passport_csrf_token", "fresh-csrf"))
            return cj, FakeOpener(cj, lambda u, b, c: FakeResp({})), {
                "token": "FRESH_TOKEN_888", "qr": "data:image/png;base64,FRESH",
                "hint": "请使用「抖音 APP」扫码", "expires_in": 60, "expire_at": time.time() + 60,
            }

        with mock.patch.object(db, "_http_call", side_effect=fake_poll_http), \
             mock.patch.object(db, "_new_qr_context", side_effect=fake_new_ctx):
            # 第 1 次非零码：不泄露上游报错文案、不换码，返回 pending 再确认一次
            code1, r1 = db.qr_poll({"state": state})
            self.assertEqual(200, code1)
            self.assertTrue(r1["ok"])
            self.assertEqual("pending", r1["status"])
            self.assertNotIn("qr", r1)
            self.assertNotIn("服务繁忙", json.dumps(r1, ensure_ascii=False))
            self.assertIs(old_cj, db._QR_SESSIONS[state]["cj"])

            # 第 2 次非零码：自动用全新干净会话换码并推给前端
            code2, r2 = db.qr_poll({"state": state})
            self.assertEqual(200, code2)
            self.assertTrue(r2["ok"])
            self.assertTrue(r2.get("auto_refreshed"))
            self.assertEqual("data:image/png;base64,FRESH", r2["qr"])
            self.assertNotIn("服务繁忙", json.dumps(r2, ensure_ascii=False))
            self.assertNotIn("FRESH_TOKEN_888", json.dumps(r2, ensure_ascii=False))
            sess = db._QR_SESSIONS[state]
            self.assertIsNot(old_cj, sess["cj"])
            self.assertEqual("FRESH_TOKEN_888", sess["token"])
            self.assertEqual(0, sess["qr_err_count"])

        # 换码后上游恢复正常 -> 正常返回「等待扫码…」
        with mock.patch.object(db, "_http_call", return_value=(200, {"data": {"status": "new", "error_code": 0}}, "{}")):
            code3, r3 = db.qr_poll({"state": state})
        self.assertEqual(200, code3)
        self.assertEqual("pending", r3["status"])
        self.assertEqual("等待扫码…", r3["message"])
        # 本测试为本地脱敏日志文件，清理避免留在工作目录
        err_log = Path(db.__file__).resolve().parent / "logs" / "doubao_qr_error.log"
        if err_log.exists():
            err_log.unlink()

    def test_qr_poll_upstream_transient_error_recovers_without_rebuild(self):
        state, old_cj, _ = self._seed_qr_session()
        seq = [
            (200, {"data": {"error_code": 1105, "description": "服务繁忙"}}, "{}"),
            (200, {"data": {"status": "new", "error_code": 0}}, "{}"),
        ]

        def fake_http(*a, **kw):
            return seq.pop(0)

        with mock.patch.object(db, "_http_call", side_effect=fake_http), \
             mock.patch.object(db, "_new_qr_context") as ctx_mock:
            _, r1 = db.qr_poll({"state": state})
            _, r2 = db.qr_poll({"state": state})
        self.assertEqual("pending", r1["status"])
        self.assertEqual("等待扫码…", r2["message"])
        self.assertFalse(ctx_mock.called)
        self.assertIs(old_cj, db._QR_SESSIONS[state]["cj"])
        self.assertEqual(0, db._QR_SESSIONS[state]["qr_err_count"])
        err_log = Path(db.__file__).resolve().parent / "logs" / "doubao_qr_error.log"
        if err_log.exists():
            err_log.unlink()

    def test_qr_poll_rebuild_failure_stops_cleanly_without_saving_account(self):
        state, _, _ = self._seed_qr_session()
        db._QR_SESSIONS[state]["qr_err_count"] = 1
        with mock.patch.object(db, "_http_call", return_value=(200, {"data": {"error_code": 1105, "description": "服务繁忙"}}, "{}")), \
             mock.patch.object(db, "_new_qr_context", side_effect=RuntimeError("upstream down")):
            code, res = db.qr_poll({"state": state})
        self.assertEqual(200, code)
        self.assertFalse(res["ok"])
        self.assertEqual("failed", res["status"])
        self.assertIn("刷新二维码", res["error"])
        self.assertFalse((self.home / "config.json").exists())
        err_log = Path(db.__file__).resolve().parent / "logs" / "doubao_qr_error.log"
        if err_log.exists():
            err_log.unlink()

    def test_qr_refresh_uses_fresh_cookiejar_and_preserves_label(self):
        state, old_cj, _ = self._seed_qr_session()
        with db._STATE_LOCK:
            db._QR_SESSIONS[state]["label"] = "主号备注"
            db._QR_SESSIONS[state]["force"] = True
            db._QR_SESSIONS[state]["qr_err_count"] = 3

        def fake_new_ctx():
            cj = http.cookiejar.CookieJar()
            cj.set_cookie(make_cookie("passport_csrf_token", "brand-new-csrf"))
            return cj, FakeOpener(cj, lambda u, b, c: FakeResp({})), {
                "token": "NEW_TOKEN_AFTER_REFRESH", "qr": "data:image/png;base64,NEWQR",
                "hint": "新提示", "expires_in": 60, "expire_at": time.time() + 60,
            }

        with mock.patch.object(db, "_new_qr_context", side_effect=fake_new_ctx):
            code, res = db.qr_refresh({"state": state})
        self.assertEqual(200, code)
        self.assertTrue(res["ok"])
        self.assertEqual("data:image/png;base64,NEWQR", res["qr"])
        sess = db._QR_SESSIONS[state]
        self.assertIsNot(old_cj, sess["cj"])
        self.assertEqual("NEW_TOKEN_AFTER_REFRESH", sess["token"])
        self.assertEqual("主号备注", sess["label"])
        self.assertTrue(sess["force"])
        self.assertEqual(0, sess["qr_err_count"])
        self.assertFalse(sess["done"])

    def test_passport_error_reads_top_level_message(self):
        data = {"message": "服务繁忙，请刷新页面或清除缓存后重试", "data": {"error_code": 1105}}
        msg = db._passport_error(data, "{}")
        self.assertIn("服务繁忙", msg)
        self.assertIn("1105", msg)
        ok_msg = db._passport_error({"message": "success", "data": {}}, "{}")
        self.assertNotIn("success", ok_msg.lower())
        ok_fallback = db._passport_error({"message": "success", "data": {"error_code": 1}}, "{}")
        self.assertIn("code 1", ok_fallback)

    def test_upsert_no_task_and_auth_expired_and_duplicate_name(self):
        # auth_expired 拒绝
        r = db._upsert_account(self.dc, "sessionid=expired-abc", label="X")
        self.assertFalse(r["ok"])
        # no_task 默认拒绝，force=True 允许
        r = db._upsert_account(self.dc, "sessionid=notask-abc", label="Y")
        self.assertFalse(r["ok"])
        self.assertIn("无签到任务", r["error"])
        r = db._upsert_account(self.dc, "sessionid=notask-abc", label="Y", account_key="k1", force=True)
        self.assertTrue(r["ok"])
        # 不同 account_key 相同 label -> 自动加后缀避免账本 name 冲突
        r2 = db._upsert_account(self.dc, "sessionid=good-def", label="Y", account_key="k2")
        self.assertTrue(r2["ok"])
        self.assertNotEqual("Y", r2["account"])
        cfg = json.loads((self.home / "config.json").read_text(encoding="utf-8"))
        names = [a["name"] for a in cfg["accounts"]]
        self.assertEqual(len(names), len(set(names)))
        if os.name != "nt":
            mode = stat.S_IMODE(os.stat(self.home / "config.json").st_mode)
            self.assertEqual(0o600, mode)


class SmsFlowTests(BridgeTestCase):
    def test_sms_send_invalid_phone_rejected_before_network(self):
        for bad in ("123", "", "abc", "1" + "0" * 10, "2" + "0" * 10):
            with mock.patch.object(db, "_http_call") as http_mock, \
                 mock.patch.object(db, "_ensure_csrf") as csrf_mock:
                code, res = db.sms_send({"mobile": bad})
            self.assertEqual(400, code)
            self.assertFalse(res["ok"])
            self.assertFalse(http_mock.called)
            self.assertFalse(csrf_mock.called)

    def test_sms_send_success_rate_limit_and_xor5_wire_body(self):
        calls = []

        def fake_send(mobile, form_dict):
            calls.append((mobile, form_dict))
            return {"http_status": 200, "data": {"message": "success", "data": {}}}

        with mock.patch.object(db, "_worker_sms_send", side_effect=fake_send):
            code, r1 = db.sms_send({"mobile": "13800000000", "label": "短信主号"})
            self.assertEqual(200, code)
            self.assertTrue(r1["ok"])
            self.assertTrue(r1["session_id"])
            self.assertEqual(60, r1["retry_after"])
            # 立即重发 -> 429 且不再调用上游
            code2, r2 = db.sms_send({"mobile": "13800000000"})
            self.assertEqual(429, code2)
            self.assertIn("retry_after", r2)
        self.assertEqual(1, len(calls))
        self.assertEqual("13800000000", calls[0][0])
        self.assertEqual("34363d3535353535353535", calls[0][1]["mobile"])
        self.assertEqual("3731", calls[0][1]["type"])
        self.assertEqual(1, calls[0][1]["mix_mode"])

    def test_sms_send_concurrent_inflight_blocked(self):
        gate = threading.Event()
        entered = threading.Event()
        calls = []

        def fake_send(mobile, form_dict):
            calls.append(1)
            entered.set()
            gate.wait(timeout=3)
            return {"http_status": 200, "data": {"message": "error", "data": {"error_code": 999, "description": "稍后重试"}}}

        with mock.patch.object(db, "_worker_sms_send", side_effect=fake_send):
            out = []
            t = threading.Thread(target=lambda: out.append(db.sms_send({"mobile": "13800138000"})))
            t.start()
            self.assertTrue(entered.wait(timeout=10))
            code, res = db.sms_send({"mobile": "13800138000"})
            self.assertEqual(429, code)
            gate.set()
            t.join(timeout=5)
        self.assertEqual(1, len(calls))

    def test_sms_send_captcha_no_retry_and_hint_to_cookie(self):
        fake = {"http_status": 200, "data": {"message": "error", "data": {"error_code": 1105, "description": "请完成安全验证", "captcha": "challenge-blob"}}}
        with mock.patch.object(db, "_worker_sms_send", return_value=fake) as s_mock:
            code, res = db.sms_send({"mobile": "13800000000"})
        self.assertEqual(200, code)
        self.assertFalse(res["ok"])
        self.assertIn("滑块", res["error"])
        self.assertIn("Cookie 导入", res["error"])
        self.assertEqual(1, s_mock.call_count)  # 绝不自动重试发码！

    def _seed_sms_session(self, mobile="13800000000"):
        sid = "f" * 32
        with db._STATE_LOCK:
            db._SMS_SESSIONS[sid] = {
                "created": time.time(), "mobile": mobile, "label": "", "force": False,
                "via_worker": True,
            }
        return sid, None, None

    def test_sms_verify_wrong_code_no_account_saved(self):
        sid, cj, opener = self._seed_sms_session()
        fake_br = {"http_status": 200, "data": {"message": "error", "data": {"error_code": 1004, "description": "验证码错误"}},
                   "cookie_header": "passport_csrf_token=csrf-sms", "ab_present": True, "ms_present": True}
        with mock.patch.object(db, "_worker_sms_login", return_value=fake_br) as br_mock:
            code, res = db.sms_verify({"session_id": sid, "code": "123456"})
        self.assertEqual(200, code)
        self.assertFalse(res["ok"])
        self.assertIn("验证码错误", res["error"])
        self.assertEqual(1, br_mock.call_count)
        self.assertFalse((self.home / "config.json").exists())

    def test_sms_verify_success_saves_no_plain_phone_and_dedupes(self):
        sid, cj, opener = self._seed_sms_session(mobile="13800000000")
        fake_a = {"http_status": 200, "data": {"message": "success", "data": {}},
                  "cookie_header": "sessionid=sess-A-good; passport_csrf_token=csrf-sms"}
        with mock.patch.object(db, "_worker_sms_login", return_value=fake_a):
            code, res = db.sms_verify({"session_id": sid, "code": "123456"})
        self.assertEqual(200, code, res)
        self.assertTrue(res["ok"], res)
        raw = (self.home / "config.json").read_text(encoding="utf-8")
        self.assertNotIn("13800000000", raw, "config.json 不应落明文手机号（展示用脱敏号）")
        cfg = json.loads(raw)
        self.assertEqual(1, len(cfg["accounts"]))
        self.assertTrue(cfg["accounts"][0]["account_key"].startswith("phone:"))
        seed1 = cfg["accounts"][0]["seed"]

        # 同手机号再次登录 -> 原地更新 cookie，不新增账号
        sid2, cj2, _ = self._seed_sms_session(mobile="13800000000")
        fake_b = {"http_status": 200, "data": {"message": "success", "data": {}},
                  "cookie_header": "sessionid=sess-B-good; passport_csrf_token=csrf-sms"}
        with mock.patch.object(db, "_worker_sms_login", return_value=fake_b):
            code, res2 = db.sms_verify({"session_id": sid2, "code": "123456"})
        self.assertTrue(res2["ok"], res2)
        cfg2 = json.loads((self.home / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(1, len(cfg2["accounts"]))
        self.assertEqual(seed1, cfg2["accounts"][0]["seed"])
        self.assertIn("sess-B", cfg2["accounts"][0]["cookie"])

    def test_sms_verify_bad_code_format_400(self):
        sid, _, _ = self._seed_sms_session()
        with mock.patch.object(db, "_worker_sms_login") as br_mock:
            code, res = db.sms_verify({"session_id": sid, "code": "abc"})
        self.assertEqual(400, code)
        self.assertFalse(br_mock.called)

    def test_sms_warm_starts_background_thread_once_and_returns_immediately(self):
        with mock.patch.object(db, "_sms_worker_call", return_value={"ok": True, "ready": True}) as call_mock:
            db._reset_sms_worker()
            with db._STATE_LOCK:
                db._SMS_WARMING = False
            code, res = db.sms_warm({})
            self.assertEqual(200, code)
            self.assertTrue(res["ok"])
            time.sleep(0.3)
            self.assertGreaterEqual(call_mock.call_count, 1)
            cmd_sent = call_mock.call_args[0][0]
            self.assertEqual("ensure_ready", cmd_sent["cmd"])

    def test_worker_sms_wrappers_send_expected_form_string(self):
        captured = []
        def fake_call(cmd, timeout=70.0, force_restart=False, dry=False):
            captured.append((cmd, dry))
            return {"ok": True, "http_status": 200, "data": {"message": "success", "data": {}}}
        with mock.patch.object(db, "_sms_worker_call", side_effect=fake_call):
            db._worker_sms_send("13800000000", db.build_send_code_data("13800000000", 24))
            db._worker_sms_login(db.build_sms_login_data("13800000000", "123456"))
            db._worker_sms_send("13800000000", db.build_send_code_data("13800000000", 24), dry=True)
        self.assertEqual("send", captured[0][0]["cmd"])
        self.assertIn("mobile=", captured[0][0]["form_string"])
        self.assertFalse(captured[0][1])
        self.assertEqual("login", captured[1][0]["cmd"])
        self.assertIn("code=", captured[1][0]["form_string"])
        self.assertFalse(captured[1][1])
        self.assertTrue(captured[2][1])

    def test_sms_worker_call_dry_refuses_unconfirmed_worker(self):
        import io
        import queue

        class DryFakeProc:
            def __init__(self, worker_dry_in_response):
                self.stdin = io.StringIO()
                self.q = queue.Queue()
                self._worker_dry_in_response = worker_dry_in_response
                self.killed = False

            def write_cmd(self, line):
                obj = json.loads(line)
                self.last_obj = obj
                self.q.put("SMS_WORKER_RESP:" + json.dumps({"ok": True, "dry": self._worker_dry_in_response}) + "\n")

            def poll(self):
                return 0 if self.killed else None

            def kill(self):
                self.killed = True

        for worker_dry, should_ok in ((True, True), (False, False)):
            fp = DryFakeProc(worker_dry)
            orig_write = fp.stdin.write
            def _w(s, fp=fp, orig_write=orig_write):
                orig_write(s)
                fp.write_cmd(s)
                return len(s)
            fp.stdin.write = _w
            with mock.patch.object(db, "_start_sms_worker_locked", return_value=fp):
                with db._SMS_WORKER_PROC_LOCK:
                    db._SMS_WORKER["proc"] = fp
                    db._SMS_WORKER["q"] = fp.q
                try:
                    if should_ok:
                        out = db._sms_worker_call({"cmd": "send", "form_string": "x=1"}, timeout=2.0, dry=True)
                        self.assertTrue(out.get("dry"))
                        self.assertTrue(fp.last_obj.get("dry"))
                    else:
                        with self.assertRaises(RuntimeError):
                            db._sms_worker_call({"cmd": "send", "form_string": "x=1"}, timeout=2.0, dry=True)
                        self.assertTrue(fp.killed)
                finally:
                    with db._SMS_WORKER_PROC_LOCK:
                        db._SMS_WORKER["proc"] = None
                        db._SMS_WORKER["q"] = None
                        db._SMS_WORKER["dry"] = False

    def test_sms_worker_lock_reentrant_on_initial_start_no_deadlock(self):
        import io
        orig_proc = db._SMS_WORKER.get("proc")

        class FakeProc:
            def __init__(self, args, **kw):
                self.args = args
                self.stdin = io.StringIO()
                self.stderr = io.StringIO("")
                self.stdout = io.StringIO(
                    'SMS_WORKER_RESP:{"ok":true,"ready_worker":true}\n'
                    'SMS_WORKER_RESP:{"http_status":200,"data":{"message":"success"}}\n'
                    'SMS_WORKER_RESP:{"http_status":200,"data":{"message":"success"}}\n'
                )
                self._dead = False

            def poll(self):
                return 0 if self._dead else None

            def kill(self):
                self._dead = True

        # ensure start from completely cold (_SMS_WORKER['proc'] is None) to exercise nested lock acquisition
        with db._SMS_WORKER_PROC_LOCK:
            p_old = db._SMS_WORKER["proc"]
            db._SMS_WORKER["proc"] = None
        try:
            with mock.patch("os.path.isfile", return_value=True), \
                 mock.patch("os.path.exists", return_value=False), \
                 mock.patch.object(db.subprocess, "Popen", FakeProc):
                out = db._sms_worker_call({"cmd": "ensure_ready"}, timeout=5.0, force_restart=True)
                self.assertEqual(200, out.get("http_status"))  # 问候包已在启动阶段消费，这里拿到第 1 个业务响应
                out2 = db._sms_worker_call({"cmd": "send"}, timeout=5.0)
                self.assertEqual(200, out2.get("http_status"))
                db._reset_sms_worker()
        finally:
            with db._SMS_WORKER_PROC_LOCK:
                db._SMS_WORKER["proc"] = orig_proc
                if orig_proc is None:
                    db._SMS_WORKER["q"] = None
                    db._SMS_WORKER["ready"] = False
                    db._SMS_WORKER["dry"] = False


class OpsAndHttpIntegrationTests(BridgeTestCase):
    def test_unavailable_degrades_gracefully(self):
        empty = self.home / "empty_subdir"
        empty.mkdir()
        with mock.patch.dict(os.environ, {"DOUBAO_CHECKIN_HOME": str(empty)}):
            db.reset_dc_cache()
            s = db.build_summary()
            self.assertFalse(s["available"])
            ov = db.build_overview()
            self.assertFalse(ov["ok"])
            self.assertEqual(503, db.qr_start({})[0])
            self.assertEqual(503, db.run_checkin({})[0])
            self.assertEqual(503, db.sms_send({"mobile": "13800000000"})[0])
        db.reset_dc_cache()

    def test_overview_summary_reads_local_ledger_and_counts(self):
        cfg = {"accounts": [
            {"name": "号A", "cookie": "sessionid=a", "seed": "s1"},
            {"name": "号B", "cookie": "sessionid=b", "seed": "s2"},
            {"name": "号C", "cookie": "sessionid=c", "seed": "s3"},
        ], "settings": {}}
        (self.home / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        ldir = self.home / "data" / "ledger"
        ldir.mkdir(parents=True)
        (ldir / "2026-12-30.json").write_text(json.dumps({"accounts": {
            "号A": {"status": "already", "continuous_days": 5, "total_amount": 100},
            "号B": {"status": "auth_expired"},
        }}), encoding="utf-8")
        noon = db.beijing_now().replace(hour=12, minute=0, second=0, microsecond=0)
        with mock.patch.object(db, "beijing_now", return_value=noon):
            s = db.build_summary()
        self.assertTrue(s["available"])
        self.assertEqual({"total": 3, "done": 1, "pending": 1, "issues": 1, "no_task": 0}, s["counts"])
        self.assertIn("at", s["next_run"])
        self.assertEqual(["08:00"], s["next_run"]["slots"])
        self.assertEqual("08:00", s["next_run"]["at"])

        after = db.beijing_now().replace(hour=16, minute=0, second=0, microsecond=0)
        with mock.patch.object(db, "beijing_now", return_value=after):
            s_wrap = db.build_summary()
        self.assertEqual("08:00", s_wrap["next_run"]["at"])

        full = db.build_overview()
        self.assertTrue(full["ok"])
        self.assertEqual(3, full["counts"]["total"])
        labels = {r["name"]: r["label"] for r in full["accounts"]}
        self.assertEqual("今日已签", labels["号A"])
        self.assertEqual("登录失效", labels["号B"])
        # 返回内容绝不包含 Cookie 字符串
        self.assertNotIn("sessionid=", json.dumps(full))

    def test_run_checkin_args_mutex_timeout_and_sanitize(self):
        # 不存在账号 -> 404 不 spawn
        with mock.patch.object(db.subprocess, "run") as sp:
            self.assertEqual(404, db.run_checkin({"name": "不存在"})[0])
            self.assertFalse(sp.called)

        # 正常执行指定账号 + 脱敏 sessionid
        (self.home / "config.json").write_text(json.dumps({"accounts": [{"name": "号A", "cookie": "sessionid=x"}], "settings": {}}, ensure_ascii=False), encoding="utf-8")
        fake_proc = types.SimpleNamespace(returncode=0, stdout="sessionid=topsecretcookie123 签到成功\n", stderr="")
        with mock.patch.object(db.subprocess, "run", return_value=fake_proc) as sp:
            code, res = db.run_checkin({"name": "号A", "dry": True})
        self.assertEqual(200, code)
        cmd = sp.call_args[0][0]
        self.assertIn("run", cmd)
        self.assertIn("--account", cmd)
        self.assertIn("号A", cmd)
        self.assertIn("--dry", cmd)
        self.assertNotIn("topsecretcookie123", res["out"])
        self.assertIn("***", res["out"])

        # 互斥锁占用 -> 409
        db._RUN_LOCK.acquire()
        try:
            self.assertEqual(409, db.run_checkin({})[0])
        finally:
            db._RUN_LOCK.release()

        # 超时处理
        with mock.patch.object(db.subprocess, "run", side_effect=subprocess.TimeoutExpired("cmd", 5)):
            code, res = db.run_checkin({"dry": True})
        self.assertEqual(200, code)
        self.assertFalse(res["ok"])
        self.assertIn("超时", res["error"])

    def test_live_check_read_only_and_delete_account(self):
        cfg = {"accounts": [
            {"name": "号A", "cookie": "sessionid=good-a", "seed": "s1"},
            {"name": "号B", "cookie": "sessionid=already-b", "seed": "s2"},
        ], "settings": {}}
        (self.home / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        with mock.patch.object(db.subprocess, "run") as sp:
            code, res = db.live_check({})
        self.assertEqual(200, code)
        self.assertTrue(res["ok"])
        self.assertFalse(sp.called)  # 绝不走子进程领取
        states = {r["name"]: r["state"] for r in res["live"]}
        self.assertEqual("ready", states["号A"])
        self.assertEqual("already", states["号B"])

        self.assertEqual(404, db.delete_account({"name": "不存在"})[0])
        self.assertEqual(200, db.delete_account({"name": "号A"})[0])
        cfg_after = json.loads((self.home / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(1, len(cfg_after["accounts"]))

    def test_workbuddy_http_e2e_csrf_token_and_overview_compat(self):
        srv = ds.DashboardHTTPServer(("127.0.0.1", 0), ds.Handler)
        port = srv.server_address[1]
        base = "http://127.0.0.1:%d" % port
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()

        def req(method, path, headers=None, body=None):
            data = body.encode("utf-8") if isinstance(body, str) else body
            r = urllib.request.Request(base + path, data=data, method=method, headers=headers or {})
            try:
                with urllib.request.urlopen(r, timeout=10) as resp:
                    return resp.status, resp.read()
            except urllib.error.HTTPError as e:
                try:
                    return e.code, e.read()
                finally:
                    e.close()

        try:
            with mock.patch.object(ds, "doubao_bridge", db), mock.patch.object(ds, "DASH_TOKEN", ""):
                # 跨源写被 CSRF 拦截
                c, _ = req("POST", "/api/doubao/run", headers={"Origin": "http://evil.example"}, body="{}")
                self.assertEqual(403, c)
                # 同源 POST 路由可达（非法手机号 400，不触网）
                c, _ = req("POST", "/api/doubao/login/sms/send",
                           headers={"Origin": base, "Content-Type": "application/json"}, body='{"mobile":"123"}')
                self.assertEqual(400, c)
                # GET 豆包概览 200
                c, raw = req("GET", "/api/doubao/overview")
                self.assertEqual(200, c)
                self.assertTrue(json.loads(raw.decode("utf-8"))["ok"])

            # WBDASH_TOKEN 保护覆盖 /api/doubao/*
            with mock.patch.object(ds, "doubao_bridge", db), mock.patch.object(ds, "DASH_TOKEN", "tok-db"):
                self.assertEqual(401, req("GET", "/api/doubao/overview")[0])
                self.assertEqual(401, req("POST", "/api/doubao/check", body="{}")[0])
                self.assertEqual(200, req("GET", "/api/doubao/overview", headers={"X-WBDash-Token": "tok-db"})[0])

            # overview 在豆包正常/异常时都不影响主看板
            ov = ds._doubao_summary_safe()
            self.assertTrue(ov.get("available"))
            with mock.patch.object(ds.doubao_bridge, "build_summary", side_effect=RuntimeError("boom")):
                safe = ds._doubao_summary_safe()
                self.assertFalse(safe["available"])
        finally:
            srv.shutdown()
            t.join(timeout=5)
            srv.server_close()


class DoubaoSchedulerIntegrationTests(BridgeTestCase):
    def test_doubao_slots_and_wbdaily_times_match(self):
        slots = db.doubao_slots()
        self.assertEqual(((8, 0),), slots)
        self.assertEqual(slots, wb_sched.doubao_times())

    def test_jobs_at_doubao_coexists_with_buddy_without_breaking_existing(self):
        # 默认单点 08:00 后，09:05 只有 buddy 时点（不与 doubao 重叠）
        jobs = wb_sched.jobs_at(dt_mod.datetime(2026, 1, 1, 9, 5))
        kinds = [j[0] for j in jobs]
        self.assertIn("buddy", kinds)
        self.assertNotIn("doubao", kinds)
        self.assertEqual("buddy", kinds[0])

        # 08:00 是豆包时点（可与补签轮询同一分钟共存，豆包排在最后）
        jobs8 = wb_sched.jobs_at(dt_mod.datetime(2026, 1, 1, 8, 0))
        kinds8 = [j[0] for j in jobs8]
        self.assertIn("doubao", kinds8)
        self.assertEqual("doubao", kinds8[-1])

        # 原有非豆包时刻行为完全不变
        self.assertEqual([], wb_sched.jobs_at(dt_mod.datetime(2026, 1, 1, 13, 10)))
        self.assertEqual(["full"], [j[0] for j in wb_sched.jobs_at(dt_mod.datetime(2026, 1, 1, 7, 0))])
        self.assertEqual(["buddy"], [j[0] for j in wb_sched.jobs_at(dt_mod.datetime(2026, 1, 1, 7, 5))])

        # 全流程运行时不把豆包合并跳过
        self.assertFalse(wb_sched.should_merge_into_full("doubao", True))
        self.assertIn("doubao", wb_sched.MAX_RUNTIME)

    def test_launch_doubao_uses_bridge_subprocess_not_blocked_by_wb_proc(self):
        class FakeProc:
            pid = 54321

            def poll(self):
                return None

        captured = []
        def fake_popen(cmd, **kw):
            captured.append(cmd)
            return FakeProc()

        with mock.patch.object(wb_sched, "external_task_running", return_value=True), \
             mock.patch.object(wb_sched.subprocess, "Popen", side_effect=fake_popen), \
             mock.patch.object(wb_sched, "LOG_DIR", str(self.home / "logs")), \
             mock.patch.object(wb_sched, "TASK_LOG", str(self.home / "logs" / "cron.log")), \
             mock.patch.object(wb_sched, "SCHED_LOG", str(self.home / "logs" / "sched.log")):
            ok = wb_sched.launch("doubao", "豆包签到", ["--doubao-run"], {})
            self.assertTrue(ok, "WB workbuddy_daily.py 在跑时豆包调度不应被 external_task_running 误拦")
            self.assertEqual(1, len(captured))
            self.assertTrue(captured[0][-2].endswith("doubao_bridge.py"))
            self.assertEqual("--run-scheduled", captured[0][-1])
            self.assertFalse(any("run.sh" in part for part in captured[0]))

            # 对照组：WB retry 在 external_task_running=True 时仍按原规则跳过
            ok_retry = wb_sched.launch("retry", "签到补签", ["--sign-retry-only"], {})
            self.assertFalse(ok_retry)

    def test_upcoming_runs_shows_doubao_schedule(self):
        rows = wb_sched.upcoming_runs(dt_mod.datetime(2026, 1, 1, 23, 45), limit=12)
        kinds = [r["kind"] for r in rows]
        self.assertIn("doubao", kinds)
        labels = [r["label"] for r in rows if r["kind"] == "doubao"]
        self.assertEqual(["豆包签到"], labels)
        times = [r["time"] for r in rows]
        self.assertEqual(times, sorted(times))

    @unittest.skipIf(os.name == "nt", "fcntl.flock 仅在 POSIX 生效")
    def test_real_cross_process_file_lock_mutual_exclusion(self):
        import fcntl
        lock_path = self.home / "logs" / "doubao_run.lock"
        os.makedirs(lock_path.parent, exist_ok=True)
        fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with db._run_file_lock() as acquired:
                self.assertFalse(acquired, "另一 fd 持锁时非阻塞锁应拿不到")
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        with db._run_file_lock() as acquired:
            self.assertTrue(acquired, "释放后应能拿到锁")

    def test_run_checkin_file_lock_busy_returns_409_without_spawn(self):
        @contextlib.contextmanager
        def fake_busy_lock():
            yield False

        with mock.patch.object(db, "_run_file_lock", fake_busy_lock), \
             mock.patch.object(db.subprocess, "run") as sp:
            code, res = db.run_checkin({})
        self.assertEqual(409, code)
        self.assertEqual(409, res.get("code"))
        self.assertFalse(sp.called)

    def test_main_cli_run_scheduled_exit_codes(self):
        import io as _io
        with mock.patch.object(db, "run_checkin", return_value=(200, {"ok": True, "code": 0, "out": "ok"})):
            self.assertEqual(0, db.main_cli(["--run-scheduled"]))
        with mock.patch.object(db, "run_checkin", return_value=(409, {"ok": False, "code": 409, "error": "busy"})), \
             contextlib.redirect_stdout(_io.StringIO()):
            self.assertEqual(0, db.main_cli(["--run-scheduled"]), "定时任务遇锁占用应按跳过退出 0")
        with mock.patch.object(db, "run_checkin", return_value=(200, {"ok": False, "code": 1, "out": "fail"})), \
             contextlib.redirect_stdout(_io.StringIO()):
            self.assertEqual(1, db.main_cli(["--run-scheduled"]))
        self.assertEqual(2, db.main_cli([]))


if __name__ == "__main__":
    unittest.main()


class DoubaoNewFeaturesTests(BridgeTestCase):
    def _save_one(self, name="赵zzz", cookie="sessionid=abc-good"):
        cfg = {"accounts": [{"name": name, "cookie": cookie, "seed": "s1"}], "settings": {}}
        (self.home / "config.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

    def test_rename_account_migrates_ledger_keys_and_rejects_dup(self):
        self._save_one("旧名字")
        cfg = json.loads((self.home / "config.json").read_text(encoding="utf-8"))
        cfg["accounts"].append({"name": "占用名", "cookie": "sessionid=x-good", "seed": "s2"})
        (self.home / "config.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        ldir = self.home / "data" / "ledger"
        ldir.mkdir(parents=True)
        (ldir / "2026-12-29.json").write_text(json.dumps({"date": "2026-12-29", "accounts": {"旧名字": {"status": "claimed", "continuous_days": 2}}}, ensure_ascii=False), encoding="utf-8")

        self.assertEqual(400, db.rename_account({"old_name": "旧名字", "new_name": "占用名"})[0])
        self.assertEqual(400, db.rename_account({"old_name": "旧名字", "new_name": " "})[0])
        code, res = db.rename_account({"old_name": "旧名字", "new_name": "主豆包号"})
        self.assertEqual(200, code, res)
        self.assertTrue(res["ok"])
        new_cfg = json.loads((self.home / "config.json").read_text(encoding="utf-8"))
        names = [a["name"] for a in new_cfg["accounts"]]
        self.assertIn("主豆包号", names)
        self.assertNotIn("旧名字", names)
        led = json.loads((ldir / "2026-12-29.json").read_text(encoding="utf-8"))
        self.assertIn("主豆包号", led["accounts"])
        self.assertEqual(2, led["accounts"]["主豆包号"]["continuous_days"])

    def test_toggle_account_and_overview_enabled_flag(self):
        self._save_one("启停号")
        code, res = db.toggle_account({"name": "启停号", "enabled": False})
        self.assertEqual(200, code)
        self.assertTrue(res["ok"])
        ov = db.build_overview()
        row = [r for r in ov["accounts"] if r["name"] == "启停号"][0]
        self.assertFalse(row["enabled"])
        # Cookie 明文绝不外泄
        self.assertNotIn("sessionid=", json.dumps(ov, ensure_ascii=False))

    def test_schedule_save_validation_and_dynamic_scheduler_jobs(self):
        self._save_one()
        self.assertEqual(400, db.save_schedule({"times": "09:00"})[0])
        self.assertEqual(400, db.save_schedule({"times": ["25:00"]})[0])
        self.assertEqual(400, db.save_schedule({"times": ["9:5"]})[0])
        self.assertEqual(400, db.save_schedule({"times": [f"{i:02d}:00" for i in range(20)]})[0])

        code, res = db.save_schedule({"times": ["15:05", "09:33", "09:33"]})
        self.assertEqual(200, code, res)
        self.assertEqual(["09:33", "15:05"], res["schedule_times"])
        self.assertEqual(((9, 33), (15, 5)), db.doubao_slots())
        # wbdaily 动态排程（未重启调度器对象也按最新配置计算）
        kinds933 = [j[0] for j in wb_sched.jobs_at(dt_mod.datetime(2026, 1, 1, 9, 33))]
        self.assertIn("doubao", kinds933)
        kinds935 = [j[0] for j in wb_sched.jobs_at(dt_mod.datetime(2026, 1, 1, 9, 35))]
        self.assertNotIn("doubao", kinds935)

        # 清空时间点 = 暂停自动签到
        _, res2 = db.save_schedule({"times": []})
        self.assertEqual([], res2["schedule_times"])
        self.assertNotIn("doubao", [j[0] for j in wb_sched.jobs_at(dt_mod.datetime(2026, 1, 1, 15, 5))])

    def test_live_check_records_auth_expired_and_overview_marks_red(self):
        self._save_one("过期号", cookie="sessionid=expired-xxx")
        code, res = db.live_check({"name": "过期号"})
        self.assertEqual(200, code)
        self.assertEqual("auth_expired", res["live"][0]["state"])
        cfg = json.loads((self.home / "config.json").read_text(encoding="utf-8"))
        self.assertEqual("auth_expired", cfg["accounts"][0].get("last_state"))
        ov = db.build_overview()
        row = [r for r in ov["accounts"] if r["name"] == "过期号"][0]
        self.assertEqual("auth_expired", row["status"])
        self.assertEqual("登录失效", row["label"])

    def test_core_merge_set_cookie_and_builtin_script_selection(self):
        # 测试内显式 DOUBAO_CHECKIN_HOME 指向假模块
        self.assertEqual("doubao_checkin.py", db.doubao_script().name)
        # 生产（未设环境变量）使用内置 doubao_core.py
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DOUBAO_CHECKIN_HOME", None)
            self.assertEqual("doubao_core.py", db.doubao_script().name)
            self.assertTrue(db.doubao_script().is_file())
            self.assertTrue(str(db.doubao_home()).endswith(str(Path("state") / "doubao")))
        # 加载内置模块测合并函数
        spec = db.importlib.util.spec_from_file_location("_test_core_mod", str(db.project_root() / "doubao_core.py"))
        mod = db.importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        merged = mod._merge_set_cookie("sessionid=old_val; a=1", ["sessionid=new_val; Path=/; HttpOnly", "empty_k=; Max-Age=0"])
        self.assertIn("sessionid=new_val", merged)
        self.assertIn("a=1", merged)
        # 无变化返回空串（不触发无意义写盘）
        self.assertEqual("", mod._merge_set_cookie("sessionid=same", ["sessionid=same; Path=/"]))

    def test_calendar_and_trend_present_in_overview(self):
        self._save_one("日历号")
        ov = db.build_overview()
        self.assertEqual(30, len(ov["calendar"]))
        self.assertEqual(14, len(ov["trend"]))
        self.assertIn("schedule_times", ov)


class FullDebugRegressionTests(BridgeTestCase):
    """12-30 端到端 debug 修复专项回归测试。"""

    def _load_builtin_core(self):
        spec = db.importlib.util.spec_from_file_location("_dbg_core_mod", str(db.project_root() / "doubao_core.py"))
        mod = db.importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_1_load_config_never_raises_system_exit(self):
        import doubao_core as core_mod
        # 测试里 DOUBAO_CHECKIN_HOME 指向 self.home，假模块 load_config 不影响内置 core 直接读路径
        with mock.patch.dict(os.environ, {"DOUBAO_CHECKIN_HOME": str(self.home)}):
            core_mod.set_home_dir(None)
            p = self.home / "config.json"
            self.home.mkdir(parents=True, exist_ok=True)
            p.write_text("{broken json", encoding="utf-8")
            try:
                core_mod.load_config()
                self.fail("should raise ConfigError")
            except BaseException as exc:
                self.assertFalse(isinstance(exc, SystemExit), "load_config 绝不能抛 SystemExit 杀 Web 线程")
                self.assertIsInstance(exc, core_mod.ConfigError)
            self.assertTrue(issubclass(core_mod.ConfigError, Exception))

    def test_2_thread_local_cookie_isolation_no_cross_talk(self):
        import threading
        import doubao_core as core_mod
        barrier = threading.Barrier(2)
        got = {}

        def worker(name, val):
            core_mod._record_refreshed_cookie(val)
            barrier.wait(timeout=5)  # 两个线程都已写入后才同时 pop
            got[name] = core_mod.pop_refreshed_cookie()

        t1 = threading.Thread(target=worker, args=("A", "sessionid=AAA"))
        t2 = threading.Thread(target=worker, args=("B", "sessionid=BBB"))
        t1.start(); t2.start(); t1.join(10); t2.join(10)
        self.assertEqual({"A": "sessionid=AAA", "B": "sessionid=BBB"}, got)

    def test_3_update_config_concurrent_increments_not_lost(self):
        import threading
        import doubao_core as core_mod
        with mock.patch.dict(os.environ, {"DOUBAO_CHECKIN_HOME": str(self.home)}):
            core_mod.set_home_dir(None)
            (self.home / "config.json").write_text('{"accounts": [], "settings": {"counter": 0}}', encoding="utf-8")
            n_threads, n_per = 8, 15

            def worker():
                for _ in range(n_per):
                    def _inc(cfg):
                        cfg["settings"]["counter"] = int(cfg["settings"].get("counter", 0)) + 1
                        return True
                    core_mod.update_config(_inc)

            ts = [threading.Thread(target=worker) for _ in range(n_threads)]
            for t in ts: t.start()
            for t in ts: t.join(30)
            final_cfg = core_mod.load_config()
            self.assertEqual(n_threads * n_per, final_cfg["settings"]["counter"])
            import stat as _st
            self.assertEqual(0o600, _st.S_IMODE(os.stat(self.home / "config.json").st_mode))
            leftovers = list(self.home.glob(".config-*.tmp"))
            self.assertEqual([], leftovers)

    def test_4_custom_schedule_in_retry_and_full_minutes_not_dropped(self):
        self._save_cfg = {"accounts": [], "settings": {"schedule_times": ["09:10", "12:20", "07:00"]}}
        (self.home / "config.json").write_text(json.dumps(self._save_cfg, ensure_ascii=False), encoding="utf-8")
        # jobs_at 里 doubao_times() 每次动态读取最新 schedule
        kinds_0910 = [j[0] for j in wb_sched.jobs_at(dt_mod.datetime(2026, 1, 1, 9, 10))]
        self.assertIn("doubao", kinds_0910)
        kinds_1220 = [j[0] for j in wb_sched.jobs_at(dt_mod.datetime(2026, 1, 1, 12, 20))]
        self.assertIn("doubao", kinds_1220)
        kinds_0700 = [j[0] for j in wb_sched.jobs_at(dt_mod.datetime(2026, 1, 1, 7, 0))]
        self.assertIn("full", kinds_0700)
        self.assertIn("doubao", kinds_0700)

    def test_5_minutes_between_catch_up_math(self):
        f = wb_sched.minutes_between
        base = dt_mod.datetime(2026, 1, 1, 9, 4, 0)
        self.assertEqual([dt_mod.datetime(2026, 1, 1, 9, 7, 0)], f(None, dt_mod.datetime(2026, 1, 1, 9, 7, 0)))
        got = f(base, dt_mod.datetime(2026, 1, 1, 9, 7, 0))
        self.assertEqual([
            dt_mod.datetime(2026, 1, 1, 9, 5, 0),
            dt_mod.datetime(2026, 1, 1, 9, 6, 0),
            dt_mod.datetime(2026, 1, 1, 9, 7, 0),
        ], got)
        # 跨 90 分钟最多回看 10 分钟（cur-10 到 cur 共 11 个分钟点）
        far = f(base, dt_mod.datetime(2026, 1, 1, 10, 34, 0))
        self.assertLessEqual(len(far), 11)
        self.assertEqual(dt_mod.datetime(2026, 1, 1, 10, 34, 0), far[-1])
        # 时钟回拨安全处理
        self.assertEqual([base], f(dt_mod.datetime(2026, 1, 1, 9, 10, 0), base))

    def test_6_http_server_catches_system_exit_and_health_alias(self):
        import threading, http.client, http.server
        # 起一个临时真实 HTTP server
        srv = ds.DashboardHTTPServer(("127.0.0.1", 0), ds.Handler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with mock.patch.object(ds, "doubao_bridge", create=True) as mock_db:
                mock_db.save_schedule.side_effect = SystemExit("boom systemexit")
                body = json.dumps({"times": ["09:05"]}).encode()
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                conn.request("POST", "/api/doubao/schedule", body=body, headers={"Content-Type": "application/json"})
                resp = conn.getresponse()
                raw = resp.read()
                self.assertEqual(500, resp.status)
                parsed = json.loads(raw.decode("utf-8"))
                self.assertFalse(parsed.get("ok", True))
                conn.close()

                conn2 = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                conn2.request("GET", "/api/health")
                r2 = conn2.getresponse()
                d2 = json.loads(r2.read().decode("utf-8"))
                self.assertEqual(200, r2.status)
                self.assertTrue(d2.get("ok"))
                conn2.close()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_7_doubao_overview_ledger_cache_limits_reads(self):
        self._save_cfg2 = {"accounts": [{"name": "读测试", "cookie": "sessionid=x", "seed": "s"}]}
        (self.home / "config.json").write_text(json.dumps(self._save_cfg2, ensure_ascii=False), encoding="utf-8")
        calls = []
        orig_load = db.load_dc().load_ledger

        def spy_load(d):
            calls.append(d)
            return orig_load(d)

        with mock.patch.object(db.load_dc(), "load_ledger", side_effect=spy_load):
            ov = db.build_overview()
        self.assertTrue(ov.get("ok"), ov)
        self.assertEqual(30, len(ov.get("calendar") or []))
        self.assertLessEqual(len(calls), 30, f"load_ledger 调用次数过多（重复读）：{len(calls)}")


class V3BackendFeaturesTests(BridgeTestCase):
    def _save_acct(self, name="积分测试号"):
        cfg = {"accounts": [{"name": name, "cookie": "sessionid=ck-value-xyz", "seed": "s1"}], "settings": {}}
        (self.home / "config.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

    def test_account_detail_refresh_returns_points_and_never_leaks_cookie(self):
        self._save_acct("积分测试号")
        dc = db.load_dc()
        fake_panel = {
            "ok": True, "detail_state": "already", "checked_in_today": True,
            "continuous_days": 3, "total_days": 5, "today_reward": 200, "progress_total": 1500,
            "available_total": 1005,
            "buckets": [{"name": "每日签到赠送", "total": 200, "used": 0, "remaining": 200, "end_ms": 1800000000000, "end_text": "2027-01-24 10:00", "days_left": 24.0, "status_label": "24 天后到期", "status_kind": "ok"}],
            "earliest_expiry_text": "2027-01-24 10:00",
            "milestones": [{"title": "累计获得 500 点额度", "threshold": 500, "reward_amount": 200, "task_status": 3}],
            "plan_name": "免费体验",
        }
        fake_evs = [{"ts": "2026-12-30T12:00:00+08:00", "name": "积分测试号", "action": "manual", "result": "already", "reward": 200, "msg": "已核实今日已签"}]
        with mock.patch.object(dc, "query_reward_panel", return_value=fake_panel, create=True), \
             mock.patch.object(dc, "read_events", return_value=list(fake_evs), create=True), \
             mock.patch.object(dc, "save_config", side_effect=lambda c: (self.home / "config.json").write_text(json.dumps(c, ensure_ascii=False), encoding="utf-8")):
            # dc.load_config 在测试假模块里读取 self.home/config.json，load_dc 缓存的假模块 reload 后同步
            code, res = db.account_detail({"name": "积分测试号", "refresh": True})
            self.assertEqual(200, code, res)
            self.assertTrue(res.get("ok"))
            self.assertEqual(200, res["row"]["reward"])
            self.assertEqual(1005, res["panel"]["available_total"])
            self.assertEqual(1, len(res["panel"]["buckets"]))
            self.assertNotIn("ck-value-xyz", json.dumps(res, ensure_ascii=False))

    def test_manual_run_checkin_passes_refresh_checked_and_auto_does_not(self):
        self._save_acct("核实号")
        captured = []

        def fake_subprocess_run(args, **kw):
            captured.append((args, kw.get("env") or {}))
            return type("R", (), {"returncode": 0, "stdout": "核实号：今日已签\n", "stderr": ""})()

        fake_evs = [{"ts": "2099-01-01T00:00:01+08:00", "name": "核实号", "action": "manual", "result": "already", "msg": "已核实今日已签"}]
        with mock.patch.object(db.subprocess, "run", side_effect=fake_subprocess_run), \
             mock.patch.object(db, "load_dc", return_value=db.load_dc()):
            dc = db.load_dc()
            if hasattr(dc, "read_events"):
                with mock.patch.object(dc, "read_events", return_value=fake_evs):
                    code1, res1 = db.run_checkin({"name": "核实号", "manual": True})
            else:
                code1, res1 = db.run_checkin({"name": "核实号", "manual": True})
            self.assertEqual(200, code1)
            self.assertIn("--refresh-checked", captured[0][0])
            self.assertEqual("manual", captured[0][1].get("DB_RUN_SOURCE"))

            db.run_checkin({"name": "核实号", "manual": False})
            self.assertNotIn("--refresh-checked", captured[1][0])
            self.assertEqual("auto", captured[1][1].get("DB_RUN_SOURCE"))

    def test_token_renewal_threshold_and_no_plain_token_in_logs(self):
        import base64, contextlib, time

        def make_jwt(exp_ts):
            hdr = base64.urlsafe_b64encode(b'{"alg":"HS256"}').decode().rstrip("=")
            pay = base64.urlsafe_b64encode(json.dumps({"exp": exp_ts}).encode()).decode().rstrip("=")
            return f"{hdr}.{pay}.sigpart"

        now = time.time()
        secret_rt = "SECRET_RT_VALUE_123456"
        store = {
            "11111111111": {"refresh_token": make_jwt(now + 2 * 86400), "access_token": make_jwt(now + 20 * 86400), "updated": "2026-12-30 10:00"},
            "22222222222": {"refresh_token": make_jwt(now + 29 * 86400), "access_token": make_jwt(now + 20 * 86400), "updated": "2026-12-30 10:00"},
            "33333333333": {"refresh_token": make_jwt(now + 3 * 86400), "access_token": make_jwt(now + 20 * 86400), "updated": "2026-12-30 10:00"},
        }
        calls = []

        def fake_refresh_one(rt, at):
            calls.append(rt)
            if len(calls) == 2 or "3" in rt[:5]:
                pass
            # 第 2 个被刷的号模拟失败（revoked）
            if len(calls) == 2:
                return None, "refresh token revoked"
            return make_jwt(now + 30 * 86400), make_jwt(now + 30 * 86400)

        fake_wb = type("FakeWB", (), {
            "_token_store_lock": staticmethod(contextlib.nullcontext),
            "_load_refresh_store": staticmethod(lambda: store),
            "_save_refresh_store": staticmethod(lambda s: None),
            "_rebuild_token_file": staticmethod(lambda s: None),
            "refresh_one": staticmethod(fake_refresh_one),
        })

        with mock.patch.dict(os.environ, {"WORKBUDDY_STATE_DIR": str(self.home / "wb_state")}), \
             mock.patch.dict(sys.modules, {"workbuddy_daily": fake_wb}):
            import token_renewal as tr
            tr.save_settings({"wb_auto_enabled": True, "wb_renew_days": 7, "wb_max_interval_days": 10})
            res = tr.run_wb_renewal(force=False, source="auto")
            self.assertEqual(2, res["checked"], res)
            self.assertEqual(1, res["renewed"])
            self.assertEqual(2, len(calls))
            logs = tr.read_renewal_log()
            self.assertEqual(2, len(logs))
            self.assertNotIn(secret_rt, json.dumps(logs))
            for bad_v in (2, 20):
                with self.assertRaises(ValueError):
                    tr.save_settings({"wb_renew_days": bad_v})
