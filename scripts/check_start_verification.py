"""启动必须「验证过真的活着」，崩溃必须收掉凭证刷新循环。

两个连着用户反馈的真实缺陷（冻结 exe 模式 = 绝大多数 Windows 用户）：

[A] `start_bot_in_process()` 建完 Task 立刻 `return True`。
    子进程模式 `start_room()` 有 `_START_VERIFY_SECONDS = 1.5` 的验证窗口，
    同进程模式**一个都没有**。于是 `prepare_credential()` 抛异常、`LiveRobot.run()`
    立刻崩这类情况，`/api/rooms/{id}/start` 与 `/restart` 都返回
    200 `{"ok": true, "status": "running"}` —— 用户看到「已启动」，刷新一下是
    「已停止」，而且永远不知道原因（真正的原因一直躺在 bot_error.json 里没人读）。

[B] Bot 崩溃后 `_inproc_bots[room_id]` 里的 entry 不会消失，再次启动是**覆盖式赋值**
    → 上一轮 `AuthManager` 连同它的 `_refresh_loop` 被丢在后台。实测连点三次「启动」
    攒出 3 个存活刷新循环，每个每 5 分钟刷同一个 B站 凭证。刷新是**轮换**语义，
    多个循环互相把对方的 cookie 作废 → 「刚才还好好的，现在又说登录失效」。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

FAILS: list[str] = []
SCRATCH = Path(os.environ.get("TMPDIR") or tempfile.gettempdir()) / "check_start_verify"
ROOM = "2999999666"


def ok(label: str, cond: bool, extra: str = "") -> None:
    if cond:
        print(f"  ok   {label}")
    else:
        FAILS.append(label)
        print(f"  FAIL {label}" + (f"  [{extra}]" if extra else ""))


def build_room(room_id: str = ROOM) -> None:
    if SCRATCH.exists():
        shutil.rmtree(SCRATCH, ignore_errors=True)
    d = SCRATCH / "rooms" / room_id
    (d / "data").mkdir(parents=True, exist_ok=True)
    (SCRATCH / "accounts").mkdir(parents=True, exist_ok=True)
    (d / "config.yaml").write_text(
        "room_display_id: {rid}\n"
        "anchor_uid: 1\n"
        "account_uid: 1\n"
        "credential:\n  sessdata: 'x'\n  bili_jct: 'y'\n  buvid3: ''\n  dedeuserid: '1'\n"
        "storage:\n  sqlite_path: data/bot.db\n"
        "runtime:\n  timezone: Asia/Shanghai\n  log_level: INFO\n"
        "auth:\n  credential_store_path: accounts/cred.json\n  refresh_interval_seconds: 300\n"
        "features: {{}}\n".format(rid=room_id), encoding="utf-8")


def live_refresh_loops() -> int:
    me = asyncio.current_task()
    n = 0
    for t in asyncio.all_tasks():
        if t is me or t.done():
            continue
        try:
            if t.get_coro().__qualname__.endswith("_refresh_loop"):
                n += 1
        except Exception:  # noqa: BLE001
            pass
    return n


async def scenario() -> None:
    import app.process_manager as pm
    from app import auth as A
    from app import bot as B

    pm.set_rooms_base_dir(str(SCRATCH))
    real_prepare = A.AuthManager.prepare_credential
    real_run = B.LiveRobot.run

    async def fake_prepare(self):
        from bilibili_api.utils.network import Credential
        return Credential(sessdata="x", bili_jct="y", buvid3=None, dedeuserid="1")

    async def boom_run(self):
        raise RuntimeError("模拟 LiveRobot.run() 立刻崩溃")

    async def quiet_run(self):
        await asyncio.sleep(3600)

    A.AuthManager.prepare_credential = fake_prepare
    try:
        # ── [1] 启动即崩必须返回 False，并把原因写下来 ──
        print("[1] 启动即崩 → 必须报失败（不能报「已启动」）")
        build_room()
        B.LiveRobot.run = boom_run
        ok_start = await pm.start_bot_in_process(ROOM)
        ok("start_bot_in_process() 返回 False", ok_start is False, repr(ok_start))
        ok("room_status() 不是 running", pm.room_status(ROOM) != "running",
           pm.room_status(ROOM))
        err = SCRATCH / "rooms" / ROOM / "data" / "bot_error.json"
        ok("bot_error.json 留下来（界面能说出原因）", err.exists())
        reason = ""
        if err.exists():
            reason = str(json.loads(err.read_text(encoding="utf-8")).get("reason") or "")
        ok("原因里带着异常原文（不是只有「启动失败」四个字）",
           "模拟 LiveRobot.run() 立刻崩溃" in reason, reason[:80])
        ok("失败后 entry 已摘掉",
           ROOM not in pm._inproc_bots)
        ok("失败后没有残留刷新循环", live_refresh_loops() == 0,
           f"n={live_refresh_loops()}")

        # ── [2] 正常运行必须返回 True ──
        print("[2] Bot 活着 → 必须报成功")
        build_room()
        B.LiveRobot.run = quiet_run
        ok_start2 = await pm.start_bot_in_process(ROOM)
        ok("start_bot_in_process() 返回 True", ok_start2 is True, repr(ok_start2))
        ok("room_status() == running", pm.room_status(ROOM) == "running",
           pm.room_status(ROOM))
        ok("存活刷新循环恰好 1 个", live_refresh_loops() == 1, f"n={live_refresh_loops()}")
        await pm.stop_room_async(ROOM)
        ok("停止后刷新循环归零", live_refresh_loops() == 0, f"n={live_refresh_loops()}")

        # ── [3] 崩 → 启 → 崩 → 启：刷新循环不许累积 ──
        print("[3] 反复崩溃后重启，凭证刷新循环不许累积")
        build_room()
        B.LiveRobot.run = boom_run
        counts = []
        for _ in range(3):
            await pm.start_bot_in_process(ROOM)
            await asyncio.sleep(0.2)
            counts.append(live_refresh_loops())
        ok("三次「启动即崩」后存活刷新循环 ≤ 1", max(counts) <= 1, str(counts))
        ok("最后一次之后是 0", counts[-1] == 0, str(counts))

        # ── [4] 崩溃发生在刷新循环起来之后 ──
        # run() 崩溃时 prepare_credential + start_refresh_loop 都已经跑过，
        # 所以这条专门验证 `_supervised_run` 的 finally 有没有 cancel 它。
        # （[1]~[3] 里 prepare_credential 之后立刻崩，能抓到泄漏但抓不到单次遗留。）
        print("[4] 崩溃发生在刷新循环起来之后，单次也不许留")
        build_room()
        B.LiveRobot.run = boom_run
        await pm.start_bot_in_process(ROOM)
        await asyncio.sleep(0.2)
        ok("崩溃后 entry 不在（没有半截状态）", ROOM not in pm._inproc_bots)
        ok("崩溃后刷新循环为 0（finally 收掉了）", live_refresh_loops() == 0,
           f"n={live_refresh_loops()}")

        # ── [5] 活得比验证窗口久，之后才崩 ──
        # **这条是唯一能单独验证 finally 的**：验证窗口（1.5s）内崩的话，
        # 启动方自己会把 entry 摘掉并 `auth.stop()`，于是「finally 有没有 cancel」
        # 被掩盖掉了（实测：只把 finally 那行删掉，[1]~[4] 一条都不红）。
        print("[5] 跑过验证窗口之后再崩，刷新循环一样要收掉")
        build_room()

        async def late_crash(self):
            await asyncio.sleep(2.0)
            raise RuntimeError("跑到一半才崩")

        B.LiveRobot.run = late_crash
        ok_late = await pm.start_bot_in_process(ROOM)
        ok("验证窗口内没崩 → 报成功", ok_late is True, repr(ok_late))
        ok("此时刷新循环 1 个", live_refresh_loops() == 1, f"n={live_refresh_loops()}")
        await asyncio.sleep(1.2)          # 2.0s 处崩，现在应该已经结束了
        ok("崩溃后刷新循环归零（finally 收掉了）", live_refresh_loops() == 0,
           f"n={live_refresh_loops()}")

        # ── [6] 上一轮遗留 entry 里的刷新循环必须被收掉 ──
        # 直接构造「entry 还在、task 已死、auth 的刷新循环还活着」这个状态，
        # 不依赖崩溃路径 —— 不然又被 [1]~[5] 的清理掩盖。
        print("[6] 上一轮遗留的 entry（含活着的刷新循环）要被清掉")
        build_room()
        B.LiveRobot.run = quiet_run
        from app.config import load_config
        stale_auth = A.AuthManager(
            load_config(str(SCRATCH / "rooms" / ROOM / "config.yaml")))
        from bilibili_api.utils.network import Credential
        stale_auth.start_refresh_loop(
            Credential(sessdata="x", bili_jct="y", buvid3=None, dedeuserid="1"))
        dead_task = asyncio.create_task(asyncio.sleep(0))
        await asyncio.sleep(0.05)
        pm._inproc_bots[ROOM] = ({}, stale_auth, dead_task)
        ok("注入成功：死 entry + 1 个活刷新循环",
           dead_task.done() and live_refresh_loops() == 1, f"n={live_refresh_loops()}")
        ok_start6 = await pm.start_bot_in_process(ROOM)
        ok("起得来", ok_start6 is True, repr(ok_start6))
        ok("遗留的那个刷新循环被收掉（只剩新 Bot 自己的 1 个）",
           live_refresh_loops() == 1, f"n={live_refresh_loops()}")
        await pm.stop_room_async(ROOM)
        ok("全停干净", live_refresh_loops() == 0, f"n={live_refresh_loops()}")

        # ── [7] 停止：某个后台任务已经崩了，stop 也真的能停 ──
        # `LiveRobot.shutdown()` 里 `await task` 对一个已异常退出的任务会把它自己的
        # 异常重抛一次（`suppress(CancelledError)` 接不住 RuntimeError），而
        # `stop_bot_in_process` 以前整个函数体共用一个 try/except →
        # `task.cancel()` 被跳过 → 界面「已停止」，Bot 还在收礼物、还在写库。
        print("[7] 停止：后台任务崩过也要真的停下来")
        build_room()

        async def run_with_dead_worker(self):
            async def boom_worker():
                raise RuntimeError("发弹幕的后台任务崩了")

            t = asyncio.create_task(boom_worker())
            await asyncio.sleep(0.1)
            # 守护任务放弃重建时，属性就停在这个已死的任务上（真实形状）
            self._msg_worker_task = t
            while True:
                await asyncio.sleep(0.1)

        B.LiveRobot.run = run_with_dead_worker
        ok_start7 = await pm.start_bot_in_process(ROOM)
        ok("起得来", ok_start7 is True, repr(ok_start7))
        await asyncio.sleep(0.4)
        entry7 = pm._inproc_bots.get(ROOM)
        bot_task = entry7[2] if entry7 else None
        robot7 = (entry7[0].get("robot") if entry7 else None)
        ok("Bot 主 Task 活着", bot_task is not None and not bot_task.done())
        await pm.stop_room_async(ROOM)
        await asyncio.sleep(0.4)
        still = bot_task is not None and not bot_task.done()
        ok("**stop 之后 Bot 主 Task 必须结束**（否则「已停止」是假的）", not still)
        ok("停止后 entry 也没了", ROOM not in pm._inproc_bots)
        # **这条单独验证 `shutdown()` 里的 except**：后台任务崩了以后 `await task`
        # 会重抛它自己的异常，shutdown() 半路中断 → 末尾的 `store.close()` 被跳过
        # → SQLite 连接泄漏 → Windows 上连房间目录都删不掉（WinError 32）。
        # 光靠「主 Task 有没有结束」验不出来：`stop_bot_in_process` 的三步拆分
        # 会把 abort 兜住，所以两个修复会互相掩盖。
        closed = False
        if robot7 is not None:
            try:
                robot7.store._conn.execute("SELECT 1")
            except Exception:  # noqa: BLE001
                closed = True
        ok("**shutdown() 被打断了也要 close 掉 store**（否则删房间 WinError 32）",
           closed, "store 还开着")
        if still:
            bot_task.cancel()
            try:
                await bot_task
            except BaseException:  # noqa: BLE001
                pass

        # ── [8] robot.shutdown() 自己抛异常，stop 也必须能停 ──
        # 这条单独验证 `stop_bot_in_process` 的三步拆分（[7] 验不出来：
        # shutdown() 内部一旦全兜住就不会抛，拆分与否结果一样）。
        print("[8] shutdown() 自己抛异常时，stop 仍然必须能停")
        build_room()
        B.LiveRobot.run = quiet_run
        real_shutdown = B.LiveRobot.shutdown

        async def raising_shutdown(self):
            raise RuntimeError("shutdown 自己炸了")

        B.LiveRobot.shutdown = raising_shutdown
        try:
            ok_start8 = await pm.start_bot_in_process(ROOM)
            ok("起得来", ok_start8 is True, repr(ok_start8))
            entry8 = pm._inproc_bots.get(ROOM)
            task8 = entry8[2] if entry8 else None
            await pm.stop_room_async(ROOM)
            await asyncio.sleep(0.4)
            ok("**shutdown() 抛异常也必须把 Bot 主 Task 停掉**",
               task8 is not None and task8.done(),
               f"done={task8.done() if task8 else None}")
            if task8 is not None and not task8.done():
                task8.cancel()
                try:
                    await task8
                except BaseException:  # noqa: BLE001
                    pass
        finally:
            B.LiveRobot.shutdown = real_shutdown
    finally:
        A.AuthManager.prepare_credential = real_prepare
        B.LiveRobot.run = real_run
        try:
            await pm.stop_room_async(ROOM)
        except Exception:  # noqa: BLE001
            pass


def structural() -> None:
    pm_src = (ROOT / "app/process_manager.py").read_text(encoding="utf-8")
    bot_src = (ROOT / "app/bot.py").read_text(encoding="utf-8")
    auth_src = (ROOT / "app/auth.py").read_text(encoding="utf-8")
    srv_src = (ROOT / "app/web/server.py").read_text(encoding="utf-8")

    print("[9] 两条启动路径都要有验证窗口")
    # 子进程模式的判据是**可验证的阶段标记**，不是「等 1.5 秒还活着」：
    # 子进程在 import bilibili_api 那几秒里一定活着，配置写错要到 load_config 才炸，
    # 负载高时 1.5 秒根本进不到 load_config → 「配置写错」被报成「已启动」。
    # （实测必现：全量门禁里 check_config_errors 就是这样变红的，而它当时
    #   正在和 PyInstaller 打包抢 CPU。）
    ok("子进程路径等的是 bot_phase.json 的 config_ok 标记",
       "_read_phase_marker(phase_file)" in pm_src
       and '"bot_phase.json"' in pm_src or "bot_phase.json" in pm_src,
       "要能看到 _read_phase_marker 与 bot_phase.json")
    ok("子进程路径的上限是 _START_VERIFY_MAX 而不是 1.5 秒",
       "_START_VERIFY_MAX" in pm_src)
    ok("启动前先删掉上一轮的标记（不许冒充）",
       re.search(r"phase_file\.unlink\(missing_ok=True\)", pm_src) is not None)
    ok("同进程路径也用了 _START_VERIFY_SECONDS",
       pm_src.count("_START_VERIFY_SECONDS") >= 2,
       f"出现 {pm_src.count('_START_VERIFY_SECONDS')} 次")
    ok("同进程路径检查 task.done()",
       re.search(r"if task\.done\(\):\s*\n\s*_inproc_bots\.pop", pm_src) is not None)
    ok("旧注释「返回 True 表示已受理」不许回来",
       "返回 True 表示已受理" not in pm_src)

    # 标记必须**紧跟 load_config** 写，写在别的阶段就等于没解决
    main_src = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    ok("app/main.py 有 _write_phase_marker",
       "def _write_phase_marker(" in main_src)
    ok("标记写在 load_config 成功之后、init_app 之前",
       main_src.index('_write_phase_marker(config, "config_ok")')
       < main_src.index("init_app(config"),
       "顺序不对：标记必须早于 init_app")
    ok("阶段标记写失败不影响启动",
       re.search(r"def _write_phase_marker.*?except Exception:.*?pass", main_src, re.S)
       is not None)

    print("[10] 刷新循环的清理点")
    ok("AuthManager 有同步版 cancel_refresh_now", "def cancel_refresh_now(self)" in auth_src)
    # 用 AST 看**函数体里有没有 Await 节点** —— 直接搜字符串会被注释/文档字符串里的
    # "await" 骗到（第一版就是这么红的）。
    import ast as _ast

    _tree = _ast.parse(auth_src)
    _fn = next((n for n in _ast.walk(_tree)
                if isinstance(n, _ast.FunctionDef) and n.name == "cancel_refresh_now"), None)
    _has_await = _fn is not None and any(isinstance(x, _ast.Await) for x in _ast.walk(_fn))
    ok("cancel_refresh_now 的函数体里没有 await（finally 里不能 await）",
       _fn is not None and not _has_await, f"fn={_fn is not None} await={_has_await}")
    ok("cancel_refresh_now 只 cancel、不置空（留给 stop() 去 await）",
       _fn is not None and "self._refresh_task = None" not in _ast.unparse(_fn))
    ok("_supervised_run 的 finally 调用 cancel_refresh_now",
       re.search(r"finally:.*?cancel_refresh_now\(\)", pm_src, re.S) is not None)
    ok("启动前清理上一轮 entry",
       re.search(r"stale = _inproc_bots\.pop\(room_id, None\)", pm_src) is not None)

    print("[11] 失败必须报到界面上（不能 200 + ok:true）")
    ok("_read_bot_error_reason 存在且不删除文件",
       "def _read_bot_error_reason" in pm_src
       and "unlink" not in pm_src.split("def _read_bot_error_reason")[1].split("\ndef ")[0])
    ok("/start 用真实原因拼 500",
       re.search(r'def api_start_room.*?"启动失败：\{detail\}"', srv_src, re.S) is not None)
    ok("/restart 用真实原因拼 500",
       re.search(r'def api_restart_room.*?"重启失败：\{detail\}"', srv_src, re.S) is not None)


    print("[12] 停止路径不许被 shutdown() 的异常打断")
    ok("stop_bot_in_process 把 task.cancel 放在 shutdown 的 try 之外",
       re.search(r"await robot\.shutdown\(\).*?except Exception[^\n]*\n[^\n]*\n\s*try:\s*\n\s*loop_closed",
                 pm_src, re.S) is not None)
    ok("shutdown() 里 await 后台任务另包了一层 except Exception",
       re.search(r"with suppress\(asyncio\.CancelledError\):\s*\n\s*try:\s*\n\s*await task\s*\n\s*except Exception",
                 bot_src) is not None)
    ok("shutdown() 的 _stop_danmaku 也单独兜底",
       re.search(r"try:\s*\n\s*await self\._stop_danmaku\(\)\s*\n\s*except Exception", bot_src)
       is not None)


def slow_failure_probe() -> None:
    """子进程「活着很久之后才因为配置错退出」时，/start 不许报已启动。

    这条**必须有牙齿**：退回到「等 `_START_VERIFY_SECONDS`(1.5s) 还活着就算成功」，
    它必须变红。普通机器上子进程 1.5 秒内就退出，所以只跑真实的
    `check_config_errors` 是测不出来的（实测：把 deadline 改回 1.5 秒，那条断言
    照样绿）。这里用假的 Popen 精确制造「2.2 秒后才死」的形状 ——
    等价于「机器在跑 PyInstaller 打包 / 杀软正在扫 bilibili_api 那几秒」。

    不 spawn 任何真实进程，也不碰真实 rooms/。
    """
    print("[13] 慢失败（活着 2.2 秒后才因配置错退出）不许报已启动")
    import json
    import shutil
    import tempfile
    import time

    import app.process_manager as pm

    tmp = Path(tempfile.mkdtemp(prefix="slowfail_"))
    room_id = "1700000001"
    rdir = tmp / "rooms" / room_id
    (rdir / "data").mkdir(parents=True)
    (rdir / "config.yaml").write_text(
        (ROOT / "config.example.yaml").read_text(encoding="utf-8"), encoding="utf-8")

    class _FakeProc:
        """模拟「进程还活着，但 2.2 秒后才以 exit=1 退出」。"""

        def __init__(self, *a, **k) -> None:
            self.pid = 424242
            self.returncode = None
            self._die_at = time.time() + 2.2

        def poll(self):
            if time.time() >= self._die_at:
                self.returncode = 1
                return 1
            return None

        def wait(self, timeout=None):
            time.sleep(min(timeout or 0.1, 0.1))
            return self.poll()

        def terminate(self) -> None:
            self.returncode = -15

        def kill(self) -> None:
            self.returncode = -9

    real_popen = pm.subprocess.Popen
    real_is_running = pm._is_running
    real_base = pm._rooms_base_dir
    try:
        pm.set_rooms_base_dir(str(tmp))
        pm._is_running = lambda rid: False  # type: ignore[assignment]
        pm.subprocess.Popen = _FakeProc  # type: ignore[assignment]
        started = time.time()
        got = pm.start_room(room_id)
        waited = time.time() - started
    finally:
        pm.subprocess.Popen = real_popen  # type: ignore[assignment]
        pm._is_running = real_is_running  # type: ignore[assignment]
        pm.set_rooms_base_dir(real_base) if real_base else None

    ok("进程 2.2 秒后才死 → start_room 必须返回 False", got is False, f"返回 {got}")
    ok("等到了进程真的退出（>2 秒），而不是 1.5 秒就下结论",
       waited >= 2.0, f"耗时 {waited:.2f}s")
    err_file = rdir / "data" / "bot_error.json"
    reason = ""
    if err_file.exists():
        try:
            reason = str(json.loads(err_file.read_text(encoding="utf-8")).get("reason", ""))
        except Exception:  # noqa: BLE001
            reason = "(解析失败)"
    ok("失败原因落到了 bot_error.json", "立即退出" in reason or "exit" in reason, reason[:60])
    shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    asyncio.run(scenario())
    structural()
    slow_failure_probe()

    print()
    if FAILS:
        print(f"FAIL {len(FAILS)} 项：")
        for f in FAILS:
            print("  -", f)
        return 1
    print("START VERIFICATION OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
