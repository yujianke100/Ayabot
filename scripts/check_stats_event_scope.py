"""同一个库里，「礼物」到底算哪些行 —— 各接口口径必须一致。

老库里残留着 `COMBO_SEND` 行：它是连击结束时 B站 补发的**汇总副本**，
真实数据核对过（`combo_total_coin` == 来源若干条 SEND_GIFT 的 `total_coin` 之和，
`batch_combo_id` 一一对应；`actual_value` 恒为 0）。所以：

  - 写入端早就不写它们了（`_on_gift` 直接跳过）
  - 月度聚合不算它们（`StatsStore.STATS_EVENT_TYPE`）
  - `#盲盒统计` / 一致性自检不算它们
  - 排行 / 导出 / 外部接口算不算？**以前不一致**

实测（rooms/1946287911 的真实库）：373 行里 19 行是 COMBO_SEND。
不过滤的接口会把「条数/件数」抬高（19/354 ≈ 5%），金额不受影响。
用户看到的就是「排行榜的条数和某个用户详情对不上」，以及日历上出现
「点进去只有 0 元连击行」的日期。

本脚本造一个「两条真礼物 + 两条连击汇总」的库，逐接口断言口径一致。
**单位口径**（容易写错，这里写清楚）：
  - `total_coin` = 金瓜子；`total_coin / 100` = 电池，`/ 1000` = 元
  - 房间排行 `total` 是**元**，外部排行 `value` 是**电池**、`value_yuan` 是元
  - 外部排行 `count` 是**件数**（= gift_count），`event_count` 才是条数

  [1] 房间排行：条数/件数/金额只算 SEND_GIFT
  [2] 外部排行：event_count / count(件数) / value 只算 SEND_GIFT
  [3] 外部个人统计：total_events / total_gift_count / total_value
  [4] 导出明细：不导出连击汇总行
  [5] 日期列表（三个接口）：只有一个连击汇总行的那天不许出现
  [6] 外部个人统计的头像：不许从连击汇总行里取
  [7] 结构：这些函数里必须出现 SEND_GIFT 过滤

    ./.venv/Scripts/python.exe scripts/check_stats_event_scope.py
"""
from __future__ import annotations

import ast
import json
import shutil
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import app.process_manager as _pm_iso

ROOM = "1888888"
UID = 777001
COMBO_ONLY_UID = 777002

DAY_A = "2026-06-10"
DAY_B = "2026-06-11"
DAY_ONLY_COMBO = "2026-06-12"


