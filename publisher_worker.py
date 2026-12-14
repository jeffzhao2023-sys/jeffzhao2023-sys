"""Process dashboard publish markers with one cross-process worker."""
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).parent
QUEUE = ROOT / ".publish_queue"
LOCK = ROOT / ".publish_worker.lock"
LOG = ROOT / "publisher.log"
DATA_FILES = ("dashboard.html", ".gitignore", "publisher_worker.py", "highest_data.js", "yushouci_data.js", "duanban_data.js", "liangri_data.js", "backtest.html", "backtest_data.js", "highest_backtest.html", "highest_backtest_data.js")
MAX_PUSH_TRIES = 5

# 2026-12-14: 两次推送之间至少间隔 N 秒, 期间的改动合并成一次提交+推送,
# 减少 GitHub Pages 构建排队(三个策略共用一个仓库, 提交太密会让 Pages 延迟 3~5 分钟)。
MIN_PUSH_INTERVAL = 60
STATE = ROOT / ".publish_state.json"

# 这些键每次都变, 但不代表数据有实质变化; 只改它们时不提交
VOLATILE_KEYS = ("generated", "lastCheck")

# 参与"是否有实质变化"判断的文件
TRACKED = ("dashboard.html", "highest_data.js", "yushouci_data.js",
           "duanban_data.js", "liangri_data.js", "backtest.html",
           "backtest_data.js", "highest_backtest.html", "highest_backtest_data.js")


def _strip_volatile(obj):
    if isinstance(obj, dict):
        return {k: _strip_volatile(v) for k, v in obj.items() if k not in VOLATILE_KEYS}
    if isinstance(obj, list):
        return [_strip_volatile(v) for v in obj]
    return obj


def _js_payload(text):
    """window.XXX = {...}; -> dict; 解析不了返回 None."""
    m = re.search(r"=\s*(\{.*\})\s*;?\s*$", text, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except Exception:
        return None


def signature():
    """当前看板内容的指纹: 去掉 generated/lastCheck 后, 命中实质变化才变。"""
    h = hashlib.sha256()
    for name in TRACKED:
        path = ROOT / name
        if not path.exists():
            h.update(("MISSING:" + name).encode())
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if name.startswith("dashboard") or name.startswith("backtest"):
            h.update(("RAW:" + name + ":" + text).encode())
            continue
        data = _js_payload(text)
        if data is None:
            h.update(("RAW:" + name + ":" + text).encode())
        else:
            h.update(("JSON:" + name + ":" + json.dumps(
                _strip_volatile(data), ensure_ascii=False, sort_keys=True)).encode())
    return h.hexdigest()


def load_state():
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return {"last_push_ts": 0.0, "signature": ""}


def save_state(state):
    try:
        tmp = STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state), encoding="utf-8")
        os.replace(tmp, STATE)
    except Exception:
        pass

# 本进程由 publish.py 以 DETACHED_PROCESS 拉起、没有控制台，
# git 子进程不加此标志会自己新建可见窗口（每次发布闪一下）
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def log(message):
    with LOG.open("a", encoding="utf-8") as handle:
        handle.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), message))


def git(*args):
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=120,
                          creationflags=NO_WINDOW)


def acquire_lock():
    try:
        fd = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        return fd
    except FileExistsError:
        try:
            if time.time() - LOCK.stat().st_mtime > 600:
                LOCK.unlink()
                return acquire_lock()
        except OSError:
            pass
        return None


def push():
    for attempt in range(1, MAX_PUSH_TRIES + 1):
        result = git("push", "origin", "main")
        if result.returncode == 0:
            return True
        log("push failed %d/%d: %s" % (attempt, MAX_PUSH_TRIES, (result.stderr or result.stdout).strip()[-500:]))
        if attempt < MAX_PUSH_TRIES:
            time.sleep(min(30, attempt * 5))
    return False


def main():
    QUEUE.mkdir(exist_ok=True)
    fd = acquire_lock()
    if fd is None:
        return 0
    try:
        while True:
            markers = sorted(QUEUE.glob("*.json"))
            if not markers:
                return 0

            sig = signature()
            state = load_state()
            if sig == state.get("signature"):
                for marker in markers:
                    marker.unlink(missing_ok=True)
                log("skip %d item(s): 仅时间戳变化, 无实质改动" % len(markers))
                continue

            # 距上次推送不足 MIN_PUSH_INTERVAL 就等, 期间的改动合并成一次提交
            wait = MIN_PUSH_INTERVAL - (time.time() - state.get("last_push_ts", 0.0))
            if wait > 0:
                log("wait %.0fs 合并推送(队列 %d 项)" % (wait, len(markers)))
                time.sleep(wait)
                markers = sorted(QUEUE.glob("*.json"))
                if not markers:
                    return 0
                sig = signature()
                if sig == load_state().get("signature"):
                    for marker in markers:
                        marker.unlink(missing_ok=True)
                    log("skip %d item(s): 等待期间无实质改动" % len(markers))
                    continue

            if not git("config", "user.name").stdout.strip():
                git("config", "user.name", "dashboard-publisher")
                git("config", "user.email", "dashboard@localhost")
            added = git("add", "--", *DATA_FILES)
            if added.returncode:
                log("git add failed: %s" % added.stderr.strip())
                return added.returncode
            status = git("status", "--porcelain", "--", *DATA_FILES)
            if status.stdout.strip():
                commit = git("commit", "-m", "auto update dashboard")
                if commit.returncode:
                    log("git commit failed: %s" % (commit.stderr or commit.stdout).strip()[-500:])
                    return commit.returncode
            if not push():
                return 1
            save_state({"last_push_ts": time.time(), "signature": sig})
            for marker in markers:
                marker.unlink(missing_ok=True)
            log("published %d queue item(s)" % len(markers))
    finally:
        os.close(fd)
        LOCK.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())
