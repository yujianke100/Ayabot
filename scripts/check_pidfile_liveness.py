"""pidfile 存活判定：心跳文件找错目录 → 每次 WebUI 启动都删掉活 Bot 的 pidfile。

`_pidfile_owner_is_live()` 以前读的是 `rooms/<id>/bot_status.json`（房间根目录），
而心跳实际写在 `rooms/<id>/data/bot_status.json`（`storage.sqlite_path` 的父目录）。
那个路径在任何部署形状下都不存在，于是：

  - `cleanup_all_stale_pidfiles()` 每次 WebUI 启动都把**活着的** Bot 判成残留，
    删掉它的 `bot.pid`
  - `_is_running()` 变 False → 界面显示「已停止」，而 Bot 正在收礼物、写 bot.db
  - 自动恢复 / 用户点启动 → 再起一个 Bot（旧那个的 pidfile 已经没了，谁也停不掉）
  - 两个 Bot 写同一个 bot.db 和同一份心跳 → 心跳 pid 来回跳 → 守护进程再重启

真实机器上攒出过 31 对孤儿进程（`python -m app.main --room 1946287911`）。

同一个函数里还有第二个必错项：uv 建的 venv 里 `.venv/Scripts/python.exe` 是
trampoline，`Popen.pid` 记的是它，而心跳里的 `os.getpid()` 是真正的解释器，
**两者永远不同**。旧代码把「不一致」直接判成「PID 复用或残留」。

本脚本断言：
  [1] 心跳在 data/ 下也能找到（不能判成「没有心跳文件」）
  [2] 心跳 pid 与 pidfile pid 不同时仍然算活着
  [3] 心跳过期 → 判死（哪怕 pid 还活着）
  [4] 没有心跳文件 + pid 活着 → 判活（宁可多留，不能误删）
  [5] 没有心跳文件 + pid 已死 → 判死
  [6] 端到端：真 Bot 在跑时 `cleanup_all_stale_pidfiles()` 不许删它的 pidfile
  [7] 真死掉的 pidfile 要被清掉
  [8] 端到端：`stop_room()` 要把「心跳里那个」进程一起杀掉（WebUI 重启后也能停）
  [9] 结构：taskkill 带 /T；stop_room 里读了心跳 pid

    ./.venv/Scripts/python.exe scripts/check_pidfile_liveness.py
"""
from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

ROOM = "1777777"
DEAD_PID = 999999  # 从未存在：Windows 上 os.kill 抛 [WinError 87]

CFG = """room_display_id: {room}
anchor_uid: 111
credential:
  sessdata: ''
features: {{}}
auth:
  wait_for_login: true
  credential_store_path: data/credential.json
storage:
  sqlite_path: data/bot.db
web_ui:
  bot_name: bot
  api_enabled: false
"""


def pid_alive(pid: int) -> bool:
    if not pid:
        return False
    out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}"],
                         capture_output=True).stdout.decode("gbk", "replace")
    return str(pid) in out


