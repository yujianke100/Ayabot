"""启动「未经证实」时不许报「已启动」。

## 背景

`start_room()` 会在 `_START_VERIFY_MAX`（8 秒）内等子进程写出 `config_ok` 阶段标记
（`data/bot_phase.json`，`app/main.py` 在 `load_config()` 成功后立刻写）。
超时以前**按启动成功处理** —— 进程还活着就报「已启动」。

机器负载高时（实测跑全量门禁时）子进程 8 秒都进不到 `load_config()`，于是配置写错的
房间被报「已启动」，几秒后它自己退出、界面变回「已停止」，而**卡片上没有任何原因**
（`bot_error.json` 只在 `start_room()` 的等待循环里写）。用户看到的是
「点了启动，闪一下又停了」。

## 修法

超时不再当成功：记进 `_UNVERIFIED_START`，`/api/rooms/<id>/start` 如实回
`status="starting"`，并起一个后台线程 `_watch_start_result()` 继续确认 ——
进程退出就把原因写进 `bot_error.json`，配置读通了就清掉标记。

## 本脚本覆盖（无端口、不 spawn、不连网）

[1] `start_verified()` 与 `_UNVERIFIED_START` 的语义
[2] 后台复核：进程退出 → 写 `bot_error.json`（取日志里的 ERROR 行）+ 清标记 + 删 pidfile
[3] 后台复核：看到 `config_ok` → 清标记、**不**写 bot_error
[4] 端点层：未证实 → `status="starting"`；已证实 → `status="running"`
[5] `stop_room()` 会把「启动中」清掉（用户点了停止就别再说启动中）

    ./.venv/Scripts/python.exe scripts/check_start_verified.py
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ["AYABOT_TEST_GUARD"] = "1"

ROOM = "1946287911"


class _FakeProc:
    """假 Popen：`poll()` 返回给定的退出码（None = 还活着）。"""

    def __init__(self, code: int | None = None, pid: int = 4242) -> None:
        self._code = code
        self.pid = pid
        self.returncode = code

    def poll(self):
        return self._code


def main() -> int:
    import app.process_manager as pm

    fails: list[str] = []

    def ok(label: str, cond: bool, extra="") -> None:
        print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
        if not cond:
            fails.append(label)

    tmp = Path(tempfile.mkdtemp(prefix="startver_"))
    try:
        room = tmp / "rooms" / ROOM
        data = room / "data"
        data.mkdir(parents=True)
        (room / "config.yaml").write_text(
            (ROOT / "config.example.yaml").read_text(encoding="utf-8"), encoding="utf-8")
        pm.set_rooms_base_dir(str(tmp))

        # ── [1] 语义 ────────────────────────────────────────────
        print("[1] start_verified() 默认视为「已证实」，进了未证实集合才算未证实")
        pm._UNVERIFIED_START.discard(ROOM)
        ok("默认是已证实", pm.start_verified(ROOM) is True)
        pm._UNVERIFIED_START.add(ROOM)
        ok("进了集合就是未证实", pm.start_verified(ROOM) is False)
        ok("别的房间不受影响", pm.start_verified("999") is True)
        pm._UNVERIFIED_START.discard(ROOM)

        # ── [2] 后台复核：进程退出 ─────────────────────────────
        print("[2] 后台复核：进程退出 → 写原因 + 清标记 + 删 pidfile")
        log = room / "bot.log"
        log.write_text(
            "2026-12-13 03:00:00,000 [INFO] bili-live-robot: robot started\n"
            "2026-12-13 03:00:00,500 [ERROR] bili-live-robot: "
            "配置文件 x.yaml：`anchor_uid`（主播 UID）必须是数字，当前是 'abc'\n",
            encoding="utf-8")
        pidf = tmp / "rooms" / ROOM / "bot.pid"
        pidf.write_text("4242", encoding="utf-8")
        pm._UNVERIFIED_START.add(ROOM)
        pm._watch_start_result(
            ROOM, _FakeProc(code=1), data / "bot_phase.json", room, log, data, budget=3.0)
        reason = ""
        try:
            reason = str(json.loads((data / "bot_error.json").read_text(encoding="utf-8"))
                         .get("reason") or "")
        except Exception as exc:  # noqa: BLE001
            reasons_err = repr(exc)
        ok("写了 bot_error.json", bool(reason), reason[:90] or "(空)")
        ok("原因里带字段名（不是只有退出码）", "anchor_uid" in reason, reason[:90])
        ok("原因里带当前值", "abc" in reason, reason[:90])
        ok("标记被清掉（不再说启动中）", pm.start_verified(ROOM) is True)
        ok("pidfile 被删掉（不留假的运行中）", not pidf.exists())

        # ── [3] 后台复核：看到阶段标记 ─────────────────────────
        print("[3] 后台复核：看到 config_ok → 清标记、不写 bot_error")
        (data / "bot_error.json").unlink(missing_ok=True)
        (data / "bot_phase.json").write_text(
            json.dumps({"phase": "config_ok", "ts": int(time.time()), "pid": 4242}),
            encoding="utf-8")
        pm._UNVERIFIED_START.add(ROOM)
        pm._watch_start_result(
            ROOM, _FakeProc(code=None), data / "bot_phase.json", room, log, data, budget=3.0)
        ok("标记被清掉（确认成功）", pm.start_verified(ROOM) is True)
        ok("没有误写 bot_error.json", not (data / "bot_error.json").exists())

        # ── [4] 端点层 ─────────────────────────────────────────
        print("[4] /api/rooms/<id>/start 的说法跟 start_verified 一致")
        from app.web import server as srv

        srv._ROOMS_BASE_DIR = str(tmp)
        pm.set_rooms_base_dir(str(tmp))   # 两条记账必须一致（门禁会查）
        srv._ROOM_DB_PATH_CACHE.clear()
        srv._DB_PATH = str(tmp / "data" / "bot.db")
        srv._CONFIG_YAML_PATH = str(tmp / "config.yaml")
        (tmp / "data").mkdir(parents=True, exist_ok=True)
        (tmp / "config.yaml").write_text(
            (ROOT / "config.example.yaml").read_text(encoding="utf-8"), encoding="utf-8")

        async def _start_once() -> dict:
            return await srv.api_start_room(ROOM)

        orig_async = pm.start_room_async
        orig_save = srv._save_room_states
        orig_desired = srv._mark_desired
        orig_clear = srv._clear_crash_state

        async def _fake_start(_rid: str) -> bool:
            return True

        orig_srv_start = srv.start_room_async
        try:
            # **patch 端点里真正用的那个名字**：server.py 是
            # `from app.process_manager import start_room_async`，patch
            # `pm.start_room_async` 对端点完全无效（第一次就踩了这个）。
            srv.start_room_async = _fake_start           # type: ignore[assignment]
            srv._save_room_states = lambda: None        # type: ignore[assignment]
            srv._mark_desired = lambda rid, val: True   # type: ignore[assignment]
            srv._clear_crash_state = lambda rid: None   # type: ignore[assignment]

            pm._UNVERIFIED_START.add(ROOM)
            print(f"       诊断: base={srv._ROOMS_BASE_DIR} exists={srv._room_exists(ROOM)}")
            body = asyncio.run(_start_once())
            if hasattr(body, "body"):
                print("       JSONResponse:", body.status_code, body.body[:160])
                body = {}
            ok("未证实 → status=starting", body.get("status") == "starting", body.get("status"))
            ok("未证实 → 带一句人话提示", bool(body.get("note")), body.get("note"))

            pm._UNVERIFIED_START.discard(ROOM)
            body = asyncio.run(_start_once())
            if hasattr(body, "body"):
                print("       JSONResponse:", body.status_code, body.body[:160])
                body = {}
            ok("已证实 → status=running", body.get("status") == "running", body.get("status"))
            ok("已证实 → 不带「尚未确认」的提示", not body.get("note"), body.get("note"))
        finally:
            srv.start_room_async = orig_srv_start       # type: ignore[assignment]
            srv._save_room_states = orig_save           # type: ignore[assignment]
            srv._mark_desired = orig_desired            # type: ignore[assignment]
            srv._clear_crash_state = orig_clear         # type: ignore[assignment]

        # ── [5] stop_room 清标记 ───────────────────────────────
        print("[5] stop_room() 会把「启动中」清掉")
        pm._UNVERIFIED_START.add(ROOM)
        pm.stop_room(ROOM)
        ok("停止后不再说启动中", pm.start_verified(ROOM) is True)

        # ── [6] 真的走一遍超时分支 ─────────────────────────────
        # 上面几段都是直接往 `_UNVERIFIED_START` 里塞值，验证的是「标记怎么被用」；
        # 这一段验证「超时真的会记这个标记」—— 否则把 add() 删掉，上面全绿。
        # 不 spawn：把 `subprocess.Popen` 换成一个假进程（永远活着），
        # 测的是 `start_room()` 的阶段标记判定逻辑本身，不是进程创建。
        print("[6] 超时分支：真实走 start_room()，进程活着但没写阶段标记")
        marker = data / "bot_phase.json"
        marker.unlink(missing_ok=True)
        pm._UNVERIFIED_START.discard(ROOM)
        old_popen = pm.subprocess.Popen
        old_max = pm._START_VERIFY_MAX
        old_exe = pm.sys_executable

        class _AliveProc:
            pid = 5150
            returncode = None

            def poll(self):
                return None

        # 超时之后**必须有人接着看**：进程可能过几秒才崩，那时没人写
        # `bot_error.json`，卡片上只剩「已停止」四个字。所以这里盯住
        # 「后台复核线程真的被启动了没有」—— 只验标记的话，把 Thread(...) 删掉
        # 本脚本仍然全绿（实测：这就是一条假绿）。
        watchers: list[str] = []
        old_watch = pm._watch_start_result

        def _spy(room_id, *a, **k):  # noqa: ANN001
            watchers.append(str(room_id))

        try:
            pm.subprocess.Popen = lambda *a, **k: _AliveProc()  # type: ignore[assignment]
            pm._START_VERIFY_MAX = 0.3
            pm.sys_executable = lambda: "python"               # type: ignore[assignment]
            pm._watch_start_result = _spy                       # type: ignore[assignment]
            started = pm.start_room(ROOM)
            import time as _t
            for _ in range(20):                                 # 最多等 1 秒
                if watchers:
                    break
                _t.sleep(0.05)
        finally:
            pm.subprocess.Popen = old_popen                     # type: ignore[assignment]
            pm._START_VERIFY_MAX = old_max
            pm.sys_executable = old_exe                         # type: ignore[assignment]
            pm._watch_start_result = old_watch                  # type: ignore[assignment]
        ok("start_room 仍返回 True（进程还活着，不该判死）", started is True, started)
        ok("但状态是「未证实」", pm.start_verified(ROOM) is False,
           pm.start_verified(ROOM))
        ok("后台复核线程真的被启动了（超时后有人接着看）",
           watchers == [ROOM], watchers)
        # 收尾：watcher 线程是 daemon，清掉记账即可，不阻塞退出
        pm.stop_room(ROOM)
        ok("停止后恢复「已证实」（不再说启动中）", pm.start_verified(ROOM) is True)
        # ── [7] 死因不能张冠李戴 ───────────────────────────────
        # `truncate_log_file` 只在小文件超限时才真截断，上一次失败留下的
        # `[ERROR] ...` 还在末尾。新一次启动如果连 ERROR 都没写（解释器层就死了），
        # 老实现会把**上一轮**的死因当成这一轮的报给用户。
        print("[7] 死因只看这次启动之后的日志（since 偏移）")
        stale = tmp / "stale.log"
        stale.write_text(
            "2026-12-13 02:00:00,000 [ERROR] bili-live-robot: 上一次的死因 anchor_uid=old\n",
            encoding="utf-8")
        offset = stale.stat().st_size
        ok("没有新内容时不报旧错误",
           pm._last_error_from_log(stale, since=offset) == "",
           pm._last_error_from_log(stale, since=offset))
        with stale.open("a", encoding="utf-8") as fh:
            fh.write("No module named 'app'\n")
        got = pm._last_error_from_log(stale, since=offset)
        ok("新内容能读到（且不是旧的那行）", "No module named" in got, got[:80])
        ok("旧的那行不会冒充这次的原因", "old" not in got, got[:80])
        ok("不传 since 时仍能读到旧内容（向后兼容）",
           "上一次的死因" in pm._last_error_from_log(stale), "")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if fails:
        print(f"FAILED {len(fails)} 项: {fails}")
        return 1
    print("START VERIFIED OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
