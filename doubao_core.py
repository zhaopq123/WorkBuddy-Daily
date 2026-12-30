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
  2. 领取（写）请求每个账号每天最多一次：失败 / 超时 / 返回未知码一律记为终态，
     当天不再自动重试——公开资料提到 710010702 写失败可能把当天资格作废，宁可不重试；
  3. 只有「读」失败（网络 / 5xx）才会在当天后续定时轮次里自动重试。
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
from datetime import datetime, timedelta, timezone
from pathlib import Path

VERSION = "1.0.0"
TZ8 = timezone(timedelta(hours=8))

DEFAULT_API_BASE = "https://www.doubao.com"
DETAIL_PATH = "/alice/ug/campaign/v3/detail/"
CHECKIN_PATH = "/alice/ug/campaign/landing/checkin"
CAMPAIGN_GROUP = "pc_incentive_task_mvp_v3"
CODE_OK = 0
CODE_LOGIN_INVALID = 710012001
CODE_NO_ACTIVITY = 710010702
TIMEOUT_DEFAULT = 20.0
INTERVAL_DEFAULT = 10.0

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

# 终态：当天不再自动重试
TERMINAL_STATES = {
    "claimed",          # 本次领取成功
    "already",          # 今天已签（含幂等返回）
    "no_task",          # 这个账号没有每日签到任务（工作版 / 企业号）
    "auth_expired",     # 登录态失效 710012001
    "no_activity",      # 有签到任务但领取返回 710010702
    "write_failed",     # 领取接口返回其它错误码
    "write_unknown",    # 领取请求超时 / 非 JSON，结果未知
}
OK_STATES = {"claimed", "already", "no_task"}
# 可重试（只读失败）
RETRYABLE_STATES = {"read_failed"}

