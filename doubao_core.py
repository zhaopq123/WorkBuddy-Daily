#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""豆包「天天领额度」多账号自动签到（纯 Python 标准库，可跑 Termux / Linux / macOS / Windows）。

协议来源（对照实现，MIT）：
  AIcivilization/dsh-checkin-all  lib/providers/doubao.js
    - 任务面板  POST https://www.doubao.com/alice/ug/campaign/v3/detail/
    - 领取      POST https://www.doubao.com/alice/ug/campaign/landing/checkin
    - 鉴权：www.doubao.com 登录 Cookie；只支持个人豆包账号
      （豆包工作版 / 飞书企业号的任务面板里没有 daily_signin 任务）

安全策略（重要）：
  1. 永远先只读任务面板，确认有 daily_signin 任务且今天未签，才发领取请求；
  2. 领取（写）走 vivo 真 Chrome 官网页内链路（UID校验 -> launch 预热 msToken -> detail 未签复查 -> bdms 原生签 a_bogus -> 单次 checkin -> detail 复核）；
     每次调用最多放行 1 个写请求；710010702 记 risk_fused、写失败/结果未知只记状态不锁当天（2026-12-31 按用户指令取消当天硬熔断），
     下一个排程时点或手动点击可继续尝试；只有 claimed/already/no_task/auth_expired 为当天终态；
  3. 单轮内多个账号按真实写请求间隔串行，只读失败只影响该账号；所有写请求均经过 Fetch 出口双签名硬闸（缺 a_bogus/msToken 本地掐死 0 字节外发）。
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import random
import secrets
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

VERSION = "1.0.0"
TZ8 = timezone(timedelta(hours=8))

DEFAULT_API_BASE = "https://www.doubao.com"
DETAIL_PATH = "/alice/ug/campaign/v3/detail/"
CHECKIN_PATH = "/alice/ug/campaign/landing/checkin"
CAMPAIGN_GROUP = "pc_incentive_task_mvp_v3"
QUOTA_DETAIL_PATH = "/alice/commerce/sale/subscription/quota_balance/detail/"
QUOTA_SUMMARY_PATH = "/alice/commerce/sale/subscription/quota/summary/"
OFFICIAL_QUERY = "version_code=20800&language=zh&device_platform=web&doubao_device_platform=web&aid=497858&os=windows"
CODE_OK = 0
CODE_LOGIN_INVALID = 710012001
CODE_NO_ACTIVITY = 710010702
TIMEOUT_DEFAULT = 20.0
INTERVAL_DEFAULT = 3.0

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) DoubaoDesktop/2.32.6 Chrome/147.0.7727.149 Safari/537.36"
)

COMMON_PARAMS = {
    "version_code": "20800",
    "language": "zh",
    "device_platform": "web",
    "doubao_device_platform": "web",
    "aid": "497858",
    "real_aid": "497858",
    "pkg_type": "release_version",
    "pc_version": "2.32.6",
    "doubao_pc_version": "5.72.66",
    "samantha_web": "1",
    "web_platform": "desktop",
    "use-olympus-account": "1",
    "web_tab_id": "0",
}

SESSION_COOKIE_KEYS = ("sessionid", "sessionid_ss", "sid_tt", "sid_guard")
LAUNCH_PATH = "/alice/user/launch"
LANDING_GET_PATH = "/alice/ug/campaign/landing/get"
LANDING_REPORT_PATH = "/alice/ug/campaign/landing/report"
DESKTOP_AID = "582478"
DEFAULT_PC_VERSION = "2.43.6"
DEFAULT_RUNTIME_VERSION = "3.52.1"

# 终态：当天不再写（既挡自动也挡手动，含 refresh_checked）
# 2026-12-31 按用户指令「都放开，正常跑」：取消风控熔断，710010702 只记状态不锁当天，
# 领取失败 / 结果未知也允许下一个排程时点继续尝试。
TERMINAL_STATES = {
    "claimed",          # 本次领取成功
    "already",          # 今天已签（含幂等返回）
    "no_task",          # 这个账号没有每日签到任务（工作版 / 企业号）
    "auth_expired",     # 登录态失效 710012001
}
# 风控熔断已停用，保留空集合兼容旧调用
DAY_WRITE_FUSE_STATES = set()
OK_STATES = {"claimed", "already", "no_task"}
# 可重试：只读失败与写失败均可下一个排程时点再试
RETRYABLE_STATES = {"read_failed", "write_failed", "write_unknown", "no_activity", "risk_fused"}

STATE_LABELS = {
    "claimed": "已领取",
    "already": "今日已签",
    "no_task": "无签到任务",
    "auth_expired": "登录失效",
    "no_activity": "领取被拒(710010702)",
    "risk_fused": "领取被拒(710010702)",
    "write_failed": "领取失败(下轮重试)",
    "write_unknown": "领取结果未知(下轮重试)",
    "read_failed": "查询失败(可重试)",
    "ready": "今日未签",
}


# --------------------------------------------------------------------------
# 路径 / 时间 / 日志
# --------------------------------------------------------------------------

_HOME_DIR_OVERRIDE = None


def set_home_dir(path) -> None:
    """由外层桥显式绑定状态目录（优先级高于环境变量与默认脚本目录）。"""
    global _HOME_DIR_OVERRIDE
    _HOME_DIR_OVERRIDE = Path(path) if path else None


def home_dir() -> Path:
    """状态目录：优先外层桥绑定路径，其次 DOUBAO_CHECKIN_HOME，最后脚本所在目录。"""
    if _HOME_DIR_OVERRIDE is not None:
        return _HOME_DIR_OVERRIDE
    env = os.environ.get("DOUBAO_CHECKIN_HOME")
    return Path(env) if env else Path(__file__).resolve().parent


def config_path() -> Path:
    return home_dir() / "config.json"


def data_dir() -> Path:
    return home_dir() / "data"


def log_file() -> Path:
    return home_dir() / "logs" / "checkin.log"


def api_base() -> str:
    return (os.environ.get("DOUBAO_API_BASE") or DEFAULT_API_BASE).rstrip("/")


def now() -> datetime:
    return datetime.now(TZ8)


def today_key() -> str:
    return now().strftime("%Y-%m-%d")


def _log_append(line: str) -> None:
    p = log_file()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.exists() and p.stat().st_size > 1_000_000:
            data = p.read_bytes()
            p.write_bytes(data[-500_000:])
        with p.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def emit(msg: str = "") -> None:
    print(msg)
    _log_append(f"[{now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}")


# --------------------------------------------------------------------------
# 配置
# --------------------------------------------------------------------------

def load_config() -> dict:
    p = config_path()
    if not p.exists():
        return {"accounts": [], "settings": {}}
    last_exc = None
    # 并发替换瞬间重试 2 次，仍失败抛普通 Exception（绝不抛 SystemExit 杀 Web 请求线程）
    for attempt in range(3):
        try:
            cfg = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(cfg, dict):
                raise ConfigError(f"配置文件格式不对（顶层应为对象）：{p}")
            cfg.setdefault("accounts", [])
            cfg.setdefault("settings", {})
            return cfg
        except (OSError, ValueError) as exc:
            last_exc = exc
            if attempt < 2:
                time.sleep(0.05)
    raise ConfigError(f"配置文件读取或解析失败：{p}（{last_exc}）")


@contextlib.contextmanager
def config_lock():
    """跨进程配置锁（锁文件与 doubao_bridge._config_file_lock 同为 config.json.lock，互斥一致）。"""
    lock_path = home_dir() / "config.json.lock"
    fd = None
    try:
        home_dir().mkdir(parents=True, exist_ok=True)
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


def update_config(mutator):
    """在跨进程锁内执行 load -> mutator(cfg) -> save（mutator 返回 False 时不落盘），杜绝并发覆盖。"""
    with config_lock():
        cfg = load_config()
        res = mutator(cfg)
        if res is not False:
            save_config(cfg)
        return cfg, res


def save_config(cfg: dict) -> None:
    p = config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".config-", suffix=".tmp", dir=str(p.parent))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, str(p))
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    try:
        os.chmod(str(p), 0o600)
    except OSError:
        pass


def pick_accounts(cfg: dict, name: str | None) -> list[dict]:
    accounts = cfg.get("accounts") or []
    if not name:
        return list(accounts)
    for acct in accounts:
        if acct.get("name") == name:
            return [acct]
    raise SystemExit(f"找不到账号「{name}」，用 list 查看已配置账号")


# --------------------------------------------------------------------------
# Cookie / 设备标识
# --------------------------------------------------------------------------

def normalize_cookie(raw: str) -> str:
    """把整段 'Cookie: a=b; c=d'（可能带换行）规整成 'a=b; c=d'。"""
    s = (raw or "").strip()
    if s.lower().startswith("cookie:"):
        s = s[7:]
    s = " ".join(s.split("\n")).replace("\r", " ")
    parts = [p.strip() for p in s.split(";")]
    parts = [p for p in parts if p]
    return "; ".join(parts)


def cookie_names(cookie: str) -> list[str]:
    names = []
    for part in cookie.split(";"):
        if "=" in part:
            names.append(part.split("=", 1)[0].strip())
    return names


def cookie_looks_valid(cookie: str) -> bool:
    return any(n in SESSION_COOKIE_KEYS for n in cookie_names(cookie))


def device_ids(seed: str) -> dict:
    """每个账号一组稳定的网页设备标识（由账号自己的 seed 派生，账号之间不同）。"""
    h = hashlib.sha256(f"doubao-dev:{seed}".encode("utf-8")).digest()
    web_id = "76" + "".join(str(b % 10) for b in h[:8])
    tea_uuid = "".join(str(b % 10) for b in h[8:16]).ljust(16, "7")
    return {"web_id": web_id, "tea_uuid": tea_uuid}


def seed_for(acct: dict) -> str:
    seed = acct.get("seed")
    if seed:
        return str(seed)
    # 老配置没写 seed：用 cookie 哈希兜底（稳定，但不随 cookie 更换轮换）
    return "h:" + hashlib.sha256(acct.get("cookie", "").encode("utf-8")).hexdigest()[:16]


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

class ConfigError(Exception):
    """配置文件读取或解析失败（普通 Exception，避免在 Web 服务线程里抛 SystemExit 杀线程）。"""