def main() -> int:
    fails: list[str] = []

    def ok(label: str, cond: bool, extra="") -> None:
        print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
        if not cond:
            fails.append(label)

    # ── [9] 结构 ───────────────────────────────────────────────
    print("[9] 结构：taskkill 带 /T、stop_room 读了心跳 pid")
    src = (ROOT / "app" / "process_manager.py").read_text(encoding="utf-8")
    tree = ast.parse(src)

    def fn(name: str):
        for n in ast.walk(tree):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name:
                return n
        return None

    kill = fn("_kill_by_pid")
    ok("_kill_by_pid 存在", kill is not None)
    if kill:
        seg = ast.get_source_segment(src, kill) or ""
        ok("Windows 上用 taskkill /T（连子进程）", '"/T"' in seg, seg.count('"/T"'))
        ok("taskkill 失败会记 warning", "warning" in seg)

    stop = fn("stop_room")
    ok("stop_room 存在", stop is not None)
    if stop:
        seg = ast.get_source_segment(src, stop) or ""
        ok("stop_room 读了心跳里的 pid", "_heartbeat_pid(" in seg)

    live_fn = fn("_pidfile_owner_is_live")
    ok("_pidfile_owner_is_live 存在", live_fn is not None)
    if live_fn:
        seg = ast.get_source_segment(src, live_fn) or ""
        ok("心跳路径不再只看房间根目录",
           'data" / hb' in seg or "_read_heartbeat(" in seg, seg[:60])
        ok("不再把 pid 不一致直接判死",
           "hb_pid != pid" in seg and "return False" in seg,
           "（需要允许 trampoline 场景）")

    # ── 纯函数断言 ─────────────────────────────────────────────
    tmp = Path(tempfile.mkdtemp(prefix="pidlive_"))
    (tmp / "data").mkdir(parents=True, exist_ok=True)
    room = tmp / "rooms" / ROOM
    (room / "data").mkdir(parents=True, exist_ok=True)

    os.environ["PYTHONPATH"] = str(ROOT) + os.pathsep + os.environ.get("PYTHONPATH", "")
    from app import process_manager as pm
    pm.set_rooms_base_dir(str(tmp))

    hb_data = room / "data" / "bot_status.json"
    hb_root = room / "bot_status.json"
    me = os.getpid()

    def write_hb(target: Path, pid: int, age: float) -> None:
        target.write_text(json.dumps({"ts": int(time.time() - age), "pid": pid}),
                          encoding="utf-8")

    print("[1] 心跳在 data/ 下时必须能找到")
    write_hb(hb_data, 424242, 1)
    alive, why = pm._pidfile_owner_is_live(room, 424242)
    ok("data/ 下的心跳被读到（不是「没有心跳文件」）", "没有心跳文件" not in why, why)

    print("[2] 心跳 pid 与 pidfile pid 不同（trampoline）仍然算活着")
    write_hb(hb_data, me, 1)
    alive, why = pm._pidfile_owner_is_live(room, DEAD_PID)
    ok("pidfile 指向已死进程、心跳指向活进程 → 活着", alive is True, why)
    ok("原因里说明了 pid 不同", "不同" in why or "pid" in why, why)

    print("[3] 心跳过期 → 判死")
    write_hb(hb_data, me, pm._PIDFILE_HB_FRESH + 30)
    alive, why = pm._pidfile_owner_is_live(room, me)
    ok("心跳过期即使进程还活着也判死", alive is False, why)

    print("[4] 没有心跳文件 + pid 活着 → 判活（宁可多留）")
    hb_data.unlink(missing_ok=True)
    alive, why = pm._pidfile_owner_is_live(room, me)
    ok("没有心跳但进程活着 → 活着", alive is True, why)

    print("[5] 没有心跳文件 + pid 已死 → 判死")
    alive, why = pm._pidfile_owner_is_live(room, DEAD_PID)
    ok("没有心跳且进程已退出 → 死", alive is False, why)

    print("[1b] 老部署把心跳放在房间根目录也认")
    write_hb(hb_root, me, 1)
    alive, why = pm._pidfile_owner_is_live(room, DEAD_PID)
    ok("房间根目录的心跳也能找到", alive is True, why)
    hb_root.unlink(missing_ok=True)

    # ── 端到端：真起一个 Bot ───────────────────────────────────
    (room / "config.yaml").write_text(CFG.format(room=ROOM), encoding="utf-8")
    (tmp / "config.yaml").write_text(CFG.format(room=ROOM), encoding="utf-8")
    hb_data.unlink(missing_ok=True)

    print("[6] 端到端：真 Bot 在跑时 cleanup 不许删它的 pidfile")
    started = pm.start_room(ROOM)
    ok("start_room 成功", started is True)
    launcher = pm._read_pid(ROOM)
    hb_pid = 0
    for _ in range(60):
        if hb_data.exists():
            try:
                hb_pid = int(json.loads(hb_data.read_text(encoding="utf-8")).get("pid") or 0)
            except Exception:  # noqa: BLE001
                hb_pid = 0
            if hb_pid:
                break
        time.sleep(0.5)
    ok("心跳已经写出来", bool(hb_pid), hb_pid)
    ok("心跳 pid 与 pidfile pid 确实不同（正是 trampoline 场景）",
       bool(hb_pid) and hb_pid != launcher, f"pidfile={launcher} hb={hb_pid}")

    cleaned = pm.cleanup_all_stale_pidfiles()
    ok("cleanup 没有删任何 pidfile", cleaned == 0, cleaned)
    ok("pidfile 仍然存在", pm._pidfile(ROOM).exists())
    ok("_is_running 仍然是 True", pm._is_running(ROOM) is True)
    ok("room_status 仍然是 running", pm.room_status(ROOM) == "running")

    print("[8] 端到端：WebUI 重启后 stop_room 仍然能停掉真正的进程")
    pm._procs.clear()          # 模拟 WebUI 被重拉：内存里的进程对象没了
    pm.stop_room(ROOM)
    time.sleep(2.0)
    ok("pidfile 指向的进程已退出", not pid_alive(launcher), launcher)
    ok("心跳里那个真正的 Bot 也已退出", not pid_alive(hb_pid), hb_pid)
    ok("pidfile 被清掉", not pm._pidfile(ROOM).exists())

    print("[8b] 启动器已被回收、只剩心跳里那个进程时，stop 也必须杀掉它")
    # 造一个「真在跑」的进程（等价于 trampoline 死了、真正的 Bot 还活着），
    # 让 pidfile 指向一个已死 pid、心跳指向它。
    fake = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(180)"])
    time.sleep(1.0)
    ok("替身进程起来了", pid_alive(fake.pid), fake.pid)
    pm._pidfile(ROOM).write_text(str(DEAD_PID), encoding="utf-8")
    write_hb(hb_data, fake.pid, 1)
    pm.stop_room(ROOM)
    time.sleep(2.0)
    ok("pidfile 已死但心跳进程仍活着时，stop 把它杀掉了",
       not pid_alive(fake.pid), fake.pid)
    try:
        fake.kill()
    except Exception:  # noqa: BLE001
        pass

    print("[7] 真死掉的 pidfile 要被清掉")
    pm._pidfile(ROOM).write_text(str(DEAD_PID), encoding="utf-8")
    write_hb(hb_data, DEAD_PID, pm._PIDFILE_HB_FRESH + 60)
    cleaned = pm.cleanup_all_stale_pidfiles()
    ok("残留 pidfile 被清理", cleaned >= 1 and not pm._pidfile(ROOM).exists(), cleaned)
    hb_data.unlink(missing_ok=True)

    shutil.rmtree(tmp, ignore_errors=True)

    print()
    if fails:
        print(f"FAILED {len(fails)} 项: {fails[:6]}")
        return 1
    print("PIDFILE LIVENESS OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