STATE_LABELS = {
    "claimed": "已领取",
    "already": "今日已签",
    "no_task": "无签到任务",
    "auth_expired": "登录失效",
    "no_activity": "无可领活动(710010702)",
    "write_failed": "领取失败(不重试)",
    "write_unknown": "领取结果未知(不重试)",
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


def _as_int(v, default: int = 0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _http_post(path: str, cookie: str, payload: dict, seed: str, timeout: float) -> tuple[int, dict]:
    _record_refreshed_cookie("")
    params = dict(COMMON_PARAMS)
    params.update(device_ids(seed))
    params.update({"device_id": "", "region": "", "sys_region": ""})
    url = api_base() + path + "?" + urllib.parse.urlencode(params)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Cookie": cookie,
            "Content-Type": "application/json",
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://www.doubao.com/pc/agent-explore",
            "Origin": "https://www.doubao.com",
            "User-Agent": UA,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            try:
                sc_headers = resp.headers.get_all("Set-Cookie") or []
            except Exception:
                sc_headers = []
            _record_refreshed_cookie(_merge_set_cookie(cookie, sc_headers))
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        try:
            raw = exc.read()
        except Exception:
            raw = b""
    except (urllib.error.URLError, TimeoutError, socket.timeout, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise ApiError(f"网络错误：{reason}") from None
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        raise ApiError(f"HTTP {status} 返回的不是 JSON") from None
    if not isinstance(data, dict):
        raise ApiError(f"HTTP {status} 返回结构异常")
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
        "reward_amount": _as_int(reward.get("reward_amount")),
        "total_amount": _as_int(prog.get("total_amount")),
    }


def post_checkin(cookie: str, seed: str, timeout: float = TIMEOUT_DEFAULT) -> dict:
    """领取（写请求）。调用方必须保证每个账号每天最多调用一次；网络异常抛 ApiError。"""
    _, body = _http_post(CHECKIN_PATH, cookie, {"scene": CAMPAIGN_GROUP}, seed, timeout)
    code = _as_int(body.get("code"), -1)
    msg = str(body.get("msg") or body.get("message") or "")
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    if code == CODE_OK:
        if data.get("idempotent") is True:
            return {"state": "already", "code": code, "msg": msg}
        return {"state": "claimed", "code": code, "msg": msg, "reward": _as_int(data.get("reward_amount"))}
    if code == CODE_LOGIN_INVALID:
        return {"state": "auth_expired", "code": code, "msg": msg}
    if code == CODE_NO_ACTIVITY:
        return {"state": "no_activity", "code": code, "msg": msg}
    return {"state": "write_failed", "code": code, "msg": msg}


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
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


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
    d = data_dir() / "ledger"
    if not d.is_dir():
        return
    cutoff = now() - timedelta(days=keep_days)
    for f in d.glob("*.json"):
        try:
            if datetime.strptime(f.stem, "%Y-%m-%d").replace(tzinfo=TZ8) < cutoff:
                f.unlink()
        except (ValueError, OSError):
            pass


# --------------------------------------------------------------------------
# 可选通知：Server酱
# --------------------------------------------------------------------------

def serverchan_send(key: str, title: str, desp: str) -> None:
    try:
        data = urllib.parse.urlencode({"title": title[:32], "desp": desp}).encode("utf-8")
        req = urllib.request.Request(f"https://sctapi.ftqq.com/{key}.send", data=data)
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()
    except Exception as exc:  # 通知失败不影响签到结果
        emit(f"[通知] Server酱推送失败：{exc}")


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
        return "有签到任务但领取返回 710010702（无可领活动），当天不再重试"
    if state == "write_failed":
        return f"领取失败（code {info.get('code')} {info.get('msg', '')}），当天不再重试"
    if state == "write_unknown":
        return "领取请求异常，结果未知，当天不再重试"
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

    def rec(name: str, state: str, **extra):
        if not args.dry:
            record(ledger, name, state, **extra)

    verified_meta = {}
    refreshed_cookies = {}

    def sync_cookie_after_request(name, current_cookie):
        rc = pop_refreshed_cookie()
        if rc and rc != current_cookie:
            refreshed_cookies[name] = rc
            return rc
        return current_cookie

    for acct in accounts:
        name = acct.get("name") or "?"
        if acct.get("enabled") is False:
            lines.append(f"{name}：已停用（跳过自动与手动签到，可在看板重新启用）")
            continue
        ent = ledger["accounts"].get(name)
        if ent and ent.get("terminal"):
            lines.append(f"{name}：今日已处理（{STATE_LABELS.get(ent.get('status'), ent.get('status'))}），跳过")
            continue

        if processed and not args.dry and interval > 0:
            time.sleep(interval + random.uniform(0, min(3.0, interval * 0.3)))
        processed += 1
        seed = seed_for(acct)

        # ---- 第一步：只读 ----
        try:
            d = query_detail(acct["cookie"], seed, timeout)
            acct["cookie"] = sync_cookie_after_request(name, acct["cookie"])
        except ApiError as exc:
            rec(name, "read_failed", detail=str(exc))
            lines.append(f"{name}：{describe_result('read_failed', {'detail': str(exc)})}（下轮定时会再试）")
            ok = False
            continue

        verified_meta[name] = d["state"]

        st = d["state"]
        if st == "already":
            rec(name, "already",
                   continuous_days=d.get("continuous_days"), total_amount=d.get("total_amount"))
            lines.append(f"{name}：今日已签（连签 {d.get('continuous_days', 0)} 天，累计 {d.get('total_amount', 0)}）")
        elif st == "no_task":
            rec(name, "no_task", detail=describe_result("no_task", d))
            lines.append(f"{name}：{describe_result('no_task', d)}（工作版/企业号没有这个玩法，换个人账号）")
            # no_task 是账号本身没玩法，不算失败
        elif st == "auth_expired":
            rec(name, "auth_expired")
            lines.append(f"{name}：{describe_result('auth_expired')}")
            ok = False
        elif st == "detail_error":
            # 非登录失效的业务错误码：按只读失败处理（可重试）
            rec(name, "read_failed", detail=describe_result("detail_error", d))
            lines.append(f"{name}：任务面板异常（code {d.get('code')} {d.get('msg', '')}），下轮再试")
            ok = False
        elif st == "ready":
            if args.dry:
                lines.append(f"{name}：今日未签（dry-run，不发送领取请求）")
                continue
            # ---- 第二步：领取（每个账号每天最多一次） ----
            try:
                r = post_checkin(acct["cookie"], seed, timeout)
                acct["cookie"] = sync_cookie_after_request(name, acct["cookie"])
            except ApiError as exc:
                rec(name, "write_unknown", detail=str(exc))
                lines.append(f"{name}：领取请求异常（{exc}），结果未知，今日不再重试；请到豆包电脑版查看")
                ok = False
                continue
            rst = r["state"]
            if rst == "claimed":
                rec(name, "claimed", reward=r.get("reward"),
                       continuous_days=d.get("continuous_days"),
                       total_amount=(d.get("total_amount") or 0) + (r.get("reward") or 0))
                lines.append(f"{name}：签到成功 +{r.get('reward') or '?'} 额度（原连签 {d.get('continuous_days', 0)} 天）")
            elif rst == "already":
                rec(name, "already", continuous_days=d.get("continuous_days"),
                       total_amount=d.get("total_amount"))
                lines.append(f"{name}：服务端返回今日已签（幂等），未重复领取")
            elif rst == "auth_expired":
                rec(name, "auth_expired")
                lines.append(f"{name}：{describe_result('auth_expired')}")
                ok = False
            elif rst == "no_activity":
                rec(name, "no_activity")
                lines.append(f"{name}：{describe_result('no_activity')}")
                ok = False
            else:
                rec(name, "write_failed", code=r.get("code"), detail=r.get("msg", ""))
                lines.append(f"{name}：{describe_result('write_failed', r)}")
                ok = False
        else:
            lines.append(f"{name}：未知状态 {st}")
            ok = False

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
        key = str(settings.get("serverchan_key") or "").strip()
        if key and lines:
            serverchan_send(key, f"豆包签到 {day}", "\n\n".join(lines))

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
CRON_TIMES = ("5 9 * * *", "35 9 * * *", "5 11 * * *", "5 15 * * *")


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
    d = shlex.quote(str(home_dir()))
    (home_dir() / "logs").mkdir(parents=True, exist_ok=True)
    lines = [CRON_MARK_BEGIN]
    for spec in CRON_TIMES:
        lines.append(f"{spec} cd {d} && mkdir -p logs && {py} doubao_checkin.py run >> {d}/logs/cron.log 2>&1")
    lines.append(CRON_MARK_END)
    _cron_write("\n".join(kept + lines) + "\n")
    print("已安装 crontab 标记块（每天 09:05 主跑，09:35 / 11:05 / 15:05 补跑，只重试查询失败的账号）：")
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
    a.add_argument("--interval", type=float, default=None, help="账号之间的间隔秒数（默认 10）")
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