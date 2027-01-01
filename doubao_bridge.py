#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""豆包多账号签到与登录桥（供 WorkBuddy 看板 :8091 调用）。

设计原则：
1. 复用内置 `doubao_core.py`（测试隔离时加载 DOUBAO_CHECKIN_HOME 下的 doubao_checkin.py）的
   config.json、每日账本（data/ledger/<date>.json）、签到明细流水（data/events/*.jsonl），
   通过 `run` CLI 子进程执行签到；每日账本记录状态用于展示与「已签/已处理」终态跳过，
   具体写安全由 doubao_core 的只读复查 + 单写上限 + 出口双签名硬闸保证。
2. 定时签到由统一调度器 scheduler.py 触发 `--run-scheduled`，本桥不自行定时，避免双跑。
3. 懒加载豆包核心库：未安装豆包子系统或路径不可用时优雅降级（available=False），
   不影响 WorkBuddy 主看板运行，也不影响 GitHub CI 无豆包环境跑测试。
4. 安全：
   - 上游 passport Cookie / token 只保存在服务端内存会话与 0600 配置文件中，绝不返回给前端；
   - 扫码回跳 redirect_url 只允许 https 且属于 doubao.com 域（防 SSRF）；
   - 短信发送严格校验 11 位手机号 + 同手机号 60 秒服务端限发 + 同号并发在途锁；
     只发单次请求绝不自动重试；遇滑块/二次校验如实提示改用扫码登录。
5. 手机号验证码编码与豆包官方 `WebInterface`（passport SDK `r3z`）完全一致：
   UTF-8 每字节 ^5 后转十六进制字符串，配合 mix_mode=1、fixed_mix_mode=1。
"""

from __future__ import annotations

import contextlib
import hashlib
import http.cookiejar
import importlib.util
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

TZ8 = timezone(timedelta(hours=8))
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
PASSPORT_ORIGIN = "https://www.doubao.com"
PASSPORT_API_ORIGIN = "https://accounts.doubao.com"  # 官方 passport API 域；GET 不带 Origin 才签发 _hl 正式登录码
PASSPORT_JSSDK_QUERY = {
    "passport_jssdk_version": "4.4.6",
    "passport_jssdk_type": "normal",
    "is_from_ttaccountsdk": "1",
    "language": "zh",
    "account_app_language": "zh-CN",
}
QR_NEXT = "https://www.doubao.com"
QR_SESSION_TTL = 600          # 扫码会话整体最长保留秒数（二维码本身 TTL 由上游给，一般 60s）
SMS_SESSION_TTL = 600         # 短信发码会话有效期（秒）
SMS_SEND_INTERVAL = 60        # 同一手机号最小发送间隔（秒）
SMS_TYPE_DEFAULT = 24         # 官方 WebInterface.sendCode 在 registerOnly=false 时的默认 type

STATUS_LABELS = {
    "unchecked": "今日未处理",
    "ready": "今日未签",
    "read_failed": "查询失败",
    "claimed": "已领取",
    "already": "今日已签",
    "no_task": "无签到任务",
    "auth_expired": "登录失效",
    "no_activity": "领取被拒(710010702)",
    "risk_fused": "领取被拒(710010702)",
    "write_failed": "领取失败(下轮重试)",
    "write_unknown": "领取结果未知(下轮重试)",
    "detail_error": "面板异常(可重试)",
}
OK_STATES = ("claimed", "already")

MAX_BODY = 64 * 1024
DOUBAO_SLOTS_DEFAULT = ((8, 0),)
_RUN_LOCK = threading.Lock()
_STATE_LOCK = threading.RLock()
_DC_CACHE = {}

_QR_SESSIONS = {}
_QR_ACTIVE = set()
_SMS_SESSIONS = {}
_SMS_LAST_SENT = {}
_SMS_INFLIGHT = set()

JWT_RE = re.compile(r"eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{4,}")
BEARER_RE = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{8,}")
SECRET_RE = re.compile(r"(?i)((?:sessionid(?:_ss)?|sid_tt|sid_guard|passport_csrf_token|token|cookie)\s*[=:]\s*)[^\s;,\"]+")


# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------

def _now_ts() -> float:
    return time.time()


def beijing_now() -> datetime:
    return datetime.now(TZ8)


def project_root() -> Path:
    return Path(__file__).resolve().parent


def doubao_home() -> Path:
    """豆包状态目录：生产默认项目内 state/doubao（自包含、已被 .gitignore 忽略）；
    测试可通过 DOUBAO_CHECKIN_HOME 指定临时目录（其内若有 doubao_checkin.py 则优先加载用于隔离测试）。"""
    env = os.environ.get("DOUBAO_CHECKIN_HOME", "").strip()
    return Path(env) if env else (project_root() / "state" / "doubao")


def doubao_script() -> Path:
    # 显式指定 DOUBAO_CHECKIN_HOME（测试隔离）时严格使用该目录下的 doubao_checkin.py
    if os.environ.get("DOUBAO_CHECKIN_HOME", "").strip():
        return doubao_home() / "doubao_checkin.py"
    # 生产默认使用项目内置自包含模块 doubao_core.py
    return project_root() / "doubao_core.py"


def load_dc():
    """懒加载 doubao_checkin.py；找不到或加载失败返回 None（不抛异常）。"""
    script = doubao_script()
    try:
        key = str(script.resolve())
    except OSError:
        key = str(script)
    with _STATE_LOCK:
        cached = _DC_CACHE.get(key)
        if cached is not None and os.path.isfile(key):
            return cached
        if not os.path.isfile(key):
            return None
        try:
            spec = importlib.util.spec_from_file_location("_doubao_checkin_bridge", key)
            if spec is None or spec.loader is None:
                return None
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            # 内置 doubao_core.py：显式把状态目录绑定到 doubao_home()（生产即项目 state/doubao）
            if hasattr(mod, "set_home_dir"):
                try:
                    mod.set_home_dir(doubao_home())
                except Exception:
                    pass
            _DC_CACHE[key] = mod
            return mod
        except Exception:
            return None


def reset_dc_cache() -> None:
    """测试用：清空懒加载缓存。"""
    with _STATE_LOCK:
        _DC_CACHE.clear()


def xor5_hex(value) -> str:
    """官方 passport `mix_mode` 编码：UTF-8 每字节 ^5 后转小写十六进制（不补零）。"""
    out = []
    for b in str(value).encode("utf-8"):
        out.append(format(b ^ 5, "x"))
    return "".join(out)


def build_send_code_data(mobile: str, sms_type: int = SMS_TYPE_DEFAULT) -> dict:
    """官方 WebInterface.sendCode 的 encryptParams({mobile, type}, ['mobile', 'type']) + is6Digits=1。"""
    return {
        "mix_mode": 1,
        "mobile": xor5_hex(mobile),
        "type": xor5_hex(str(int(sms_type))),
        "is6Digits": 1,
        "fixed_mix_mode": 1,
    }


def build_sms_login_data(mobile: str, code: str) -> dict:
    """官方 WebInterface.smsLogin 的 encryptParams({mobile, code, login_only:false}, ['mobile','code'])。"""
    return {
        "mix_mode": 1,
        "mobile": xor5_hex(mobile),
        "code": xor5_hex(str(code).strip()),
        "login_only": "false",
        "fixed_mix_mode": 1,
    }


def valid_mobile(mobile) -> bool:
    return bool(re.fullmatch(r"1[3-9]\d{9}", str(mobile or "").strip()))


def mask_phone(phone: str) -> str:
    p = str(phone or "")
    return (p[:3] + "****" + p[-4:]) if len(p) >= 7 else p


def sanitize(text) -> str:
    s = str(text or "")
    s = JWT_RE.sub("***JWT***", s)
    s = BEARER_RE.sub(r"\1***", s)
    s = SECRET_RE.sub(r"\1***", s)
    return s


def _form_encode(data: dict) -> bytes:
    norm = {}
    for k, v in (data or {}).items():
        if v is None:
            continue
        if isinstance(v, bool):
            norm[k] = "true" if v else "false"
        else:
            norm[k] = str(v)
    return urllib.parse.urlencode(norm).encode("utf-8")


def _is_allowed_doubao_url(url: str) -> bool:
    """只允许 https 且主机为 doubao.com 或其子域名（防 SSRF）。"""
    try:
        u = urllib.parse.urlparse(str(url or ""))
    except ValueError:
        return False
    if u.scheme != "https":
        return False
    host = (u.hostname or "").lower()
    return host == "doubao.com" or host.endswith(".doubao.com")


class _DoubaoRedirectHandler(urllib.request.HTTPRedirectHandler):
    max_redirections = 8

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        if not _is_allowed_doubao_url(target):
            raise urllib.error.URLError("blocked redirect to non-doubao host")
        return super().redirect_request(req, fp, code, msg, headers, target)


def new_passport_session():
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(cj),
        _DoubaoRedirectHandler(),
    )
    return cj, opener


def _csrf_from_jar(cj) -> str:
    for c in cj:
        if c.name == "passport_csrf_token" and c.value:
            return c.value
    return ""


def _ensure_csrf(cj, opener, timeout: float = 15.0) -> str:
    csrf = _csrf_from_jar(cj)
    if csrf:
        return csrf
    try:
        req = urllib.request.Request(
            PASSPORT_API_ORIGIN + "/passport/safe/csrf_token/?aid=497858",
            headers={"User-Agent": UA, "Referer": "https://www.doubao.com/"},
        )
        with opener.open(req, timeout=timeout) as resp:
            resp.read(65536)
    except Exception:
        pass
    return _csrf_from_jar(cj)


def _warm_base_cookies(cj, opener, timeout: float = 8.0) -> None:
    """对齐官方浏览器：先访问豆包首页拿服务端下发的 ttwid 等基础 Cookie（失败不阻塞登录流程）。"""
    for c in cj:
        if c.name == "ttwid" and c.value:
            return
    try:
        req = urllib.request.Request(
            "https://www.doubao.com/",
            headers={"User-Agent": UA, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
        )
        with opener.open(req, timeout=timeout) as resp:
            resp.read(65536)
    except Exception:
        pass


def _log_qr_upstream_error(state: str, http_status: int, data: dict, sess: dict) -> None:
    """记录脱敏的上游扫码轮询错误，便于定位真实 error_code（绝不写 token / cookie 值）。"""
    try:
        log_dir = Path(__file__).resolve().parent / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / "doubao_qr_error.log"
        d = data.get("data") if isinstance(data.get("data"), dict) else {}
        desc = str(d.get("description") or "")[:120]
        desc = sanitize(desc)
        top_msg = str(data.get("message") or "")[:80]
        cookie_names = sorted({c.name for c in sess.get("cj", []) if c.name})
        line = {
            "ts": datetime.now(TZ8).strftime("%Y-%m-%d %H:%M:%S"),
            "state8": str(state)[:8],
            "http": http_status,
            "err_code": d.get("error_code"),
            "up_status": d.get("status"),
            "desc": desc,
            "top_msg": top_msg,
            "has_captcha": bool(d.get("captcha")),
            "scan_app_id": d.get("scan_app_id"),
            "err_count": int(sess.get("qr_err_count") or 0),
            "age_s": int(_now_ts() - float(sess.get("created") or _now_ts())),
            "cookies": cookie_names,
        }
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, ensure_ascii=False) + "\n")
        if os.name != "nt":
            os.chmod(log_path, 0o600)
    except Exception:
        pass


def cookies_to_header(cj) -> str:
    """把 cookiejar 中 doubao.com 域 Cookie 合并为请求头字符串；重名优先根域 .doubao.com。"""
    items = [c for c in cj if c.name and c.value and (c.domain or "").endswith("doubao.com")]
    items.sort(key=lambda c: 1 if (c.domain or "").lstrip(".") == "doubao.com" else 0)
    merged = {}
    for c in items:
        merged[c.name] = c.value
    return "; ".join(f"{k}={v}" for k, v in merged.items())


def _http_call(opener, method: str, path: str, query: dict | None = None, form: dict | None = None,
               csrf: str = "", timeout: float = 20.0) -> tuple[int, dict, str]:
    qs = dict(PASSPORT_JSSDK_QUERY)
    qs.update(query or {})
    qs.setdefault("aid", "497858")
    qs.setdefault("ts", str(int(_now_ts())))
    url = PASSPORT_API_ORIGIN + path
    if qs:
        url += "?" + urllib.parse.urlencode(qs)
    # 浏览器 GET 不发送 Origin；带 Origin 请求 accounts 域会被签发 _lq 非正式码导致手机扫码 2046
    headers = {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Referer": PASSPORT_ORIGIN + "/",
    }
    if method.upper() != "GET":
        headers["Origin"] = PASSPORT_ORIGIN
    if csrf:
        headers["x-tt-passport-csrf-token"] = csrf
    body = None
    if method.upper() != "GET":
        body = _form_encode(form or {})
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=body, method=method.upper(), headers=headers)
    raw = b""
    status = 0
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            raw = resp.read(1024 * 1024)
    except urllib.error.HTTPError as exc:
        status = exc.code
        try:
            raw = exc.read(1024 * 1024)
        except Exception:
            raw = b""
        finally:
            exc.close()
    text = raw.decode("utf-8", "replace")
    try:
        data = json.loads(text) if text.strip() else {}
    except ValueError:
        data = {}
    return status, (data if isinstance(data, dict) else {}), text


def _passport_error(data: dict, raw_text: str = "") -> str:
    d = data.get("data") if isinstance(data.get("data"), dict) else {}
    top_msg = str(data.get("message") or "").strip()
    if top_msg.lower() == "success":
        top_msg = ""
    msg = str(
        d.get("description") or d.get("msg") or data.get("description") or data.get("msg") or top_msg or ""
    ).strip()
    if not msg:
        msg = "登录接口返回异常"
        if raw_text:
            msg += "：" + sanitize(raw_text[:80])
    code = d.get("error_code")
    if code in (None, ""):
        code = data.get("error_code")
    return msg if code in (None, "") else f"{msg}（code {code}）"


def _strip_bbcode(text: str) -> str:
    s = re.sub(r"\[/\]|\[/?[a-zA-Z]+(?:=[^\]]+)?\]", "", str(text or ""))
    return s.strip()


def _extract_qr_hint(raw_copywriting) -> str:
    if not raw_copywriting:
        return "请使用官方提示的 App 扫码并确认登录"
    try:
        obj = json.loads(raw_copywriting) if isinstance(raw_copywriting, str) else raw_copywriting
        if isinstance(obj, dict):
            title = _strip_bbcode(obj.get("title"))
            desc = _strip_bbcode(obj.get("desc"))
            joined = "，".join(x for x in (title, desc) if x)
            if joined:
                return joined[:160]
    except Exception:
        pass
    return _strip_bbcode(raw_copywriting)[:160] or "请使用官方提示的 App 扫码并确认登录"


def _qr_payload_from_resp(data: dict) -> dict | None:
    d = data.get("data") if isinstance(data.get("data"), dict) else {}
    err = d.get("error_code")
    token = str(d.get("token") or "").strip()
    qr = str(d.get("qrcode") or "").strip()
    if err not in (0, None) or not token or not qr:
        return None
    exp_ts = d.get("expire_time")
    now = _now_ts()
    try:
        exp_ts = float(exp_ts)
    except (TypeError, ValueError):
        exp_ts = now + 60
    expires_in = int(max(15, min(180, exp_ts - now)))
    return {
        "token": token,
        "qr": qr,
        "hint": "请用「豆包 App」或「飞书 App」扫码并确认（不要用抖音 App 扫）",
        "expires_in": expires_in,
        "expire_at": exp_ts,
    }


# --------------------------------------------------------------------------
# 官方浏览器扫码桥（Windows 无头 Edge 跑官网原版扫码，规避纯 HTTP 会话被风控 2046）
# --------------------------------------------------------------------------

OFFICIAL_HINT_TEXT = "请用「豆包 App」或「飞书 App」扫码并确认（不要用抖音 App 扫）"


def _qr_bridge_conf() -> dict | None:
    try:
        cfgp = Path(doubao_home()) / "browser_bridge.json"
        if cfgp.is_file():
            obj = json.loads(cfgp.read_text(encoding="utf-8"))
            if isinstance(obj, dict) and obj.get("url") and obj.get("token"):
                return obj
    except Exception:
        pass
    return None


def _qr_bridge_call(path: str, payload: dict, timeout: float = 60.0) -> dict:
    conf = _qr_bridge_conf()
    if not conf:
        raise RuntimeError("未配置浏览器扫码桥")
    url = str(conf["url"]).rstrip("/") + path
    req = urllib.request.Request(
        url,
        data=json.dumps(payload or {}, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-Bridge-Token": str(conf["token"])},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read(1024 * 1024).decode("utf-8", "replace")
    return json.loads(raw)


def _qr_bridge_start(body: dict, is_refresh: bool = False):
    body = body or {}
    label = str(body.get("label") or "").strip()[:40]
    force = bool(body.get("force"))
    payload = {"label": label, "force": force}
    ep = "/qr/start"
    if is_refresh:
        st = str(body.get("state") or "").strip()
        if st:
            payload["state"] = st
        ep = "/qr/refresh"
    try:
        data = _qr_bridge_call(ep, payload, timeout=75.0)
    except Exception as exc:
        return 502, {"ok": False, "error": "连接官方扫码浏览器失败：" + sanitize(str(exc))[:100] + "，请点击「刷新二维码」重试，或改用「手机号登录」。"}
    if data.get("ok") and data.get("qr") and data.get("state"):
        return 200, {
            "ok": True, "state": data["state"], "qr": data["qr"],
            "hint": OFFICIAL_HINT_TEXT, "expires_in": int(data.get("expires_in") or 120),
        }
    return 502, {"ok": False, "error": str(data.get("error") or "浏览器扫码服务未返回二维码，请稍后重试")[:160]}


def _qr_bridge_poll(state: str):
    try:
        data = _qr_bridge_call("/qr/poll", {"state": state}, timeout=25.0)
    except Exception:
        return 200, {"ok": True, "status": "pending", "message": "扫码服务连接波动，正在重试…"}
    if not isinstance(data, dict):
        return 200, {"ok": True, "status": "pending", "message": "正在检查扫码状态…"}

    st = data.get("status")
    if st == "success":
        dc = load_dc()
        cookie = str(data.get("cookie") or "")
        if not cookie or dc is None:
            return 200, {"ok": True, "status": "success", "message": "扫码登录成功，账号已处理"}
        if not dc.cookie_looks_valid(cookie):
            return 200, {"ok": False, "status": "failed", "error": "扫码登录后 Cookie 校验未通过，请重新扫码"}
        uid = str(data.get("uid") or "").strip()
        if not uid:
            m = re.search(r"(?:^|;\s*)uid_tt=([^;]+)", cookie)
            if m:
                uid = m.group(1).strip()
        account_key = ("uid:" + uid) if uid else ""
        label = str(data.get("label") or data.get("nickname") or "").strip()[:40]
        res = _upsert_account(dc, cookie, label=label, account_key=account_key, force=bool(data.get("force")))
        if res.get("ok"):
            return 200, {"ok": True, "status": "success", "account": res.get("account"), "message": res.get("message") or "豆包账号已添加"}
        return 200, {"ok": False, "status": "failed", "error": res.get("error") or "保存账号未通过校验"}

    if st in ("pending", "scanned"):
        out = {"ok": True, "status": st, "message": data.get("message") or ("等待扫码…" if st == "pending" else "已扫码，请在手机上确认…")}
        if st == "scanned":
            out["hint"] = "已扫码，请在手机上点「确认登录」"
        if data.get("qr") and data.get("auto_refreshed"):
            out["qr"] = data["qr"]
            out["auto_refreshed"] = True
            out["expires_in"] = int(data.get("expires_in") or 60)
            out["hint"] = OFFICIAL_HINT_TEXT
        return 200, out

    if st == "expired":
        return 200, {"ok": True, "status": "expired", "message": data.get("message") or "二维码已过期，请点击「刷新二维码」"}
    if st == "risk_blocked":
        return 200, {"ok": True, "status": "risk_blocked", "message": data.get("message") or "本次扫码被官方拒绝，请刷新二维码重试或改用手机号登录"}
    return 200, {"ok": False, "status": "failed", "error": str(data.get("error") or data.get("message") or "扫码失败，请刷新二维码重试")[:160]}


def _passport_gen_qr(cj, opener) -> dict:
    csrf = _ensure_csrf(cj, opener)
    _, data, raw_text = _http_call(
        opener, "GET", "/passport/web/get_qrcode/",
        query={"next": QR_NEXT, "aid": "497858"}, csrf=csrf, timeout=20,
    )
    payload = _qr_payload_from_resp(data)
    if not payload:
        raise RuntimeError(_passport_error(data, raw_text))
    return payload


# --------------------------------------------------------------------------
# 状态与账本（只读本地，不联网）
# --------------------------------------------------------------------------

def schedule_time_strings() -> list[str]:
    """返回豆包配置的 HH:MM 时间点字符串列表（默认 08:00 单时点；显式空列表返回 [] 表示暂停）。"""
    dc = load_dc()
    settings = {}
    if dc is not None:
        try:
            settings = dc.load_config().get("settings") or {}
        except Exception:
            settings = {}
    raw_times = settings.get("schedule_times")
    out = []
    if isinstance(raw_times, list):
        for item in raw_times:
            s = str(item or "").strip()
            m = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
            if m:
                h, mi = int(m.group(1)), int(m.group(2))
                if 0 <= h <= 23 and 0 <= mi <= 59:
                    t = f"{h:02d}:{mi:02d}"
                    if t not in out:
                        out.append(t)
        if raw_times == [] or out:
            return sorted(out)
    # 默认回退到 CRON_TIMES
    cron_raw = getattr(dc, "CRON_TIMES", None) if dc is not None else None
    slots = []
    if cron_raw:
        for spec in cron_raw:
            try:
                parts = str(spec).split()
                mi, h = int(parts[0]), int(parts[1])
                if 0 <= h <= 23 and 0 <= mi <= 59:
                    t = f"{h:02d}:{mi:02d}"
                    if t not in slots:
                        slots.append(t)
            except (ValueError, IndexError, TypeError):
                continue
    return sorted(slots) if slots else ["08:00"]


def doubao_slots() -> tuple:
    """返回豆包定时签到时点 ((hour, minute), ...)，供 WorkBuddy scheduler.py 与看板共用同一数据源。"""
    out = []
    for t in schedule_time_strings():
        h, m = int(t[:2]), int(t[3:])
        out.append((h, m))
    return tuple(out)


@contextlib.contextmanager
def _run_file_lock(home=None):
    """跨进程豆包执行锁：手动（看板）与定时（wbdaily）共用，防止两个进程同时跑 doubao_checkin。"""
    lock_path = (Path(home) if home is not None else doubao_home()) / "logs" / "doubao_run.lock"
    fd = None
    acquired = False
    try:
        os.makedirs(str(lock_path.parent), exist_ok=True)
        fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
        if os.name != "nt":
            import fcntl
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except OSError:
                acquired = False
        else:
            acquired = True
        yield acquired
    finally:
        if fd is not None:
            if acquired and os.name != "nt":
                try:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            os.close(fd)


def _next_run_info(dc) -> dict:
    strings = schedule_time_strings()
    now = beijing_now()
    cands = []
    for s in strings:
        hour, minute = int(s[:2]), int(s[3:])
        t = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if t <= now:
            t += timedelta(days=1)
        cands.append(t)
    nr = min(cands) if cands else None
    return {
        "at": nr.strftime("%H:%M") if nr else "未启用",
        "date": nr.strftime("%Y-%m-%d") if nr else "",
        "slots": strings,
        "in_seconds": max(0, int((nr - now).total_seconds())) if nr else 0,
        "enabled": bool(strings),
    }


def build_summary() -> dict:
    """给 WorkBuddy 总览用的轻量只读摘要：只读本地配置与账本，绝不联网，失败也不影响主看板。"""
    dc = load_dc()
    if dc is None:
        return {"available": False, "reason": "豆包内置签到模块未加载"}
    try:
        cfg = dc.load_config()
        accounts = cfg.get("accounts") or []
        ledger = dc.load_ledger(dc.today_key())
        counts = {"total": len(accounts), "done": 0, "pending": 0, "issues": 0, "no_task": 0}
        for a in accounts:
            if a.get("enabled") is False:
                continue
            ent = (ledger.get("accounts") or {}).get(str(a.get("name") or "")) or {}
            st = str(ent.get("status") or "unchecked")
            if st in OK_STATES:
                counts["done"] += 1
            elif st == "no_task":
                counts["no_task"] += 1
            elif st in ("unchecked", "ready"):
                counts["pending"] += 1
            else:
                counts["issues"] += 1
        enabled_n = sum(1 for a in accounts if a.get("enabled") is not False)
        return {
            "available": True,
            "today": dc.today_key(),
            "counts": counts,
            "enabled_count": enabled_n,
            "schedule_times": schedule_time_strings(),
            "next_run": _next_run_info(dc),
        }
    except Exception as exc:
        return {"available": True, "error": sanitize(str(exc))[:120], "counts": {"total": 0, "done": 0, "pending": 0, "issues": 0, "no_task": 0}}


def last_at_max(ent: dict) -> str:
    return str((ent or {}).get("last_at") or "")


_PREWARM_LOCK = threading.Lock()
_PREWARM_STATE = {"last_at": 0.0, "running": False}


def _maybe_prewarm_async() -> None:
    """用户查看豆包页面时后台预热未签账号的浏览器签名环境（只读准备，绝不发写请求；测试隔离环境自动跳过）。"""
    try:
        if os.environ.get("DOUBAO_CHECKIN_HOME", "").strip():
            return
        if doubao_script().name != "doubao_core.py":
            return
        if _RUN_LOCK.locked():
            return
        now_ts = time.time()
        with _PREWARM_LOCK:
            if _PREWARM_STATE["running"] or now_ts - _PREWARM_STATE["last_at"] < 90:
                return
            _PREWARM_STATE["last_at"] = now_ts
            _PREWARM_STATE["running"] = True

        def _job():
            try:
                dc = load_dc()
                if dc is None or not hasattr(dc, "warm_sign_accounts"):
                    return
                cfg = dc.load_config()
                led = dc.load_ledger(dc.today_key())
                terms = set(getattr(dc, "TERMINAL_STATES", ()))
                cands = []
                for a in cfg.get("accounts") or []:
                    if a.get("enabled") is False:
                        continue
                    ent = (led.get("accounts") or {}).get(str(a.get("name") or "")) or {}
                    if str(ent.get("status") or "") in terms:
                        continue
                    cands.append(a)
                if cands:
                    dc.warm_sign_accounts(cands[:2], {"browser_sign_worker_enabled": True}, timeout_each=75.0)
            except Exception:
                pass
            finally:
                with _PREWARM_LOCK:
                    _PREWARM_STATE["running"] = False

        threading.Thread(target=_job, daemon=True).start()
    except Exception:
        with _PREWARM_LOCK:
            _PREWARM_STATE["running"] = False


def build_overview() -> dict:
    """豆包页完整数据：本地账本状态 + 7 天历史 + 下次排程（纯本地读）。"""
    _maybe_prewarm_async()
    dc = load_dc()
    if dc is None:
        return {"ok": False, "available": False, "error": f"豆包签到模块不可用（{doubao_home()}）"}
    try:
        cfg = dc.load_config()
        accounts = cfg.get("accounts") or []
        day = dc.today_key()
        ledger = dc.load_ledger(day)
        labels = dict(getattr(dc, "STATE_LABELS", {}))
        labels.update(STATUS_LABELS)
        rows = []
        counts = {"total": len(accounts), "done": 0, "pending": 0, "issues": 0, "no_task": 0}
        last_run = ""
        for a in accounts:
            name = str(a.get("name") or "")
            ent = (ledger.get("accounts") or {}).get(name) or {}
            st = str(ent.get("status") or "unchecked")
            enabled = a.get("enabled") is not False
            if enabled:
                if st in OK_STATES:
                    counts["done"] += 1
                elif st == "no_task":
                    counts["no_task"] += 1
                elif st in ("unchecked", "ready"):
                    counts["pending"] += 1
                else:
                    counts["issues"] += 1
            last_at = str(ent.get("last_at") or "")
            if last_at > last_run:
                last_run = last_at
            # 若最近一次只读探测已确认登录失效且账本尚未记录，界面直接标红「登录失效」
            eff_st = st
            if st in ("unchecked", "ready") and a.get("last_state") == "auth_expired":
                eff_st = "auth_expired"
            eff_label = "已停用" if not enabled else labels.get(eff_st, eff_st)
            live_panel = a.get("live_panel") or {}
            # reward 语义严格限定为「今日已实际入账的奖励」：只有今天已签/已领取的账号才回退展示面板里的今日奖励面额；
            # 未签账号的面额（today_reward）只通过 live_panel 供详情页展示「今日签到后可领」，不得在总览标成已入账。
            done_today = eff_st in OK_STATES
            # 两处进度各有时间戳：谁更新用谁（实时面板点击查询后 pane 更新；今日签到写账本后 ledger 更新），避免旧值盖新值
            _panel_fresh = str(a.get("live_panel_at") or "") > str(ent.get("last_at") or "")
            _panel_cd = live_panel.get("continuous_days")
            _panel_ta = live_panel.get("progress_total")
            _panel_av = live_panel.get("available_total")
            _panel_td = live_panel.get("total_days")
            ent_reward = ent.get("reward")
            if ent_reward is not None:
                reward_val = ent_reward
            elif done_today and live_panel.get("today_reward") is not None:
                reward_val = live_panel.get("today_reward")
            else:
                reward_val = None
            rows.append({
                "name": name,
                "status": eff_st if enabled else "disabled",
                "label": eff_label,
                "enabled": enabled,
                "terminal": bool(eff_st in set(getattr(dc, "TERMINAL_STATES", ()))),
                "attempts": ent.get("attempts", 0),
                "last_at": last_at,
                "detail": sanitize(str(ent.get("detail") or ""))[:200],
                "continuous_days": (_panel_cd if _panel_fresh and _panel_cd is not None else (ent.get("continuous_days") if ent.get("continuous_days") is not None else _panel_cd)),
                "total_amount": (_panel_ta if _panel_fresh and _panel_ta is not None else (ent.get("total_amount") if ent.get("total_amount") is not None else _panel_ta)),
                "reward": reward_val,
                "available_total": (_panel_av if _panel_fresh and _panel_av is not None else (ent.get("available_total") if ent.get("available_total") is not None else _panel_av)),
                "total_days": (_panel_td if _panel_fresh and _panel_td is not None else (ent.get("total_days") if ent.get("total_days") is not None else _panel_td)),
                "live_panel_at": a.get("live_panel_at") or "",
                "added_at": a.get("added_at") or "",
                "cookie_updated_at": a.get("cookie_updated_at") or a.get("updated_at") or a.get("added_at") or "",
                "last_verified_at": a.get("last_verified_at") or "",
                "last_state": str(a.get("last_state") or ""),
                "last_beat_at": a.get("last_beat_at") or "",
                "last_beat_ok": a.get("last_beat_ok"),
                "last_beat_ok_at": a.get("last_beat_ok_at") or "",
                "last_beat_msg": a.get("last_beat_msg") or "",
                "beat_fail_streak": a.get("beat_fail_streak") or 0,
            })
        ledger_cache = {day: ledger}

        def _cached_ledger(d_key):
            if d_key not in ledger_cache:
                ledger_cache[d_key] = dc.load_ledger(d_key) or {}
            return ledger_cache[d_key]

        history = []
        ldir = Path(dc.data_dir()) / "ledger"
        if ldir.is_dir():
            files = sorted(ldir.glob("*.json"))[-7:]
            for f in files:
                try:
                    led = _cached_ledger(f.stem)
                except Exception:
                    continue
                accs = led.get("accounts") if isinstance(led.get("accounts"), dict) else {}
                states = [v.get("status") for v in accs.values() if isinstance(v, dict)]
                history.append({
                    "date": f.stem,
                    "done": sum(1 for s in states if s in OK_STATES),
                    "issues": sum(1 for s in states if s not in OK_STATES + ("no_task",)),
                    "no_task": sum(1 for s in states if s == "no_task"),
                    "summary": "；".join(
                        f"{k}:{labels.get(v.get('status'), v.get('status'))}"
                        for k, v in accs.items() if isinstance(v, dict)
                    )[:200],
                })
        # 近 30 天日历与趋势聚合（纯本地账本，按当前账号备注名对齐）
        # items/totals 覆盖全部账号（含已停用，保证停用账号详情页的历史日历/趋势不丢）；done/total 统计仍只算启用账号
        today_dt = beijing_now().date()
        all_names = [r["name"] for r in rows]
        enabled_names = [r["name"] for r in rows if r["enabled"]]
        enabled_set = set(enabled_names)
        cal = []
        for offset in range(29, -1, -1):
            d_obj = today_dt - timedelta(days=offset)
            d_key = d_obj.strftime("%Y-%m-%d")
            led = _cached_ledger(d_key)
            accs = led.get("accounts") or {}
            items = {}
            done_c = 0
            for nm in all_names:
                ent = accs.get(nm) or {}
                st_v = str(ent.get("status") or "")
                items[nm] = st_v or "none"
                if nm in enabled_set and st_v in OK_STATES:
                    done_c += 1
            cal.append({
                "date": d_key,
                "done": done_c,
                "total": len(enabled_names),
                "items": items,
            })
        trend = []
        for row_c in cal[-14:]:
            totals = {}
            led = _cached_ledger(row_c["date"])
            for nm in all_names:
                ent = (led.get("accounts") or {}).get(nm) or {}
                if ent.get("total_amount") is not None:
                    totals[nm] = ent.get("total_amount")
            trend.append({"date": row_c["date"][5:], "full_date": row_c["date"], "done": row_c["done"], "totals": totals})

        return {
            "ok": True,
            "available": True,
            "now": beijing_now().isoformat(timespec="seconds"),
            "today": day,
            "accounts": rows,
            "counts": counts,
            "last_run": last_run,
            "next_run": _next_run_info(dc),
            "schedule_times": schedule_time_strings(),
            "calendar": cal,
            "trend": trend,
            "history": history,
        }
    except Exception as exc:
        return {"ok": False, "available": True, "error": sanitize(str(exc))[:160]}


# --------------------------------------------------------------------------
# 账号入库（加文件锁 + 只读校验 + account_key 去重 + seed 保持 + name 唯一）
# --------------------------------------------------------------------------

@contextlib.contextmanager
def _config_file_lock(home: Path):
    lock_path = home / "config.json.lock"
    fd = None
    try:
        os.makedirs(home, exist_ok=True)
        fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
        if os.name != "nt":
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        if fd is not None:
            if os.name != "nt":
                try:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            os.close(fd)


def _account_info_nickname(opener) -> str:
    """尽力查询豆包昵称（失败静默返回空串，绝不阻断登录）。"""
    try:
        req = urllib.request.Request(
            PASSPORT_ORIGIN + "/passport/account/info/v2/?aid=497858",
            headers={"User-Agent": UA, "Referer": PASSPORT_ORIGIN + "/chat/", "Accept": "application/json"},
        )
        with opener.open(req, timeout=8) as resp:
            body = json.loads(resp.read(262144).decode("utf-8", "replace") or "{}")
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        for k in ("nickname", "name", "screen_name", "username"):
            v = str(data.get(k) or "").strip()
            if v:
                return v[:30]
    except Exception:
        pass
    return ""


def _uid_from_cookie_jar(cj) -> str:
    for key in ("uid_tt", "uid_tt_ss", "passport_auth_user_id"):
        for c in cj:
            if c.name == key and c.value:
                return str(c.value)
    return ""


def _upsert_account(dc, cookie: str, label: str = "", account_key: str = "", force: bool = False,
                    phone_plain: str = "", explicit_name: bool = False) -> dict:
    cookie = dc.normalize_cookie(cookie)
    if not dc.cookie_looks_valid(cookie):
        return {"ok": False, "error": "未获取到有效的豆包会话 Cookie（缺少 sessionid/sid_tt），请重新登录"}

    cfg = dc.load_config()
    accounts = cfg.setdefault("accounts", [])
    existing = None
    if explicit_name and label:
        existing = next((a for a in accounts if a.get("name") == label), None)
    if existing is None and account_key:
        existing = next((a for a in accounts if account_key and a.get("account_key") == account_key), None)

    seed = existing.get("seed") if existing and existing.get("seed") else secrets.token_hex(8)
    timeout = float((cfg.get("settings") or {}).get("timeout_seconds", getattr(dc, "TIMEOUT_DEFAULT", 20)))
    try:
        d = dc.query_detail(cookie, seed, timeout)
    except dc.ApiError as exc:
        d = {"state": "skip"}
        verify_note = f"（暂时无法联网校验：{sanitize(str(exc))[:60]}，已先保存）"
    except Exception as exc:
        d = {"state": "skip"}
        verify_note = f"（校验异常已先保存：{sanitize(str(exc))[:50]}）"
    else:
        verify_note = ""
        st = d.get("state")
        if st == "auth_expired":
            return {"ok": False, "error": "登录态校验失败（710012001 Cookie 无效或已过期），请重新用手机号登录或 Cookie 导入更新"}
        if st == "no_task" and not force:
            return {
                "ok": False,
                "error": "该账号任务面板里没有「天天领额度」每日签到任务（豆包工作版/企业号无此玩法）。确认仍要添加可勾选「无签到任务也保存」。",
            }

    ts = beijing_now().isoformat(timespec="seconds")
    base_name = str(label or "").strip()[:40]
    base_name = base_name.lstrip("-").strip()
    if not base_name:
        if phone_plain:
            base_name = mask_phone(phone_plain)
        else:
            base_name = f"豆包号-{account_key[-6:]}" if account_key else f"豆包账号-{secrets.token_hex(2)}"

    if existing is not None and not (explicit_name and label):
        # 非显式改名重登时保持原 name 不变，保证历史账本 key 连续
        final_name = str(existing.get("name") or base_name)
    else:
        taken = {str(a.get("name")) for a in accounts if a is not existing}
        final_name = base_name
        n = 2
        while final_name in taken:
            suffix = f"-{n}"
            final_name = base_name[: max(1, 40 - len(suffix))] + suffix
            n += 1

    with _config_file_lock(Path(dc.home_dir())):
        # 锁内重读，防并发登录覆盖彼此新增账号
        cfg = dc.load_config()
        accounts = cfg.setdefault("accounts", [])
        target = None
        for a in accounts:
            if existing is not None and a is existing:
                target = a
                break
            if existing is not None and existing.get("name") and a.get("name") == existing.get("name"):
                target = a
                break
            if account_key and a.get("account_key") == account_key:
                target = a
                break
        # 若并发间已有同名但不同 account_key，重算唯一 name
        if target is None:
            taken = {str(a.get("name")) for a in accounts}
            if final_name in taken:
                base = final_name
                n = 2
                while final_name in taken:
                    suffix = f"-{n}"
                    final_name = base[: max(1, 40 - len(suffix))] + suffix
                    n += 1
            item = {"name": final_name, "cookie": cookie, "seed": seed, "added_at": ts,
                    "enabled": True, "cookie_updated_at": ts}
            if account_key:
                item["account_key"] = account_key
            accounts.append(item)
            is_update = False
        else:
            target["cookie"] = cookie
            target["seed"] = target.get("seed") or seed
            target["updated_at"] = ts
            target["cookie_updated_at"] = ts
            if account_key:
                target["account_key"] = account_key
            if (explicit_name and label) or not (existing or {}).get("name"):
                target["name"] = final_name
            else:
                final_name = target["name"]
            is_update = True
        # 记录本次校验活性状态（清除旧的登录失效标记）
        try:
            if isinstance(d, dict) and d.get("state") and d.get("state") != "skip":
                target_state_name = final_name
                for item_a in accounts:
                    if item_a.get("name") == target_state_name:
                        item_a["last_state"] = d.get("state")
                        item_a["last_verified_at"] = ts
        except Exception:
            pass
        dc.save_config(cfg)
        total = len(accounts)

    verb = "已更新账号" if is_update else "已添加账号"
    return {
        "ok": True,
        "status": "success",
        "account": final_name,
        "updated": is_update,
        "total": total,
        "message": f"{verb}「{final_name}」{verify_note}，当前共 {total} 个豆包账号",
    }


def _tail_sanitize(text: str, limit: int = 80) -> str:
    lines = str(text or "").strip().splitlines()[-limit:]
    return "\n".join(sanitize(l)[:400] for l in lines)


# --------------------------------------------------------------------------
# 扫码登录（会话只存服务端内存）
# --------------------------------------------------------------------------

def _prune_sessions() -> None:
    now = _now_ts()
    for k in [k for k, v in _QR_SESSIONS.items() if now - v.get("created", 0) > QR_SESSION_TTL]:
        _QR_SESSIONS.pop(k, None)
    for k in [k for k, v in _SMS_SESSIONS.items() if now - v.get("created", 0) > SMS_SESSION_TTL]:
        _SMS_SESSIONS.pop(k, None)
    for k in [k for k, v in _SMS_LAST_SENT.items() if now - v > 3600]:
        _SMS_LAST_SENT.pop(k, None)


def _new_qr_context() -> tuple:
    """创建全新的干净 passport 会话（新 CookieJar + 新 opener + 基础 Cookie + 新二维码）。"""
    cj, opener = new_passport_session()
    _warm_base_cookies(cj, opener)
    _ensure_csrf(cj, opener)
    payload = _passport_gen_qr(cj, opener)
    return cj, opener, payload


def qr_start(body: dict) -> tuple[int, dict]:
    if _qr_bridge_conf() is not None:
        return _qr_bridge_start(body, is_refresh=False)
    dc = load_dc()
    if dc is None:
        return 503, {"ok": False, "error": f"豆包子系统未安装或未找到（{doubao_home()}）"}
    label = str((body or {}).get("label") or "").strip()[:40]
    force = bool((body or {}).get("force"))
    try:
        cj, opener, payload = _new_qr_context()
        state = secrets.token_hex(16)
        with _STATE_LOCK:
            _prune_sessions()
            _QR_SESSIONS[state] = {
                "created": _now_ts(), "cj": cj, "opener": opener,
                "token": payload["token"], "next": QR_NEXT,
                "qr": payload["qr"], "hint": payload["hint"],
                "expires_in": payload["expires_in"], "expire_at": payload["expire_at"],
                "label": label, "force": force, "status": "pending", "done": False, "result": None,
                "qr_err_count": 0,
            }
        return 200, {
            "ok": True, "state": state, "qr": payload["qr"], "hint": payload["hint"],
            "expires_in": payload["expires_in"],
        }
    except Exception as exc:
        return 502, {"ok": False, "error": "获取豆包登录二维码失败：" + sanitize(str(exc))[:120]}


def qr_refresh(body: dict) -> tuple[int, dict]:
    if _qr_bridge_conf() is not None:
        return _qr_bridge_start(body, is_refresh=True)
    state = str((body or {}).get("state") or "").strip()
    with _STATE_LOCK:
        sess = _QR_SESSIONS.get(state)
    if not sess:
        return 404, {"ok": False, "error": "扫码会话不存在或已过期，请重新获取二维码"}
    try:
        # 不复用旧 CookieJar：旧会话若已被上游风控标记，换新 token 也会持续报错
        cj, opener, payload = _new_qr_context()
        with _STATE_LOCK:
            sess.update({
                "created": _now_ts(), "cj": cj, "opener": opener,
                "token": payload["token"], "qr": payload["qr"], "hint": payload["hint"],
                "expires_in": payload["expires_in"], "expire_at": payload["expire_at"],
                "status": "pending", "done": False, "result": None, "qr_err_count": 0,
            })
        return 200, {
            "ok": True, "state": state, "qr": payload["qr"], "hint": payload["hint"],
            "expires_in": payload["expires_in"],
        }
    except Exception as exc:
        return 502, {"ok": False, "error": "刷新二维码失败：" + sanitize(str(exc))[:120]}


def qr_poll(body: dict) -> tuple[int, dict]:
    dc = load_dc()
    if dc is None:
        return 503, {"ok": False, "error": "豆包签到模块未加载"}
    state = str((body or {}).get("state") or "").strip()
    if _qr_bridge_conf() is not None:
        return _qr_bridge_poll(state)
    with _STATE_LOCK:
        sess = _QR_SESSIONS.get(state)
        if not sess:
            return 404, {"ok": False, "error": "扫码会话不存在或已失效，请重新获取二维码"}
        if _now_ts() - sess.get("created", 0) > QR_SESSION_TTL:
            _QR_SESSIONS.pop(state, None)
            return 400, {"ok": False, "status": "expired", "error": "扫码会话已超时，请重新获取二维码"}
        if sess.get("done") and sess.get("result"):
            return sess["result"]
        if state in _QR_ACTIVE:
            st = sess.get("status") or "pending"
            msg_map = {"pending": "等待扫码…", "scanned": "已扫码，请在手机上确认登录…"}
            return 200, {"ok": True, "status": st, "message": msg_map.get(st, "正在处理…")}
        _QR_ACTIVE.add(state)

    try:
        csrf = _csrf_from_jar(sess["cj"])
        http_status, data, raw_text = _http_call(
            sess["opener"], "GET", "/passport/web/check_qrconnect/",
            query={"next": sess.get("next") or QR_NEXT, "token": sess["token"], "aid": "497858"},
            csrf=csrf, timeout=20,
        )
        d = data.get("data") if isinstance(data.get("data"), dict) else {}
        err_code = d.get("error_code")
        if err_code is None:
            err_code = data.get("error_code")
        st = str(d.get("status") or "").strip()

        if st == "new" and err_code in (0, None):
            with _STATE_LOCK:
                sess["status"] = "pending"
                sess["qr_err_count"] = 0
            return 200, {"ok": True, "status": "pending", "message": "等待扫码…"}
        if st == "scanned" and err_code in (0, None):
            with _STATE_LOCK:
                sess["status"] = "scanned"
                sess["qr_err_count"] = 0
            return 200, {"ok": True, "status": "scanned", "message": "已扫码，请在手机上确认登录…"}
        if st in ("expired", "refused") and err_code in (0, None):
            with _STATE_LOCK:
                sess["status"] = st
                sess["qr_err_count"] = 0
            return 200, {"ok": True, "status": st, "message": "二维码已过期或已取消，请点击「刷新二维码」"}
        if st != "confirmed":
            if err_code not in (0, None):
                # 上游业务错误（如扫码后风控「服务繁忙」）：不再吞成正常 pending 死循环。
                # 首次先短提示并复查一次；连续非零则用全新干净会话自动换码，避免旧 CookieJar 被污染后无法恢复。
                with _STATE_LOCK:
                    cnt = int(sess.get("qr_err_count") or 0) + 1
                    sess["qr_err_count"] = cnt
                    sess["status"] = "pending"
                _log_qr_upstream_error(state, http_status, data, sess)
                desc_txt = str(d.get("description") or "")
                if err_code == 2046 or "为保证账号安全，暂不支持此操作" in desc_txt:
                    if cnt >= 2:
                        with _STATE_LOCK:
                            sess["status"] = "risk_blocked"
                        return 200, {
                            "ok": True, "status": "risk_blocked",
                            "message": "本次扫码被拒（2046）：请确认是用「豆包 App」或「飞书 App」内扫一扫扫的（不要用抖音 App、微信或手机相机扫）。请点下方「刷新二维码」换新码后用豆包 App 重扫。",
                        }
                    return 200, {"ok": True, "status": "pending", "message": "扫码遇到官方安全校验，正在复查…"}
                if cnt < 2:
                    return 200, {"ok": True, "status": "pending", "message": "正在确认扫码状态…"}
                try:
                    cj, opener, payload = _new_qr_context()
                except Exception:
                    return 200, {
                        "ok": False, "status": "failed",
                        "error": "豆包登录服务暂时繁忙，请点击「刷新二维码」重试，或改用「手机号登录」",
                    }
                with _STATE_LOCK:
                    sess.update({
                        "created": _now_ts(), "cj": cj, "opener": opener,
                        "token": payload["token"], "qr": payload["qr"], "hint": payload["hint"],
                        "expires_in": payload["expires_in"], "expire_at": payload["expire_at"],
                        "status": "pending", "done": False, "result": None, "qr_err_count": 0,
                    })
                return 200, {
                    "ok": True, "status": "pending", "auto_refreshed": True,
                    "qr": payload["qr"], "hint": payload["hint"], "expires_in": payload["expires_in"],
                    "message": "二维码已自动更新，请用「豆包 App」或「飞书 App」扫码确认",
                }
            with _STATE_LOCK:
                sess["qr_err_count"] = 0
            return 200, {"ok": True, "status": "pending", "message": "等待扫码…"}

        # confirmed：跟随官方回跳地址收集会话 Cookie
        redirect_url = str(d.get("redirect_url") or "").strip()
        if redirect_url:
            redirect_url = urllib.parse.urljoin(PASSPORT_API_ORIGIN + "/", redirect_url)
        else:
            redirect_url = sess.get("next") or QR_NEXT
        if not _is_allowed_doubao_url(redirect_url):
            code, res = 200, {"ok": False, "status": "failed", "error": "官方回跳地址域名校验未通过，已安全拦截，请重试"}
            with _STATE_LOCK:
                sess["done"] = True
                sess["token"] = ""
                sess["result"] = (code, res)
            return code, res

        req = urllib.request.Request(
            redirect_url,
            headers={"User-Agent": UA, "Referer": PASSPORT_ORIGIN + "/login"},
        )
        with sess["opener"].open(req, timeout=20) as resp:
            resp.read(16384)

        cookie = cookies_to_header(sess["cj"])
        if not dc.cookie_looks_valid(cookie):
            code, res = 200, {
                "ok": False, "status": "failed",
                "error": "扫码回跳后未收到 sessionid 会话 Cookie（可能回跳未完成授权），请重试扫码或使用 Cookie 导入",
            }
            with _STATE_LOCK:
                sess["done"] = True
                sess["token"] = ""
                sess["result"] = (code, res)
            return code, res

        nickname = _account_info_nickname(sess["opener"])
        label = sess.get("label") or nickname
        account_key = ""
        uid = _uid_from_cookie_jar(sess["cj"])
        if uid:
            account_key = "uid:" + uid
        res = _upsert_account(dc, cookie, label=label, account_key=account_key, force=bool(sess.get("force")))
        if not res.get("ok"):
            code, out = 200, {"ok": False, "status": "failed", "error": res.get("error") or "保存账号未通过校验"}
        else:
            code, out = 200, {"ok": True, "status": "success", "account": res.get("account"), "message": res.get("message")}
        with _STATE_LOCK:
            sess["done"] = True
            sess["token"] = ""
            sess["result"] = (code, out)
        return code, out
    except Exception as exc:
        # 网络抖动不中断扫码：返回 pending 让前端继续下一轮（TTL 兜底）
        return 200, {"ok": True, "status": sess.get("status") or "pending",
                     "message": "网络波动，继续检测扫码状态…", "detail": sanitize(str(exc))[:80]}
    finally:
        with _STATE_LOCK:
            _QR_ACTIVE.discard(state)


# --------------------------------------------------------------------------
# 手机号验证码登录
# --------------------------------------------------------------------------

def sms_send(body: dict) -> tuple[int, dict]:
    dc = load_dc()
    if dc is None:
        return 503, {"ok": False, "error": "豆包签到模块未加载"}
    body = body or {}
    mobile = str(body.get("mobile") or "").strip()
    if not valid_mobile(mobile):
        return 400, {"ok": False, "error": "请输入正确的 11 位大陆手机号"}

    sms_type = os.environ.get("DOUBAO_SMS_TYPE", str(SMS_TYPE_DEFAULT))
    try:
        sms_type_int = int(sms_type)
    except (TypeError, ValueError):
        sms_type_int = SMS_TYPE_DEFAULT
    if not (1 <= sms_type_int <= 999):
        sms_type_int = SMS_TYPE_DEFAULT

    label = str(body.get("label") or "").strip()[:40]
    force = bool(body.get("force"))
    phone_key = hashlib.sha256(("doubao-sms:" + mobile).encode("utf-8")).hexdigest()[:16]

    now = _now_ts()
    with _STATE_LOCK:
        _prune_sessions()
        if phone_key in _SMS_INFLIGHT:
            return 429, {"ok": False, "error": "该手机号正在发送验证码，请稍候"}
        last = _SMS_LAST_SENT.get(phone_key, 0)
        elapsed = now - last
        if elapsed < SMS_SEND_INTERVAL:
            remain = int(SMS_SEND_INTERVAL - elapsed + 0.999)
            return 429, {"ok": False, "retry_after": remain,
                         "error": f"发送太频繁，请 {remain} 秒后再获取（同一手机号 60 秒内限发一次）"}
        _SMS_INFLIGHT.add(phone_key)

    try:
        # 发码与后续验码统一在同一个常驻浏览器会话内完成（同域 CookieJar + 设备指纹 + bdms 签名），单次请求绝不自动重试
        br = _worker_sms_send(mobile, build_send_code_data(mobile, sms_type_int))
        if not isinstance(br, dict):
            return 200, {"ok": False, "error": "发送验证码请求返回异常，未重试；请稍后重试或改用 Cookie 导入", "use_qr_hint": True}
        if br.get("error") and not br.get("data"):
            return 200, {"ok": False, "error": "发送验证码失败：" + sanitize(str(br.get("error")))[:120] + "（未重试，请稍候再试或改用 Cookie 导入）", "use_qr_hint": True}
        data = br.get("data") if isinstance(br.get("data"), dict) else {}
        raw_text = json.dumps(data, ensure_ascii=False)
        d = data.get("data") if isinstance(data.get("data"), dict) else {}
        err_code = d.get("error_code")
        msg_top = str(data.get("message") or "")
        success = (msg_top == "success") or (err_code == 0 and msg_top != "error")

        if not success:
            desc = _passport_error(data, raw_text)
            has_captcha = bool(d.get("captcha"))
            tip = "（触发了官方滑块/安全验证，请改用上方「Cookie 导入」，1 分钟即可完成）" if has_captcha else "（未发送成功，可稍后重试或改用上方「Cookie 导入」）"
            return 200, {"ok": False, "error": desc + tip, "error_code": err_code, "use_qr_hint": True}

        sid = secrets.token_hex(16)
        with _STATE_LOCK:
            _SMS_LAST_SENT[phone_key] = _now_ts()
            _SMS_SESSIONS[sid] = {
                "created": _now_ts(), "mobile": mobile, "label": label, "force": force,
                "via_worker": True,
            }
        return 200, {"ok": True, "session_id": sid, "retry_after": SMS_SEND_INTERVAL, "message": "验证码已发送，请注意查收短信"}
    except Exception as exc:
        return 502, {"ok": False, "error": "发送验证码请求异常：" + sanitize(str(exc))[:100] + "（未重试，请稍候再试或改用 Cookie 导入）"}
    finally:
        with _STATE_LOCK:
            _SMS_INFLIGHT.discard(phone_key)


# --------------------------------------------------------------------------
# 常驻 SMS 登录浏览器工作进程管理（按需启动、单进程内发码+验码同源同 CookieJar、闲置自动退出、父进程退出自动清理）
# --------------------------------------------------------------------------

_SMS_WORKER = {"proc": None, "q": None, "ready": False, "dry": False, "err": None}
_SMS_WORKER_PROC_LOCK = threading.RLock()
_SMS_CALL_LOCK = threading.Lock()
_SMS_WARMING = False


def _reset_sms_worker() -> None:
    with _SMS_WORKER_PROC_LOCK:
        proc = _SMS_WORKER.get("proc")
        _SMS_WORKER["proc"] = None
        _SMS_WORKER["q"] = None
        _SMS_WORKER["ready"] = False
        _SMS_WORKER["dry"] = False
        if proc is not None:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.stdin and proc.stdin.close()
            except Exception:
                pass
    # 兜底回收本工作进程专属前缀（db-smswork-）的残留浏览器进程与临时目录，绝不动其他进程
    try:
        for n in os.listdir("/proc"):
            if not n.isdigit():
                continue
            try:
                with open(f"/proc/{n}/cmdline", "rb") as _fh:
                    cmd = _fh.read().replace(b"\x00", b" ").decode("utf-8", "ignore")
                if "db-smswork-" in cmd and int(n) != os.getpid() and "python" not in cmd[:40]:
                    os.kill(int(n), 9)
            except Exception:
                pass
    except Exception:
        pass
    proot_tmp = "/data/data/com.termux/files/usr/var/lib/proot-distro/containers/ubuntu/rootfs/tmp"
    try:
        if os.path.isdir(proot_tmp):
            for name in os.listdir(proot_tmp):
                if name.startswith("db-smswork-"):
                    shutil.rmtree(os.path.join(proot_tmp, name), ignore_errors=True)
    except Exception:
        pass


def _start_sms_worker_locked(dry: bool = False):
    proc = _SMS_WORKER.get("proc")
    if proc is not None and proc.poll() is None and _SMS_WORKER.get("q") is not None:
        if bool(_SMS_WORKER.get("dry")) == bool(dry):
            return proc
        # 演练与真实会话绝不共用同一个浏览器进程，避免状态交叉
        _reset_sms_worker()
    _reset_sms_worker()
    script = Path(__file__).resolve().parent / "doubao_sms_worker.mjs"
    if not script.is_file():
        raise RuntimeError(f"短信登录工作进程脚本不存在：{script}")
    proot_distro = "/data/data/com.termux/files/usr/bin/proot-distro"
    if not os.path.isfile(proot_distro):
        raise RuntimeError("未找到 proot-distro，短信浏览器登录仅支持 vivo 环境")
    import queue as _queue
    from collections import deque as _deque
    q = _queue.Queue()
    err_q = _deque(maxlen=60)
    proc = subprocess.Popen(
        [proot_distro, "login", "ubuntu", "--", "/usr/local/bin/node", str(script)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", bufsize=1,
    )

    def _reader(out_pipe, out_q):
        try:
            for line in out_pipe:
                out_q.put(line)
        except Exception:
            pass
        finally:
            out_q.put(None)

    def _err_reader(err_pipe, buf):
        try:
            for line in err_pipe:
                s = line.strip()
                if s:
                    buf.append(s[:200])
        except Exception:
            pass

    t = threading.Thread(target=_reader, args=(proc.stdout, q), daemon=True)
    t.start()
    threading.Thread(target=_err_reader, args=(proc.stderr, err_q), daemon=True).start()
    try:
        greet = q.get(timeout=10)
        if greet is None or not str(greet).strip().startswith("SMS_WORKER_RESP:"):
            raise RuntimeError("短信浏览器工作进程握手异常")
        greet_obj = json.loads(str(greet).strip()[len("SMS_WORKER_RESP:"):])
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
        raise
    _SMS_WORKER["proc"] = proc
    _SMS_WORKER["q"] = q
    _SMS_WORKER["err"] = err_q
    _SMS_WORKER["ready"] = False
    _SMS_WORKER["dry"] = bool(isinstance(greet_obj, dict) and greet_obj.get("dry"))
    return proc


def _sms_worker_call(cmd: dict, timeout: float = 70.0, force_restart: bool = False, dry: bool = False) -> dict:
    with _SMS_CALL_LOCK:
        try:
            if force_restart:
                _reset_sms_worker()
            with _SMS_WORKER_PROC_LOCK:
                proc = _start_sms_worker_locked(dry=dry)
            payload = dict(cmd)
            if dry:
                payload["dry"] = True
            line = json.dumps(payload, ensure_ascii=False) + "\n"
            proc.stdin.write(line)
            proc.stdin.flush()

            deadline = time.time() + timeout
            q = _SMS_WORKER["q"]
            while True:
                rem = deadline - time.time()
                if rem <= 0:
                    raise TimeoutError("worker response timeout")
                try:
                    msg = q.get(timeout=rem)
                except Exception as exc:
                    raise TimeoutError("worker response timeout") from exc
                if msg is None:
                    raise RuntimeError("短信浏览器工作进程已退出")
                s = msg.strip()
                if s.startswith("SMS_WORKER_RESP:"):
                    obj = json.loads(s[len("SMS_WORKER_RESP:"):])
                    if isinstance(obj, dict):
                        if "dry" in obj:
                            _SMS_WORKER["dry"] = bool(obj.get("dry"))
                        if dry and not obj.get("dry"):
                            raise RuntimeError("worker DRY 模式未生效，已终止以防误发真实请求")
                        return obj
        except Exception:
            _reset_sms_worker()
            raise


def _form_dict_to_string(form_dict: dict) -> str:
    norm = {}
    for k, v in (form_dict or {}).items():
        if v is None:
            continue
        norm[k] = ("true" if v else "false") if isinstance(v, bool) else str(v)
    return urllib.parse.urlencode(norm)


def _worker_sms_send(mobile: str, form_dict: dict, dry: bool = False) -> dict:
    return _sms_worker_call(
        {"cmd": "send", "mobile": mobile, "form_string": _form_dict_to_string(form_dict)},
        timeout=75.0, dry=dry,
    )


def _worker_sms_login(form_dict: dict, dry: bool = False) -> dict:
    return _sms_worker_call(
        {"cmd": "login", "form_string": _form_dict_to_string(form_dict)},
        timeout=75.0, dry=dry,
    )


def _warm_worker_async() -> None:
    global _SMS_WARMING
    try:
        r = _sms_worker_call({"cmd": "ensure_ready"}, timeout=70.0)
        if r.get("ok") or r.get("ready"):
            with _SMS_WORKER_PROC_LOCK:
                _SMS_WORKER["ready"] = True
    except Exception:
        pass
    finally:
        with _STATE_LOCK:
            _SMS_WARMING = False


def sms_warm(body: dict) -> tuple[int, dict]:
    """手机号登录 Tab 打开时后台异步预热浏览器工作进程（立即返回，绝不发送短信）。"""
    global _SMS_WARMING
    with _STATE_LOCK:
        already = bool(_SMS_WORKER.get("proc") is not None and _SMS_WORKER.get("ready"))
        if not already and not _SMS_WARMING:
            _SMS_WARMING = True
            threading.Thread(target=_warm_worker_async, daemon=True).start()
    return 200, {"ok": True, "warming": not already, "already_warm": already, "message": "后台预热浏览器登录环境中"}


def sms_verify(body: dict) -> tuple[int, dict]:
    dc = load_dc()
    if dc is None:
        return 503, {"ok": False, "error": "豆包签到模块未加载"}
    body = body or {}
    sid = str(body.get("session_id") or "").strip()
    code = str(body.get("code") or "").strip()
    if not re.fullmatch(r"\d{4,8}", code):
        return 400, {"ok": False, "error": "请输入短信中的数字验证码（4–8 位数字）"}

    inflight_key = "sms-verify:" + sid
    with _STATE_LOCK:
        sess = _SMS_SESSIONS.get(sid)
        if not sess:
            return 400, {"ok": False, "error": "验证码会话不存在或已过期，请重新点击「获取验证码」"}
        if _now_ts() - sess.get("created", 0) > SMS_SESSION_TTL:
            _SMS_SESSIONS.pop(sid, None)
            return 400, {"ok": False, "error": "验证码已过期（超过 10 分钟），请重新获取验证码"}
        if inflight_key in _SMS_INFLIGHT:
            return 429, {"ok": False, "error": "正在登录验证中，请稍候"}
        _SMS_INFLIGHT.add(inflight_key)

    try:
        mobile = sess["mobile"]
        br = _worker_sms_login(build_sms_login_data(mobile, code))
        if not isinstance(br, dict):
            return 200, {"ok": False, "status": "failed", "error": "登录验证请求返回异常，请稍后重试或改用 Cookie 导入"}
        data = br.get("data") if isinstance(br.get("data"), dict) else {}
        raw_text = json.dumps(data, ensure_ascii=False)
        cookie = str(br.get("cookie_header") or "")
        has_session = dc.cookie_looks_valid(cookie)
        d = data.get("data") if isinstance(data.get("data"), dict) else {}
        msg_top = str(data.get("message") or "")

        if not has_session:
            desc = _passport_error(data, raw_text)
            if d.get("profile_key") or d.get("verify_ticket"):
                desc += "（官方要求二次安全验证，请改用「Cookie 导入」，不受此限制）"
            return 200, {"ok": False, "status": "failed", "error": desc}

        # 登录成功：只读校验 + 入库（account_key 用手机号哈希去重，不落明文手机号）
        phone_hash = hashlib.sha256(("doubao-phone:" + mobile).encode("utf-8")).hexdigest()[:12]
        res = _upsert_account(
            dc, cookie, label=sess.get("label") or "",
            account_key="phone:" + phone_hash, force=bool(sess.get("force")),
            phone_plain=mobile,
        )
        if res.get("ok"):
            with _STATE_LOCK:
                _SMS_SESSIONS.pop(sid, None)
            # 登录成功入库后立即回收常驻浏览器，释放内存
            _reset_sms_worker()
            return 200, {"ok": True, "status": "success", "account": res.get("account"), "message": res.get("message")}
        return 200, {"ok": False, "status": "failed", "error": res.get("error") or "保存账号未通过校验"}
    except Exception as exc:
        return 200, {"ok": False, "status": "failed", "error": "登录验证请求异常：" + sanitize(str(exc))[:100] + "（可重试或改用 Cookie 导入）"}
    finally:
        with _STATE_LOCK:
            _SMS_INFLIGHT.discard(inflight_key)


# --------------------------------------------------------------------------
# 签到执行 / 实时只读查询 / Cookie 导入 / 删除 / 日志
# --------------------------------------------------------------------------

def run_checkin(body: dict) -> tuple[int, dict]:
    dc = load_dc()
    if dc is None:
        return 503, {"ok": False, "error": "豆包签到模块未加载"}
    body = body or {}
    name = str(body.get("name") or "").strip()
    if name.startswith("-"):
        return 400, {"ok": False, "error": "账号备注名不能以「-」开头"}
    dry = bool(body.get("dry"))
    manual = body.get("manual", True) is not False
    retry_only = bool(body.get("retry_only")) and not dry
    refresh_checked = bool(body.get("refresh_checked", manual)) and not dry and not retry_only

    # 校验指定账号是否存在（提前给出明确报错，不空跑）
    if name:
        cfg = dc.load_config()
        names = [str(a.get("name")) for a in (cfg.get("accounts") or [])]
        if name not in names:
            return 404, {"ok": False, "error": f"找不到豆包账号「{name}」"}

    if not _RUN_LOCK.acquire(blocking=False):
        return 409, {"ok": False, "error": "已有豆包签到任务正在执行，请稍候"}

    script = str(doubao_script())
    args = [sys.executable, script, "run"]
    if dry:
        args.append("--dry")
    if refresh_checked:
        args.append("--refresh-checked")
    if retry_only:
        args.append("--retry-pending")
    if name:
        args += ["--account", name]
    try:
        timeout = float(body.get("timeout") or 300)
    except (TypeError, ValueError):
        timeout = 300.0
    timeout = max(30.0, min(600.0, timeout))
    try:
        with _run_file_lock() as file_ok:
            if not file_ok:
                return 409, {"ok": False, "code": 409, "error": "已有其他进程在执行豆包签到（跨进程锁占用），本轮跳过"}
            env = dict(os.environ)
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            env["DOUBAO_CHECKIN_HOME"] = str(doubao_home())
            env["DB_RUN_SOURCE"] = "manual" if manual else "auto"
            t0 = time.time()
            start_iso = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(t0 - 1))
            try:
                r = subprocess.run(
                    args, cwd=str(project_root()), capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=timeout, env=env,
                )
                out = _tail_sanitize((r.stdout or "") + "\n" + (r.stderr or ""))
                ev_list = []
                try:
                    if hasattr(dc, "read_events"):
                        for ev in dc.read_events(days=1, name=name or None, limit=40):
                            if str(ev.get("ts") or "") >= start_iso:
                                ev_list.append(ev)
                except Exception:
                    ev_list = []
                ev_list.sort(key=lambda e: str(e.get("ts") or ""))
                duration_ms = int((time.time() - t0) * 1000)
                summary_lines = [str(e.get("msg") or "") for e in ev_list if e.get("msg")] or [ln for ln in out.splitlines() if ln.strip()][-5:]
                return 200, {
                    "ok": r.returncode == 0,
                    "code": r.returncode,
                    "out": out,
                    "events": ev_list,
                    "summary_lines": summary_lines,
                    "duration_ms": duration_ms,
                    "finished_at": beijing_now().strftime("%H:%M:%S"),
                    "message": ("豆包签到执行完成" if r.returncode == 0 else "豆包签到存在未成功项，详见输出"),
                }
            except subprocess.TimeoutExpired as exc:
                partial = ""
                if exc.stdout:
                    partial = exc.stdout if isinstance(exc.stdout, str) else exc.stdout.decode("utf-8", "replace")
                return 200, {"ok": False, "code": -1, "out": _tail_sanitize(partial), "error": f"豆包签到执行超时（>{int(timeout)}s）已终止"}
            except OSError as exc:
                return 500, {"ok": False, "error": "启动豆包签到失败：" + str(exc)[:120]}
    finally:
        _RUN_LOCK.release()


def live_check(body: dict) -> tuple[int, dict]:
    """只读现场查询 detail（绝不调用领取接口、不写账本）。"""
    dc = load_dc()
    if dc is None:
        return 503, {"ok": False, "error": "豆包签到模块未加载"}
    body = body or {}
    only_name = str(body.get("name") or "").strip()
    cfg = dc.load_config()
    accounts = cfg.get("accounts") or []
    if only_name:
        accounts = [a for a in accounts if a.get("name") == only_name]
        if not accounts:
            return 404, {"ok": False, "error": f"找不到豆包账号「{only_name}」"}
    try:
        timeout = float((cfg.get("settings") or {}).get("timeout_seconds", getattr(dc, "TIMEOUT_DEFAULT", 20)))
    except (TypeError, ValueError):
        timeout = float(getattr(dc, "TIMEOUT_DEFAULT", 20))
    out = []
    meta_updates = {}
    panel_cache = {}
    events_to_append = []

    def _probe_one(i, a):
        name = str(a.get("name") or "")
        if a.get("enabled") is False:
            return i, {"name": name, "state": "disabled", "label": "已停用"}, None, None, None
        try:
            d = dc.query_detail(a.get("cookie", ""), dc.seed_for(a), timeout)
            new_ck = ""
            if hasattr(dc, "pop_refreshed_cookie"):
                try:
                    new_ck = dc.pop_refreshed_cookie() or ""
                except Exception:
                    new_ck = ""
        except Exception as exc:
            # ApiError 与任意意外异常（如字段结构异常）都只把本账号标为查询失败，绝不拖垮整批只读查询
            return i, {"name": name, "state": "read_failed", "label": "查询失败", "msg": sanitize(str(exc))[:120]}, None, None, None
        st = d.get("state", "?")
        item = {"name": name, "state": st, "label": STATUS_LABELS.get(st, st)}
        qb = None
        if st in ("ready", "already"):
            item.update({
                "continuous_days": d.get("continuous_days", 0),
                "total_amount": d.get("total_amount", 0),
                "reward_amount": d.get("reward_amount", 0),
            })
            if hasattr(dc, "query_quota_balance"):
                try:
                    qb = dc.query_quota_balance(new_ck or a.get("cookie", ""), dc.seed_for(a), 8)
                    if hasattr(dc, "pop_refreshed_cookie"):
                        try:
                            ck2 = dc.pop_refreshed_cookie() or ""
                            if ck2:
                                new_ck = ck2
                        except Exception:
                            pass
                except Exception:
                    qb = None
        else:
            item["msg"] = str(d.get("msg") or "")[:80]
        meta_tup = (st, new_ck, d, a.get("cookie", ""), a.get("seed", ""))
        ev = {
            "name": name, "action": "check", "result": st,
            "reward": d.get("reward_amount") if st in ("ready", "already") else None,
            "reward_gained": 0,
            "continuous_days": d.get("continuous_days"),
            "total_amount": d.get("total_amount"),
            "msg": f"只读查询：{item.get('label')}" + (f"，今日奖励 {d.get('reward_amount')}，连签 {d.get('continuous_days')} 天" if st in ("ready", "already") else ""),
        }
        return i, item, meta_tup, qb, ev

    if accounts:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(4, len(accounts))) as pool:
            results = list(pool.map(lambda ia: _probe_one(ia[0], ia[1]), enumerate(accounts)))
        results.sort(key=lambda r: r[0])
        for _, item, meta_tup, qb, ev in results:
            out.append(item)
            nm = item["name"]
            if meta_tup is not None:
                meta_updates[nm] = meta_tup
                if qb is not None:
                    panel_cache[nm] = qb
            if ev is not None:
                events_to_append.append(ev)
    if events_to_append and hasattr(dc, "append_event"):
        for ev in events_to_append:
            try:
                dc.append_event(ev)
            except Exception:
                pass

    # 回写活性状态与上游续期 Cookie（若有），使「登录失效」标记与续期持久生效
    if meta_updates and hasattr(dc, "save_config"):
        exp_map = {}
        try:
            with _config_file_lock(Path(dc.home_dir())):
                latest = dc.load_config()
                ts_now = beijing_now().isoformat(timespec="seconds")
                for item in latest.get("accounts") or []:
                    nm = str(item.get("name") or "")
                    if nm in meta_updates:
                        st_v, new_ck, d, _, _ = meta_updates[nm]
                        item["last_state"] = st_v
                        item["last_verified_at"] = ts_now
                        if new_ck and item.get("cookie") != new_ck:
                            item["cookie"] = new_ck
                            item["cookie_updated_at"] = ts_now
                            item["cookie_refresh_reason"] = "上游滑动续期自动捕获"
                            try:
                                import token_renewal as _tr
                                _tr.append_renewal_log({"platform": "doubao", "account": nm, "kind": "cookie_slide", "ok": True, "msg": "捕获上游滑动续期 Cookie 并自动保存"})
                            except Exception:
                                pass
                        if nm in panel_cache:
                            lp = dict(item.get("live_panel") or {})
                            lp.update(panel_cache[nm])
                            item["live_panel"] = lp
                            item["live_panel_at"] = ts_now
                dc.save_config(latest)
            # 同步更新今日账本的今日奖励展示字段（不增加领取尝试次数 attempts）
            # 与 cmd_run 共用豆包执行锁：若此刻有签到任务正在写账本，本次只更新配置与回执，不抢写账本避免覆盖结果
            try:
                with _run_file_lock(dc.home_dir()) as _ledger_ok:
                    if not _ledger_ok:
                        raise RuntimeError("checkin running, skip ledger sync")
                    day_k = dc.today_key()
                    led = dc.load_ledger(day_k)
                    touched = False
                    accs_l = led.setdefault("accounts", {})
                    for nm, tup in meta_updates.items():
                        d = tup[2]
                        if d.get("state") in ("ready", "already"):
                            ent_l = accs_l.get(nm)
                            if not isinstance(ent_l, dict):
                                # 当日账本尚无该账号记录（例如仅只读核实过）：建立展示条目但不增加领取尝试次数
                                ent_l = {"attempts": 0, "history": []}
                                accs_l[nm] = ent_l
                            if d.get("state") == "already":
                                ent_l["status"] = "already"
                            elif ent_l.get("status") in (None, "unchecked"):
                                ent_l["status"] = "ready"
                            ent_l["reward"] = d.get("reward_amount")
                            ent_l["continuous_days"] = d.get("continuous_days")
                            ent_l["total_amount"] = d.get("total_amount")
                            if nm in panel_cache and panel_cache[nm].get("available_total") is not None:
                                ent_l["available_total"] = panel_cache[nm].get("available_total")
                            touched = True
                    if touched:
                        dc.save_ledger(led)
            except Exception:
                pass
        except Exception:
            pass
    return 200, {"ok": True, "live": out, "checked_at": beijing_now().strftime("%H:%M:%S")}


def cookie_import(body: dict) -> tuple[int, dict]:
    dc = load_dc()
    if dc is None:
        return 503, {"ok": False, "error": "豆包签到模块未加载"}
    body = body or {}
    name = str(body.get("name") or "").strip()
    cookie = str(body.get("cookie") or "")
    force = bool(body.get("force"))
    if not name or len(name) > 40:
        return 400, {"ok": False, "error": "账号备注名不能为空且不超过 40 字"}
    if name.startswith("-"):
        return 400, {"ok": False, "error": "备注名不能以「-」开头"}
    if not cookie.strip():
        return 400, {"ok": False, "error": "Cookie 不能为空"}
    res = _upsert_account(dc, cookie, label=name, explicit_name=True, force=force)
    code = 200 if res.get("ok") else 400
    return code, res


def delete_account(body: dict) -> tuple[int, dict]:
    dc = load_dc()
    if dc is None:
        return 503, {"ok": False, "error": "豆包签到模块未加载"}
    body = body or {}
    name = str(body.get("name") or "").strip()
    if not name:
        return 400, {"ok": False, "error": "缺少账号名"}
    if _RUN_LOCK.locked():
        return 409, {"ok": False, "error": "豆包签到任务正在执行，请稍后再删除"}
    with _run_file_lock(dc.home_dir()) as _lock_ok:
        if not _lock_ok:
            return 409, {"ok": False, "error": "豆包签到任务正在执行（跨进程锁占用），请稍后再删除"}
        with _config_file_lock(Path(dc.home_dir())):
            cfg = dc.load_config()
            accounts = cfg.get("accounts") or []
            kept = [a for a in accounts if a.get("name") != name]
            if len(kept) == len(accounts):
                return 404, {"ok": False, "error": f"找不到豆包账号「{name}」"}
            cfg["accounts"] = kept
            dc.save_config(cfg)
    return 200, {"ok": True, "removed": name, "remaining": len(kept), "message": f"已删除豆包账号「{name}」，历史账本保留"}


def rename_account(body: dict) -> tuple[int, dict]:
    """修改账号备注名：config 原地改名 + 迁移每日账本键名（保证历史日历连续）。"""
    dc = load_dc()
    if dc is None:
        return 503, {"ok": False, "error": "豆包签到模块未加载"}
    body = body or {}
    old_name = str(body.get("old_name") or body.get("name") or "").strip()
    new_name = str(body.get("new_name") or "").strip()[:40]
    if not old_name or not new_name:
        return 400, {"ok": False, "error": "原名称与新备注名都不能为空"}
    if new_name.startswith("-"):
        return 400, {"ok": False, "error": "备注名不能以「-」开头"}
    if _RUN_LOCK.locked():
        return 409, {"ok": False, "error": "豆包签到任务正在执行，请稍后再改名"}
    with _run_file_lock(dc.home_dir()) as _lock_ok:
        if not _lock_ok:
            return 409, {"ok": False, "error": "豆包签到任务正在执行（跨进程锁占用），请稍后再改名"}
        with _config_file_lock(Path(dc.home_dir())):
            cfg = dc.load_config()
            accounts = cfg.get("accounts") or []
            target = next((a for a in accounts if a.get("name") == old_name), None)
            if not target:
                return 404, {"ok": False, "error": f"找不到豆包账号「{old_name}」"}
            if new_name != old_name and any(a.get("name") == new_name for a in accounts):
                return 400, {"ok": False, "error": f"备注名「{new_name}」已被其他账号使用"}
            target["name"] = new_name
            dc.save_config(cfg)
        if new_name != old_name and hasattr(dc, "data_dir"):
            data_root = Path(dc.data_dir())
            ldir = data_root / "ledger"
            if ldir.is_dir():
                for f in ldir.glob("*.json"):
                    try:
                        led = json.loads(f.read_text(encoding="utf-8"))
                        accs = led.get("accounts") if isinstance(led.get("accounts"), dict) else None
                        if accs is not None and old_name in accs:
                            old_ent = accs.pop(old_name)
                            cur_ent = accs.get(new_name)
                            if isinstance(cur_ent, dict) and isinstance(old_ent, dict):
                                # 目标名在账本里已有历史记录（例如曾用过的名字）：按较新一份为主，合并两边 history 去重，绝不静默丢数据
                                old_last = str(old_ent.get("last_at") or "")
                                cur_last = str(cur_ent.get("last_at") or "")
                                base, other = (old_ent, cur_ent) if old_last > cur_last else (cur_ent, old_ent)
                                merged = dict(base)
                                hist, seen_h = [], set()
                                for h in list(old_ent.get("history") or []) + list(cur_ent.get("history") or []):
                                    if not isinstance(h, dict):
                                        continue
                                    hk = (str(h.get("at") or ""), str(h.get("state") or ""))
                                    if hk in seen_h:
                                        continue
                                    seen_h.add(hk)
                                    hist.append(h)
                                hist.sort(key=lambda h: str(h.get("at") or ""))
                                if hist:
                                    merged["history"] = hist[-20:]
                                try:
                                    merged["attempts"] = max(int(old_ent.get("attempts") or 0), int(cur_ent.get("attempts") or 0))
                                except (TypeError, ValueError):
                                    pass
                                accs[new_name] = merged
                            else:
                                accs[new_name] = old_ent
                            tmp_f = f.with_name(f".{f.name}.{secrets.token_hex(4)}.tmp")
                            try:
                                tmp_f.write_text(json.dumps(led, ensure_ascii=False, indent=2), encoding="utf-8")
                                os.chmod(str(tmp_f), 0o600)
                                os.replace(str(tmp_f), str(f))
                            except OSError:
                                try:
                                    tmp_f.unlink()
                                except OSError:
                                    pass
                    except (OSError, ValueError):
                        continue
            # 同步迁移签到明细流水（events/*.jsonl）里的账号名，避免改名后历史签到明细丢失只剩账本兼容记录
            edir = data_root / "events"
            if edir.is_dir():
                for ef in edir.glob("*.jsonl"):
                    try:
                        src_lines = ef.read_text(encoding="utf-8", errors="replace").splitlines()
                    except OSError:
                        continue
                    changed = False
                    out_lines = []
                    for ln in src_lines:
                        if not ln.strip():
                            continue
                        try:
                            row = json.loads(ln)
                        except ValueError:
                            out_lines.append(ln)
                            continue
                        if isinstance(row, dict) and row.get("name") == old_name:
                            row["name"] = new_name
                            changed = True
                            out_lines.append(json.dumps(row, ensure_ascii=False))
                        else:
                            out_lines.append(ln)
                    if changed:
                        tmp_e = ef.with_name(f".{ef.name}.{secrets.token_hex(4)}.tmp")
                        try:
                            tmp_e.write_text("\n".join(out_lines) + ("\n" if out_lines else ""), encoding="utf-8")
                            os.chmod(str(tmp_e), 0o600)
                            os.replace(str(tmp_e), str(ef))
                        except OSError:
                            try:
                                tmp_e.unlink()
                            except OSError:
                                pass
    return 200, {"ok": True, "old_name": old_name, "name": new_name, "message": f"备注已改为「{new_name}」"}


def toggle_account(body: dict) -> tuple[int, dict]:
    """启用/停用账号：停用后定时与全部手动签到跳过该账号。"""
    dc = load_dc()
    if dc is None:
        return 503, {"ok": False, "error": "豆包签到模块未加载"}
    body = body or {}
    name = str(body.get("name") or "").strip()
    enabled = bool(body.get("enabled"))
    if not name:
        return 400, {"ok": False, "error": "缺少账号名"}
    with _run_file_lock(dc.home_dir()) as _lock_ok:
        if not _lock_ok:
            return 409, {"ok": False, "error": "豆包签到任务正在执行（跨进程锁占用），请稍后再切换"}
        with _config_file_lock(Path(dc.home_dir())):
            cfg = dc.load_config()
            accounts = cfg.get("accounts") or []
            target = next((a for a in accounts if a.get("name") == name), None)
            if not target:
                return 404, {"ok": False, "error": f"找不到豆包账号「{name}」"}
            target["enabled"] = enabled
            dc.save_config(cfg)
    return 200, {"ok": True, "name": name, "enabled": enabled,
                 "message": f"已{'启用' if enabled else '停用'}账号「{name}」"}


def save_schedule(body: dict) -> tuple[int, dict]:
    """保存豆包自动签到时间点（HH:MM 列表，支持空列表暂停自动签到），wbdaily 下一轮轮询即生效无需重启。"""
    dc = load_dc()
    if dc is None:
        return 503, {"ok": False, "error": "豆包签到模块未加载"}
    body = body or {}
    raw = body.get("times")
    if not isinstance(raw, list):
        return 400, {"ok": False, "error": "times 必须是时间点字符串数组，如 ['09:05', '15:05']"}
    clean = []
    for item in raw:
        s = str(item or "").strip()
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
        if not m:
            return 400, {"ok": False, "error": f"时间点格式不正确：「{s}」，请用 HH:MM（如 09:30）"}
        h, mi = int(m.group(1)), int(m.group(2))
        if not (0 <= h <= 23 and 0 <= mi <= 59):
            return 400, {"ok": False, "error": f"时间点超出范围：「{s}」（小时 0-23，分钟 0-59）"}
        t = f"{h:02d}:{mi:02d}"
        if t not in clean:
            clean.append(t)
    clean.sort()
    if len(clean) > 16:
        return 400, {"ok": False, "error": "每天自动签到时间点最多 16 个（过多频繁请求易触发风控）"}
    with _config_file_lock(Path(dc.home_dir())):
        cfg = dc.load_config()
        cfg.setdefault("settings", {})["schedule_times"] = clean
        dc.save_config(cfg)
    return 200, {"ok": True, "schedule_times": clean, "next_run": _next_run_info(dc),
                 "message": (f"已保存 {len(clean)} 个自动签到时间点，约 10 秒内自动生效" if clean else "已暂停豆包自动签到（定时不再执行）")}


ACTION_LABELS = {"manual": "手动签到", "auto": "定时自动", "check": "只读查询", "legacy": "历史记录"}


def _is_readonly_intercept(ev: dict) -> bool:
    if str(ev.get("result") or "") not in ("risk_fused", "no_activity"):
        return False
    msg = str(ev.get("msg") or "")
    return ("未发送签到写请求" in msg) or ("未发送领取请求" in msg)


def _enrich_event_labels(events: list) -> list:
    for e in events or []:
        e["action_label"] = ACTION_LABELS.get(str(e.get("action") or ""), str(e.get("action") or ""))
        ro = _is_readonly_intercept(e)
        e["no_write_sent"] = bool(ro)
        e["result_label"] = "未发请求·仅核实" if ro else RESULT_LABELS.get(str(e.get("result") or ""), str(e.get("result") or ""))
    return events
RESULT_LABELS = {
    "claimed": "签到成功", "already": "今日已签", "ready": "今日未签", "no_task": "无签到任务",
    "auth_expired": "登录失效", "read_failed": "查询失败", "write_failed": "领取失败",
    "write_unknown": "结果未知", "no_activity": "领取被拒", "risk_fused": "领取被拒", "detail_error": "面板异常",
}


def account_detail(body: dict) -> tuple[int, dict]:
    """单账号详情聚合：本地账本/流水/日历秒回 + 可选实时拉取赠送额度明细与里程碑（只读）。"""
    dc = load_dc()
    if dc is None:
        return 503, {"ok": False, "error": "豆包签到模块未加载"}
    body = body or {}
    name = str(body.get("name") or "").strip()
    refresh = bool(body.get("refresh", False))
    local_only = bool(body.get("local_only", False))
    if not name:
        return 400, {"ok": False, "error": "缺少账号名"}

    ov = build_overview()
    row = next((r for r in (ov.get("accounts") or []) if r.get("name") == name), None)
    if not row:
        return 404, {"ok": False, "error": f"找不到豆包账号「{name}」"}

    panel_error = ""
    panel_checked = False
    if not local_only:
        cfg = dc.load_config()
        acct = next((a for a in (cfg.get("accounts") or []) if str(a.get("name")) == name), None)
        if acct and acct.get("enabled") is not False and hasattr(dc, "query_reward_panel"):
            try:
                timeout = float((cfg.get("settings") or {}).get("timeout_seconds", getattr(dc, "TIMEOUT_DEFAULT", 20)))
            except (TypeError, ValueError):
                timeout = float(getattr(dc, "TIMEOUT_DEFAULT", 20))
            try:
                panel = dc.query_reward_panel(acct.get("cookie", ""), dc.seed_for(acct), min(timeout, 20.0))
                new_ck = ""
                if hasattr(dc, "pop_refreshed_cookie"):
                    try:
                        new_ck = dc.pop_refreshed_cookie() or ""
                    except Exception:
                        new_ck = ""
                exp_ms = None
                if hasattr(dc, "pop_refreshed_cookie_exp"):
                    try:
                        exp_ms = dc.pop_refreshed_cookie_exp()
                    except Exception:
                        exp_ms = None
                if panel.get("ok"):
                    panel_checked = bool(panel.get("checked_in_today"))
                    ts_now = beijing_now().isoformat(timespec="seconds")
                    with _config_file_lock(Path(dc.home_dir())):
                        latest = dc.load_config()
                        for a_it in latest.get("accounts") or []:
                            if str(a_it.get("name")) == name:
                                a_it["live_panel"] = {
                                    "available_total": panel.get("available_total"),
                                    "buckets": panel.get("buckets") or [],
                                    "earliest_expiry_text": panel.get("earliest_expiry_text") or "",
                                    "milestones": panel.get("milestones") or [],
                                    "today_reward": panel.get("today_reward"),
                                    "total_days": panel.get("total_days"),
                                    "continuous_days": panel.get("continuous_days"),
                                    "progress_total": panel.get("progress_total"),
                                    "plan_name": panel.get("plan_name") or "",
                                }
                                a_it["live_panel_at"] = ts_now
                                a_it["last_state"] = panel.get("detail_state") or a_it.get("last_state")
                                a_it["last_verified_at"] = ts_now
                                if new_ck and a_it.get("cookie") != new_ck:
                                    a_it["cookie"] = new_ck
                                    a_it["cookie_updated_at"] = ts_now
                                    a_it["cookie_refresh_reason"] = "上游滑动续期自动捕获"
                                    try:
                                        import token_renewal as _tr
                                        _tr.append_renewal_log({"platform": "doubao", "account": name, "kind": "cookie_slide", "ok": True, "msg": "捕获上游滑动续期 Cookie 并自动保存"})
                                    except Exception:
                                        pass
                                if exp_ms:
                                    try:
                                        a_it["cookie_expires_at"] = int(exp_ms)
                                    except (TypeError, ValueError):
                                        pass
                        dc.save_config(latest)
                    # 同步今日账本展示字段（不增加领取尝试次数 attempts）
                    try:
                        with _run_file_lock(dc.home_dir()) as _ledger_ok:
                            if not _ledger_ok:
                                raise RuntimeError("checkin running, skip ledger sync")
                            led = dc.load_ledger(dc.today_key())
                            if "date" not in led:
                                led["date"] = dc.today_key()
                            accs = led.setdefault("accounts", {})
                            ent = accs.get(name)
                            if not isinstance(ent, dict) and panel.get("checked_in_today"):
                                # 账本尚无该账号当日记录（例如只在官网手签过）：补建条目用于展示，不增加领取尝试次数
                                ent = {"attempts": 0, "history": []}
                                accs[name] = ent
                            if isinstance(ent, dict):
                                # today_reward 是「今日可领面额」而非「已领奖励」，只有官方确认今日已签时才补齐 reward
                                if panel.get("checked_in_today") and ent.get("reward") is None:
                                    ent["reward"] = panel.get("today_reward")
                                ent["continuous_days"] = panel.get("continuous_days")
                                ent["total_amount"] = panel.get("progress_total")
                                ent["total_days"] = panel.get("total_days")
                                if panel.get("available_total") is not None:
                                    ent["available_total"] = panel.get("available_total")
                                if panel.get("checked_in_today") and ent.get("status") in ("unchecked", "ready", "no_activity", "risk_fused", "read_failed", None):
                                    ent["status"] = "already"
                                    ent["label_state"] = "already"
                                    ent["terminal"] = True
                                dc.save_ledger(led)
                    except Exception:
                        pass
                    if refresh and hasattr(dc, "append_event"):
                        dc.append_event({
                            "name": name, "action": "check", "result": panel.get("detail_state") or "already",
                            "reward": panel.get("today_reward"), "reward_gained": 0,
                            "continuous_days": panel.get("continuous_days"), "total_amount": panel.get("progress_total"),
                            "msg": f"实时查积分：当前可用赠送额度 {panel.get('available_total') if panel.get('available_total') is not None else '未知'} 点，今日奖励 {panel.get('today_reward') or 0} 点",
                        })
                else:
                    panel_error = panel.get("msg") or "查询未返回签到面板数据"
                    # 面板明确返回登录失效时，把账号 last_state 标为 auth_expired，让总览/侧栏立即标红并可提示重登；
                    # 即使本次面板非 ok，上游响应里若已轮换 Cookie/过期时间也必须落盘，不能白白丢弃
                    if panel.get("detail_state") == "auth_expired" or new_ck or exp_ms:
                        ts_now = beijing_now().isoformat(timespec="seconds")
                        with _config_file_lock(Path(dc.home_dir())):
                            latest = dc.load_config()
                            for a_it in latest.get("accounts") or []:
                                if str(a_it.get("name")) == name:
                                    if panel.get("detail_state") == "auth_expired":
                                        a_it["last_state"] = "auth_expired"
                                    a_it["last_verified_at"] = ts_now
                                    if new_ck and a_it.get("cookie") != new_ck:
                                        a_it["cookie"] = new_ck
                                        a_it["cookie_updated_at"] = ts_now
                                        a_it["cookie_refresh_reason"] = "上游滑动续期自动捕获"
                                        try:
                                            import token_renewal as _tr
                                            _tr.append_renewal_log({"platform": "doubao", "account": name, "kind": "cookie_slide", "ok": True, "msg": "捕获上游滑动续期 Cookie 并自动保存"})
                                        except Exception:
                                            pass
                                    if exp_ms:
                                        try:
                                            a_it["cookie_expires_at"] = int(exp_ms)
                                        except (TypeError, ValueError):
                                            pass
                            dc.save_config(latest)
            except Exception as exc:
                panel_error = sanitize(str(exc))[:120]
        elif acct and acct.get("enabled") is False:
            panel_error = "账号已停用，跳过联网刷新（本地历史数据正常显示）"

    # 重新读最新 overview 拿最新缓存值
    ov = build_overview()
    row = next((r for r in (ov.get("accounts") or []) if r.get("name") == name), row)

    cfg2 = dc.load_config()
    acct2 = next((a for a in (cfg2.get("accounts") or []) if str(a.get("name")) == name), {})
    panel_out = dict(acct2.get("live_panel") or {})
    panel_at = acct2.get("live_panel_at") or ""

    # 本次面板实时确认今日已签时，即使账本写入失败/账本尚无条目，返回给前端的 row 也必须与面板一致
    if panel_checked and row.get("status") not in OK_STATES:
        row["status"] = "already"
        row["label"] = "今日已签"
    # 当日签到奖励兜底：仅当今日已签/已领取时补齐；未签时面板里只是「可领面额」，不得写成 row.reward
    if (row.get("reward") is None and panel_out.get("today_reward") is not None
            and row.get("status") in OK_STATES):
        row["reward"] = panel_out.get("today_reward")

    # 签到明细流水 + 中文标签
    events = dc.read_events(days=30, name=name, limit=100) if hasattr(dc, "read_events") else []
    _enrich_event_labels(events)

    # 该账号近 30 天日历
    cal_out = []
    label_map = {**RESULT_LABELS, "none": "未签"}
    for c in ov.get("calendar") or []:
        st_c = str((c.get("items") or {}).get(name) or "none")
        ok_states = {"claimed", "already"}
        err_states = {"auth_expired", "write_failed", "write_unknown", "no_activity", "risk_fused", "read_failed"}
        lvl = "lv3" if st_c in ok_states else ("err" if st_c in err_states else "lv0")
        cal_out.append({
            "date": c.get("date"), "day": str(c.get("date"))[8:], "status": st_c,
            "label": label_map.get(st_c, st_c), "cls": lvl,
            "tip": f"{c.get('date')} · {label_map.get(st_c, st_c)}",
        })

    return 200, {
        "ok": True,
        "name": name,
        "row": row,
        "panel": panel_out,
        "panel_at": panel_at,
        "panel_error": panel_error,
        "events": events,
        "calendar": cal_out,
        "schedule_times": ov.get("schedule_times") or [],
        "next_run": ov.get("next_run") or {},
    }


def list_events(body: dict) -> tuple[int, dict]:
    """统一签到流水接口（跨账号），供「记录与日志 → 签到流水」使用。"""
    dc = load_dc()
    if dc is None:
        return 503, {"ok": False, "error": "豆包签到模块未加载"}
    body = body or {}
    try:
        limit = max(1, min(int(body.get("limit") or 100), 300))
    except (TypeError, ValueError):
        limit = 100
    name = str(body.get("name") or "").strip() or None
    events = dc.read_events(days=30, name=name, limit=limit) if hasattr(dc, "read_events") else []
    _enrich_event_labels(events)
    return 200, {"ok": True, "events": events}


def read_logs(lines: int = 80) -> dict:
    n = max(1, min(int(lines or 80), 300))
    result = {}
    log_dir = doubao_home() / "logs"
    for fn in ("checkin.log", "cron.log", "scheduler.log"):
        p = log_dir / fn
        try:
            with open(p, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                start = max(0, size - 65536)
                fh.seek(start)
                raw = fh.read()
            if start > 0:
                cut = raw.find(b"\n")
                raw = raw[cut + 1:] if cut >= 0 else b""
            rows = raw.decode("utf-8", "replace").splitlines()[-n:]
        except OSError:
            rows = []
        result[fn] = [sanitize(r)[:300] for r in rows]
    return {"ok": True, "logs": result}


def main_cli(argv=None) -> int:
    """供 WorkBuddy scheduler.py 以独立子进程调用（不经 workbuddy_daily.py，不碰 WB token）。"""
    args = list(sys.argv[1:] if argv is None else argv)
    if "--run-scheduled" in args or "--run-scheduled-retry" in args:
        retry_only = "--run-scheduled-retry" in args
        body = {"timeout": 480 if not retry_only else 360, "manual": False}
        if retry_only:
            body["retry_only"] = True
        code, res = run_checkin(body)
        out = res.get("out") or ""
        if out:
            print(out, flush=True)
        if code == 409 or res.get("code") == 409:
            print("ℹ️ 已有豆包签到任务在执行，本轮跳过（跨进程锁保护）", flush=True)
            return 0
        print(res.get("message") or res.get("error") or "", flush=True)
        return 0 if (code == 200 and res.get("ok")) else 1
    print("用法: python doubao_bridge.py --run-scheduled | --run-scheduled-retry", flush=True)
    return 2


if __name__ == "__main__":
    raise SystemExit(main_cli())
