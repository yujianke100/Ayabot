"""两个「让检查本身说谎」的缺陷 + 一个由它们掩盖的真 bug。

A. `run_all_checks.judge()` 以前**没有 FAIL 分支**
   `rc != 0` 且不是 flaky → 直接落到最后的 `else` → "PASS"。
   于是汇总里的「0 FAIL」永远成立、`fails` 列表恒为空：
   任何真失败都被报成通过。实测 `check_danmaku_liveness` 单跑 exit=1，
   批量跑却显示 PASS —— 整套门禁一直在说谎。

B. `check_danmaku_liveness` 的心跳断言用「字符距离 < 400」这种实现细节当契约，
   而真正被它掩盖的是一条**真 bug**。

C. 真 bug：`_on_all_events` 里 `_last_event_ts` 记在「带后缀 cmd 兜底」之后，
   而那段里有 `return`。房间如果主要收带后缀事件（B站 对 DANMU_MSG 一直这么发），
   心跳时间戳永远不更新 → 180 秒后判定「连接假死」→ 强制重连 →
   重连后又只有带后缀事件 → **无限重连**。
   用户看到的就是「机器人莫名其妙断开，点一下重启又好了」。

    ./.venv/Scripts/python.exe scripts/check_check_harness.py
"""
from __future__ import annotations

import asyncio
import importlib.util
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

UID = 313131


def load_runner():
    """按路径加载 run_all_checks.py（它在 scripts/ 下，不是包）。"""
    path = ROOT / "scripts" / "run_all_checks.py"
    spec = importlib.util.spec_from_file_location("_ayabot_runner", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def main() -> int:
    fails: list[str] = []

    def ok(label: str, cond: bool, extra=None) -> None:
        print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra is not None else ""))
        if not cond:
            fails.append(label)

    print("[1] 门禁判定：失败必须报 FAIL")
    runner = load_runner()
    ok("有 judge() 这个纯函数", hasattr(runner, "judge"))
    if hasattr(runner, "judge"):
        J = runner.judge
        ok("rc=0 -> PASS", J(0, False, "ok") == "PASS", J(0, False, "ok"))
        ok("**rc=1 -> FAIL**（以前是 PASS）", J(1, False, "boom") == "FAIL", J(1, False, "boom"))
        ok("rc=124（超时）-> FAIL", J(124, False, "超时") == "FAIL", J(124, False, "超时"))
        ok("重试才过 -> FLAKY 而不是 PASS", J(1, True, "ok") == "FLAKY", J(1, True, "ok"))
        ok("显式 SKIP： -> SKIP", J(0, False, "SKIP：没有 docker") == "SKIP")
        ok("只是提到 SKIP 两个字不算跳过",
           J(0, False, "某项豁免 SKIP 而已") == "PASS", J(0, False, "某项豁免 SKIP 而已"))
        ok("rc!=0 时即使输出里有 SKIP 也报 FAIL",
           J(1, False, "SKIP：xxx") == "FAIL", J(1, False, "SKIP：xxx"))

    print("[2] 真 bug：带后缀事件不能跳过心跳时间戳")
    from app.bot import LiveRobot
    from app.config import load_config

    tmp = Path(tempfile.mkdtemp(prefix="harness_"))
    try:
        cfg_file = tmp / "config.yaml"
        cfg_file.write_text((ROOT / "config.example.yaml").read_text(encoding="utf-8"),
                            encoding="utf-8")
        cfg = load_config(str(cfg_file))

        class _FakeAuth:
            status = "ok"

            def write_status(self, *a, **k) -> None:
                pass

            def mark_needs_login(self, *a, **k) -> None:
                pass

        class _FakeStore:
            def __getattr__(self, name):  # noqa: ANN001
                def _noop(*a, **k):
                    return None
                return _noop

        robot = LiveRobot(config=cfg, credential=object(), auth=_FakeAuth())
        robot.store = _FakeStore()  # type: ignore[assignment]

        async def _noop_async(*a, **k) -> None:
            return None

        # 必须是**协程**：`_handle_gift_payload` 会 `await self._enqueue_message(...)`，
        # 换成返回 None 的普通 lambda 会抛 TypeError（第一版就是这么炸的）。
        robot._enqueue_reply = _noop_async  # type: ignore[assignment]
        robot._enqueue_message = _noop_async  # type: ignore[assignment]

        print("      （带后缀 cmd 的事件 —— B站 对 DANMU_MSG 一直这么发）")
        robot._last_event_ts = 0.0
        asyncio.run(robot._on_all_events({
            "type": "SEND_GIFT:4:0:2:2:2:0",
            "data": {"cmd": "SEND_GIFT:4:0:2:2:2:0", "data": {
                "uid": UID, "uname": "甲", "giftName": "辣条", "num": 1,
                "tid": "harness-1", "timestamp": int(time.time()), "total_coin": 100}},
        }))
        ok("**带后缀事件也更新了 _last_event_ts**", robot._last_event_ts > 0,
           robot._last_event_ts)

        # 直接验证后果：只有带后缀事件时不能判定「连接假死」。
        # `_danmaku_health_action` 的两道前置闸：`_danmaku is None` 和
        # `not self._is_live` 都会直接返回 None —— 不设它们的话下面两条断言
        # 会因为**错误的原因**通过（第一版就踩了）。
        class _AliveTask:
            def done(self) -> bool:
                return False

            def cancelled(self) -> bool:
                return False

            def exception(self):
                return None

        robot._danmaku = object()  # type: ignore[assignment]
        robot._danmaku_task = _AliveTask()  # type: ignore[assignment]
        robot._is_live = True
        robot._last_event_ts = time.time()
        ok("任务活着 + 刚收到事件 -> 不重连",
           robot._danmaku_health_action() is None, robot._danmaku_health_action())

        # 反向：真的很久没事件时才该判定假死（证明上面那条不是因为
        # 「这个函数根本不返回原因」而通过）
        robot._last_event_ts = time.time() - 400
        action = robot._danmaku_health_action()
        ok("真静默 400 秒时才重连", action is not None, action)

        print("[3] 结构断言：心跳时间戳必须在所有 early return 之前")
        src = (ROOT / "app" / "bot.py").read_text(encoding="utf-8")
        i_fn = src.index("async def _on_all_events")
        i_bump = src.index("self._bump_event_count(event_type)", i_fn)
        i_stamp = src.index("self._last_event_ts = time.time()", i_bump)
        code_between = [ln for ln in src[i_bump:i_stamp].splitlines()
                        if ln.strip() and not ln.strip().startswith("#")]
        ok("_bump 与 _stamp 之间没有代码行（更不会有 return）",
           all("return" not in ln for ln in code_between),
           [ln.strip() for ln in code_between if "return" in ln][:2])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if fails:
        print(f"FAILED {len(fails)} 项: {fails}")
        return 1
    print("CHECK HARNESS OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
