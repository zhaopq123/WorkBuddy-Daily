#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AI 签到台 轻量统一调度器（替代 crond，负责 WorkBuddy 与豆包排程）。

为什么不用 crond：Termux 的 cronie 1.7.2 靠 /etc/passwd 解析 spool 用户名，
Android 上 /etc/passwd 为空，查不到用户会静默跳过所有任务（2026-12-03 实测），
crond 服务长期处于 down 状态。因此这里自己按 10 秒轮询触发，不依赖系统 cron。
crontab 中旧的 WorkBuddy 三行已于 2026-12-30 全部注释停用（crond 服务也保持 down），避免日后被拉起双跑。

由 runit 托管（$PREFIX/var/service/wbdaily）：开机自启，挂了自动拉起。
WorkBuddy 排程：
  07:00 / 12:00 / 23:30   全流程（run.sh）
  07:10-12:50 每 10 分钟  --sign-retry-only（跳过整点全流程）
  每小时 :05 / :25 / :45  --buddy-tick（Buddy 轻量巡检）
豆包排程：
  默认 08:00 单时点（2026-12-31 按用户指令改为早 8 点、取消风控熔断），可在看板「豆包签到」页随时修改（state/doubao/config.json settings.schedule_times），
  下一轮 10 秒轮询自动生效；豆包与 WB 令牌池完全独立，设定的时间点严格触发，不做静默丢弃。
可靠性：
  每轮自动补算上次检查时刻到当前时刻之间跨过的所有分钟（最多回看 10 分钟），防手机休眠/调度卡顿跨分钟漏触发。
日志：
  logs/cron.log       任务输出（与原 crontab 的 >> logs/cron.log 同路径）
  logs/scheduler.log  调度器自身日志（触发 / 跳过 / 轮转 / 异常）
