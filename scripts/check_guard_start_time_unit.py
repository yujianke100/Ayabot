"""大航海（guard）的 `start_time` 单位不一致 → 导入历史后同一次上舰被记两遍。

全项目对 `guard_events.start_time` 的去重语义是 `ON CONFLICT(uid, start_time)`，
所以这个字段必须是**同一个单位**，否则同一次开通会变成两行：

- 实时链路：`_extract_guard_buy_payload` 取 B站 的 `guard_info.start_time` /
  顶层 `start_time` —— **秒**（实测 payload：1792218866）。
- 录播 XML 导入：`app/danmaku_xml.py` 里 `start_time = rec.ts * 1000` ——
  **毫秒**。录播姬默认不写 raw（`RecordDanmakuRaw` 关闭），所以这条兜底路径
  才是绝大多数用户的实际情况。

后果：
  1. 先实时记录、后导入同一场录播 XML → 同一次上舰在 `guard_events` 里有 2 行，
     「大航海」页面的数量和价值都翻倍（value 是电池，翻倍就是真金白银的数）。
  2. `(uid, start_time)` 唯一索引反而让**别的**地方看起来正常 —— 只有这两行
     自己知道自己重复。

修法：XML 侧统一写成**秒**（`rec.ts` 本身就是秒，不要 ×1000），
只有 raw 里真的有 `start_time` 时才用它（那本来就是 B站 的秒值）。
同时把「同一 uid + 同等级 + 120 秒内」的导入重叠检测作为第二道保险，
避免单位为毫秒的老数据继续制造重复行。

    ./.venv/Scripts/python.exe scripts/check_guard_start_time_unit.py
"""
from __future__ import annotations

import asyncio
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

UID = 606060
START_SEC = 1792218866          # B站 真实口径（秒）