class ApiError(Exception):
    """网络错误 / 非 JSON 响应 / HTTP 异常。"""


# 线程本地存储：Web 多线程并发查询不同账号时，滑动续期 Cookie 绝不跨线程串号
_TLS = threading.local()

_ROLLING_COOKIE_NAMES = {
    "sessionid", "sessionid_ss", "sid_tt", "sid_guard",
    "passport_csrf_token", "passport_csrf_token_default", "ttwid", "odin_tt",
}


def _merge_set_cookie(cookie: str, set_cookie_headers) -> str:
    """把上游 Set-Cookie 中新的会话 Cookie 合并进当前 Cookie 串（忽略空值删除项）。"""
    if not set_cookie_headers:
        return ""
    jar = {}
    for part in str(cookie or "").split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            k = k.strip()
            if k:
                jar[k] = v.strip()
    changed = False
    for line in set_cookie_headers:
        first = str(line or "").split(";", 1)[0]
        if "=" not in first:
            continue
        k, v = first.split("=", 1)
        k, v = k.strip(), v.strip()
        if not k or k not in _ROLLING_COOKIE_NAMES:
            continue
        # Max-Age=0 的清除头不覆盖现有有效 Cookie
        low_line = str(line).lower()
        if "max-age=0" in low_line and not v:
            continue
        if v and jar.get(k) != v:
            jar[k] = v
            changed = True
    if not changed:
        return ""
    return "; ".join(f"{k}={v}" for k, v in jar.items())


def pop_refreshed_cookie() -> str:
    """取出当前线程最近一次请求捕获到的上游滚动续期 Cookie（取出后清空）。"""
    val = getattr(_TLS, "refreshed_cookie", "") or ""
    _TLS.refreshed_cookie = ""
    return val


def _record_refreshed_cookie(value: str) -> None:
    _TLS.refreshed_cookie = value or ""


def _record_refreshed_cookie_exp(ms) -> None:
    _TLS.refreshed_cookie_exp = ms


def pop_refreshed_cookie_exp():
    ms = getattr(_TLS, "refreshed_cookie_exp", None)
    _TLS.refreshed_cookie_exp = None
    return ms


def _extract_session_expire_ms(set_cookie_headers):
    """从上游 Set-Cookie 的 sessionid/sid_tt 过期时间属性解析到期毫秒时间戳（没有返回 None）。"""
    now_ms = int(time.time() * 1000)
    best = None
    for line in set_cookie_headers or []:
        parts = [p.strip() for p in str(line or "").split(";")]
        if not parts or "=" not in parts[0]:
            continue
        k = parts[0].split("=", 1)[0].strip()
        if k not in ("sessionid", "sessionid_ss", "sid_tt"):
            continue
        max_age = None
        expires_ts = None
        for attr in parts[1:]:
            if "=" not in attr:
                continue
            ak, av = attr.split("=", 1)
            ak = ak.strip().lower()
            av = av.strip()
            if ak == "max-age":
                try:
                    max_age = int(av)
                except ValueError:
                    pass
            elif ak == "expires":
                try:
                    from email.utils import parsedate_to_datetime
                    expires_ts = int(parsedate_to_datetime(av).timestamp() * 1000)
                except Exception:
                    pass
        cand = None
        if max_age is not None and max_age > 0:
            cand = now_ms + max_age * 1000
        elif expires_ts and expires_ts > now_ms:
            cand = expires_ts
        if cand and (best is None or cand < best):
            best = cand
    return best