"""
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta

BASE = os.path.dirname(os.path.abspath(__file__))
RUN_SH = os.path.join(BASE, "run.sh")
LOG_DIR = os.path.join(BASE, "logs")
TASK_LOG = os.path.join(LOG_DIR, "cron.log")
SCHED_LOG = os.path.join(LOG_DIR, "scheduler.log")
STATE_DIR = os.environ.get("WORKBUDDY_STATE_DIR", "").strip() or os.path.join(BASE, "state")
PID_FILE = os.path.join(STATE_DIR, "scheduler.pid")

FULL_TIMES = ((7, 0), (12, 0), (23, 30))
RETRY_HOURS = (7, 12)
RETRY_STEP_MINUTES = 10
# Buddy 轻量巡检：每 20 分钟一次（:05 / :25 / :45），避开整点全流程与 10 分钟补签时刻
BUDDY_MINUTES = (5, 25, 45)
POLL_SECONDS = 10
LOG_ROTATE_BYTES = 5 * 1024 * 1024
LOG_KEEP_LINES = 3000
ROTATE_INTERVAL_SECONDS = 3600
# 单轮任务硬性上限（秒）。补签几十秒；全流程实测约 8-10 分钟/账号，
# 3 个账号约 25-30 分钟（活动任务有判据延迟，每个等约 2 分钟），
# 上限必须明显大于正常耗时，否则会把正常全流程误杀（2026-12-17 实测 20 分钟上限
# 连续在 23:30 / 07:00 杀掉跑到账号3的全流程）。
# 2026-12-16 曾出现全流程卡死在网络读（线程阻塞 unix_stream_read_generic），
# 而 launch() 会因「全流程仍在运行」永久跳过后续补签，故这里仍需兜底上限。
MAX_RUNTIME = {"full": 45 * 60, "retry": 5 * 60, "buddy": 3 * 60, "doubao": 10 * 60, "doubao_retry": 8 * 60, "token_renew": 5 * 60, "doubao_beat": 30 * 60}
# 到点任务若因并发保护（手动查询/操作刚好在跑）启动失败，在此宽限期内继续重试；
# 超过宽限期仍无法启动才放弃，避免整点全流程被一次手动查询撞掉。
LAUNCH_GRACE_SECONDS = 5 * 60
STARTED = {}


def _log(message):
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(SCHED_LOG, "a", encoding="utf-8") as fh:
            fh.write("[%s] %s\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), message))
    except OSError:
        pass


def retry_times():
    """补签轮询时刻：07:10-12:50 每 10 分钟，避开整点全流程。"""
    result = []
    for hour in range(RETRY_HOURS[0], RETRY_HOURS[1] + 1):
        for minute in range(0, 60, RETRY_STEP_MINUTES):
            if (hour, minute) not in FULL_TIMES:
                result.append((hour, minute))
    return tuple(result)


RETRY_TIMES = retry_times()


def should_merge_into_full(kind, full_running):
    """全流程运行期间，补签与 Buddy 巡检是否直接并入全流程而不排队等宽限。

    全流程自身执行签到与 Buddy 玩法；此时 retry/buddy 空等 300 秒只会每天固定刷出
    假 GIVEUP（实测 07:15/07:25/12:15/12:25），并做大量无谓并发扫描尝试。
    """
    return bool(full_running) and kind in ("retry", "buddy")


def doubao_times():
    """豆包定时时点（与 doubao_bridge.doubao_slots 同源，默认/失败回退 08:00 单时点）。"""
    try:
        import doubao_bridge
        return tuple((int(h), int(m)) for h, m in doubao_bridge.doubao_slots())
    except Exception:
        return ((8, 0),)


DOUBAO_TIMES = doubao_times()


BEAT_MINUTE = 23  # 本地到期检查固定在每 4h 的 :23，避开补签整 10 分、Buddy :05/:25/:45 与 08:55 续期
BEAT_CHECK_TIMES = tuple((h, BEAT_MINUTE) for h in range(0, 24, 4))


def beat_times():
    """豆包心跳本地到期检查时点（固定每 4h 醒一次，纯本地判断 0 外网）；
    实际是否发心跳由 token_renewal.run_doubao_heartbeat 按每号 last_beat_ok_at 与设定间隔（默认 144h 即 6 天，可设 2–168h）决定，
    因此 8/12/24/48h 等长间隔都支持，且实际间隔随上次成功时间自然浮动，不卡死板整点。"""
    return BEAT_CHECK_TIMES


def doubao_retry_times():
    """豆包自动补签时点：每个用户设定时点后 +30 / +90 / +180 分钟（不晚于 23:50，避开原设定时点）。
    仅由 cmd_run --retry-pending 处理当天尚未成功且未发送过写请求的账号；终态账号本地跳过不联网。"""
    base = doubao_times()
    out = set()
    for h, m in base:
        for off in (30, 90, 180):
            total = h * 60 + m + off
            if total >= 24 * 60:
                continue
            t = (total // 60, total % 60)
            if t not in base:
                out.add(t)
    return tuple(sorted(out))


def jobs_at(now):
    """返回 now 这一分钟应触发的任务：[(kind, label, args)]。纯函数，便于测试。

    顺序保持 full / retry / buddy 在前，doubao 追加在后，兼容既有测试与排程展示。
    """
    hm = (now.hour, now.minute)
    jobs = []
    if hm in FULL_TIMES:
        label = "夜猫子全流程" if hm == (23, 30) else "全流程签到"
        jobs.append(("full", label, []))
    elif hm in RETRY_TIMES:
        jobs.append(("retry", "签到补签", ["--sign-retry-only"]))
    elif now.minute in BUDDY_MINUTES:
        jobs.append(("buddy", "Buddy 巡检", ["--buddy-tick"]))
    # 豆包有独立 Cookie/token 与跨进程执行锁，与 WB 排程互不抢占；用户在页面设定的任意时间点均严格生效
    db_times = doubao_times()
    if hm in db_times:
        jobs.append(("doubao", "豆包签到", ["--doubao-run"]))
    elif hm in doubao_retry_times():
        jobs.append(("doubao_retry", "豆包补签检查", ["--doubao-retry"]))
    if hm == (8, 55):
        jobs.append(("token_renew", "Token 自动续期检查", []))
    if hm in beat_times():
        jobs.append(("doubao_beat", "豆包心跳保活", []))
    return jobs


def upcoming_runs(now=None, limit=6):
    """后续排程（给看板展示用，只算计划时间，不读进程状态）。"""
    now = now or datetime.now()

    def next_at(hm):
        hour, minute = hm
        at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if at <= now:
            at += timedelta(days=1)
        return at

    items = []
    for hm in FULL_TIMES:
        label = "夜猫子全流程" if hm == (23, 30) else "全流程签到"
        items.append((next_at(hm), "full", label))
    if RETRY_TIMES:
        next_retry = min(next_at(hm) for hm in RETRY_TIMES)
        items.append((next_retry, "retry", "签到补签"))
    if BUDDY_MINUTES:
        buddy_cands = []
        for hour in range(24):
            for minute in BUDDY_MINUTES:
                at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
                if at <= now:
                    at += timedelta(days=1)
                buddy_cands.append(at)
        items.append((min(buddy_cands), "buddy", "Buddy 巡检"))
    db_times = doubao_times()
    if db_times:
        next_doubao = min(next_at(hm) for hm in db_times)
        items.append((next_doubao, "doubao", "豆包签到"))
    db_retry = doubao_retry_times()
    if db_retry:
        next_doubao_retry = min(next_at(hm) for hm in db_retry)
        items.append((next_doubao_retry, "doubao_retry", "豆包补签检查"))
    b_times = beat_times()
    if b_times:
        next_beat = min(next_at(hm) for hm in b_times)
        items.append((next_beat, "doubao_beat", "豆包心跳保活"))
    next_renew = next_at((8, 55))
    items.append((next_renew, "token_renew", "Token 自动续期检查"))
    items.sort(key=lambda item: item[0])
    return [{"time": at.strftime("%Y-%m-%d %H:%M"), "kind": kind, "label": label}
            for at, kind, label in items[:limit]]


def rotate_logs():
    """日志超过 5MB 只留最后 3000 行，手机存储有限。"""
    for name in ("cron.log", "scheduler.log", "dashboard.log", "scheduler.out.log"):
        path = os.path.join(LOG_DIR, name)
        try:
            if not os.path.isfile(path) or os.path.getsize(path) < LOG_ROTATE_BYTES:
                continue
            with open(path, encoding="utf-8", errors="replace") as fh:
                tail = fh.readlines()[-LOG_KEEP_LINES:]
            with open(path, "w", encoding="utf-8") as fh:
                fh.writelines(tail)
            _log("ROTATE %s -> %d 行" % (name, len(tail)))
        except OSError as exc:
            _log("ROTATE_ERR %s: %s" % (name, str(exc)[:80]))


def kill_tree(proc, label):
    """结束任务进程组（start_new_session 使其自成一组），先 TERM 后 KILL。"""
    import signal
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        pgid = None
    for sig, wait in ((signal.SIGTERM, 10), (signal.SIGKILL, 5)):
        try:
            if pgid:
                os.killpg(pgid, sig)
            else:
                proc.kill()
        except OSError:
            pass
        for _ in range(wait):
            if proc.poll() is not None:
                return True
            time.sleep(1)
    _log("KILL_FAIL %s pid=%s 仍未退出" % (label, proc.pid))
    return False


def external_task_running():
    """是否有其它进程在跑 workbuddy_daily.py（如看板手动操作），避免并发。"""
    try:
        names = os.listdir("/proc")
    except OSError:
        return False
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(os.path.join("/proc", name, "cmdline"), "rb") as fh:
                cmdline = fh.read().decode("utf-8", "ignore").replace("\0", " ")
        except OSError:
            continue
        if "workbuddy_daily.py" in cmdline:
            return True
    return False


def launch(kind, label, args, running, quiet=False):
    """起一个任务子进程（不等待结束）。同类型上一轮还在跑则跳过。

    quiet=True 时被并发保护跳过不再重复写日志（宽限期内的重试由调用方汇总）。
    """
    proc = running.get(kind)
    if proc is not None and proc.poll() is None:
        if not quiet:
            _log("SKIP %s: 上一轮仍在运行 pid=%s" % (label, proc.pid))
        return False
    if kind == "retry":
        full = running.get("full")
        if full is not None and full.poll() is None:
            if not quiet:
                _log("SKIP %s: 全流程正在运行 pid=%s" % (label, full.pid))
            return False
    if kind == "buddy":
        full = running.get("full")
        if full is not None and full.poll() is None:
            if not quiet:
                _log("SKIP %s: 全流程正在运行 pid=%s" % (label, full.pid))
            return False
    # 豆包签到/补签/豆包心跳均不占 WB token 池，不被 WB workbuddy_daily.py 在跑而跳过；
    # 豆包心跳本身有独立非阻塞互斥锁 + 单号最小间隔硬闸，与豆包签到写口也完全解耦。
    if kind not in ("doubao", "doubao_retry", "doubao_beat") and external_task_running():
        if not quiet:
            _log("SKIP %s: 检测到其它 workbuddy_daily.py 正在运行" % label)
        return False
    if kind in ("doubao", "doubao_retry"):
        other = running.get("doubao_retry" if kind == "doubao" else "doubao")
        if other is not None and other.poll() is None:
            if not quiet:
                _log("SKIP %s: 另一豆包任务仍在运行 pid=%s" % (label, other.pid))
            return False
    if kind == "doubao":
        cmd = [sys.executable, os.path.join(BASE, "doubao_bridge.py"), "--run-scheduled"]
    elif kind == "doubao_retry":
        cmd = [sys.executable, os.path.join(BASE, "doubao_bridge.py"), "--run-scheduled-retry"]
    elif kind == "token_renew":
        cmd = [sys.executable, os.path.join(BASE, "token_renewal.py"), "--run-check"]
    elif kind == "doubao_beat":
        cmd = [sys.executable, os.path.join(BASE, "token_renewal.py"), "--run-beat"]
    else:
        cmd = [RUN_SH] + list(args)
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(TASK_LOG, "a", encoding="utf-8") as out:
            proc = subprocess.Popen(
                cmd,
                cwd=BASE,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        running[kind] = proc
        STARTED[kind] = time.time()
        _log("START %s (pid %s)" % (label, proc.pid))
        return True
    except Exception as exc:
        _log("ERR %s: %s: %s" % (label, type(exc).__name__, str(exc)[:120]))
        return False


def minutes_between(last_seen_min, cur_min, max_lookback=10):
    """计算本次循环需要检查的分钟序列 [(datetime, ...)...]：
    补算 (last_seen_min, cur_min] 区间内的每一分钟（最多回看 max_lookback 分钟），防休眠/卡顿跨分钟漏触发。
    """
    if last_seen_min is None:
        return [cur_min]
    if cur_min <= last_seen_min:
        return [cur_min]
    begin = max(last_seen_min + timedelta(minutes=1), cur_min - timedelta(minutes=max_lookback))
    out = []
    m = begin
    while m <= cur_min:
        out.append(m)
        m += timedelta(minutes=1)
    return out


def main():
    os.makedirs(LOG_DIR, exist_ok=True)
    os.makedirs(STATE_DIR, exist_ok=True)
    try:
        with open(PID_FILE, "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()))
    except OSError:
        pass
    _log("scheduler started, pid=%s" % os.getpid())
    done = set()
    pending = {}
    running = {}
    current_day = None
    last_seen_min = None
    last_rotate = 0.0
    while True:
        try:
            now = datetime.now()
            day = now.strftime("%Y-%m-%d")
            day_changed = current_day != day
            if day_changed or time.time() - last_rotate >= ROTATE_INTERVAL_SECONDS:
                rotate_logs()
                last_rotate = time.time()
            if day_changed:
                current_day = day
                done = set(key for key in done if day in key)
                pending = {k: v for k, v in pending.items() if day in k}
            for kind in list(running):
                proc = running[kind]
                rc = proc.poll()
                if rc is not None:
                    _log("DONE %s pid=%s rc=%s" % (kind, proc.pid, rc))
                    running.pop(kind, None)
                    STARTED.pop(kind, None)
                    continue
                limit = MAX_RUNTIME.get(kind, 45 * 60)
                spent = time.time() - STARTED.get(kind, time.time())
                if spent > limit:
                    _log("TIMEOUT %s pid=%s 已运行 %d 秒（上限 %d 秒），强制结束"
                         % (kind, proc.pid, int(spent), limit))
                    kill_tree(proc, kind)
                    running.pop(kind, None)
                    STARTED.pop(kind, None)
            cur_min = now.replace(second=0, microsecond=0)
            for m_dt in minutes_between(last_seen_min, cur_min):
                for kind, label, args in jobs_at(m_dt):
                    key = "%s %02d:%02d %s" % (day, m_dt.hour, m_dt.minute, kind)
                    if key in done or key in pending:
                        continue
                    pending[key] = {"kind": kind, "label": label, "args": args,
                                    "first": time.time(), "attempts": 0}
            last_seen_min = cur_min
            for key in list(pending):
                item = pending[key]
                full = running.get("full")
                full_alive = full is not None and full.poll() is None
                if should_merge_into_full(item["kind"], full_alive):
                    # 全流程自身会做签到与 Buddy 巡检，无需空等补跑产生假 GIVEUP
                    done.add(key)
                    pending.pop(key, None)
                    continue
                quiet = item["attempts"] > 0
                item["attempts"] += 1
                if launch(item["kind"], item["label"], item["args"], running, quiet=quiet):
                    done.add(key)
                    pending.pop(key, None)
                    continue
                if time.time() - item["first"] > LAUNCH_GRACE_SECONDS:
                    _log("GIVEUP %s: %d 秒内仍无法启动（并发占用），放弃本轮"
                         % (item["label"], int(time.time() - item["first"])))
                    done.add(key)
                    pending.pop(key, None)
            if len(done) > 300:
                done = set(key for key in done if day in key)
            time.sleep(POLL_SECONDS)
        except KeyboardInterrupt:
            _log("scheduler stopped by SIGINT")
            return
        except Exception as exc:
            _log("LOOP_ERR %s: %s" % (type(exc).__name__, str(exc)[:120]))
            time.sleep(30)


if __name__ == "__main__":
    if "--print-plan" in sys.argv:
        for row in upcoming_runs():
            print(row["time"], row["kind"], row["label"])
    else:
        main()
