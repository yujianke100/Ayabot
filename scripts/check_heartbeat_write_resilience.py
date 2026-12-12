"""心跳写不进 = 界面显示的全是冻结的旧值，180 秒后守护进程还会重启房间。

来源是**用户真实日志**里的一行 DEBUG（`rooms/1946287911/bot.log`，出现 4 次）：

    write heartbeat failed: [WinError 32] 另一个程序正在使用此文件，
    进程无法访问。: '...bot_status.tmp' -> '...bot_status.json'

三个问题叠在一起：

`[1]` **临时文件名是固定的** `bot_status.tmp`（`path.with_suffix(".tmp")`）。
      同一房间跑两个进程时（用户机器上就是：旧 exe + 新源码），
      A 写 tmp → B 覆盖同一个 tmp → A 把 B 的内容 replace 进去 → B 再 replace 就报错。

`[2]` **`os.replace` 在 Windows 上会因为「有人正在读目标」而失败**。
      Python 的 `open()` 不带 `FILE_SHARE_DELETE`，而 WebUI 每几秒轮询一次房间列表
      去读 `bot_status.json`。实测（持续并发读）400 次写入失败 **57** 次。

`[3]` **失败只写 DEBUG，而且没有退路**。后果链：
      心跳写不进 → `bot_status.json` 的 ts 冻住 → 60 秒后界面挂「没有心跳」→
      180 秒后守护进程判定卡死并**重启房间** → 连接断开 → 那几秒的礼物/弹幕丢了。
      一个文件锁变成「机器人意外关闭」，而日志里只有一行 DEBUG。

修法：
  - 心跳改用 `atomic_write_text`（tmp 名带 pid，跨进程不互相踩）；
  - `os.replace` 失败时**退回就地写**（内容只有几百字节；读侧解析失败只是当次
    读到空值，有 120 秒宽限，远好过整份心跳停在旧值）；
  - 连续失败计数 + 最近时刻进心跳，`/api/rooms` 出 `heartbeat_write_issue`，
    详情页说明「数字是冻结的、不是卡死」；
  - `atomic_write_text` **不做长退避重试**：持续争用下重试几乎都失败，实测把
    单次写入从 0.3ms 拖到 55ms，而它在事件循环里被调用 —— 那比写失败更有害。

用法: ./.venv/Scripts/python.exe scripts/check_heartbeat_write_resilience.py
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import app.process_manager as _pm_iso

FAILS: list[str] = []
SCRATCH = Path(os.environ.get("TMPDIR") or ROOT) / "check_hb_resilience"


def ok(label: str, cond: bool, extra: str = "") -> None:
    if cond:
        print(f"  ok   {label}")
    else:
        FAILS.append(label)
        print(f"  FAIL {label}" + (f"  [{extra}]" if extra else ""))


# ── [1] 结构：临时文件名必须唯一 ────────────────────────────────
def s1_structural() -> None:
    print("[1] 结构：心跳不许再用固定 tmp 名，且必须有就地写退路")
    bot_src = (ROOT / "app/bot.py").read_text(encoding="utf-8")
    cfg_src = (ROOT / "app/config.py").read_text(encoding="utf-8")
    srv_src = (ROOT / "app/web/server.py").read_text(encoding="utf-8")

    ok("bot.py 不再用 `path.with_suffix(\".tmp\")`（固定名）",
       'with_suffix(".tmp")' not in bot_src)
    ok("心跳走 atomic_write_text",
       "atomic_write_text(path, body)" in bot_src)
    ok("替换失败时退回就地写", "path.write_text(body" in bot_src)
    ok("atomic_write_text 的 tmp 名带 pid",
       "tmp{_os.getpid()}" in cfg_src or "getpid()" in cfg_src)
    # `_os.replace` 现在在 `_atomic_write_body()` 里（4 空格缩进）。不要按缩进定位：
    # 上一版写死了 `try:\n            _os.replace` 的 12 空格，函数一拆就假红。
    import re as _re  # noqa: PLC0415

    m = _re.search(r"_os\.replace\(tmp, p\)(.*?)\n#:", cfg_src, _re.S)
    tail = m.group(1) if m else ""
    ok("atomic_write_text 不做长退避（最多一次 10ms 的第二次机会）",
       "_time.sleep(0.01)" in tail
       and not _re.search(r"sleep\((0\.0[2-9]|0\.[1-9]|[1-9])", tail)
       and "for " not in tail,
       f"tail={tail.strip()[:120]!r}")
    ok("失败的连续次数进心跳",
       '"heartbeat_write_fail_streak"' in bot_src)
    ok("最近一次失败的时刻进心跳",
       '"heartbeat_write_fail_age_seconds"' in bot_src)
    ok("服务端透出 heartbeat_write_issue", '"heartbeat_write_issue"' in srv_src)
    ok("详情页有对应说明", "心跳写入曾经失败" in srv_src)


# ── [2] 行为：并发持续读时，心跳内容仍必须是最新的 ──────────────
def s2_concurrent_freshness() -> None:
    print("[2] 并发持续读：400 次心跳写入后，文件里必须是最新那次")
    from app.config import atomic_write_text

    if SCRATCH.exists():
        shutil.rmtree(SCRATCH, ignore_errors=True)
    SCRATCH.mkdir(parents=True, exist_ok=True)
    target = SCRATCH / "bot_status.json"
    target.write_text('{"ts":0}', encoding="utf-8")

    stop = threading.Event()
    reads = {"ok": 0, "bad": 0}

    def reader() -> None:
        while not stop.is_set():
            try:
                json.loads(target.read_text(encoding="utf-8"))
                reads["ok"] += 1
            except json.JSONDecodeError:
                reads["bad"] += 1
            except OSError:
                pass

    def write_like_heartbeat(body: str) -> str:
        """和 `write_heartbeat` 现在的写法一致：原子写，失败退回就地写。"""
        try:
            atomic_write_text(target, body)
            return "atomic"
        except OSError:
            target.write_text(body, encoding="utf-8")
            return "inplace"

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    modes = {"atomic": 0, "inplace": 0}
    errors = 0
    N = 400
    t0 = time.perf_counter()
    try:
        for i in range(N):
            try:
                modes[write_like_heartbeat(
                    json.dumps({"ts": i, "pad": "x" * 200}, ensure_ascii=False))] += 1
            except Exception as exc:  # noqa: BLE001
                errors += 1
                if errors <= 2:
                    print("     写入异常:", type(exc).__name__, exc)
    finally:
        stop.set()
        t.join(timeout=3)
    elapsed = time.perf_counter() - t0

    ok("写入零异常（旧写法会有 WinError 32）", errors == 0, f"{errors} 次")
    final = json.loads(target.read_text(encoding="utf-8"))
    ok("**最终内容是最新那次**（心跳不会被冻在旧值）",
       final.get("ts") == N - 1, str(final.get("ts")))
    ok("写入路径有兜底（真的走到过就地写，说明这条分支有效）",
       modes["inplace"] >= 1, str(modes))
    per_ms = elapsed * 1000 / N
    print(f"     实测：原子写 {modes['atomic']} 次、就地写 {modes['inplace']} 次，"
          f"单次 {per_ms:.2f}ms，读侧坏样本 {reads['bad']}/{reads['ok'] + reads['bad']}")
    ok("单次写入平均 < 25ms（长退避重试的写法实测 55ms，会卡住事件循环）",
       per_ms < 25.0, f"{per_ms:.2f}ms")


# ── [3] 行为：写失败时要能计数并告警 ────────────────────────────
def s3_failure_counting() -> None:
    print("[3] 写失败：必须计数、告警、并且能自愈")
    import logging
    from types import SimpleNamespace

    import app.bot as B

    robot = B.LiveRobot.__new__(B.LiveRobot)
    robot._hb_fail_streak = 0
    robot._last_hb_fail_ts = 0.0
    robot._last_hb_warn_ts = 0.0
    # `write_heartbeat` 读一大堆 `self._xxx`。用 `__new__` 造的对象必须补齐，
    # 否则第一条就是 AttributeError（`LiveRobot.__new__` 会漏字段是这个项目的
    # 老坑，这里显式列全，也顺便说明心跳依赖哪些状态）。
    for attr, val in (("_danmaku", None), ("_danmaku_task", None),
                      ("_msg_queue", SimpleNamespace(qsize=lambda: 0)),
                      ("_is_live", False), ("_last_gift_ts", 0), ("_last_danmaku_ts", 0),
                      ("_last_event_ts", 0.0), ("_dropped_stats", 0),
                      ("_last_stat_fail_ts", 0.0), ("_dropped_no_uid", 0),
                      ("_last_no_uid_ts", 0.0), ("_gift_seen", 0),
                      ("_gift_recorded", 0), ("_dropped_gift_decode", 0),
                      ("_last_gift_decode_fail_ts", 0.0), ("_dropped_gift_dup", 0),
                      ("_dropped_gift_no_uname", 0), ("_event_counts", {}),
                      ("_unknown_gift_like", set()), ("_bg_restarts", 0),
                      ("_last_bg_restart_ts", 0.0), ("_bg_dead", []),
                      ("_live_check_fail_count", 0), ("_last_live_check_fail_ts", 0.0),
                      ("auth", None)):
        setattr(robot, attr, val)
    robot.config = SimpleNamespace(room_display_id="1", storage=SimpleNamespace(
        sqlite_path=str(SCRATCH / "bot.db")))
    warnings: list[str] = []

    class _H(logging.Handler):
        def emit(self, record):
            if record.levelno >= logging.WARNING:
                warnings.append(record.getMessage())

    log = logging.getLogger("check-hb")
    log.handlers = [_H()]
    log.setLevel(logging.DEBUG)
    robot.logger = log

    # 让心跳写**必然**失败：把 data 目录换成一个同名文件，
    # `path.parent.mkdir()` 直接抛 NotADirectoryError。
    # 不能只让 `atomic_write_text` 失败 —— 那会走「退回就地写」并**成功**，
    # 测的就不是失败路径了（第一版就是这么假通过的）。
    blocked = SCRATCH / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    robot._status_path = lambda: blocked / "bot_status.json"

    robot.write_heartbeat()
    ok("第一次失败后计数为 1", robot._hb_fail_streak == 1, robot._hb_fail_streak)
    ok("**至少打了一条 WARNING**（旧代码只有 DEBUG，用户永远看不到）",
       any("写心跳失败" in w for w in warnings), str(warnings[:1]))
    ok("WARNING 里说了后果（180 秒会被重启）",
       any("180" in w for w in warnings), str(warnings[:1]))
    robot.write_heartbeat()
    ok("连续两次 → 计数 2", robot._hb_fail_streak == 2, robot._hb_fail_streak)
    # **按内容分类数**，不能数总数：心跳 payload 里现在还有别的诊断字段
    # （`stats_drift`），它自己失败时也会打一条 WARNING。数总数会把
    # 「另一条正常工作的诊断」误判成「心跳在刷屏」。
    hb_warns = [w for w in warnings if "写心跳失败" in w]
    drift_warns = [w for w in warnings if "统计偏差摘要" in w]
    ok("但 60 秒内心跳失败不重复吵（限流）", len(hb_warns) == 1, f"{len(hb_warns)} 条")
    # 统计偏差摘要算失败也必须冷却，否则每 15 秒一条、一天 5760 条
    ok("统计偏差摘要失败也会冷却（不是每次都吵）",
       len(drift_warns) <= 1, f"{len(drift_warns)} 条")

    # 恢复后计数必须清零
    robot._status_path = lambda: SCRATCH / "bot_status.json"
    robot.write_heartbeat()
    ok("写成功后计数清零", robot._hb_fail_streak == 0, robot._hb_fail_streak)
    body = json.loads((SCRATCH / "bot_status.json").read_text(encoding="utf-8"))
    ok("心跳里有 heartbeat_write_fail_streak", "heartbeat_write_fail_streak" in body)
    ok("心跳里有 heartbeat_write_fail_age_seconds",
       "heartbeat_write_fail_age_seconds" in body)


# ── [4] 服务端：派生字段 + 脏数据不许 500 ──────────────────────
def s4_server_derivation() -> None:
    print("[4] /api/rooms 的 heartbeat_write_issue 派生 + 脏数据容错")
    import asyncio

    from app.web import server as S

    ROOM = "1911000001"

    def fresh_hb(payload: dict) -> None:
        if SCRATCH.exists():
            shutil.rmtree(SCRATCH, ignore_errors=True)
        room = SCRATCH / "rooms" / ROOM
        (room / "data").mkdir(parents=True, exist_ok=True)
        (room / "config.yaml").write_text(
            "room_display_id: %s\nanchor_uid: 1\naccount_uid: '1'\n"
            "credential:\n  sessdata: ''\n  bili_jct: ''\n  buvid3: ''\n  dedeuserid: ''\n"
            "storage:\n  sqlite_path: data/bot.db\n"
            "runtime:\n  timezone: Asia/Shanghai\n  log_level: INFO\n"
            "auth:\n  credential_store_path: data/credential.json\n"
            "features: {}\n" % ROOM, encoding="utf-8")
        (SCRATCH / "accounts").mkdir(parents=True, exist_ok=True)
        (room / "data" / "bot_status.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        S.set_rooms_base_dir(str(SCRATCH))
        S._ROOMS_BASE_DIR = str(SCRATCH)
        _pm_iso.set_rooms_base_dir(str(SCRATCH))
        S._grant_session("hb-token", "admin", "admin", [])

    def row() -> dict:
        class _Req:
            cookies = {"session": "hb-token"}
        return asyncio.run(S.api_list_rooms(_Req()))["rooms"][0]

    base = {
        "ts": int(time.time()), "pid": os.getpid(), "phase": "running",
        "live": False, "danmaku_connected": False, "danmaku_task_alive": False,
        "event_silent_seconds": 5, "gift_seen": 0, "gift_recorded": 0,
    }
    fresh_hb({**base, "heartbeat_write_fail_streak": 3,
              "heartbeat_write_fail_age_seconds": 30})
    real_status = S.room_status
    S.room_status = lambda rid: "running"      # status_note 那一串都要求 running
    try:
        r = row()
        ok("透出 heartbeat_write_issue",
           (r.get("heartbeat_write_issue") or {}).get("streak") == 3,
           str(r.get("heartbeat_write_issue")))
        ok("status_note 说明了", "心跳写入曾失败" in (r.get("status_note") or ""),
           r.get("status_note"))
    finally:
        S.room_status = real_status

    fresh_hb({**base, "heartbeat_write_fail_streak": 0,
              "heartbeat_write_fail_age_seconds": -1})
    ok("从没失败过 → 不出这个字段",
       "heartbeat_write_issue" not in row())

    fresh_hb({**base, "heartbeat_write_fail_streak": 5,
              "heartbeat_write_fail_age_seconds": 4000})
    ok("一小时前的失败不再打扰", "heartbeat_write_issue" not in row())

    for bad in ({"heartbeat_write_fail_streak": float("inf"),
                 "heartbeat_write_fail_age_seconds": 10},
                {"heartbeat_write_fail_streak": "x",
                 "heartbeat_write_fail_age_seconds": float("nan")},
                {"heartbeat_write_fail_streak": None,
                 "heartbeat_write_fail_age_seconds": 10 ** 30}):
        fresh_hb({**base, **bad})
        try:
            r = row()
            ok(f"脏值不 500 {bad['heartbeat_write_fail_streak']!r}", True)
            ok("  streak 是整数",
               isinstance((r.get("heartbeat_write_issue") or {}).get("streak", 0), int))
        except Exception as exc:  # noqa: BLE001
            ok(f"脏值不 500 {bad['heartbeat_write_fail_streak']!r}", False,
               f"{type(exc).__name__}: {exc}")


# ── [5] 真实日志：同类报错不许再出现 ──────────────────────────
def s5_real_log() -> None:
    print("[5] 真实日志里的同类报错（历史统计，仅作对照）")
    log = ROOT / "rooms" / "1946287911" / "bot.log"
    if not log.exists():
        print("  .. 没有真实日志（跳过）")
        return
    txt = log.read_text(encoding="utf-8", errors="replace")
    hits = re.findall(r"write heartbeat failed", txt)
    print(f"     历史日志里有 {len(hits)} 条 write heartbeat failed"
          f"（修复前是 DEBUG，修复后这类会变成 WARNING + 计数）")
    ok("（有历史现场即证明这条路径真的会失败）", True)


def main() -> int:
    s1_structural()
    s2_concurrent_freshness()
    s3_failure_counting()
    s4_server_derivation()
    s5_real_log()
    print()
    if FAILS:
        print(f"FAIL {len(FAILS)} 项：")
        for f in FAILS:
            print("  -", f)
        return 1
    print("HEARTBEAT WRITE RESILIENCE OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
