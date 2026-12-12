"""「过了多久」必须用单调时钟，不能用墙钟（`time.time()`）。

## 为什么

定时消息和弹幕回复的节流都是 `wait = interval - (now - last_send)` 这种形状。
`now` 如果用墙钟，**往回拨**就会让 `now - last_send` 变成负数：

    last_send = 1000
    系统校时 / 用户改时间 / 唤醒后同步，钟从 1000 拨回 400
    wait = 600 - (400 - 1000) = 600 + 600 = 1200
    → 这一轮要等 1200 秒（20 分钟）才发下一条

日志里一个字都没有，用户看到的是「机器人有时候好久不说话、不回复」。
Windows 上真会发生的触发源：NTP 校时（往回几十秒~几分钟）、用户手动修时间
（可能几小时）、休眠唤醒后同步。

绝对时间（写库的 `ts` / `month`）必须继续用 `time.time()`，两者不能混用 ——
`time.monotonic()` 的起点是进程启动时的任意值。

## 这个脚本验什么

1. `_now_ts()` 返回的是单调时钟（跨 `time.sleep` 前进、且不受墙钟回拨影响）
2. 结构：`_periodic_message_loop` / `_message_worker` 里的间隔判断都走 `_now_ts()`
3. 功能：假时钟**往回拨 600 秒**，定时消息仍然按 `interval` 发，不会停摆
4. 反方向：把 `_now_ts` 改成 `time.time()` 时第 3 条必须变红（由 rev 脚本验）

    ./.venv/Scripts/python.exe scripts/check_monotonic_intervals.py
"""
from __future__ import annotations

import ast
import asyncio
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

BAD: list[str] = []


def ok(label: str, cond: bool, extra="") -> None:
    print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
    if not cond:
        BAD.append(label)


class _StopLoop(Exception):
    pass


def _code_only(fn) -> str:  # noqa: ANN001
    """函数体的**可执行**源码（去掉 docstring）。

    不能用 `ast.unparse(fn).replace(ast.get_docstring(fn), "")` ——
    `ast.unparse` 会把三引号归一化、重排缩进，替换根本不命中，
    于是 docstring 里提到的符号会被当成代码（本脚本第一版就这么假红过）。
    正确做法：**拷一份节点、把 body 里那个 docstring 表达式删掉**再 unparse。
    """
    import copy
    node = copy.deepcopy(fn)
    body = getattr(node, "body", [])
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant)             and isinstance(body[0].value.value, str):
        node.body = body[1:]
    return ast.unparse(node)


ROOM_CFG = """\
room_display_id: "111111"
anchor_uid: 111111
bot_name: 测试
credential:
  sessdata: ""
  bili_jct: ""
  buvid3: ""
  dedeuserid: "1"
runtime:
  timezone: Asia/Shanghai
  poll_interval_seconds: 60
storage:
  sqlite_path: data/bot.db
features:
  periodic_message_enabled: true
  periodic_message_interval_seconds: 600
  periodic_message_template: "提醒A"
  allow_bare_commands: false
rate_limit:
  send_interval_seconds: 3
  max_text_len: 20
  retry_count: 0
"""


def _drain(robot) -> list[str]:  # noqa: ANN001
    out = []
    while True:
        try:
            out.append(robot._msg_queue.get_nowait().text)
        except asyncio.QueueEmpty:
            break
    return out


async def _drive(robot, steps: int, jump_at: int | None, jump: float) -> list[str]:
    """跑 `_periodic_message_loop`：sleep 变成「推进假时钟」，不真等。"""
    import app.bot as botmod

    clock = {"t": 10000.0}        # 单调时钟的任意起点
    robot._now_ts = lambda: clock["t"]          # type: ignore[assignment]
    n = {"i": 0}

    async def fake_sleep(_secs: float) -> None:
        n["i"] += 1
        if jump_at is not None and n["i"] == jump_at:
            clock["t"] -= jump      # 墙钟回拨（用单调时钟时不该影响任何东西）
        clock["t"] += 60.0
        await asyncio.sleep(0)
        if n["i"] >= steps:
            raise _StopLoop

    real_asyncio = botmod.asyncio
    botmod.asyncio = type("A", (), {"sleep": staticmethod(fake_sleep),
                                    "QueueEmpty": real_asyncio.QueueEmpty})  # type: ignore[assignment]
    try:
        try:
            await robot._periodic_message_loop()
        except _StopLoop:
            pass
    finally:
        botmod.asyncio = real_asyncio  # type: ignore[assignment]
        del robot._now_ts
    return _drain(robot)


