"""配置改了但机器人还在用启动快照 —— 界面会读另一个（空的）库，显示全 0。

**这是从「改 sqlite_path」这条真实路径上测出来的**（探针脚本实测）：

    1. 机器人往 rooms/<id>/data/bot.db 写了 3 件礼物
    2. 用户把 config.yaml 的 storage.sqlite_path 改成 data/custom.db
    3. WebUI 立刻改读 custom.db（不存在）→ 排行接口返回 {"ranking": []} → 全 0
       而机器人**继续正常**写 bot.db

两套事实来源：`/api/rooms` 每次请求都重新读 config.yaml
（`_room_db_path` 按 mtime 缓存），而 `LiveRobot` 用的是构造时的 `config` 快照。
同类字段还有 `account_uid`（机器人还用旧账号发弹幕）和 `room_display_id`
（机器人还连旧直播间）。三者都不报错、不写日志，用户只看到「统计是 0 / 设置没生效」。

修法：机器人把自己**实际在用**的 `db_path` / `account_uid` 写进心跳；
服务端与当前配置比对，不一致就出 `config_drift`，详情页说明「界面读新库、
机器人写旧库，所以统计可能是 0」，`status_note` 也带上「需要重启」。

用法: ./.venv/Scripts/python.exe scripts/check_config_drift.py
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import app.process_manager as _pm_iso

FAILS: list[str] = []
SCRATCH = Path(os.environ.get("TMPDIR") or ROOT) / "check_config_drift"
ROOM = "1934000001"

CFG = (
    "room_display_id: {room}\n"
    "anchor_uid: 1\n"
    "account_uid: '{acc}'\n"
    "credential:\n  sessdata: ''\n  bili_jct: ''\n  buvid3: ''\n  dedeuserid: ''\n"
    "storage:\n  sqlite_path: {db}\n"
    "runtime:\n  timezone: Asia/Shanghai\n  log_level: INFO\n"
    "auth:\n  credential_store_path: data/credential.json\n"
    "features: {{}}\n"
)


def ok(label: str, cond: bool, extra: str = "") -> None:
    if cond:
        print(f"  ok   {label}")
    else:
        FAILS.append(label)
        print(f"  FAIL {label}" + (f"  [{extra}]" if extra else ""))


def setup(*, db="data/bot.db", acc="1", room=ROOM) -> Path:
    if SCRATCH.exists():
        shutil.rmtree(SCRATCH, ignore_errors=True)
    d = SCRATCH / "rooms" / ROOM
    (d / "data").mkdir(parents=True, exist_ok=True)
    (d / "config.yaml").write_text(
        CFG.format(room=room, acc=acc, db=db), encoding="utf-8")
    (SCRATCH / "accounts").mkdir(parents=True, exist_ok=True)
    return d


def write_hb(room_dir: Path, **over) -> None:
    """写一份「运行中机器人」的心跳。`db_path` 由调用方给（=机器人快照里的值）。

    `hb_room` 故意**不做 int() 转换**：这个夹具要能造出畸形值（"abc" / None /
    10**30），转换放在夹具里会让测试因为夹具自己抛异常而"假红"（第一版就
    这么写过，三条全是夹具的错，不是产品的错）。
    """
    hb = {
        "ts": int(time.time()), "pid": os.getpid(), "phase": "running",
        "room_display_id": over.pop("hb_room", ROOM),
        "live": False, "danmaku_connected": False, "danmaku_task_alive": False,
        "event_silent_seconds": 5, "gift_seen": 0, "gift_recorded": 0,
        "event_types": {}, "last_gift_ts": 0, "last_danmaku_ts": 0,
        "account_uid": over.pop("hb_acc", "1"),
        "db_path": over.pop("hb_db", str(room_dir / "data" / "bot.db")),
    }
    hb.update(over)
    p = room_dir / "data" / "bot_status.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(hb, ensure_ascii=False), encoding="utf-8")


def row(*, running: bool = True) -> dict:
    from app.web import server as S
    S.set_rooms_base_dir(str(SCRATCH))
    S._ROOMS_BASE_DIR = str(SCRATCH)
    _pm_iso.set_rooms_base_dir(str(SCRATCH))
    S._grant_session("drift", "admin", "admin", [])
    real = S.room_status
    S.room_status = lambda _r: ("running" if running else "stopped")

    class _Req:
        cookies = {"session": "drift"}

    try:
        return asyncio.run(S.api_list_rooms(_Req()))["rooms"][0]
    finally:
        S.room_status = real


def main() -> int:
    import app.bot as B
    from app.config import norm_path

    # ── [1] 路径归一：同一文件的不同写法不许判成漂移 ────────────────
    print("[1] 路径归一")
    d = setup()
    db = d / "data" / "bot.db"
    same = [
        str(db),
        str(db).upper(),                          # 大小写
        str(db).replace("\\", "/"),               # 分隔符
        str(d / "data" / ".." / "data" / "bot.db"),  # 中间带 ..
    ]
    normed = {norm_path(x) for x in same}
    ok("四种写法归一成同一个值", len(normed) == 1, str(normed))
    ok("不同文件归一后不同", norm_path(db) != norm_path(d / "data" / "x.db"))
    ok("空值不抛异常", isinstance(norm_path(""), str))
    ok("None 不抛异常", isinstance(norm_path(None), str))
    ok("bot 与 server 用的是同一个函数",
       B.norm_path is norm_path)

    # ── [2] 一致时不许报 ─────────────────────────────────────────
    print("[2] 配置与机器人心跳一致 → 不报")
    d = setup()
    write_hb(d)
    r = row()
    ok("没有 config_drift", "config_drift" not in r, str(r.get("config_drift")))
    ok("status_note 不提重启", "配置已改" not in (r.get("status_note") or ""),
       r.get("status_note"))

    # 写法不同但同一文件 → 仍然不报（否则是假警报）
    d = setup()
    write_hb(d, hb_db=str(d / "data" / "bot.db").replace("\\", "/").upper())
    ok("同一文件不同写法 → 不报", "config_drift" not in row())

    # ── [3] 改库路径 → 报 db_path，并且统计确实是 0 ────────────────
    print("[3] 改了 storage.sqlite_path")
    d = setup()
    # 机器人快照里还是默认库
    write_hb(d)
    # 用户把配置改成另一个库
    (d / "config.yaml").write_text(
        CFG.format(room=ROOM, acc="1", db="data/custom.db"), encoding="utf-8")
    time.sleep(1.05)
    r = row()
    drift = r.get("config_drift") or {}
    ok("**报出 config_drift**", bool(drift), str(r.get("config_drift")))
    ok("字段是 db_path", drift.get("fields") == ["db_path"], str(drift.get("fields")))
    ok("status_note 说要重启", "需要重启" in (r.get("status_note") or ""),
       r.get("status_note"))

    # 这条漂移真的会让界面读空库（复现用户看到的「全 0」）
    from app.web import server as S
    ok("WebUI 现在读的是新路径",
       norm_path(S._room_db_path(ROOM)) == norm_path(d / "data" / "custom.db"),
       str(S._room_db_path(ROOM)))
    ok("新路径文件不存在（所以统计会是 0）", not (d / "data" / "custom.db").exists())

    # ── [3b] 数据目录整个搬走（sqlite_path 指向别处）──
    # 机器人旧心跳还在 `rooms/<id>/data/`，而配置指向新目录。
    # `_read_room_json` 有「主路径不存在就退回默认目录」的兜底，
    # 所以这条也能靠心跳把漂移指出来（否则界面只剩「全 0」+ 没有心跳）。
    print("[3b] 把 sqlite_path 指向别的目录")
    d = setup()
    write_hb(d)                        # 心跳写在 rooms/<id>/data/
    elsewhere = SCRATCH / "elsewhere" / "bot.db"
    (d / "config.yaml").write_text(
        CFG.format(room=ROOM, acc="1", db=str(elsewhere).replace("\\", "/")),
        encoding="utf-8")
    time.sleep(1.05)
    r = row()
    ok("读到的是默认目录里的旧心跳（兜底生效）", bool(r.get("heartbeat")))
    ok("**报 db_path 漂移**", (r.get("config_drift") or {}).get("fields") == ["db_path"],
       str(r.get("config_drift")))

    # ── [4] 改账号 / 改直播号 ──────────────────────────────────────
    print("[4] 改了 account_uid / room_display_id")
    d = setup()
    write_hb(d)                        # 心跳里 account_uid=1, room=ROOM
    (d / "config.yaml").write_text(
        CFG.format(room=ROOM, acc="999", db="data/bot.db"), encoding="utf-8")
    time.sleep(1.05)
    ok("改账号 → 报 account_uid",
       (row().get("config_drift") or {}).get("fields") == ["account_uid"],
       str(row().get("config_drift")))

    d = setup()
    write_hb(d)
    (d / "config.yaml").write_text(
        CFG.format(room="1934000002", acc="1", db="data/bot.db"), encoding="utf-8")
    time.sleep(1.05)
    ok("改直播号 → 报 room_display_id",
       (row().get("config_drift") or {}).get("fields") == ["room_display_id"],
       str(row().get("config_drift")))

    d = setup()
    write_hb(d)
    (d / "config.yaml").write_text(
        CFG.format(room="1934000003", acc="888", db="data/x.db"), encoding="utf-8")
    time.sleep(1.05)
    fields = (row().get("config_drift") or {}).get("fields") or []
    ok("三处同时改 → 三个字段都报",
       set(fields) == {"db_path", "account_uid", "room_display_id"}, str(fields))

    # ── [5] 不该报的时候不许报 ────────────────────────────────────
    print("[5] 老心跳 / 没在跑 / 心跳过期 → 一律不报")
    d = setup()
    # 老版本机器人的心跳：只有 ts/pid/phase/room_display_id/live，
    # 没有 db_path 也没有 account_uid。配置只改库路径（**不改直播号**，
    # 否则报 room_display_id 是正确的，会把这条测成假通过）。
    hb = {"ts": int(time.time()), "pid": os.getpid(), "phase": "running",
          "room_display_id": ROOM, "live": False}
    (d / "data" / "bot_status.json").write_text(
        json.dumps(hb, ensure_ascii=False), encoding="utf-8")
    (d / "config.yaml").write_text(
        CFG.format(room=ROOM, acc="2", db="data/zz.db"), encoding="utf-8")
    time.sleep(1.05)
    ok("老心跳（没有 db_path/account_uid）→ 不报（宁可漏报不要误报）",
       "config_drift" not in row(), str(row().get("config_drift")))

    d = setup()
    write_hb(d, ts=int(time.time()) - 400)
    (d / "config.yaml").write_text(
        CFG.format(room=ROOM, acc="7", db="data/q.db"), encoding="utf-8")
    time.sleep(1.05)
    ok("心跳过期（>120s）→ 不报（那是「卡死」那条横幅的事）",
       "config_drift" not in row())

    d = setup()
    write_hb(d)
    (d / "config.yaml").write_text(
        CFG.format(room=ROOM, acc="7", db="data/q.db"), encoding="utf-8")
    time.sleep(1.05)
    ok("房间没在运行 → 不报", "config_drift" not in row(running=False))

    # ── [6] 脏心跳不许 500 ───────────────────────────────────────
    print("[6] 脏值不许把 /api/rooms 打 500")
    for bad in ({"hb_db": None, "hb_acc": None, "hb_room": "abc"},
                {"hb_db": 123, "hb_acc": ["x"], "hb_room": 10 ** 30},
                {"hb_db": "\\x00bad", "hb_acc": {"a": 1}, "hb_room": None}):
        d = setup()
        try:
            write_hb(d, **bad)
            r = row()
            ok(f"脏心跳不抛异常 {list(bad.values())[:1]}", True)
            ok("  fields 是列表或不存在",
               not r.get("config_drift")
               or isinstance((r.get("config_drift") or {}).get("fields"), list))
        except Exception as exc:  # noqa: BLE001
            ok(f"脏心跳不抛异常 {list(bad.values())[:1]}", False,
               f"{type(exc).__name__}: {exc}")

    # ── [7] 结构 ─────────────────────────────────────────────────
    print("[7] 结构：机器人在写、服务端在读、界面在渲染")
    bot_src = (ROOT / "app/bot.py").read_text(encoding="utf-8")
    srv_src = (ROOT / "app/web/server.py").read_text(encoding="utf-8")
    cfg_src = (ROOT / "app/config.py").read_text(encoding="utf-8")
    ok("心跳写了 db_path", '"db_path": norm_path(' in bot_src)
    ok("心跳写了 account_uid", '"account_uid": str(getattr(' in bot_src)
    ok("服务端比对 db_path", "now_db = norm_path(_room_db_path(rid))" in srv_src)
    ok("服务端比对 account_uid", 'drift.append("account_uid")' in srv_src)
    ok("服务端比对 room_display_id", 'drift.append("room_display_id")' in srv_src)
    ok("只在 running + 心跳新鲜时比对",
       'if r.get("status") == "running" and hb_age is not None and hb_age < 120:\n            drift' in srv_src)
    ok("详情页有 config_drift 面板", "selectedRoom.config_drift" in srv_src)
    ok("面板解释了「统计可能是 0」", "统计可能是 0" in srv_src)
    ok("status_note 带「需要重启」", "配置已改，需要重启" in srv_src)
    ok("norm_path 在 config.py（bot/server 共用）", "def norm_path(" in cfg_src)
    # 不允许两边各写一份（曾经因此判错过）
    ok("bot.py 不再自己实现一份", "def _norm_path(" not in bot_src)

    # ── [8] 真跑一次 write_heartbeat，断言字段真的写出来了 ──────────
    print("[8] 真机器人的心跳里必须带 db_path / account_uid")
    import logging
    from types import SimpleNamespace

    d = setup(acc="424242")
    robot = B.LiveRobot.__new__(B.LiveRobot)
    for attr, val in (
        ("_danmaku", None), ("_danmaku_task", None),
        ("_msg_queue", SimpleNamespace(qsize=lambda: 0)),
        ("_is_live", False), ("_last_gift_ts", 0), ("_last_danmaku_ts", 0),
        ("_last_event_ts", 0.0), ("_dropped_stats", 0), ("_last_stat_fail_ts", 0.0),
        ("_dropped_no_uid", 0), ("_last_no_uid_ts", 0.0), ("_gift_seen", 0),
        ("_gift_recorded", 0), ("_dropped_gift_decode", 0),
        ("_last_gift_decode_fail_ts", 0.0), ("_dropped_gift_dup", 0),
        ("_dropped_gift_no_uname", 0), ("_event_counts", {}),
        ("_unknown_gift_like", set()), ("_bg_restarts", 0),
        ("_last_bg_restart_ts", 0.0), ("_bg_dead", []),
        ("_live_check_fail_count", 0), ("_last_live_check_fail_ts", 0.0),
        ("_hb_fail_streak", 0), ("_last_hb_fail_ts", 0.0), ("_last_hb_warn_ts", 0.0),
        ("auth", None),
    ):
        setattr(robot, attr, val)
    robot.config = SimpleNamespace(
        room_display_id=ROOM, account_uid="424242",
        storage=SimpleNamespace(sqlite_path=str(d / "data" / "bot.db")))
    robot.logger = logging.getLogger("check-drift")
    robot._status_path = lambda: d / "data" / "bot_status.json"

    robot.write_heartbeat()
    body = json.loads((d / "data" / "bot_status.json").read_text(encoding="utf-8"))
    ok("**心跳真的写了 db_path**", "db_path" in body, str(body.get("db_path")))
    ok("db_path 是归一化后的当前库",
       norm_path(body.get("db_path", "")) == norm_path(d / "data" / "bot.db"),
       str(body.get("db_path")))
    ok("**心跳真的写了 account_uid**", body.get("account_uid") == "424242",
       str(body.get("account_uid")))
    ok("心跳里也有 room_display_id（本来就有）",
       str(body.get("room_display_id")) == ROOM, str(body.get("room_display_id")))

    # 这份真实心跳喂给接口：配置没改 → 不该报漂移（端到端一次）
    ok("真心跳 + 没改配置 → 不报 config_drift", "config_drift" not in row(),
       str(row().get("config_drift")))

    # 改库路径 → 必须报（这次用的是**真心跳**，不是夹具造的）
    (d / "config.yaml").write_text(
        CFG.format(room=ROOM, acc="424242", db="data/moved.db"), encoding="utf-8")
    time.sleep(1.05)
    r = row()
    ok("**真心跳 + 改了库路径 → 报 db_path**",
       (r.get("config_drift") or {}).get("fields") == ["db_path"],
       str(r.get("config_drift")))

    print()
    if FAILS:
        print(f"FAIL {len(FAILS)} 项：")
        for f in FAILS:
            print("  -", f)
        return 1
    print("CONFIG DRIFT OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
