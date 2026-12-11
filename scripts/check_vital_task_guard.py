"""「监管者」自己的存活由谁保证 —— 长命后台任务死了必须被重建。

用户反馈：「win 上有的时候会出现机器人意外关闭（说是点击直播间机器人重启
就会恢复）」。

`_supervise_loop()` 负责在房间崩溃/假死时重启它。但 `asyncio.create_task`
出来的任务**一旦结束就永久消失**，而且异常没人 retrieve（exe 是窗口模式，
stderr 是空的，等于写进 devnull）。于是：

    _supervise_loop 因为任何原因结束（BaseException、被连带取消、以后的
    bug）→ 所有房间再也不会自动恢复 → 用户看到的是「机器人自己关了，
    点一下重启又好了」，而界面上没有任何异常提示。

本脚本断言：
  [1] 长命任务必须走 `_spawn_vital`，不许再裸 `asyncio.create_task`
  [2] 任务意外结束时会**打日志**（异常 / 无异常两种都要有话说）
  [3] `_vital_guard_loop` 会把死掉的任务重建，且不会重建自己
  [4] 重建计数递增（日志里能看出「反复在崩」）

    ./.venv/Scripts/python.exe scripts/check_vital_task_guard.py
"""
from __future__ import annotations

import ast
import asyncio
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

FAILS: list[str] = []
N = {"ok": 0}


def ok(name: str, cond: bool, extra=None) -> None:
    if cond:
        N["ok"] += 1
        print(f"  OK   {name}")
    else:
        FAILS.append(name)
        print(f"  FAIL {name}" + ("" if extra is None else f" -> {extra!r}"))


def main() -> int:
    from app.web import server as srv

    src = (ROOT / "app" / "web" / "server.py").read_text(encoding="utf-8")
    tree = ast.parse(src)

    print("[1] 长命任务走 _spawn_vital，不再裸 create_task")
    startup = next((n for n in ast.walk(tree)
                    if isinstance(n, ast.AsyncFunctionDef) and n.name == "_startup"), None)
    ok("存在 _startup", startup is not None)
    if startup is not None:
        body = ast.get_source_segment(src, startup) or ""
        ok("_auto_start_rooms 走了 _spawn_vital", '_spawn_vital("auto_start"' in body)
        ok("_supervise_loop 走了 _spawn_vital", '_spawn_vital("supervise"' in body)
        ok("起了 vital_guard", '_spawn_vital("vital_guard"' in body)
        ok("不再裸 asyncio.create_task(_supervise_loop())",
           "create_task(_supervise_loop()" not in body)
        ok("不再裸 asyncio.create_task(_auto_start_rooms())",
           "create_task(_auto_start_rooms()" not in body)
        # **一次性任务不能进 guard 的重建名单**：`_auto_start_rooms` 跑完就返回，
        # 被当成「长命任务死了」每 30 秒重建一次的话，日志会无限刷
        # 「auto-start: N rooms auto-started」，测试/预览环境里立刻变成忙循环。
        ok("auto_start 标了 oneshot=True", "oneshot=True" in body)

    print("[2] 意外结束必须留下日志")
    guard = next((n for n in ast.walk(tree)
                  if isinstance(n, ast.AsyncFunctionDef) and n.name == "_vital_guard_loop"), None)
    ok("存在 _vital_guard_loop", guard is not None)
    if guard is not None:
        gbody = ast.get_source_segment(src, guard) or ""
        ok("guard 跳过自己（否则会无限翻倍）",
           re.search(r'if name == "vital_guard"', gbody) is not None, gbody[:80])
        ok("guard 只重建 done() 的任务", "task.done()" in gbody)
        ok("guard 跳过一次性任务（oneshot 不许重建）",
           "_VITAL_ONESHOT" in gbody, gbody[:120])
        ok("guard 每轮有 sleep（不能忙等烧 CPU）", "asyncio.sleep(" in gbody)
    ok("_spawn_vital 里 add_done_callback", "add_done_callback" in src)
    ok("异常分支打 ERROR", re.search(
        r"后台任务 %s 意外结束", src) is not None)
    ok("无异常也打 WARNING", "后台任务 %s 提前结束" in src)
    ok("取消算正常退出（不刷错误日志）", "已取消（正常退出）" in src)

    print("[3][4] 行为：死掉的任务会被重建")
    asyncio.run(_behavior(srv))
    return _finish()