def _as_int(v, default: int = 0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


_MS_TLS = threading.local()


def _record_ms_token(tok: str) -> None:
    _MS_TLS.token = str(tok or "")


def get_ms_token() -> str:
    return str(getattr(_MS_TLS, "token", "") or "")


def _csrf_from_cookie(cookie: str) -> str:
    for part in str(cookie or "").split(";"):
        p = part.strip()
        if p.startswith("passport_csrf_token=") or p.startswith("passport_csrf_token_default="):
            return p.split("=", 1)[1].strip()
    return ""


def _ms_token_from_cookie(cookie: str) -> str:
    for part in str(cookie or "").split(";"):
        p = part.strip()
        if p.startswith("msToken="):
            return p.split("=", 1)[1].strip()
    return ""


def desktop_runtime_cfg(settings: dict | None = None) -> dict:
    s = dict(settings or {})
    pc_ver = str(os.environ.get("DOUBAO_PC_VERSION") or s.get("pc_version") or DEFAULT_PC_VERSION).strip()
    rt_ver = str(os.environ.get("DOUBAO_RUNTIME_VERSION") or s.get("runtime_version") or DEFAULT_RUNTIME_VERSION).strip()
    nums = [int(x) for x in re.findall(r"\d+", pc_ver)[:3]] or [2, 43, 6]
    while len(nums) < 3:
        nums.append(0)
    vc = str(os.environ.get("DOUBAO_VERSION_CODE") or s.get("version_code") or (nums[0] * 10000 + nums[1] * 100 + nums[2])).strip()
    device_id = str(os.environ.get("DOUBAO_DEVICE_ID") or s.get("device_id") or "").strip()
    install_id = str(os.environ.get("DOUBAO_INSTALL_ID") or s.get("install_id") or "").strip()
    return {"pc_version": pc_ver, "runtime_version": rt_ver, "version_code": vc, "device_id": device_id, "install_id": install_id}


def _http_post(path: str, cookie: str, payload: dict, seed: str, timeout: float, *,
               desktop: bool = False, use_ms_token: bool = False, settings: dict | None = None) -> tuple[int, dict]:
    _record_refreshed_cookie("")
    _record_refreshed_cookie_exp(None)
    if desktop:
        dcfg = desktop_runtime_cfg(settings)
        dev_id = dcfg["device_id"] or device_ids(seed).get("web_id", "")
        dids = device_ids(seed)
        params = {
            "version_code": dcfg["version_code"],
            "language": "zh",
            "device_platform": "web",
            "doubao_device_platform": "desktop",
            "aid": DESKTOP_AID,
            "real_aid": DESKTOP_AID,
            "os": "windows",
            "pkg_type": "release_version",
            "pc_version": dcfg["pc_version"],
            "doubao_pc_version": dcfg["pc_version"],
            "region": "CN",
            "sys_region": "CN",
            "samantha_web": "1",
            "web_platform": "desktop",
            "use-olympus-account": "1",
            "runtime": "web",
            "runtime_version": dcfg["runtime_version"],
            "client_platform": "pc_client",
            "channel": "win",
            "device_id": dev_id,
            "web_id": dids.get("web_id", dev_id),
            "tea_uuid": dids.get("tea_uuid", ""),
        }
        if dcfg["install_id"]:
            params["iid"] = dcfg["install_id"]
        ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              f"(KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36 SamanthaDoubao/{dcfg['pc_version']}")
        headers = {
            "Cookie": cookie,
            "Content-Type": "application/json",
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://www.doubao.com/",
            "Origin": "https://www.doubao.com",
            "User-Agent": ua,
            "Agw-Js-Conv": "str",
        }
        csrf = _csrf_from_cookie(cookie)
        if csrf:
            headers["x-tt-passport-csrf-token"] = csrf
    else:
        params = dict(COMMON_PARAMS)
        params.update(device_ids(seed))
        params.update({"device_id": "", "region": "", "sys_region": ""})
        headers = {
            "Cookie": cookie,
            "Content-Type": "application/json",
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://www.doubao.com/pc/agent-explore",
            "Origin": "https://www.doubao.com",
            "User-Agent": UA,
        }

    if use_ms_token:
        tok = get_ms_token() or _ms_token_from_cookie(cookie)
        if tok:
            params["msToken"] = tok

    url = api_base() + path + "?" + urllib.parse.urlencode(params)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST", headers=headers)
    sc_headers = []
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            try:
                sc_headers = resp.headers.get_all("Set-Cookie") or []
            except Exception:
                sc_headers = []
            x_ms = resp.headers.get("x-ms-token") if resp.headers else None
            if x_ms:
                _record_ms_token(x_ms)
            _record_refreshed_cookie(_merge_set_cookie(cookie, sc_headers))
            exp_ms = _extract_session_expire_ms(sc_headers)
            if exp_ms:
                _record_refreshed_cookie_exp(exp_ms)
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        try:
            raw = exc.read()
        except Exception:
            raw = b""
        finally:
            try:
                exc.close()
            except Exception:
                pass
    except (urllib.error.URLError, TimeoutError, socket.timeout, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise ApiError(f"网络错误：{reason}") from None
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        raise ApiError(f"HTTP {status} 返回的不是 JSON") from None
    if not isinstance(data, dict):
        raise ApiError(f"HTTP {status} 返回结构异常")
    merged_for_ms = _merge_set_cookie(cookie, sc_headers) if sc_headers else ""
    if merged_for_ms:
        ck_ms = _ms_token_from_cookie(merged_for_ms)
        if ck_ms and not get_ms_token():
            _record_ms_token(ck_ms)
    return status, data


def query_detail(cookie: str, seed: str, timeout: float = TIMEOUT_DEFAULT) -> dict:
    """只读：查任务面板。网络/结构异常抛 ApiError。"""
    _, body = _http_post(DETAIL_PATH, cookie, {"campaign_group_code": CAMPAIGN_GROUP}, seed, timeout)
    code = _as_int(body.get("code"), -1)
    msg = str(body.get("msg") or body.get("message") or "")
    if code == CODE_LOGIN_INVALID:
        return {"state": "auth_expired", "code": code, "msg": msg}
    if code != CODE_OK:
        return {"state": "detail_error", "code": code, "msg": msg}
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    tasks = data.get("tasks") if isinstance(data.get("tasks"), list) else []
    task = None
    for t in tasks:
        if isinstance(t, dict) and t.get("task_kind") == "daily_signin":
            task = t
            break
    if task is None:
        kinds = sorted({str(t.get("task_kind")) for t in tasks if isinstance(t, dict) and t.get("task_kind")})
        return {"state": "no_task", "kinds": kinds, "task_count": len(tasks)}
    dc = task.get("daily_checkin") if isinstance(task.get("daily_checkin"), dict) else {}
    reward = dc.get("reward") if isinstance(dc.get("reward"), dict) else {}
    prog = data.get("progress") if isinstance(data.get("progress"), dict) else {}
    checked = dc.get("checked_in_today") is True
    return {
        "state": "already" if checked else "ready",
        "continuous_days": _as_int(dc.get("continuous_days")),
        "total_days": _as_int(dc.get("total_days")),
        "reward_amount": _as_int(reward.get("reward_amount")),
        "total_amount": _as_int(prog.get("total_amount")),
    }


def _num(v, default=0.0):
    try:
        if isinstance(v, str):
            v = v.replace(",", "").strip()
        return float(v)
    except (TypeError, ValueError):
        return default


def _parse_quota_buckets(qdata: dict) -> tuple[list[dict], int | None]:
    buckets = []
    avail_total = None
    qdata = qdata or {}
    if qdata.get("total_remaining_amount") is not None:
        avail_total = int(round(_num(qdata.get("total_remaining_amount"))))
    now_ms = int(time.time() * 1000)
    groups = qdata.get("groups") if isinstance(qdata.get("groups"), list) else []
    for g in groups:
        items = g.get("items") if isinstance(g, dict) and isinstance(g.get("items"), list) else []
        for it in items:
            if not isinstance(it, dict):
                continue
            tot = int(round(_num(it.get("total_amount"))))
            used = int(round(_num(it.get("used_amount"))))
            rem = max(0, tot - used)
            end_ms = it.get("end_time")
            try:
                end_ms = float(end_ms) if end_ms not in (None, "") else None
            except (TypeError, ValueError):
                end_ms = None
            try:
                end_dt = datetime.fromtimestamp(end_ms / 1000, TZ8) if end_ms else None
            except (OverflowError, OSError, ValueError):
                end_ms, end_dt = None, None
            days_left = round((end_ms - now_ms) / 86400000.0, 1) if end_ms else None
            if rem <= 0:
                st_label, st_kind = "已用完", "used"
            elif days_left is not None and days_left <= 7:
                st_label = "明天到期" if days_left <= 1.2 else f"{max(1, int(round(days_left)))} 天后到期"
                st_kind = "urgent"
            else:
                st_label = f"{int(round(days_left))} 天后到期" if days_left is not None else "有效"
                st_kind = "ok"
            buckets.append({
                "name": str(it.get("display_name") or "赠送额度"),
                "total": tot,
                "used": used,
                "remaining": rem,
                "end_ms": end_ms,
                "end_text": end_dt.strftime("%Y-%m-%d %H:%M") if end_dt else "—",
                "days_left": days_left,
                "status_label": st_label,
                "status_kind": st_kind,
            })
    buckets.sort(key=lambda b: (b["end_ms"] or 10**15, 0 if b["remaining"] > 0 else 1))
    return buckets, avail_total


def _summarize_buckets(buckets: list[dict]) -> str:
    first_live = next((b for b in buckets if b["remaining"] > 0), None)
    if not first_live:
        return ""
    return f"{first_live['end_text']}（{first_live['status_label']}）"


def query_quota_balance(cookie: str, seed: str, timeout: float = TIMEOUT_DEFAULT) -> dict:
    """只读：仅查当前可用赠送额度与逐笔过期明细（供签到后同步余额）。"""
    _, qb = _http_post(QUOTA_DETAIL_PATH, cookie, {"product_line": "membership"}, seed, timeout)
    qdata = qb.get("data") if isinstance(qb.get("data"), dict) else {}
    buckets, avail_total = _parse_quota_buckets(qdata)
    return {"available_total": avail_total, "buckets": buckets, "earliest_expiry_text": _summarize_buckets(buckets)}


def query_reward_panel(cookie: str, seed: str, timeout: float = TIMEOUT_DEFAULT) -> dict:
    """只读：一次查齐豆包签到状态、今日奖励、可用赠送额度、逐笔过期时间与里程碑进度（绝不写）。

    面板查询包含 detail -> quota detail -> quota summary 三次上游请求；上游可能在任一响应里滚动续期
    Cookie/过期时间。必须把最新 Cookie 传给后续请求，并在结束时把累计到的最新值写回线程本地，
    供 bridge 层 pop_refreshed_cookie()/pop_refreshed_cookie_exp() 取走持久化（不能只保留最后一次的返回）。
    """
    orig_cookie = str(cookie or "")
    cur_cookie = orig_cookie
    exp_box = [None]

    def _sync_refresh():
        nonlocal cur_cookie
        try:
            nck = pop_refreshed_cookie()
        except Exception:
            nck = ""
        if nck:
            cur_cookie = nck
        try:
            nexp = pop_refreshed_cookie_exp()
        except Exception:
            nexp = None
        if nexp:
            exp_box[0] = nexp

    def _publish_refresh():
        if cur_cookie and cur_cookie != orig_cookie:
            _record_refreshed_cookie(cur_cookie)
        if exp_box[0]:
            _record_refreshed_cookie_exp(exp_box[0])

    try:
        _, body = _http_post(DETAIL_PATH, cur_cookie, {"campaign_group_code": CAMPAIGN_GROUP}, seed, timeout)
        _sync_refresh()
        code = _as_int(body.get("code"), -1)
        msg = str(body.get("msg") or body.get("message") or "")
        if code == CODE_LOGIN_INVALID:
            return {"ok": False, "detail_state": "auth_expired", "msg": msg or "登录失效", "code": code}
        if code != CODE_OK:
            return {"ok": False, "detail_state": "detail_error", "msg": f"面板异常 code {code} {msg}", "code": code}

        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        tasks = data.get("tasks") if isinstance(data.get("tasks"), list) else []
        task = next((t for t in tasks if isinstance(t, dict) and t.get("task_kind") == "daily_signin"), None)
        if task is None:
            return {"ok": False, "detail_state": "no_task", "msg": "该账号无每日签到任务"}

        dc = task.get("daily_checkin") if isinstance(task.get("daily_checkin"), dict) else {}
        rw_obj = dc.get("reward") if isinstance(dc.get("reward"), dict) else {}
        prog = data.get("progress") if isinstance(data.get("progress"), dict) else {}
        checked = dc.get("checked_in_today") is True

        milestones = []
        ms_raw = data.get("milestones") if isinstance(data.get("milestones"), list) else []
        for m in ms_raw:
            if not isinstance(m, dict):
                continue
            rs = m.get("reward_summaries") if isinstance(m.get("reward_summaries"), list) else []
            rw = 0
            for item in rs:
                if isinstance(item, dict) and item.get("reward_amount"):
                    rw = _as_int(item.get("reward_amount"))
                    break
            milestones.append({
                "title": str(m.get("title") or ""),
                "subtitle": str(m.get("subtitle") or ""),
                "threshold": _as_int(m.get("milestone_threshold")),
                "reward_amount": rw,
                "task_status": _as_int(m.get("task_status")),
            })
        milestones.sort(key=lambda x: x["threshold"])

        out = {
            "ok": True,
            "detail_state": "already" if checked else "ready",
            "checked_in_today": checked,
            "continuous_days": _as_int(dc.get("continuous_days")),
            "total_days": _as_int(dc.get("total_days")),
            "today_reward": _as_int(rw_obj.get("reward_amount")),
            "progress_total": _as_int(prog.get("total_amount")),
            "milestones": milestones,
            "msg": "",
        }

        try:
            _, qb = _http_post(QUOTA_DETAIL_PATH, cur_cookie, {"product_line": "membership"}, seed, timeout)
            _sync_refresh()
            qdata = qb.get("data") if isinstance(qb.get("data"), dict) else {}
            buckets, avail_total = _parse_quota_buckets(qdata)
            out["buckets"] = buckets
            out["available_total"] = avail_total
            out["earliest_expiry_text"] = _summarize_buckets(buckets)
        except ApiError as exc:
            out["buckets"] = []
            out["available_total"] = None
            out["earliest_expiry_text"] = ""
            out["quota_error"] = str(exc)[:120]

        try:
            _, qs = _http_post(QUOTA_SUMMARY_PATH, cur_cookie, {"product_line": "membership"}, seed, timeout)
            _sync_refresh()
            sub = ((qs.get("data") or {}).get("current_subscription") or {}).get("display") or {}
            out["plan_name"] = str(sub.get("short_name") or sub.get("product_name") or "")
        except ApiError:
            out["plan_name"] = ""
        return out
    finally:
        _publish_refresh()


def _find_landing_card_ids(data) -> tuple[str, str]:
    """从 landing/get 响应里尽力提取 card_id 与 button_id（找不到用官方 daily_signin / checkin 兜底）。"""
    found_card = ""
    found_btn = ""

    def walk(node, inside_card=False):
        nonlocal found_card, found_btn
        if isinstance(node, dict):
            dc_code = str(node.get("card_code") or node.get("code") or node.get("task_code") or "")
            is_card = inside_card or dc_code == "daily_signin" or "daily_checkin" in node
            cid = node.get("card_id")
            if is_card and cid and not found_card:
                found_card = str(cid)
            bid = node.get("button_id")
            if bid and not found_btn:
                found_btn = str(bid)
            for v in node.values():
                walk(v, is_card)
        elif isinstance(node, list):
            for v in node:
                walk(v, inside_card)

    walk(data)
    return found_card or "daily_signin", found_btn or "checkin"


PROOT_ROOTFS_TMP_CANDIDATES = (
    "/data/data/com.termux/files/usr/var/lib/proot-distro/containers/ubuntu/rootfs/tmp",
    "/data/data/com.termux/files/usr/var/lib/proot-distro/installed-rootfs/ubuntu/tmp",
)
PROOT_DISTRO_BIN = "/data/data/com.termux/files/usr/bin/proot-distro"


def _proot_rootfs_tmp() -> str | None:
    for p in PROOT_ROOTFS_TMP_CANDIDATES:
        if os.path.isdir(p):
            return p
    return None


def _run_browser_signer_cold(cookie: str, expected_uid: str = "", settings: dict | None = None,
                             timeout: float = TIMEOUT_DEFAULT, intercept_mode: str = "") -> tuple[dict | None, bool]:
    """在 vivo proot Ubuntu 内调用真 Chrome 浏览器签到脚本 doubao_browser_sign.mjs。
    返回 (result_dict_or_None, write_dispatched)。Cookie 经 proot /tmp 下 0600 临时文件传递，用完即删。
    """
    if "unittest" in sys.modules and os.environ.get("DB_ALLOW_REAL_BROWSER_IN_TEST") != "1":
        raise ApiError("单测环境默认禁用真实浏览器（0 写请求）")
    settings = settings or {}
    rootfs_tmp = _proot_rootfs_tmp()
    if rootfs_tmp is None:
        raise ApiError("未找到 vivo proot Ubuntu 的 /tmp 目录（浏览器签到需要 proot 环境）")

    script_src = Path(os.environ.get("DOUBAO_SIGN_MJS") or (Path(__file__).resolve().parent / "doubao_browser_sign.mjs"))
    if not script_src.is_file():
        raise ApiError(f"浏览器签到脚本不存在：{script_src}")
    script_text = script_src.read_text(encoding="utf-8")

    b_timeout = float(settings.get("browser_sign_timeout_seconds") or 95)
    b_timeout = max(20.0, min(120.0, b_timeout))

    fd_cfg, cfg_host = tempfile.mkstemp(prefix=".dbsign-cfg-", suffix=".json", dir=rootfs_tmp)
    os.chmod(cfg_host, 0o600)
    fd_js, js_host = tempfile.mkstemp(prefix=".dbsign-js-", suffix=".mjs", dir=rootfs_tmp)
    os.chmod(js_host, 0o600)
    try:
        with os.fdopen(fd_cfg, "w", encoding="utf-8") as fh:
            json.dump({
                "cookie": cookie,
                "expected_uid": expected_uid,
                "initial_ms_token": _ms_token_from_cookie(cookie),
                "intercept_mode": intercept_mode,
            }, fh, ensure_ascii=False)
        with os.fdopen(fd_js, "w", encoding="utf-8") as fh:
            fh.write(script_text)

        proc_args = [
            PROOT_DISTRO_BIN, "login", "ubuntu", "--",
            "/usr/local/bin/node", "/tmp/" + os.path.basename(js_host), "/tmp/" + os.path.basename(cfg_host),
        ]
        proc = subprocess.Popen(proc_args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8", errors="replace")
        try:
            out, err = proc.communicate(timeout=b_timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                out, err = proc.communicate(timeout=10)
            except Exception:
                out, err = "", ""
            combined = (out or "") + "\n" + (err or "")
            return None, ("WRITE_DISPATCHED:1" in combined)

        combined = (out or "") + "\n" + (err or "")
        dispatched = "WRITE_DISPATCHED:1" in combined
        result = None
        for line in (out or "").splitlines():
            if line.startswith("SIGN_RESULT_JSON:"):
                try:
                    obj = json.loads(line[len("SIGN_RESULT_JSON:"):])
                    if isinstance(obj, dict) and obj.get("state"):
                        result = obj
                except ValueError:
                    pass
        return result, dispatched
    finally:
        for p in (cfg_host, js_host):
            try:
                os.unlink(p)
            except OSError:
                pass


# --------------------------------------------------------------------------
# 常驻预热浏览器 Worker 客户端（复用 Chrome 与预热页面，消除每次冷启动开销）
# 安全：请求超时但可能已发出写请求时绝不自动回退重发（保守返回 write_unknown）；
#       仅连接未建立（请求根本没到 Worker）时才允许回退冷启动脚本。
# --------------------------------------------------------------------------

class _WorkerUnavailable(Exception):
    pass


def _sign_worker_script() -> Path:
    return Path(os.environ.get("DOUBAO_SIGN_WORKER_MJS") or (Path(__file__).resolve().parent / "doubao_sign_worker.mjs"))


def _sign_worker_state_dir() -> Path:
    # 与 doubao_core 的 home_dir 保持一致（默认仓库 state/doubao，可由 set_home_dir / DOUBAO_CHECKIN_HOME 覆写），
    # 保证 wbdash 绑定目录、CLI 子进程与临时脚本共用同一锁与状态文件。
    return Path(home_dir())


def _sign_worker_state_path() -> Path:
    return _sign_worker_state_dir() / "sign_worker.json"


def _sign_worker_http(port: int, token: str, method: str, path: str, payload: dict | None = None, timeout: float = 5.0) -> dict:
    data = None
    headers = {"Authorization": "Bearer " + token}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"http://127.0.0.1:{int(port)}{path}", data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
    obj = json.loads(raw or "{}")
    if not isinstance(obj, dict):
        raise ValueError("worker response is not an object")
    return obj


def _worker_probe(meta: dict) -> bool:
    try:
        h = _sign_worker_http(int(meta.get("port") or 0), str(meta.get("token") or ""), "GET", "/health", timeout=2.0)
        return bool(h.get("ok"))
    except Exception:
        return False


def _ensure_sign_worker(settings: dict | None = None) -> dict:
    import secrets
    settings = settings or {}
    if "unittest" in sys.modules and os.environ.get("DB_ALLOW_REAL_BROWSER_IN_TEST") != "1":
        raise _WorkerUnavailable("unittest 环境禁用真实浏览器 worker")
    if settings.get("browser_sign_worker_enabled", True) is False:
        raise _WorkerUnavailable("worker disabled by settings")
    script_path = _sign_worker_script()
    if not script_path.is_file() or not os.path.isfile(PROOT_DISTRO_BIN):
        raise _WorkerUnavailable("worker script or proot-distro missing")
    st = script_path.stat().st_mtime_ns
    sf = _sign_worker_state_path()
    old_meta = None
    try:
        m = json.loads(sf.read_text(encoding="utf-8"))
        if isinstance(m, dict):
            old_meta = m
            if int(m.get("script_mtime") or 0) == st and m.get("port") and m.get("token") and _worker_probe(m):
                return m
    except Exception:
        pass

    lock_path = _sign_worker_state_dir() / "logs" / "sign_worker_start.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    import fcntl
    with open(lock_path, "a+") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            try:
                m = json.loads(sf.read_text(encoding="utf-8"))
                if isinstance(m, dict) and int(m.get("script_mtime") or 0) == st and _worker_probe(m):
                    return m
            except Exception:
                pass

            if old_meta and int(old_meta.get("script_mtime") or 0) != st and old_meta.get("port") and old_meta.get("token"):
                try:
                    _sign_worker_http(int(old_meta["port"]), str(old_meta["token"]), "POST", "/shutdown", {}, timeout=2.0)
                except Exception:
                    pass

            rootfs_tmp = _proot_rootfs_tmp()
            if not rootfs_tmp:
                raise _WorkerUnavailable("proot rootfs tmp missing")
            token = secrets.token_hex(24)
            tag = secrets.token_hex(6)
            try:
                idle_sec = float(settings.get("browser_sign_worker_idle_seconds") or 600)
            except (TypeError, ValueError):
                idle_sec = 600.0
            idle_ms = int(idle_sec * 1000)
            idle_ms = max(60000, min(3600000, idle_ms))

            fd_t, tok_host = tempfile.mkstemp(prefix=".dbsign-wtok-", suffix=".json", dir=rootfs_tmp)
            os.chmod(tok_host, 0o600)
            with os.fdopen(fd_t, "w", encoding="utf-8") as fh:
                json.dump({"token": token}, fh)
            tok_proot = "/tmp/" + os.path.basename(tok_host)

            log_p = _sign_worker_state_dir() / "logs" / "sign_worker.log"
            try:
                if log_p.exists() and log_p.stat().st_size > 2 * 1024 * 1024:
                    os.truncate(log_p, 0)
            except OSError:
                pass
            lfh = open(log_p, "ab")
            try:
                proc = subprocess.Popen(
                    [PROOT_DISTRO_BIN, "login", "ubuntu", "--", "/usr/local/bin/node", str(script_path),
                     "--config-file", tok_proot, "--idle-ms", str(idle_ms), "--tag", tag, "--state-file", str(sf)],
                    stdin=subprocess.DEVNULL, stdout=lfh, stderr=subprocess.STDOUT,
                    start_new_session=True, close_fds=True,
                )
            finally:
                lfh.close()

            meta = None
            deadline = time.time() + 22.0
            while time.time() < deadline:
                try:
                    m = json.loads(sf.read_text(encoding="utf-8"))
                    if isinstance(m, dict) and m.get("tag") == tag and int(m.get("port") or 0) > 0:
                        cand = {"port": int(m["port"]), "token": str(m.get("token") or token), "tag": tag, "script_mtime": st}
                        if _worker_probe(cand):
                            meta = cand
                            break
                except Exception:
                    pass
                time.sleep(0.25)

            try:
                if os.path.exists(tok_host):
                    os.unlink(tok_host)
            except OSError:
                pass

            if meta is None:
                try:
                    if sf.exists():
                        cur = json.loads(sf.read_text(encoding="utf-8"))
                        if cur.get("tag") == tag:
                            sf.unlink()
                except Exception:
                    pass
                try:
                    proc.kill()
                except Exception:
                    pass
                raise _WorkerUnavailable("worker 启动握手超时")
            try:
                sf.write_text(json.dumps(meta), encoding="utf-8")
                os.chmod(sf, 0o600)
            except Exception:
                pass
            return meta
        finally:
            try:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass


def _cookie_sessionid(cookie: str) -> str:
    for part in (cookie or '').split(';'):
        k, sep, v = part.strip().partition('=')
        if sep and k == 'sessionid':
            return v.strip()
    return ''


def _sign_via_worker(cookie: str, expected_uid: str, settings: dict | None,
                     intercept_mode: str, b_timeout: float) -> tuple[dict | None, bool]:
    import hashlib
    import socket
    meta = _ensure_sign_worker(settings)
    port, token = int(meta["port"]), str(meta["token"])
    _sid = _cookie_sessionid(cookie) or cookie
    key = hashlib.sha256(_sid.encode('utf-8')).hexdigest()[:16]
    budget_ms = max(15000, min(65000, int(b_timeout * 1000) - 12000))
    d0 = -1
    try:
        d0 = int(_sign_worker_http(port, token, "GET", "/health", timeout=2.0).get("dispatched_total", -1))
    except Exception:
        d0 = -1
    payload = {"account_key": key, "cookie": cookie, "expected_uid": str(expected_uid or ""),
               "intercept_mode": str(intercept_mode or ""), "budget_ms": budget_ms}
    try:
        resp = _sign_worker_http(port, token, "POST", "/sign", payload, timeout=b_timeout)
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", None)
        if isinstance(reason, (ConnectionRefusedError, ConnectionAbortedError, socket.gaierror)) or getattr(reason, "errno", None) == 111:
            raise _WorkerUnavailable(str(exc))
        return _worker_timeout_reconcile(port, token, d0)
    except (TimeoutError, socket.timeout):
        return _worker_timeout_reconcile(port, token, d0)
    if not resp.get("state"):
        if resp.get("dispatched"):
            return None, True
        return {"state": "read_failed", "code": -1, "msg": str(resp.get("msg") or resp.get("error") or "worker 返回异常（未发送写请求）")}, False
    return resp, bool(resp.get("dispatched"))


def _worker_timeout_reconcile(port: int, token: str, d0: int) -> tuple[dict | None, bool]:
    """客户端超时：先立刻撤销出口放行闸（阻止迟到写包），再核对真实放行计数。""" 
    try:
        _sign_worker_http(port, token, "POST", "/cancel", {}, timeout=2.0)
    except Exception:
        pass
    time.sleep(0.3)
    try:
        d1 = int(_sign_worker_http(port, token, "GET", "/health", timeout=2.0).get("dispatched_total", -1))
    except Exception:
        return None, True
    if d0 >= 0 and d1 >= 0 and d1 == d0:
        return {"state": "read_failed", "code": -1,
                "msg": "签到执行超时（已撤销出口放行闸并核实 0 个签到写请求外发）"}, False
    return None, True


def warm_sign_accounts(accounts: list, settings: dict | None = None, timeout_each: float = 75.0) -> dict:
    """后台预热若干账号的浏览器页面与签名钩子（只做只读准备，绝不发签到写请求）。"""
    import hashlib
    if "unittest" in sys.modules and os.environ.get("DB_ALLOW_REAL_BROWSER_IN_TEST") != "1":
        return {"warmed": []}
    warmed = []
    meta = _ensure_sign_worker(settings)
    for a in accounts or []:
        if a.get("enabled") is False or not a.get("cookie"):
            continue
        expected_uid = str(a.get("uid") or "")
        _sid = _cookie_sessionid(str(a.get('cookie') or '')) or str(a.get('cookie') or '')
        key = hashlib.sha256(_sid.encode('utf-8')).hexdigest()[:16]
        try:
            r = _sign_worker_http(int(meta["port"]), str(meta["token"]), "POST", "/warm",
                                  {"account_key": key, "cookie": a["cookie"], "expected_uid": expected_uid},
                                  timeout=timeout_each)
            warmed.append({"name": a.get("name"), "ok": bool(r.get("ok")), "warm": bool(r.get("warm")), "ms": r.get("total_ms")})
        except Exception as exc:
            warmed.append({"name": a.get("name"), "ok": False, "err": str(exc)[:80]})
    return {"warmed": warmed}


def _run_browser_signer(cookie: str, expected_uid: str = "", settings: dict | None = None,
                        timeout: float = TIMEOUT_DEFAULT, intercept_mode: str = "") -> tuple[dict | None, bool]:
    """优先走常驻预热 Worker；请求未到达 Worker（连接未建立/Worker 未启动）时回退单次冷启动脚本。"""
    settings = settings or {}
    if settings.get("browser_sign_worker_enabled", True) is not False:
        b_timeout = max(20.0, min(150.0, float(settings.get("browser_sign_timeout_seconds") or 80)))
        try:
            return _sign_via_worker(cookie, expected_uid, settings, intercept_mode, b_timeout)
        except _WorkerUnavailable:
            pass
    return _run_browser_signer_cold(cookie, expected_uid=expected_uid, settings=settings, timeout=timeout, intercept_mode=intercept_mode)


def post_checkin(cookie: str, seed: str, timeout: float = TIMEOUT_DEFAULT, settings: dict | None = None,
                 expected_uid: str = "", intercept_mode: str = "") -> dict:
    """真浏览器页内原生签名签到（UID校验 -> msToken 预热 -> detail 复查 -> bdms 签 a_bogus -> 单次 checkin）。
    写前安全条件不满足时返回 read_failed（未发写请求）；触发 710010702 返回 risk_fused（只记状态，不锁当天）。
    """
    try:
        result, dispatched = _run_browser_signer(
            cookie, expected_uid=expected_uid, settings=settings, timeout=timeout, intercept_mode=intercept_mode
        )
    except ApiError as exc:
        return {"state": "read_failed", "code": -1, "msg": f"浏览器签到未启动（未发送写请求）：{exc}"}
    if isinstance(result, dict) and result.get("state"):
        if result["state"] == "no_activity":
            result["state"] = "risk_fused"
            result["code"] = result.get("code") or CODE_NO_ACTIVITY
        if result["state"] == "auth_expired" and not dispatched:
            # 浏览器内会话/页面瞬时失败绝不能让账号直接进入「登录失效」终态：用 HTTP 只读详情复核一次
            chk_st = ""
            try:
                chk = query_detail(cookie, seed, min(max(float(timeout or TIMEOUT_DEFAULT), 3.0), 10.0))
                chk_st = str((chk or {}).get("state") or "")
            except Exception:
                chk_st = ""
            if chk_st == "already":
                return {"state": "already", "code": 0, "msg": "浏览器会话核验异常，但 HTTP 复核确认今日已签（未重复领取）"}
            if chk_st == "no_task":
                return {"state": "no_task", "code": 0, "msg": "浏览器会话核验异常，但 HTTP 复核确认账号无每日签到任务"}
            if chk_st == "ready":
                return {"state": "read_failed", "code": -1,
                        "msg": "浏览器内登录态查询瞬时失败，但 HTTP 只读复核正常（今日未签），按可重试失败处理，未发送签到写请求"}
            if chk_st != "auth_expired":
                return {"state": "read_failed", "code": -1,
                        "msg": "浏览器内登录态查询异常且 HTTP 复核未完成，按可重试失败处理（未发送签到写请求）"}
        return result
    if not dispatched:
        return {"state": "read_failed", "code": -1, "msg": "浏览器签到在发出写请求前中止，未向豆包发送签到请求"}
    return {"state": "write_unknown", "code": -1, "msg": "浏览器签到发出写请求后超时或进程异常，结果未知，下个排程时点再核实"}


# --------------------------------------------------------------------------
# 每日账本（防止重复领取 / 重复写失败）
# --------------------------------------------------------------------------

def ledger_file(day: str) -> Path:
    return data_dir() / "ledger" / f"{day}.json"


def load_ledger(day: str) -> dict:
    p = ledger_file(day)
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("accounts"), dict):
                return data
        except (OSError, ValueError):
            pass
    return {"date": day, "accounts": {}}


def save_ledger(ledger: dict) -> None:
    p = ledger_file(ledger["date"])
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".ledger-", suffix=".tmp", dir=str(p.parent))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(ledger, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_name, str(p))
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


# --------------------------------------------------------------------------
# 签到明细流水（JSON Lines 追加写，跨进程安全，供详情页「签到记录」与流水查询）
# --------------------------------------------------------------------------

def event_file(day: str) -> Path:
    return data_dir() / "events" / f"{day}.jsonl"


def append_event(ev: dict) -> None:
    try:
        ts = now().isoformat(timespec="seconds")
        row = dict(ev or {})
        row.setdefault("ts", ts)
        row.setdefault("name", "?")
        row.setdefault("action", "auto")
        row.setdefault("result", "?")
        day = str(row["ts"])[:10]
        p = event_file(day)
        p.parent.mkdir(parents=True, exist_ok=True)
        line = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
        fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except Exception:
        # 流水落盘失败绝不阻断签到主流程
        pass


def read_events(days: int = 30, name: str | None = None, limit: int = 80) -> list[dict]:
    out = []
    today_d = now().date()
    ldir = data_dir() / "ledger"
    legacy_added = False
    for i in range(max(1, days)):
        d_str = (today_d - timedelta(days=i)).strftime("%Y-%m-%d")
        p = event_file(d_str)
        if p.is_file():
            try:
                raw_lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                raw_lines = []
            for ln in raw_lines:
                try:
                    r = json.loads(ln)
                    if isinstance(r, dict) and (not name or r.get("name") == name):
                        out.append(r)
                except ValueError:
                    continue
    out.sort(key=lambda r: str(r.get("ts") or ""), reverse=True)
    # 兼容：上线前账本 history 里已有、但流水文件里尚未记录的早期签到记录（如今天的 12:19 首次记录）
    try:
        ledger_extra = []
        seen_keys = set()
        for r in out:
            seen_keys.add((str(r.get("ts") or "")[:16], str(r.get("name") or ""), str(r.get("result") or "")))
        for i in range(min(max(1, days), 30)):
            d_str = (today_d - timedelta(days=i)).strftime("%Y-%m-%d")
            lp = ledger_file(d_str)
            if not lp.is_file():
                continue
            led = load_ledger(d_str)
            for nm, ent in (led.get("accounts") or {}).items():
                if name and nm != name:
                    continue
                hist = ent.get("history") if isinstance(ent, dict) else None
                if not isinstance(hist, list):
                    continue
                for h in hist:
                    if not isinstance(h, dict):
                        continue
                    at = str(h.get("at") or "")[:19].replace("T", " ")
                    st_v = str(h.get("state") or "")
                    iso_key = at.replace(" ", "T")
                    if (iso_key[:16], nm, st_v) in seen_keys:
                        continue
                    seen_keys.add((iso_key[:16], nm, st_v))
                    label_map = {"claimed": "签到成功", "already": "今日已签", "ready": "今日未签", "auth_expired": "登录失效", "no_task": "无签到任务", "read_failed": "查询失败", "write_failed": "领取失败"}
                    ledger_extra.append({
                        "ts": at,
                        "name": nm,
                        "action": "legacy",
                        "result": st_v,
                        "reward": h.get("reward") if st_v == "claimed" else (ent.get("reward") if st_v == "already" else None),
                        "reward_gained": h.get("reward") if st_v == "claimed" else 0,
                        "continuous_days": h.get("continuous_days"),
                        "total_amount": h.get("total_amount"),
                        "msg": f"历史账本记录：{label_map.get(st_v, st_v)}",
                    })
        out.extend(ledger_extra)
        out.sort(key=lambda r: str(r.get("ts") or ""), reverse=True)
    except Exception:
        pass
    return out[:max(1, min(int(limit or 80), 300))]


def record(ledger: dict, name: str, state: str, **extra) -> dict:
    ent = ledger["accounts"].setdefault(name, {"attempts": 0, "history": []})
    ent["attempts"] = int(ent.get("attempts", 0)) + 1
    ent["status"] = state
    ent["terminal"] = state in TERMINAL_STATES
    ent["last_at"] = now().isoformat(timespec="seconds")
    for k, v in extra.items():
        if v is not None:
            ent[k] = v
    hist = ent.setdefault("history", [])
    hist.append({"at": ent["last_at"], "state": state, **{k: v for k, v in extra.items() if v is not None}})
    del hist[:-20]
    save_ledger(ledger)
    return ent


def prune_old_ledgers(keep_days: int = 60) -> None:
    """清理超过保留期的每日账本与签到流水文件（按文件名日期判断，不误删非日期文件）。"""
    cutoff = now() - timedelta(days=keep_days)
    targets = ((data_dir() / "ledger", "*.json"), (data_dir() / "events", "*.jsonl"))
    for d, pattern in targets:
        if not d.is_dir():
            continue
        for f in d.glob(pattern):
            try:
                if datetime.strptime(f.stem, "%Y-%m-%d").replace(tzinfo=TZ8) < cutoff:
                    f.unlink()
            except (ValueError, OSError):
                pass


# --------------------------------------------------------------------------
# 子命令
# --------------------------------------------------------------------------

def describe_result(state: str, info: dict | None = None) -> str:
    info = info or {}
    if state == "claimed":
        r = info.get("reward")
        return f"已领取 +{r} 额度" if r else "已领取"
    if state == "already":
        return "今日已签"
    if state == "no_task":
        kinds = info.get("kinds") or []
        extra = f"（现有任务：{'/'.join(kinds)}）" if kinds else ""
        return "这个账号没有每日签到任务" + extra
    if state == "auth_expired":
        return "登录失效 / Cookie 已过期（710012001），请重新登录 www.doubao.com 换 Cookie"
    if state == "no_activity":
        return "领取被拒（710010702），已记录，下一个排程时点继续尝试"
    if state == "risk_fused":
        return "领取被拒（710010702），已记录，下一个排程时点继续尝试"
    if state == "write_failed":
        return f"领取失败（code {info.get('code')} {info.get('msg', '')}），下一个排程时点继续尝试"
    if state == "write_unknown":
        return "领取请求异常，结果未知，下一个排程时点继续尝试"
    if state == "read_failed":
        return f"查询失败：{info.get('detail', '')}"
    if state == "detail_error":
        return f"任务面板异常（code {info.get('code')} {info.get('msg', '')}）"
    return STATE_LABELS.get(state, state)


def cmd_add(args) -> int:
    cfg = load_config()
    name = (args.name or "").strip()
    if not name:
        print("账号名不能为空：--name 主号")
        return 2

    raw = None
    if args.cookie:
        raw = args.cookie
    elif args.cookie_file:
        raw = Path(args.cookie_file).read_text(encoding="utf-8", errors="ignore")
    elif args.cookie_stdin:
        raw = sys.stdin.read()
    if not raw or not raw.strip():
        print("没有拿到 Cookie。三种给法：--cookie \"...\" / --cookie-file cookie.txt / --cookie-stdin（粘贴后 Ctrl-D）")
        return 2

    cookie = normalize_cookie(raw)
    if not cookie_looks_valid(cookie):
        print("这不像豆包登录 Cookie：缺 sessionid / sid_tt 等登录字段。")
        print("正确取法：浏览器登录 www.doubao.com → F12 → Network → 任意 www.doubao.com 请求 → Request Headers → 复制整条 Cookie")
        return 2

    accounts = cfg.setdefault("accounts", [])
    existing = next((a for a in accounts if a.get("name") == name), None)
    seed = existing.get("seed") if existing else None
    seed = seed or secrets.token_hex(8)

    if not args.no_verify:
        try:
            d = query_detail(cookie, seed)
        except ApiError as exc:
            print(f"[提醒] 暂时无法联网校验（{exc}），先保存；稍后用 status 复查。")
            d = {"state": "skip"}
        st = d["state"]
        if st == "auth_expired":
            print("Cookie 无效或已过期（710012001）。请重新登录 www.doubao.com 后复制新的 Cookie。")
            return 1
        if st == "no_task":
            msg = describe_result("no_task", d)
            print(f"校验结果：{msg}。")
            print("豆包「天天领额度」每日签到只对个人豆包账号开放，豆包工作版 / 飞书企业号没有这个任务。")
            if not args.force:
                print("没有保存。确认仍要加，请加 --force。")
                return 1
        elif st == "detail_error":
            print(f"[提醒] 任务面板返回异常码 {d.get('code')} {d.get('msg', '')}，先保存；稍后用 status 复查。")
        elif st == "ready":
            days = d.get("continuous_days") or 0
            print(f"校验通过：有每日签到任务，今日未签（当前连签 {days} 天，累计 {d.get('total_amount', 0)}）。")
        elif st == "already":
            days = d.get("continuous_days") or 0
            print(f"校验通过：有每日签到任务，今日已签（当前连签 {days} 天，累计 {d.get('total_amount', 0)}）。")

    if existing:
        existing.update({"cookie": cookie, "seed": seed, "updated_at": now().isoformat(timespec="seconds")})
    else:
        accounts.append({
            "name": name,
            "cookie": cookie,
            "seed": seed,
            "added_at": now().isoformat(timespec="seconds"),
        })
    save_config(cfg)
    print(f"已{'更新' if existing else '添加'}账号「{name}」，当前共 {len(accounts)} 个账号。")
    return 0


def cmd_list(args) -> int:
    cfg = load_config()
    accounts = cfg.get("accounts") or []
    if not accounts:
        print("还没有配置账号。用 add 添加，例如：")
        print("  python3 doubao_checkin.py add --name 主号 --cookie-stdin")
        return 0
    for i, a in enumerate(accounts, 1):
        ck = a.get("cookie", "")
        print(f"{i}. {a.get('name')}  cookie={len(ck)} 字符  添加于 {a.get('added_at', '-')}  更新于 {a.get('updated_at', '-')}")
    return 0


def cmd_remove(args) -> int:
    cfg = load_config()
    accounts = cfg.get("accounts") or []
    kept = [a for a in accounts if a.get("name") != args.name]
    if len(kept) == len(accounts):
        print(f"找不到账号「{args.name}」")
        return 1
    cfg["accounts"] = kept
    save_config(cfg)
    print(f"已删除账号「{args.name}」，剩 {len(kept)} 个账号。")
    return 0


def cmd_status(args) -> int:
    cfg = load_config()
    accounts = pick_accounts(cfg, args.account)
    if not accounts:
        print("还没有配置账号。先 add。")
        return 2
    timeout = float((cfg.get("settings") or {}).get("timeout_seconds", TIMEOUT_DEFAULT))
    bad = 0
    for i, acct in enumerate(accounts):
        if i:
            time.sleep(0.3)
        name = acct["name"]
        try:
            d = query_detail(acct["cookie"], seed_for(acct), timeout)
        except ApiError as exc:
            print(f"{name}  {STATE_LABELS['read_failed']}：{exc}")
            bad += 1
            continue
        st = d["state"]
        if st in ("ready", "already"):
            print(f"{name}  {STATE_LABELS[st]}  连签 {d.get('continuous_days', 0)} 天  累计 {d.get('total_amount', 0)} 额度"
                  f"  今日签到奖励 {d.get('reward_amount', 0)}")
        else:
            print(f"{name}  {describe_result(st, d)}")
            if st != "no_task":
                bad += 1
    return 0 if bad == 0 else 1


def cmd_run(args) -> int:
    cfg = load_config()
    accounts = pick_accounts(cfg, args.account)
    if not accounts:
        print("还没有配置账号。先 add。")
        return 2

    settings = cfg.get("settings") or {}
    timeout = float(settings.get("timeout_seconds", TIMEOUT_DEFAULT))
    interval = float(args.interval if args.interval is not None else settings.get("interval_seconds", INTERVAL_DEFAULT))
    day = today_key()
    ledger = load_ledger(day)
    lines = []
    ok = True
    processed = 0
    last_write_end = [0.0]

    run_source = "check" if args.dry else (os.environ.get("DB_RUN_SOURCE") or "auto")
    retry_mode = bool(getattr(args, "retry_pending", False))

    def rec(name: str, state: str, **extra):
        if not args.dry:
            record(ledger, name, state, **extra)

    def log_ev(name: str, result: str, msg: str, reward=None, reward_gained=0, continuous_days=None, total_amount=None, action=None):
        append_event({
            "name": name,
            "action": action or run_source,
            "result": result,
            "reward": reward,
            "reward_gained": reward_gained or 0,
            "continuous_days": continuous_days,
            "total_amount": total_amount,
            "msg": msg,
        })

    verified_meta = {}
    refreshed_cookies = {}

    def sync_cookie_after_request(name, current_cookie):
        rc = pop_refreshed_cookie()
        if rc and rc != current_cookie:
            refreshed_cookies[name] = rc
            return rc
        return current_cookie

    # 后台并行预热未签账号的浏览器与签名钩子（只读准备，不发写；已签终态账号不浪费资源预热）
    if not args.dry and settings.get("browser_sign_worker_enabled", True) is not False and ("unittest" not in sys.modules or os.environ.get("DB_ALLOW_REAL_BROWSER_IN_TEST") == "1"):
        candidates = []
        for _a in accounts:
            if _a.get("enabled") is False:
                continue
            _ent = ledger["accounts"].get(_a.get("name") or "")
            _st = str((_ent or {}).get("status") or "")
            if retry_mode and _st in ("claimed", "already", "no_task", "risk_fused", "write_failed", "write_unknown"):
                continue
            if _st not in TERMINAL_STATES:
                candidates.append(_a)
        if candidates:
            import threading as _th
            # 只预热首个待处理账号（worker 单 Chrome，多预热在切换账号时会被淘汰重建，反而浪费冷启动时间）
            _first = candidates[:1]
            _th.Thread(target=lambda: warm_sign_accounts(_first, settings), daemon=True).start()

    RETRY_SKIP_STATES = ("claimed", "already", "no_task", "risk_fused", "write_failed", "write_unknown")
    for acct in accounts:
        name = acct.get("name") or "?"
        if acct.get("enabled") is False:
            lines.append(f"{name}：已停用（跳过自动与手动签到，可在看板重新启用）")
            continue
        seed = seed_for(acct)
        refresh_checked = bool(getattr(args, "refresh_checked", False)) and not args.dry
        ent = ledger["accounts"].get(name)
        ent_status = str((ent or {}).get("status") or "")
        # 自动补签模式：只处理尚未成功且当天未尝试写入的账号；已领取/已签/已尝试写（风控或失败）一律让过，避免重复写
        if retry_mode and ent_status in RETRY_SKIP_STATES:
            continue
        # 自愈：账本记录登录失效，但 HTTP 只读复核能正常读到任务面板（旧版误判或用户已重新登录）→ 纠正误判后继续正常流程
        if ent_status == "auth_expired" and not args.dry:
            try:
                chk = query_detail(acct["cookie"], seed, timeout)
                acct["cookie"] = sync_cookie_after_request(name, acct["cookie"])
            except Exception:
                chk = None
            cst = str((chk or {}).get("state") or "")
            if cst == "already":
                ledger["accounts"].pop(name, None)
                rec(name, "already", continuous_days=chk.get("continuous_days"), total_amount=chk.get("total_amount"),
                    reward=chk.get("reward_amount"), total_days=chk.get("total_days"))
                verified_meta[name] = "already"
                lines.append(f"{name}：账本登录失效经 HTTP 复核恢复正常（今日已签，连签 {chk.get('continuous_days', 0)} 天，累计 {chk.get('total_amount', 0)} 额度）")
                log_ev(name, "already", "纠正账本误判登录失效：HTTP 复核今日已签", reward=chk.get("reward_amount"),
                       reward_gained=0, continuous_days=chk.get("continuous_days"), total_amount=chk.get("total_amount"))
                continue
            if cst == "no_task":
                ledger["accounts"].pop(name, None)
                rec(name, "no_task", detail=describe_result("no_task", chk))
                verified_meta[name] = "no_task"
                lines.append(f"{name}：账本登录失效经 HTTP 复核恢复正常（{describe_result('no_task', chk)}）")
                log_ev(name, "no_task", "纠正账本误判登录失效：HTTP 复核账号无每日签到任务")
                continue
            if cst == "ready":
                ledger["accounts"].pop(name, None)
                save_ledger(ledger)
                ent = None
                ent_status = ""
                lines.append(f"{name}：账本登录失效为误判或已重新登录，HTTP 复核正常（今日未签），继续处理")
                log_ev(name, "ready", "纠正账本误判登录失效：HTTP 复核正常（今日未签）")
        ent = ledger["accounts"].get(name)
        ent_status = str((ent or {}).get("status") or "")
        if retry_mode and ent_status in RETRY_SKIP_STATES:
            continue
        is_terminal_acct = bool(ent and ent_status in TERMINAL_STATES)
        if is_terminal_acct and not refresh_checked:
            if retry_mode:
                continue
            st_old = ent_status
            lbl_old = STATE_LABELS.get(st_old, st_old)
            skip_msg = f"今日已处理（{lbl_old}），跳过"
            lines.append(f"{name}：{skip_msg}")
            log_ev(name, st_old or "already", skip_msg, reward=ent.get("reward"), reward_gained=0,
                   continuous_days=ent.get("continuous_days"), total_amount=ent.get("total_amount"))
            continue

        processed += 1

        # ---- 第一步：只读 ----
        try:
            d = query_detail(acct["cookie"], seed, timeout)
            acct["cookie"] = sync_cookie_after_request(name, acct["cookie"])
        except ApiError as exc:
            rec(name, "read_failed", detail=str(exc))
            lines.append(f"{name}：{describe_result('read_failed', {'detail': str(exc)})}（下轮定时会再试）")
            log_ev(name, "read_failed", str(exc)[:100])
            ok = False
            continue

        verified_meta[name] = d["state"]

        st = d["state"]
        if st == "already":
            verified_meta[name] = "already"
            rec(name, "already",
                   continuous_days=d.get("continuous_days"), total_amount=d.get("total_amount"),
                   reward=d.get("reward_amount"), total_days=d.get("total_days"))
            cd_v = d.get("continuous_days", 0)
            rw_v = d.get("reward_amount", 0)
            lines.append(f"{name}：今日已签（今日奖励 {rw_v} 已入账，连签 {cd_v} 天，累计额度 {d.get('total_amount', 0)}）")
            log_ev(name, "already", f"已核实今日已签，{rw_v} 奖励已入账，连签 {cd_v} 天",
                   reward=rw_v, reward_gained=0, continuous_days=cd_v, total_amount=d.get("total_amount"))
            try:
                qb2 = query_quota_balance(acct["cookie"], seed, min(timeout, 6.0))
                acct["cookie"] = sync_cookie_after_request(name, acct["cookie"])
                ledger["accounts"][name]["available_total"] = qb2.get("available_total")
                save_ledger(ledger)
            except Exception:
                pass
        elif st == "no_task":
            rec(name, "no_task", detail=describe_result("no_task", d))
            log_ev(name, "no_task", "任务面板无每日签到（工作版/企业号无此玩法）")
            lines.append(f"{name}：{describe_result('no_task', d)}（工作版/企业号没有这个玩法，换个人账号）")
            # no_task 是账号本身没玩法，不算失败
        elif st == "auth_expired":
            verified_meta[name] = "auth_expired"
            rec(name, "auth_expired")
            lines.append(f"{name}：{describe_result('auth_expired')}")
            log_ev(name, "auth_expired", "登录态失效（710012001），请重新登录")
            ok = False
        elif st == "detail_error":
            # 非登录失效的业务错误码：按只读失败处理（可重试）
            rec(name, "read_failed", detail=describe_result("detail_error", d))
            lines.append(f"{name}：任务面板异常（code {d.get('code')} {d.get('msg', '')}），下轮再试")
            log_ev(name, "read_failed", f"任务面板异常 code {d.get('code')}")
            ok = False
        elif st == "ready":
            if is_terminal_acct:
                # 今日账本已为真终态（已领/已签/无任务/登录失效）：即便手动 refresh_checked 也不重复写
                st_old = str(ent.get("status") or "read_failed")
                lbl_old = STATE_LABELS.get(st_old, st_old)
                lines.append(f"{name}：今日已处理过（{lbl_old}），按安全规则不重复发起领取（官方当前显示未签）")
                log_ev(name, st_old, f"今日已处理过（{lbl_old}），安全规则保护未重复领取",
                       continuous_days=d.get("continuous_days"), total_amount=d.get("total_amount"))
                continue
            if args.dry:
                lines.append(f"{name}：今日未签（dry-run，不发送领取请求）")
                log_ev(name, "ready", "今日未签（dry-run 预演未领取）", reward=d.get("reward_amount"),
                       continuous_days=d.get("continuous_days"), total_amount=d.get("total_amount"))
                continue
            # ---- 第二步：领取（失败只记状态，下一个排程时点继续尝试） ----
            try:
                if interval > 0 and last_write_end[0] > 0:
                    _gap = time.time() - last_write_end[0]
                    if _gap < interval:
                        time.sleep(interval - _gap)
                r = post_checkin(acct["cookie"], seed, timeout, settings=settings,
                                 expected_uid=str(acct.get("uid") or ""))
                last_write_end[0] = time.time()
                acct["cookie"] = sync_cookie_after_request(name, acct["cookie"])
            except ApiError as exc:
                last_write_end[0] = time.time()
                rec(name, "write_unknown", detail=str(exc))
                lines.append(f"{name}：领取请求异常（{exc}），结果未知，请到豆包电脑版核实")
                log_ev(name, "write_unknown", lines[-1].split("：", 1)[-1])
                ok = False
                continue
            rst = r["state"]
            if rst == "claimed":
                verified_meta[name] = "claimed"
                rw_g = r.get("reward") or 0
                new_tot = (d.get("total_amount") or 0) + rw_g
                new_cd = (d.get("continuous_days") or 0) + 1
                rec(name, "claimed", reward=rw_g,
                       continuous_days=new_cd,
                       total_amount=new_tot, total_days=d.get("total_days"))
                lines.append(f"{name}：签到成功 +{rw_g} 额度（连签 {d.get('continuous_days', 0)} → {new_cd} 天）")
                log_ev(name, "claimed", f"签到成功，本次领取 +{rw_g}，连签 {new_cd} 天",
                       reward=rw_g, reward_gained=rw_g, continuous_days=new_cd, total_amount=new_tot)
                try:
                    qb2 = query_quota_balance(acct["cookie"], seed, min(timeout, 6.0))
                    acct["cookie"] = sync_cookie_after_request(name, acct["cookie"])
                    ledger["accounts"][name]["available_total"] = qb2.get("available_total")
                    save_ledger(ledger)
                except Exception:
                    pass
            elif rst == "already":
                verified_meta[name] = "already"
                rec(name, "already", continuous_days=d.get("continuous_days"),
                       total_amount=d.get("total_amount"), reward=d.get("reward_amount"))
                log_ev(name, "already", "服务端幂等返回今日已签，未重复领取", reward=d.get("reward_amount"),
                       continuous_days=d.get("continuous_days"), total_amount=d.get("total_amount"))
                lines.append(f"{name}：服务端返回今日已签（幂等），未重复领取")
            elif rst == "auth_expired":
                verified_meta[name] = "auth_expired"
                rec(name, "auth_expired")
                _msg_ae = str(r.get("msg") or "").strip()
                log_ev(name, "auth_expired", "领取时返回登录失效" + (f"（{_msg_ae[:80]}）" if _msg_ae else ""))
                lines.append(f"{name}：{describe_result('auth_expired')}" + (f"（{_msg_ae[:60]}）" if _msg_ae else ""))
                ok = False
            elif rst in ("no_activity", "risk_fused"):
                st_rec = "risk_fused"
                rec(name, st_rec, code=r.get("code") or CODE_NO_ACTIVITY)
                msg_r = r.get("msg") or ""
                lines.append(f"{name}：{describe_result('risk_fused')}（返回 {r.get('code') or CODE_NO_ACTIVITY} {msg_r[:40]}）")
                log_ev(name, st_rec, lines[-1].split("：", 1)[-1], continuous_days=d.get("continuous_days"), total_amount=d.get("total_amount"))
                ok = False
            elif rst == "read_failed":
                rec(name, "read_failed", detail=r.get("msg", ""))
                lines.append(f"{name}：{r.get('msg') or '写请求发出前安全中止'}（未发送签到写请求）")
                log_ev(name, "read_failed", lines[-1].split("：", 1)[-1])
                ok = False
            else:
                rec(name, "write_failed", code=r.get("code"), detail=r.get("msg", ""))
                lines.append(f"{name}：{describe_result('write_failed', r)}")
                log_ev(name, "write_failed", lines[-1].split("：", 1)[-1], continuous_days=d.get("continuous_days"), total_amount=d.get("total_amount"))
                ok = False
        else:
            lines.append(f"{name}：当前状态 {STATE_LABELS.get(st, st)}（未重复发起领取）")
            log_ev(name, st or "unknown", lines[-1].split("：", 1)[-1])

    for ln in lines:
        emit(ln)

    if not args.dry:
        prune_old_ledgers()
        # 统一回写账号活性状态与上游滚动续期 Cookie（跨进程锁内重读最新配置再合并，绝不覆盖并发新增/开关改动）
        try:
            def _apply_meta(cfg_to_upd):
                changed = False
                ts_now = now().isoformat(timespec="seconds")
                for item in cfg_to_upd.get("accounts") or []:
                    nm = str(item.get("name") or "")
                    if nm in verified_meta:
                        if item.get("last_state") != verified_meta[nm]:
                            item["last_state"] = verified_meta[nm]
                            changed = True
                        item["last_verified_at"] = ts_now
                        changed = True
                    if nm in refreshed_cookies and refreshed_cookies[nm] and item.get("cookie") != refreshed_cookies[nm]:
                        item["cookie"] = refreshed_cookies[nm]
                        item["cookie_updated_at"] = ts_now
                        item["cookie_refresh_reason"] = "上游滑动续期自动捕获"
                        changed = True
                return changed
            update_config(_apply_meta)
        except Exception:
            pass
        emit(f"汇总：{'; '.join(lines) if lines else '无账号处理'}")

    if args.dry:
        return 0
    return 0 if ok else 1


def cmd_report(args) -> int:
    day = today_key()
    ledger = load_ledger(day)
    accounts = ledger["accounts"]
    if not accounts:
        print(f"{day} 还没有签到记录。")
    else:
        print(f"{day} 签到记录：")
        for name, ent in accounts.items():
            st = ent.get("status", "?")
            print(f"  {name}  {STATE_LABELS.get(st, st)}  尝试 {ent.get('attempts', 0)} 次  最后 {ent.get('last_at', '-')}")
    d = data_dir() / "ledger"
    if d.is_dir():
        files = sorted(d.glob("*.json"))[-7:]
        if files:
            print("最近 7 天：")
            for f in files:
                try:
                    led = json.loads(f.read_text(encoding="utf-8"))
                    states = [v.get("status") for v in (led.get("accounts") or {}).values()]
                    print(f"  {f.stem}  {', '.join(STATE_LABELS.get(s, str(s)) for s in states) or '-'}")
                except (OSError, ValueError):
                    pass
    return 0


def cmd_doctor(args) -> int:
    print(f"doubao_checkin.py {VERSION}")
    print(f"Python {sys.version.split()[0]}  ({sys.executable})")
    print(f"目录：{home_dir()}")
    print(f"时间：{now().isoformat(timespec='seconds')}（UTC+8）")
    print(f"接口：{api_base()}")

    problems = 0
    try:
        p = home_dir() / "data"
        p.mkdir(parents=True, exist_ok=True)
        probe = p / ".write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        print("数据目录可写：是")
    except OSError as exc:
        print(f"数据目录可写：否（{exc}）")
        problems += 1

    p = config_path()
    if p.exists():
        try:
            mode = oct(p.stat().st_mode & 0o777)
            print(f"配置文件：{p}（权限 {mode}）")
            if os.name != "nt" and (p.stat().st_mode & 0o077):
                print("  [提醒] 配置里有 Cookie，建议 chmod 600 config.json")
        except OSError:
            pass
    else:
        print(f"配置文件：未创建（{p}）")

    cfg = load_config()
    accounts = cfg.get("accounts") or []
    print(f"已配置账号：{len(accounts)} 个")
    if not accounts:
        print("下一步：python3 doubao_checkin.py add --name 主号 --cookie-stdin")
        return 0 if problems == 0 else 1

    timeout = float((cfg.get("settings") or {}).get("timeout_seconds", TIMEOUT_DEFAULT))
    for acct in accounts:
        name = acct["name"]
        try:
            d = query_detail(acct["cookie"], seed_for(acct), timeout)
            st = d["state"]
            print(f"  {name}：{describe_result(st, d)}")
            if st in ("auth_expired", "detail_error"):
                problems += 1
        except ApiError as exc:
            print(f"  {name}：查询失败（{exc}）")
            problems += 1
    print("自检结果：" + ("OK" if problems == 0 else f"{problems} 项需要处理"))
    return 0 if problems == 0 else 1


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

CRON_MARK_BEGIN = "# >>> doubao-checkin >>>"
CRON_MARK_END = "# <<< doubao-checkin <<<"
CRON_TIMES = ("0 8 * * *",)


def _cron_read() -> str:
    try:
        r = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        raise SystemExit(f"读取 crontab 失败：{exc}")
    return r.stdout if r.returncode == 0 else ""


def _cron_write(text: str) -> None:
    try:
        r = subprocess.run(["crontab", "-"], input=text, text=True, capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        raise SystemExit(f"写入 crontab 失败：{exc}")
    if r.returncode != 0:
        raise SystemExit(f"写入 crontab 失败：{(r.stderr or '').strip()}")


def cmd_cron(args) -> int:
    """把本项目的定时任务写进当前用户 crontab（带标记块，可重复执行；uninstall 只删自己的块）。"""
    cur = _cron_read()
    kept, skipping = [], False
    for line in cur.splitlines():
        if line.strip() == CRON_MARK_BEGIN:
            skipping = True
            continue
        if line.strip() == CRON_MARK_END:
            skipping = False
            continue
        if not skipping:
            kept.append(line)
    while kept and not kept[-1].strip():
        kept.pop()

    if args.action == "uninstall":
        _cron_write("\n".join(kept) + ("\n" if kept else ""))
        print("已移除豆包签到的 crontab 标记块")
        return 0

    if not any(line.startswith("PATH=") for line in kept):
        kept.insert(0, "PATH=/data/data/com.termux/files/usr/bin:/usr/local/bin:/usr/bin:/bin")

    py = shlex.quote(sys.executable)
    script = shlex.quote(str(Path(__file__).resolve()))
    d = shlex.quote(str(home_dir()))
    (home_dir() / "logs").mkdir(parents=True, exist_ok=True)
    lines = [CRON_MARK_BEGIN]
    for spec in CRON_TIMES:
        lines.append(f"{spec} cd {d} && mkdir -p logs && DOUBAO_CHECKIN_HOME={d} {py} {script} run >> {d}/logs/cron.log 2>&1")
    lines.append(CRON_MARK_END)
    _cron_write("\n".join(kept + lines) + "\n")
    print("已安装 crontab 标记块（每天 08:00 自动签到）：")
    print("\n".join(lines))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="doubao_checkin.py",
        description="豆包「天天领额度」多账号自动签到（先只读后领取；写失败当天不重试）",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("add", help="添加 / 更新一个账号（会先只读校验 Cookie）")
    a.add_argument("--name", required=True, help="账号备注名，如 主号 / 小号1")
    a.add_argument("--cookie", help="整条 Cookie 字符串")
    a.add_argument("--cookie-file", help="从文件读取 Cookie")
    a.add_argument("--cookie-stdin", action="store_true", help="从标准输入读取 Cookie")
    a.add_argument("--no-verify", action="store_true", help="不做联网校验，直接保存")
    a.add_argument("--force", action="store_true", help="校验为无签到任务（工作版/企业号）时仍然保存")
    a.set_defaults(func=cmd_add)

    a = sub.add_parser("list", help="列出已配置账号")
    a.set_defaults(func=cmd_list)

    a = sub.add_parser("remove", help="删除账号")
    a.add_argument("name")
    a.set_defaults(func=cmd_remove)

    a = sub.add_parser("status", help="只读：查每个账号今天签没签（不会领取）")
    a.add_argument("--account", help="只看某一个账号")
    a.set_defaults(func=cmd_status)

    a = sub.add_parser("run", help="签到：先只读确认，未签才领取（每个账号每天最多一次写请求）")
    a.add_argument("--dry", action="store_true", help="只读预演，不发送领取请求")
    a.add_argument("--account", help="只处理某一个账号")
    a.add_argument("--interval", type=float, default=None, help="相邻真实写请求之间的最小间隔秒数（默认 3）")
    a.add_argument("--refresh-checked", action="store_true", help="手动模式：对已终态/熔断账号也做一次只读核实（绝不发送写请求）")
    a.add_argument("--retry-pending", action="store_true", help="自动补签模式：只处理今日未签成且尚未发送写请求的账号（已领/已签/已尝试写均跳过）")
    a.set_defaults(func=cmd_run)

    a = sub.add_parser("report", help="看今天和最近 7 天的签到账本")
    a.set_defaults(func=cmd_report)

    a = sub.add_parser("doctor", help="自检：环境 / 配置 / 各账号只读状态")
    a.set_defaults(func=cmd_doctor)

    a = sub.add_parser("cron", help="安装 / 卸载 crontab 定时任务（只动本项目的标记块）")
    a.add_argument("action", nargs="?", default="install", choices=["install", "uninstall"])
    a.set_defaults(func=cmd_cron)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