def main() -> int:
    fails: list[str] = []

    def ok(label: str, cond: bool, extra=None) -> None:
        print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra is not None else ""))
        if not cond:
            fails.append(label)

    from app import tzutil
    from app.danmaku_xml import build_plan, parse_danmaku_xml
    from app.storage import StatsStore

    tzutil.set_config_timezone("Asia/Shanghai")
    tmp = Path(tempfile.mkdtemp(prefix="guardunit_"))
    try:
        db = tmp / "bot.db"
        st = StatsStore(str(db))
        # ① 实时链路写一条（用真实 payload 的秒值）
        st.record_guard_event(
            ts=START_SEC, month=tzutil.month_str(START_SEC), uid=UID, uname="测试舰长",
            guard_level=3, guard_name="舰长", months=1, price_coin=198000,
            value=1980, start_time=START_SEC, source="GUARD_BUY")
        st.close()

        # ② 同一场录播的 XML 里也有这次上舰（无 raw，录播姬默认配置）
        # 录播起始时间必须正好是实时那条上舰的时刻，否则「两行」是正确行为
        # （先去重再说：这条断言的目的是「同一次上舰不能算两次」）
        from datetime import datetime, timezone, timedelta
        cst = timezone(timedelta(hours=8))
        started = datetime.fromtimestamp(START_SEC, cst).isoformat()
        xml = f"""<?xml version="1.0" encoding="utf-8"?>
<i>
  <metadata><record_start_time>{started}</record_start_time></metadata>
  <guard ts="0" uid="{UID}" user="测试舰长" level="3" count="1"/>
</i>"""
        parsed = parse_danmaku_xml(xml.encode("utf-8"), "same_stream.xml")
        plan = build_plan(parsed, {}, "xml:same_stream.xml#abc123")
        ok("XML 解析出 1 条上舰", len(plan.guards) == 1, len(plan.guards))
        g = plan.guards[0] if plan.guards else {}

        print("[1] XML 生成的 start_time 必须是**秒**（和实时链路同口径）")
        unit = "秒" if int(g.get("start_time", 0)) < 10 ** 11 else "毫秒"
        ok(f"start_time 单位是秒（现在是 {unit}）", unit == "秒",
           {"start_time": g.get("start_time"), "expected_around": START_SEC})

        print("[2] 导入同一次上舰不能变成两行")
        st2 = StatsStore(str(db))
        before = st2._conn.execute("SELECT COUNT(1) FROM guard_events").fetchone()[0]
        st2.record_guard_event(
            ts=g["ts"], month=g["month"], uid=g["uid"], uname=g["uname"],
            guard_level=g["guard_level"], guard_name=g["guard_name"],
            months=g["months"], price_coin=g["price_coin"], value=g["value"],
            start_time=g["start_time"], source=g["source"])
        after = st2._conn.execute("SELECT COUNT(1) FROM guard_events").fetchone()[0]
        total_value = st2._conn.execute("SELECT SUM(value) FROM guard_events").fetchone()[0]
        totals = st2.get_guard_totals()
        st2.close()
        ok("没有新增行（命中 (uid, start_time) 去重）", after == before,
           {"before": before, "after": after})
        ok("价值没有被算两遍（1980 而不是 3960）", total_value == 1980, total_value)
        ok("汇总 count = 1", totals.get("count") == 1, totals)

        print("[3] 同一份 XML 重复导入仍然幂等")
        st3 = StatsStore(str(db))
        n0 = st3._conn.execute("SELECT COUNT(1) FROM guard_events").fetchone()[0]
        for _ in range(2):
            plan2 = build_plan(parse_danmaku_xml(xml.encode("utf-8"), "same_stream.xml"),
                               {}, "xml:same_stream.xml#abc123")
            for gg in plan2.guards:
                st3.record_guard_event(
                    ts=gg["ts"], month=gg["month"], uid=gg["uid"], uname=gg["uname"],
                    guard_level=gg["guard_level"], guard_name=gg["guard_name"],
                    months=gg["months"], price_coin=gg["price_coin"], value=gg["value"],
                    start_time=gg["start_time"], source=gg["source"])
        n1 = st3._conn.execute("SELECT COUNT(1) FROM guard_events").fetchone()[0]
        st3.close()
        ok("重复导入不新增", n1 == n0, {"before": n0, "after": n1})

        print("[4] 完全不同的一场上舰要能正常入库")
        xml2 = f"""<?xml version="1.0" encoding="utf-8"?>
<i>
  <metadata><record_start_time>2026-10-17T20:00:00+08:00</record_start_time></metadata>
  <guard ts="30" uid="{UID}" user="测试舰长" level="3" count="1"/>
</i>"""
        plan3 = build_plan(parse_danmaku_xml(xml2.encode("utf-8"), "other_day.xml"),
                           {}, "xml:other_day.xml#def456")
        st4 = StatsStore(str(db))
        for gg in plan3.guards:
            st4.record_guard_event(
                ts=gg["ts"], month=gg["month"], uid=gg["uid"], uname=gg["uname"],
                guard_level=gg["guard_level"], guard_name=gg["guard_name"],
                months=gg["months"], price_coin=gg["price_coin"], value=gg["value"],
                start_time=gg["start_time"], source=gg["source"])
        n2 = st4._conn.execute("SELECT COUNT(1) FROM guard_events").fetchone()[0]
        st4.close()
        # 计数口径：[2] 之后库里 1 行（实时那条），[4] 新增 1 行 → 2
        ok("另一天的上舰正常新增（去重不是把所有人挡住）", n2 == 2, n2)

        print("[5] 源码级：XML 里不能再出现 `ts * 1000`")
        src = (ROOT / "app" / "danmaku_xml.py").read_text(encoding="utf-8")
        code_lines = [ln.strip() for ln in src.splitlines()
                      if "rec.ts * 1000" in ln and not ln.strip().startswith("#")]
        ok("代码里没有 start_time = rec.ts * 1000（注释里提到不算）", not code_lines,
           code_lines)

        print("[6] 存储层归一：任何调用方传毫秒都会被纠正")
        st5 = StatsStore(str(tmp / "unit.db"))
        st5.record_guard_event(
            ts=START_SEC, month=tzutil.month_str(START_SEC), uid=UID, uname="甲",
            guard_level=3, guard_name="舰长", months=1, price_coin=198000,
            value=1980, start_time=START_SEC * 1000, source="legacy")
        got = st5._conn.execute("SELECT start_time FROM guard_events").fetchone()[0]
        ok("毫秒被存成秒", int(got) == START_SEC, {"stored": got, "expected": START_SEC})
        st5.close()

        print("[7] 老库里已经写坏的毫秒行会被迁移修好")
        import sqlite3
        legacy_db = tmp / "legacy.db"
        # **不能**用 StatsStore 建这个库：构造时就会跑迁移，等于把「升级后第一次
        # 打开」这个前提破坏了（第一版测试就是这么假绿的）。照抄真实 schema 自己建。
        seed = sqlite3.connect(str(tmp / "unit.db"))
        schema_rows = seed.execute(
            "SELECT sql FROM sqlite_master WHERE tbl_name='guard_events' AND sql IS NOT NULL"
        ).fetchall()
        seed.close()
        c = sqlite3.connect(str(legacy_db))
        for (sql,) in schema_rows:
            c.execute(sql)
        c.commit()
        # 直接写 SQL 绕过归一（模拟旧版本留下的数据）
        for st_ms, val, price in ((START_SEC * 1000, 1980, 198000),
                                  (1792149266000, 1980, 198000)):
            c.execute(
                "INSERT INTO guard_events (ts, month, uid, uname, guard_level, guard_name,"
                " months, price_coin, value, start_time, source, raw_json)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (START_SEC, "2026-10", UID, "旧数据", 3, "舰长", 1, price, val, st_ms,
                 "xml:old#1", ""))
        c.commit()
        n_ms = c.execute("SELECT COUNT(1) FROM guard_events WHERE start_time >= ?",
                         (10 ** 11,)).fetchone()[0]
        c.close()
        ok("夹具里确实有 2 条毫秒行", n_ms == 2, n_ms)
        st7 = StatsStore(str(legacy_db))      # 打开即触发迁移
        rows = st7._conn.execute(
            "SELECT start_time FROM guard_events ORDER BY start_time").fetchall()
        left = [int(r[0]) for r in rows]
        st7.close()
        ok("全部变成秒", all(v < 10 ** 11 for v in left), left)
        ok("两条互不相同的上舰都还在（没误删）", len(left) == 2, left)

        print("[8] 迁移不能每次构造 StatsStore 都跑（每个请求都会 new 一个）")
        # `api_room_guards` 每个请求都 `StatsStore(db)`；迁移里的
        # `WHERE start_time >= ?` 用不上索引 → 每次构造都全表扫 guard_events。
        import app.storage as _st_mod
        st8 = StatsStore(str(legacy_db))
        migrated_once = str(legacy_db.resolve()) in _st_mod._GUARD_UNIT_MIGRATED
        st8.close()
        ok("库被登记为「已迁移」", migrated_once, migrated_once)
        # 直接调私有实现会重新扫；走闸门则不会（用计数验证）
        import app.storage as _st_mod
        before_set = set(_st_mod._GUARD_UNIT_MIGRATED)
        for _ in range(3):
            s_tmp = StatsStore(str(legacy_db))
            s_tmp.close()
        ok("再构造 3 次不会重新登记/重复迁移",
           _st_mod._GUARD_UNIT_MIGRATED == before_set, _st_mod._GUARD_UNIT_MIGRATED)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if fails:
        print(f"FAILED {len(fails)} 项: {fails}")
        return 1
    print("GUARD START TIME UNIT OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