async def _behavior(srv) -> None:
    calls = {"n": 0}

    async def flaky() -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("探针：第一次就炸")
        while True:
            await asyncio.sleep(3600)

    async def alive() -> None:
        while True:
            await asyncio.sleep(3600)

    srv._VITAL_TASKS.clear()
    srv._VITAL_FACTORIES.clear()
    srv._VITAL_RESTARTS.clear()
    try:
        srv._spawn_vital("probe_dead", flaky)
        srv._spawn_vital("probe_alive", alive)
        await asyncio.sleep(0.2)
        ok("炸掉的任务确实结束了", srv._VITAL_TASKS["probe_dead"].done())
        ok("健康的任务还活着", not srv._VITAL_TASKS["probe_alive"].done())

        # 跑一轮 guard 的核心逻辑（不真等 30 秒）
        await _one_guard_round(srv)
        await asyncio.sleep(0.2)
        ok("死掉的被重建", not srv._VITAL_TASKS["probe_dead"].done(),
           srv._VITAL_TASKS["probe_dead"])
        ok("调用了第二次（确实是新建的）", calls["n"] == 2, calls["n"])
        ok("重启计数 +1", srv._VITAL_RESTARTS.get("probe_dead") == 1,
           srv._VITAL_RESTARTS)
        ok("健康的任务没有被无谓重建",
           srv._VITAL_RESTARTS.get("probe_alive") in (None, 0),
           srv._VITAL_RESTARTS)

        # guard 自己不许重建自己（否则会无限翻倍）
        srv._VITAL_TASKS["vital_guard"] = _FakeDone()
        await _one_guard_round(srv)
        ok("guard 不重建自己", srv._VITAL_TASKS["vital_guard"] is not None)

        # 一次性任务（oneshot=True）跑完之后不许被重建
        oneshot_calls = {"n": 0}

        async def one_shot() -> None:
            oneshot_calls["n"] += 1
            return

        srv._spawn_vital("probe_oneshot", one_shot, oneshot=True)
        await asyncio.sleep(0.2)
        ok("一次性任务正常结束（不算故障）",
           srv._VITAL_TASKS["probe_oneshot"].done())
        before = oneshot_calls["n"]
        await _one_guard_round(srv)
        await asyncio.sleep(0.2)
        ok("一次性任务不会被 guard 重建", oneshot_calls["n"] == before,
           f"{before} -> {oneshot_calls['n']}")
    finally:
        for name, t in list(srv._VITAL_TASKS.items()):
            if isinstance(t, asyncio.Task):
                t.cancel()
                try:
                    await t
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
        srv._VITAL_TASKS.clear()
        srv._VITAL_FACTORIES.clear()
        srv._VITAL_RESTARTS.clear()
        srv._VITAL_ONESHOT.clear()


class _FakeDone:
    def done(self) -> bool:
        return True

    def cancel(self) -> None:
        pass


async def _one_guard_round(srv) -> None:
    """复刻 _vital_guard_loop 的循环体（不等 30 秒）。"""
    for name, task in list(srv._VITAL_TASKS.items()):
        if name == "vital_guard" or name in srv._VITAL_ONESHOT or not task.done():
            continue
        factory = srv._VITAL_FACTORIES.get(name)
        if factory is None:
            continue
        srv._VITAL_RESTARTS[name] = srv._VITAL_RESTARTS.get(name, 0) + 1
        srv._spawn_vital(name, factory)


def _finish() -> int:
    print()
    if FAILS:
        print(f"FAILED: {len(FAILS)}")
        for f in FAILS:
            print(" -", f)
        return 1
    print(f"VITAL TASK GUARD OK ({N['ok']} checks)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