def main() -> int:
    fails: list[str] = []

    def ok(label: str, cond: bool, extra="") -> None:
        print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
        if not cond:
            fails.append(label)

    from app import tzutil
    from app.storage import GiftEvent, StatsStore

    tzutil.set_config_timezone("Asia/Shanghai")

    # 用配置时区把日期换成时间戳（写成字面量会差一天：实测 1781000000 是 06-09）
    TS_A = tzutil.day_range(DAY_A)[0] + 3600
    TS_B = tzutil.day_range(DAY_B)[0] + 3600
    TS_ONLY_COMBO = tzutil.day_range(DAY_ONLY_COMBO)[0] + 3600
    assert tzutil.day_str(TS_A) == DAY_A and tzutil.day_str(TS_B) == DAY_B

    tmp = Path(tempfile.mkdtemp(prefix="scope_"))
    room_dir = tmp / "rooms" / ROOM
    (room_dir / "data").mkdir(parents=True, exist_ok=True)
    raw_cfg = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    raw_cfg["room_display_id"] = int(ROOM)
    raw_cfg["anchor_uid"] = 1
    raw_cfg["storage"]["sqlite_path"] = "data/bot.db"
    raw_cfg["auth"]["credential_store_path"] = "data/credential.json"
    (room_dir / "config.yaml").write_text(
        yaml.safe_dump(raw_cfg, allow_unicode=True), encoding="utf-8")

    from app.web import server as srv
    srv._ROOMS_BASE_DIR = str(tmp)
    _pm_iso.set_rooms_base_dir(str(tmp))
    srv._ROOM_DB_PATH_CACHE.clear()
    db_path = room_dir / "data" / "bot.db"
    srv._DB_PATH = str(db_path)

    store = StatsStore(str(db_path))
    # 两条真礼物：2 件 2000 金瓜子(=20 电池/2 元) + 1 件 1000 金瓜子(=10 电池/1 元)
    for ts, coin, num in ((TS_A, 2000, 2), (TS_B, 1000, 1)):
        store.record_gift_event(GiftEvent(
            ts=ts, month="2026-06", uid=UID, uname="真实用户",
            event_type="SEND_GIFT", gift_name="辣条", gift_num=num, is_blind_box=0,
            blind_box_cost=0, actual_value=0, profit_value=0,
            raw_json=json.dumps({"total_coin": coin, "uid": UID, "face": "https://x/face.png",
                                 "gift_info": {"img_basic": "https://x/icon.png"}},
                                ensure_ascii=False)))

    combo_sql = """
        INSERT INTO gift_events (ts, month, uid, uname, event_type, gift_name,
                                 gift_num, is_blind_box, blind_box_cost,
                                 actual_value, profit_value, raw_json,
                                 dedupe_key, source)
        VALUES (?, '2026-06', ?, ?, 'COMBO_SEND', '辣条', 3, 0, 0, 0, 0, ?, '', '')
    """
    # 连击汇总比真礼物**更新**、且没有 face 字段 —— 不过滤的接口会拿它当头像来源
    store._conn.execute(combo_sql, (
        TS_B + 60, UID, "真实用户",
        json.dumps({"batch_combo_id": "batch:gift:combo_id:1:2:3",
                    "combo_total_coin": 3000, "combo_num": 3}, ensure_ascii=False)))
    # 一个「整天只有连击汇总」的用户（明细被保留期删掉、汇总行还在的真实形状）
    store._conn.execute(combo_sql, (
        TS_ONLY_COMBO, COMBO_ONLY_UID, "仅汇总", "{}"))
    store._conn.commit()
    store.close()

    print("[1] 房间排行：只算 SEND_GIFT")
    rank = srv._room_ranking_blocking(ROOM, "2026-06-01", "2026-06-30", "all")
    rows = rank.get("ranking") or []
    mine = [r for r in rows if int(r["uid"]) == UID]
    ok("榜上有这个用户", bool(mine), len(rows))
    if mine:
        r = mine[0]
        ok("条数 = 2（不算连击汇总）", int(r["count"]) == 2, r["count"])
        ok("件数 = 3（2+1，不算连击汇总的 3 件）",
           int(r["gift_count"]) == 3, r["gift_count"])
        ok("金额 = 3.0 元（2 元 + 1 元）", abs(float(r["total"]) - 3.0) < 0.01, r["total"])
    ok("只有连击汇总的用户不上榜",
       not any(int(r["uid"]) == COMBO_ONLY_UID for r in rows),
       [r["uid"] for r in rows])

    print("[2] 外部排行：只算 SEND_GIFT（count 是件数，event_count 才是条数）")
    ext = srv._external_ranking_blocking(db_path, "all", "all", 100)
    ext_rows = ext.get("ranking") or []
    nine = [r for r in ext_rows if int(r["uid"]) == UID]
    ok("外部榜有这个用户", bool(nine), len(ext_rows))
    if nine:
        r = nine[0]
        ok("event_count（条数）= 2", int(r["event_count"]) == 2, r["event_count"])
        ok("count（件数）= 3", int(r["count"]) == 3, r["count"])
        ok("gift_count = 3", int(r["gift_count"]) == 3, r["gift_count"])
        ok("value = 30 电池", int(r["value"]) == 30, r["value"])
        ok("value_yuan = 3.0", abs(float(r["value_yuan"]) - 3.0) < 0.01, r["value_yuan"])
    ok("只有连击汇总的用户不在外部榜",
       not any(int(r["uid"]) == COMBO_ONLY_UID for r in ext_rows),
       [r["uid"] for r in ext_rows])

    print("[3] 外部个人统计：只算 SEND_GIFT")
    st = srv._external_user_stats_blocking(db_path, UID, "all")
    gift = st.get("gift") or {}
    ok("total_events = 2", int(gift.get("total_events") or 0) == 2, gift.get("total_events"))
    ok("total_gift_count = 3", int(gift.get("total_gift_count") or 0) == 3,
       gift.get("total_gift_count"))
    ok("total_value = 30 电池", int(gift.get("total_value") or 0) == 30,
       gift.get("total_value"))
    details = gift.get("details") or []
    ok("明细里辣条是 3 件（不是 3+3）",
       any(d.get("name") == "辣条" and int(d.get("count")) == 3 for d in details),
       details)

    print("[4] 导出明细：不导出连击汇总行")
    exported, total = srv._export_all_blocking(
        db_path, "2026-06-01", "2026-07-01", "all", "asc", 0)
    names = [(row.get("gift_name"), row.get("gift_num")) for row in exported]
    ok("导出行数 = 2（两条真礼物）", len(exported) == 2,
       f"{len(exported)} 行 / X-Ayabot-Total-Rows={total}")
    ok("没有 3 件的那条连击汇总", ("辣条", 3) not in names, names)

    print("[5] 日期列表：只有连击汇总的那天不许出现")
    d_user = srv._api_user_dates_blocking(UID)
    ok("_api_user_dates 只返回真实礼物的日期", set(d_user) == {DAY_A, DAY_B}, d_user)
    d_room_user = srv._api_room_user_dates_blocking(ROOM, UID)
    ok("房间版 user_dates 同上", set(d_room_user) == {DAY_A, DAY_B}, d_room_user)
    # 这两个断言才真正「有牙齿」：这个用户只有连击汇总行，列表必须是空的。
    # 上面那条对 UID 不敏感（他的连击行和真礼物同一天，过滤与不过滤都一样）。
    ok("_api_user_dates 对「只有连击汇总」的用户返回空",
       srv._api_user_dates_blocking(COMBO_ONLY_UID) == [],
       srv._api_user_dates_blocking(COMBO_ONLY_UID))
    ok("房间版 user_dates 对「只有连击汇总」的用户返回空",
       srv._api_room_user_dates_blocking(ROOM, COMBO_ONLY_UID) == [],
       srv._api_room_user_dates_blocking(ROOM, COMBO_ONLY_UID))
    d_all = srv._all_dates_blocking(db_path)
    ok("all_dates 不包含「只有连击汇总」的那天", DAY_ONLY_COMBO not in set(d_all), d_all)
    ok("all_dates 包含两个真实日期", {DAY_A, DAY_B} <= set(d_all), d_all)

    print("[6] 头像：不许从「更新但没有 face」的连击汇总行里取")
    avatar = str(st.get("avatar") or "")
    ok("头像取自真礼物行", avatar.endswith("face.png"), avatar or "（空）")
    ok("昵称是真实昵称", str(st.get("uname") or "") == "真实用户", st.get("uname"))

    print("[7] 结构：这些函数里必须自己过滤 SEND_GIFT")
    src = (ROOT / "app" / "web" / "server.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    need = ["_api_user_dates_blocking", "_api_room_user_dates_blocking",
            "_all_dates_blocking", "_export_all_blocking", "_room_ranking_blocking",
            "_api_ranking_blocking", "_external_ranking_blocking",
            "_external_user_stats_blocking"]
    for fname in need:
        node = None
        for n in ast.walk(tree):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == fname:
                node = n
                break
        seg = ast.get_source_segment(src, node) if node else ""
        ok(f"{fname} 里有 SEND_GIFT 过滤", bool(seg) and "SEND_GIFT" in seg,
           "函数不存在" if not seg else "")

    shutil.rmtree(tmp, ignore_errors=True)

    print()
    if fails:
        print(f"FAILED {len(fails)} 项: {fails[:6]}")
        return 1
    print("STATS EVENT SCOPE OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
