"""端到端：真实礼物事件 → 关键词统计回复（不打网络、不发弹幕）。

用户原话：「礼物统计功能失效，关键词可以触发查看统计，但是所有统计都是 0」。

这条链路有三段，任何一段断了都表现为「回复是 0」：
  1. `_on_gift` 收到 SEND_GIFT（含带后缀 cmd / V2 / 缺字段变体）
  2. `record_gift_event` 写进 gift_events（month 必须和查询同口径）
  3. `#盲盒统计` 关键词读出来

这里把三段串起来跑：造 6 种真实形状的礼物 payload 喂 `_on_gift`，
然后走**真正的事件处理入口**（`_on_danmaku` 里那段 command 逻辑）拿回复文本，
断言数字和 SQL 独立算出来的一致。

用法: ./.venv/Scripts/python.exe scripts/check_gift_to_keyword_e2e.py
"""
from __future__ import annotations

import asyncio
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SCRATCH = Path("C:/Users/shinshi/AppData/Local/hermes/cache/scratch/gift_e2e")
FAILS: list[str] = []
N = {"ok": 0}


def ok(name: str, cond: bool, extra=None) -> None:
    if cond:
        N["ok"] += 1
        print(f"  OK   {name}")
    else:
        FAILS.append(name)
        print(f"  FAIL {name}" + ("" if extra is None else f" -> {extra!r}"))


def gift_payload(*, uid: int = 27950910, uname: str = "观众A", gift: str = "心动盲盒",
                 num: int = 1, coin: int = 15000, blind: dict | None = None,
                 tid: str = "") -> dict:
    data = {
        "uid": uid, "uname": uname, "giftName": gift, "num": num,
        "total_coin": coin, "tid": tid, "timestamp": 0,
    }
    if blind is not None:
        data["blind_gift"] = blind
    return {"type": "SEND_GIFT", "data": data}