def main() -> int:
    from app.bot import LiveRobot                       # noqa: PLC0415
    from app.config import load_config                  # noqa: PLC0415

    print("[1] _now_ts 必须是单调时钟")
    t_a = time.monotonic()
    time.sleep(0.05)
    t_b = time.monotonic()
    ok("time.monotonic 在前进（环境自检）", t_b > t_a, f"{t_a} -> {t_b}")

    src = (ROOT / "app" / "bot.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    now_ts = next((n for n in ast.walk(tree)
                   if isinstance(n, ast.FunctionDef) and n.name == "_now_ts"), None)
    ok("找到 _now_ts", now_ts is not None)
    # **docstring 会污染 AST 断言**：`ast.unparse` 把说明文字里的 `time.time()`
    # 也一起打出来，于是「不再返回 time.time()」永远为假（假红）。
    # 先把 docstring 剥掉，只看可执行语句。
    code_only = _code_only(now_ts) if now_ts else ""
    ok("_now_ts 返回 time.monotonic()", "time.monotonic()" in code_only)
    ok("_now_ts 不再返回 time.time()", "time.time()" not in code_only,
       [ln.strip() for ln in code_only.splitlines() if "time.time()" in ln][:3])

    print("[2] 结构：两个节流循环都用 _now_ts()，不用 time.time()")
    for fn_name in ("_periodic_message_loop", "_message_worker"):
        # **这两个都是 `async def` → `ast.AsyncFunctionDef`**。
        # 只查 `ast.FunctionDef` 会一个都找不到（假红）。
        fn = next((n for n in ast.walk(tree)
                   if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                   and n.name == fn_name), None)
        ok(f"找到 {fn_name}", fn is not None)
        if fn is None:
            continue
        fcode = _code_only(fn)
        ok(f"{fn_name} 里没有 time.time()", "time.time()" not in fcode,
           [ln.strip() for ln in fcode.splitlines() if "time.time()" in ln][:3])
        ok(f"{fn_name} 里用了 _now_ts()", "_now_ts()" in fcode)

    print("[3] 功能：把**墙钟**往回拨，`_now_ts()` 必须不动")
    # 关键：这里桩的是 `time.time`（墙钟），**不是 `_now_ts` 本身** ——
    # 上一版把 `_now_ts` 换成假时钟，等于把被测的那一层整个绕过，
    # 有回拨/无回拨的差异只是假时钟走了多少格，测不出任何东西。
    tmp = Path(tempfile.mkdtemp(prefix="mono_"))
    real_time = time.time
    try:
        (tmp / "rooms" / "111111" / "data").mkdir(parents=True)
        (tmp / "rooms" / "111111" / "config.yaml").write_text(ROOM_CFG, encoding="utf-8")
        cfg = load_config(str(tmp / "rooms" / "111111" / "config.yaml"))
        robot = LiveRobot(cfg)

        fake = {"wall": 1_700_000_000.0}
        time.time = lambda: fake["wall"]        # type: ignore[assignment]
        try:
            a = robot._now_ts()
        finally:
            time.time = real_time              # type: ignore[assignment]

        # 墙钟往回拨 600 秒
        fake2 = {"wall": 1_700_000_000.0 - 600.0}
        time.time = lambda: fake2["wall"]       # type: ignore[assignment]
        try:
            b = robot._now_ts()
        finally:
            time.time = real_time               # type: ignore[assignment]

        ok("墙钟回拨 600 秒后 _now_ts 仍然前进（说明它不看墙钟）",
           b > a, f"a={a:.3f} b={b:.3f}")
        ok("差值远小于 600 秒（没被墙钟拖走）", abs(b - a) < 60,
           f"Δ={b - a:.3f}")

        # 反方向确认：如果实现退回 time.time()，上面两条一定红。
        # 这里额外报一下当前实现返回的量级，方便诊断。
        print(f"       （_now_ts 起点量级 {a:.1f}，墙钟是 1.7e9 —— 明显不是同一个时钟）")
    finally:
        time.time = real_time                   # type: ignore[assignment]
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if BAD:
        print(f"FAILED {len(BAD)} 项:")
        for b in BAD:
            print("  -", b)
        return 1
    print("MONOTONIC INTERVALS OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
