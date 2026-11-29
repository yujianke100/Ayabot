"""「统计全是 0」的第三种形态：什么都没丢，但也什么都没收到 —— 界面一片正常。

用户原话：「礼物统计功能失效，关键词可以触发查看统计，但是所有统计都是 0，
应该是统计方式变更导致机器人无法识别到了」。

前几轮修的是「收到了但丢了」（缺 uid / 缺昵称 / 解码失败 / 写库失败 / 去重误杀），
那些都会让 `gift_seen > 0` → `gift_issue` 成立 → 界面有红条。

但**最常见**的那种一个红条都没有：
  - 弹幕连接根本没打通 → 一件礼物、一条弹幕都没收到 → `gift_seen = 0`
  - B站 换了礼物事件名/字段 → 我们认不出，`gift_seen` 还是不涨

机器人在 `write_heartbeat()` 里早就在写三样东西，WebUI 从来没读过：
  `event_types`     —— 最近收到的事件类型 Top12（排查「收不到礼物」的第一现场）
  `last_gift_ts`    —— 最后一件礼物是什么时候
  `last_danmaku_ts` —— 最后一条弹幕是什么时候

有了它们才能把两种情况分开：
  event_types 有内容但没有 GIFT/COMBO → 协议变了（连接是通的）
  event_types 全空 + 两个 age 都是 -1  → 连接从来没通

顺带修：`gift_issue.unknown_events` 在「解码失败 / 缺 uid」那条支路上被硬编码成
`[]`，把机器人真正检测到的 `unknown_gift_events` 丢掉了 —— 而那正是最需要它的时刻。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

FAILS: list[str] = []
SCRATCH = Path(os.environ.get("TMPDIR") or ROOT) / "check_gift_activity"
ROOM = "1910000001"


def ok(label: str, cond: bool, extra: str = "") -> None:
    if cond:
        print(f"  ok   {label}")
    else:
        FAILS.append(label)
        print(f"  FAIL {label}" + (f"  [{extra}]" if extra else ""))


def fresh() -> Path:
    if SCRATCH.exists():
        shutil.rmtree(SCRATCH, ignore_errors=True)
    room = SCRATCH / "rooms" / ROOM
    (room / "data").mkdir(parents=True, exist_ok=True)
    (room / "config.yaml").write_text(
        "room_display_id: {r}\nanchor_uid: 1\naccount_uid: '1'\n"
        "credential:\n  sessdata: ''\n  bili_jct: ''\n  buvid3: ''\n  dedeuserid: ''\n"
        "storage:\n  sqlite_path: data/bot.db\n"
        "runtime:\n  timezone: Asia/Shanghai\n  log_level: INFO\n"
        "auth:\n  credential_store_path: data/credential.json\n"
        "features: {{}}\n".format(r=ROOM), encoding="utf-8")
    (SCRATCH / "accounts").mkdir(parents=True, exist_ok=True)
    return SCRATCH


def write_hb(root: Path, payload: dict) -> None:
    p = root / "rooms" / ROOM / "data" / "bot_status.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def base_hb(**over) -> dict:
    hb = {
        "ts": int(time.time()), "pid": os.getpid(), "phase": "running",
        "room_display_id": ROOM, "live": True,
        "danmaku_connected": True, "danmaku_task_alive": True,
        "event_silent_seconds": 5,
        "gift_seen": 0, "gift_recorded": 0, "gift_dropped_decode": 0,
        "gift_dropped_dup": 0, "gift_dropped_no_uname": 0, "dropped_no_uid": 0,
        "no_uid_age_seconds": -1, "stats_fail_age_seconds": -1,
        "dropped_stats": 0, "bg_restarts": 0, "bg_restart_age_seconds": -1,
        "live_check_fail_count": 0, "live_check_fail_age_seconds": -1,
        "credential_status": "ok",
    }
    hb.update(over)
    return hb


def call_rooms_endpoint(root: Path) -> dict:
    """真的调用 `/api/rooms` 的处理函数（同步跑，注入管理员会话）。"""
    import asyncio
    from app.web import server as S

    S.set_rooms_base_dir(str(root))
    S._ROOMS_BASE_DIR = str(root)
    # 造一个管理员会话，绕开鉴权（这段只测心跳派生）
    token = "check-gift-activity-token"
    S._SESSIONS[token] = (time.time() + 3600, "admin", "admin", [])

    class _Req:
        cookies = {"session": token}

    return asyncio.run(S.api_list_rooms(_Req()))


def main() -> int:
    from app.web import server as S

    # ── [1] 「连事件都没收到」→ verdict = no_events ────────────────
    print("[1] 连接没打通：一件事件都没收到")
    root = fresh()
    write_hb(root, base_hb(event_types={}, last_gift_ts=0, last_danmaku_ts=0))
    d = call_rooms_endpoint(root)
    row = d["rooms"][0]
    ga = row.get("gift_activity") or {}
    ok("透出了 gift_activity", bool(ga))
    ok("verdict = no_events", ga.get("verdict") == "no_events", ga.get("verdict"))
    ok("last_gift_age_seconds = -1（从没收到过）",
       ga.get("last_gift_age_seconds") == -1, ga.get("last_gift_age_seconds"))
    ok("last_danmaku_age_seconds = -1",
       ga.get("last_danmaku_age_seconds") == -1, ga.get("last_danmaku_age_seconds"))
    ok("gift_issue 不成立（什么都没丢，这就是它有红条的原因）",
       "gift_issue" not in row)

    # ── [2] 有事件在流，但没有礼物类 → no_gift_events（协议变更）──
    print("[2] 连接是通的，但收到的事件里没有礼物类")
    root = fresh()
    write_hb(root, base_hb(
        event_types={"DANMU_MSG": 300, "INTERACT_WORD_V2": 88, "LIKE_INFO_V3_CLICK": 12},
        last_gift_ts=0, last_danmaku_ts=int(time.time()) - 20))
    row = call_rooms_endpoint(root)["rooms"][0]
    ga = row.get("gift_activity") or {}
    ok("verdict = no_gift_events", ga.get("verdict") == "no_gift_events", ga.get("verdict"))
    ok("事件类型透传下来", (ga.get("event_types") or {}).get("DANMU_MSG") == 300,
       str(ga.get("event_types")))
    ok("gift_event_types 是空列表（一个礼物类都没有）",
       ga.get("gift_event_types") == [], str(ga.get("gift_event_types")))
    ok("最后一条弹幕 20 秒前（能证明连接活着）",
       15 <= (ga.get("last_danmaku_age_seconds") or 0) <= 30,
       ga.get("last_danmaku_age_seconds"))

    # ── [3] 礼物类事件在 → 不许报 ─────────────────────────────────
    print("[3] 正常收礼物时不许挂这条提示")
    root = fresh()
    write_hb(root, base_hb(
        event_types={"SEND_GIFT": 42, "DANMU_MSG": 100},
        last_gift_ts=int(time.time()) - 30,
        last_danmaku_ts=int(time.time()) - 5))
    row = call_rooms_endpoint(root)["rooms"][0]
    ga = row.get("gift_activity") or {}
    ok("verdict 为空（不提示）", ga.get("verdict") == "", ga.get("verdict"))
    ok("gift_event_types 认出了 SEND_GIFT",
       "SEND_GIFT" in (ga.get("gift_event_types") or []), str(ga.get("gift_event_types")))

    # ── [4] 很久没收到礼物 → gift_stale ───────────────────────────
    print("[4] 见过礼物，但已经很久没有新的")
    root = fresh()
    write_hb(root, base_hb(
        event_types={"SEND_GIFT": 42, "DANMU_MSG": 900},
        last_gift_ts=int(time.time()) - 3600,
        last_danmaku_ts=int(time.time()) - 10))
    ga = call_rooms_endpoint(root)["rooms"][0].get("gift_activity") or {}
    ok("verdict = gift_stale", ga.get("verdict") == "gift_stale", ga.get("verdict"))
    ok("age 如实反映", 3500 <= (ga.get("last_gift_age_seconds") or 0) <= 3700,
       ga.get("last_gift_age_seconds"))

    # ── [5] 未知礼物事件+解码失败：unknown_events 不许被清空 ───────
    print("[5] unknown_events 在「解码失败」那条支路上不许被清空")
    root = fresh()
    write_hb(root, base_hb(
        event_types={"UNIVERSAL_EVENT_GIFT_V3": 17},
        unknown_gift_events=["UNIVERSAL_EVENT_GIFT_V3"],
        gift_seen=17, gift_recorded=0, gift_dropped_decode=17,
        gift_decode_fail_age_seconds=30,
        last_gift_ts=0, last_danmaku_ts=int(time.time()) - 5))
    row = call_rooms_endpoint(root)["rooms"][0]
    gi = row.get("gift_issue") or {}
    ok("gift_issue 成立（确实丢了）", bool(gi))
    ok("**unknown_events 透出来了**（以前这里是硬编码 []）",
       gi.get("unknown_events") == ["UNIVERSAL_EVENT_GIFT_V3"],
       str(gi.get("unknown_events")))
    ga = row.get("gift_activity") or {}
    ok("未知事件名也算礼物类（能被认出来）",
       "UNIVERSAL_EVENT_GIFT_V3" in (ga.get("gift_event_types") or []),
       str(ga.get("gift_event_types")))

    # ── [6] 脏心跳不许 500 ───────────────────────────────────────
    print("[6] 畸形的 event_types / 时间戳不许把 /api/rooms 打 500")
    for bad in (
        {"event_types": [], "last_gift_ts": "abc", "last_danmaku_ts": None},
        {"event_types": {"A": "x", "B": None}, "last_gift_ts": -5},
        {"event_types": "not-a-dict", "last_gift_ts": float("inf")},
        {"event_types": {"SEND_GIFT": float("nan")}, "last_gift_ts": 10**30},
    ):
        root = fresh()
        write_hb(root, base_hb(**bad))
        try:
            row = call_rooms_endpoint(root)["rooms"][0]
            ga = row.get("gift_activity")
            ok(f"脏心跳不抛异常 {list(bad)[0]}={bad[list(bad)[0]]!r:.20}", True)
            if ga is not None:
                ok("  verdict 是字符串", isinstance(ga.get("verdict"), str),
                   repr(ga.get("verdict")))
        except Exception as exc:  # noqa: BLE001
            ok(f"脏心跳不抛异常 {list(bad)[0]}", False, f"{type(exc).__name__}: {exc}")

    # ── [7] 结构：三处都接上了，硬编码 [] 不许回来 ────────────────
    print("[7] 结构")
    src = (ROOT / "app/web/server.py").read_text(encoding="utf-8")
    ok("读 event_types", '.get("event_types")' in src)
    ok("读 last_gift_ts", '"last_gift_ts"' in src and ".get(src_key)" in src)
    ok("读 last_danmaku_ts", '"last_danmaku_ts"' in src and ".get(src_key)" in src)
    ok("旧的 `\"unknown_events\": [],` 硬编码不许回来",
       '"unknown_events": [],' not in src)
    ok("_looks_like_gift_event 存在", "def _looks_like_gift_event" in src)
    ok("UI 渲染 gift_activity", "selectedRoom.gift_activity" in src)
    ok("UI 三分支都说了人话",
       all(k in src for k in ("verdict === 'no_events'",
                              "verdict === 'no_gift_events'",
                              "已经很久没收到礼物了")))

    # 关键词必须和机器人一致（不一致就会「机器人说有未知、界面说没有」）
    import app.bot as B
    ok("_GIFT_EVENT_HINTS 与 bot 的 _GIFT_LIKE_HINTS 一致",
       tuple(S._GIFT_EVENT_HINTS) == tuple(B._GIFT_LIKE_HINTS),
       f"{S._GIFT_EVENT_HINTS} vs {B._GIFT_LIKE_HINTS}")

    # 机器人真的在写这几个字段（否则前面全是空转）
    bot_src = (ROOT / "app/bot.py").read_text(encoding="utf-8")
    for key in ("event_types", "last_gift_ts", "last_danmaku_ts", "unknown_gift_events"):
        ok(f"bot 心跳里写了 {key}", f'"{key}"' in bot_src)

    print()
    if FAILS:
        print(f"FAIL {len(FAILS)} 项：")
        for f in FAILS:
            print("  -", f)
        return 1
    print("GIFT ACTIVITY OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