def main() -> int:
    from app.bot import LiveRobot, _parse_command
    from app.config import load_config
    from app.storage import StatsStore

    if SCRATCH.exists():
        shutil.rmtree(SCRATCH)
    SCRATCH.mkdir(parents=True, exist_ok=True)

    base = (ROOT / "rooms" / "1946287911" / "config.yaml").read_text(encoding="utf-8")
    import yaml
    raw = yaml.safe_load(base)
    raw["storage"] = {"sqlite_path": str(SCRATCH / "bot.db")}
    raw["auth"] = dict(raw.get("auth") or {}, wait_for_login=True,
                       credential_store_path=str(SCRATCH / "cred.json"))
    raw["features"] = dict(raw.get("features") or {})
    raw["features"]["blindbox_glassheart_enabled"] = False
    cfg_path = SCRATCH / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")

    config = load_config(str(cfg_path))
    store = StatsStore(config.storage.sqlite_path)

    # **必须走真正的 __init__**：手写一套计数器（上一版就是这么干的）会漏字段
    # （漏了 `_dropped_gift_no_uname` → AttributeError），而且以后新增计数器
    # 这个脚本会以「脚本崩了」而不是「产品坏了」的形式报错。
    # __init__ 里没有任何网络调用：只建 Credential / LiveRoom / StatsStore。
    robot = LiveRobot(config=config, credential=None, auth=None)
    robot.store = store
    replies: list[str] = []

    async def _capture(text: str, reply_uid=None) -> None:
        replies.append(text)

    robot._enqueue_reply = _capture  # type: ignore[assignment]
    robot._enqueue_message = _capture  # type: ignore[assignment]

    async def go() -> None:
        # ── [1] 6 种真实形状 ────────────────────────────────
        print("[1] _on_gift 吃下各种真实形状")
        cases = [
            ("普通盲盒（带 blind_gift）", "SEND_GIFT", "SEND_GIFT",
             gift_payload(blind={"gift_id": 37291, "gift_name": "辣条",
                          "original_gift_price": 15000,
                          "gift_tip_price": 10000,
                          "blind_gift_num": 2}), 1),
            ("带后缀 cmd", "SEND_GIFT:4:0:2:2:2:0", "SEND_GIFT",
             gift_payload(uid=1002, uname="观众B", gift="小心心", num=3, coin=0), 1),
            ("V2 协议", "SEND_GIFT_V2", "SEND_GIFT",
             gift_payload(uid=1003, uname="观众C", gift="辣条", num=1, coin=100,
                          blind={"gift_id": 37291, "gift_name": "小花花",
                          "original_gift_price": 15000,
                          "gift_tip_price": 5000,
                          "blind_gift_num": 1}), 1),
            ("缺 uname（补占位，不能丢）", "SEND_GIFT", "SEND_GIFT",
             {"type": "SEND_GIFT", "data": {"uid": 1004, "giftName": "辣条", "num": 1,
                                            "total_coin": 100}}, 1),
            ("缺 uid（必须丢弃并计数）", "SEND_GIFT", "SEND_GIFT",
             {"type": "SEND_GIFT", "data": {"uname": "匿名", "giftName": "辣条", "num": 1,
                                            "total_coin": 100}}, 0),
            ("连击汇总副本 COMBO_SEND（不能进统计）", "COMBO_SEND", "SEND_GIFT",
             {"type": "COMBO_SEND", "data": {"uid": 1005, "uname": "观众E",
                                             "combo_num": 5, "combo_total_coin": 500}}, 0),
        ]
        for name, etype, base_type, payload, expect in cases:
            payload = dict(payload)
            payload["type"] = etype
            before = store._conn.execute("SELECT COUNT(1) FROM gift_events").fetchone()[0]
            await robot._on_gift(payload)
            print(f"       {name}: base={base_type} before={before}")

        rows = store._conn.execute(
            "SELECT uid, uname, gift_name, gift_num, is_blind_box, event_type "
            "FROM gift_events ORDER BY id").fetchall()
        ok("写入 4 条（缺 uid / COMBO 都不进）", len(rows) == 4, len(rows))
        ok("缺 uname 那条用占位而不是被丢掉",
           any(r[0] == 1004 and str(r[1]).startswith("用户") for r in rows),
           [tuple(r) for r in rows])
        ok("缺 uid 被计进丢弃计数器", robot._dropped_no_uid == 1, robot._dropped_no_uid)
        ok("COMBO_SEND 一条都没写", all(r[5] == "SEND_GIFT" for r in rows),
           [r[5] for r in rows])

        # ── [2] 关键词：主播视角（本月全部） ────────────────
        print("[2] #盲盒统计 —— 主播视角读的是明细")
        expected = store._conn.execute(
            "SELECT COALESCE(SUM(gift_num),0), COALESCE(SUM(blind_box_cost),0), "
            "COALESCE(SUM(profit_value),0) FROM gift_events "
            "WHERE is_blind_box = 1 AND event_type = 'SEND_GIFT'").fetchone()
        replies.clear()
        await robot._on_danmaku(_danmaku_event(config.anchor_uid, "主播", "#盲盒统计"))
        ok("主播拿到了回复", bool(replies), replies)
        if replies:
            txt = replies[0]
            print("       回复:", txt)
            ok("回复里的数量不是 0", expected[0] > 0 and str(int(expected[0])) in txt, (txt, expected))
            ok("回复里的成本不是 0", expected[1] > 0 and str(int(expected[1])) in txt, (txt, expected))
        print("       独立 SQL:", tuple(expected))

        # ── [3] 关键词：普通用户视角 ────────────────────────
        print("[3] #盲盒统计 —— 普通用户只看到自己")
        u_sum = store._conn.execute(
            "SELECT COALESCE(SUM(gift_num),0), COALESCE(SUM(blind_box_cost),0) "
            "FROM gift_events WHERE uid = 27950910 AND is_blind_box = 1 "
            "AND event_type = 'SEND_GIFT'").fetchone()
        replies.clear()
        await robot._on_danmaku(_danmaku_event(27950910, "观众A", "#盲盒统计"))
        ok("普通用户拿到了回复", bool(replies), replies)
        if replies:
            print("       回复:", replies[0])
            ok("普通用户看到的是自己的数量", str(int(u_sum[0])) in replies[0], (replies[0], u_sum))

        # ── [4] 「今日盲盒」也必须是真数 ────────────────────
        print("[4] #今日盲盒")
        replies.clear()
        await robot._on_danmaku(_danmaku_event(config.anchor_uid, "主播", "#今日盲盒"))
        ok("今日盲盒有回复", bool(replies), replies)
        if replies:
            print("       回复:", replies[0])
            ok("今日盲盒不是全 0（今天的礼物刚写进去）",
               any(ch.isdigit() and ch != "0" for ch in replies[0].split("数量")[-1][:8]),
               replies[0])

        # ── [5] month 口径：写入与查询必须同一套 ────────────
        print("[5] month 列和查询口径一致")
        from app import tzutil
        from app.storage import StatsStore as SS
        months = [r[0] for r in store._conn.execute(
            "SELECT DISTINCT month FROM gift_events").fetchall()]
        want = tzutil.month_str()
        ok("写入的 month == tzutil.month_str()", months == [want], (months, want))
        ok("month_of_ts 与 tzutil 同源",
           SS.month_of_ts(int(__import__("time").time())) == want)
        # 解析：别把命令名解析成别的
        ok("'#盲盒统计' 解析成 blindbox_me",
           _parse_command("#盲盒统计") == ("blindbox_me", ""), _parse_command("#盲盒统计"))

    asyncio.run(go())

    print()
    if FAILS:
        print(f"FAILED: {len(FAILS)}")
        for f in FAILS:
            print(" -", f)
        return 1
    print(f"GIFT -> KEYWORD E2E OK ({N['ok']} checks)")
    return 0


def _danmaku_event(uid: int, uname: str, text: str) -> dict:
    return {"type": "DANMU_MSG", "data": {
        "info": [[0, 1, 25, 16777215, 1700000000, 0, 0, "", 0],
                 text, [uid, uname, 0, 0, 0, 10000, 1, ""]]
    }}


if __name__ == "__main__":
    raise SystemExit(main())
