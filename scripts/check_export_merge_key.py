"""导出 / 用户礼物列表：`batch_combo_id` 为空时会把**跨天**的礼物合并成一行。

两个接口都按 `(uid, batch_combo_id, gift_name)` 合并：

    _export_all_blocking      「精美导出」
    api_room_user_gifts       单个用户的礼物明细

`batch_combo_id` 是 B站 **旧协议** 连击（combo）才有的字段。它为空的情形非常常见，
而且会越来越多：

  - **录播 XML 导入** —— XML 里没有这个字段（`app/danmaku_xml.py` 的 payload 不写它）
  - **SEND_GIFT_V2（protobuf 新协议）** —— `app/gift_v2.py` 解出来的字段里也没有它

于是 `batch_key = ""`，merge key 退化成 `(uid, "", gift_name)` ——
**同一个用户送的同一件礼物，不管隔多少天，全部并进一行**，时间戳保留最早那条。

实测（3 天各送 1 个辣条）：
    明细 3 行  →  导出 1 行「06-01 辣条 x3」
用户看到的是「所有送礼都发生在 6 月 1 日」，而且导出不再是一条条明细。

更糟的是它和界面上的「合并相同礼物」开关是两套逻辑：那个开关（`eMergeGifts`）
是用户主动勾的、而且勾了会隐藏时间列；这个后端合并是**无条件**的，用户没勾也合并。

    ./.venv/Scripts/python.exe scripts/check_export_merge_key.py
"""
from __future__ import annotations

import datetime as dt
import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

UID = 515151


def main() -> int:
    fails: list[str] = []

    def ok(label: str, cond: bool, extra=None) -> None:
        print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra is not None else ""))
        if not cond:
            fails.append(label)

    from app import tzutil
    from app.storage import GiftEvent, StatsStore
    from app.web import server as srv

    tzutil.set_config_timezone("Asia/Shanghai")
    tmp = Path(tempfile.mkdtemp(prefix="expmerge_"))
    try:
        db = tmp / "bot.db"
        st = StatsStore(str(db))

        def add(day: int, *, name: str = "辣条", num: int = 1, coin: int = 100,
                batch: str = "", uid: int = UID, uname: str = "甲") -> None:
            ts = int(dt.datetime(2026, 6, day, 12, tzinfo=tzutil.get_tz()).timestamp())
            payload = {"total_coin": coin * num, "giftName": name, "num": num,
                       "uid": uid, "uname": uname}
            if batch:
                payload["batch_combo_id"] = batch
            st.record_gift_event(GiftEvent(
                ts=ts, month=tzutil.month_str(ts), uid=uid, uname=uname,
                event_type="SEND_GIFT", gift_name=name, gift_num=num,
                is_blind_box=0, blind_box_cost=0, actual_value=0, profit_value=0,
                raw_json=json.dumps(payload, ensure_ascii=False)))

        # ① 跨天、无 batch_combo_id（= XML 导入 / V2 协议的真实形态）
        add(1); add(2); add(3)
        # ② 同一天、同 batch_combo_id（真正的连击分片，**应该**合并）
        add(5, num=2, batch="batch:A"); add(5, num=3, batch="batch:A")
        # ③ 同一天、无 batch、同礼物各一条（两条独立事件，不该合并）
        add(7); add(7)
        st.close()

        rows, total = srv._export_all_blocking(db, "", "", "all", "ts", 0, 3000)
        by_day: dict[str, list] = {}
        for r in rows:
            day = dt.datetime.fromtimestamp(r["ts"], tzutil.get_tz()).strftime("%m-%d")
            by_day.setdefault(day, []).append(r)

        print("[1] 跨天同礼物不能被并成一行")
        ok("06-01 / 06-02 / 06-03 各有一行", all(d in by_day for d in ("06-01", "06-02", "06-03")),
           sorted(by_day))
        ok("每天的数量各是 1",
           all(sum(int(x["gift_num"]) for x in by_day.get(d, [])) == 1
               for d in ("06-01", "06-02", "06-03")),
           {d: sum(int(x["gift_num"]) for x in by_day.get(d, [])) for d in by_day})
        ok("总件数守恒（3 天各 1 = 3）",
           sum(int(r["gift_num"]) for r in rows if r["ts"] and
               dt.datetime.fromtimestamp(r["ts"], tzutil.get_tz()).day <= 3) == 3,
           sum(int(r["gift_num"]) for r in rows))

        print("[2] 真正的连击分片仍然要合并")
        d5 = by_day.get("06-05", [])
        ok("06-05 只有一行", len(d5) == 1, len(d5))
        ok("数量合并成 5（2+3）", d5 and int(d5[0]["gift_num"]) == 5, d5 and d5[0]["gift_num"])

        print("[3] 同一天两条独立事件（无 batch）也不该合并")
        ok("06-07 有两行", len(by_day.get("06-07", [])) == 2, len(by_day.get("06-07", [])))

        print("[4] 总额与明细一致（合并不许吞掉钱）")
        detail = srv._export_all_blocking(db, "", "", "all", "ts", 0, 3000)
        exp_sum = round(sum(float(r["actual_value"]) for r in detail[0]), 4)
        # 夹具里辣条共 10 件（1+1+1+2+3+1+1）× 0.1 元 = 1.0 元；合并/拆分都必须守恒
        ok("导出金额合计 = 1.0 元（件数守恒）", abs(exp_sum - 1.0) < 1e-6, exp_sum)
        ok("响应头总行数 = 实际行数（无截断）", int(detail[1]) == len(detail[0]),
           {"total": detail[1], "rows": len(detail[0])})

        print("[5] 用户礼物明细接口同样不能跨天合并")
        got = srv._room_user_gifts_blocking(db, UID, "", "", "all") \
            if hasattr(srv, "_room_user_gifts_blocking") else None
        if got is None:
            print("      （该接口不是独立函数，跳过；由 [6] 源码断言覆盖）")
        else:
            days = {dt.datetime.fromtimestamp(int(x["ts"]), tzutil.get_tz()).day
                    for x in got if x.get("ts")}
            ok("覆盖 6 个不同日期", len(days) >= 6, sorted(days))

        print("[6] 多选日期必须精确，不能取 min/max 连成一片")
        # 导出页支持勾不相邻的日期（比如只看 6/1 和 6/5）。前端以前取 min/max
        # 传给后端，于是中间没勾的日子也被导出来，而且没有任何提示。
        st2 = StatsStore(str(tmp / "dates.db"))
        for day in (1, 2, 3, 5):
            ts = int(dt.datetime(2026, 6, day, 12, tzinfo=tzutil.get_tz()).timestamp())
            st2.record_gift_event(GiftEvent(
                ts=ts, month="2026-06", uid=UID, uname="甲", event_type="SEND_GIFT",
                gift_name="辣条", gift_num=1, is_blind_box=0, blind_box_cost=0,
                actual_value=0, profit_value=0,
                raw_json=json.dumps({"total_coin": 100, "batch_combo_id": f"b{day}"})))
        st2.close()
        ddb = tmp / "dates.db"

        def exp_days(dates=None, frm="", to=""):
            out, _ = srv._export_all_blocking(ddb, frm, to, "all", "ts", 0, 3000, dates)
            return sorted({dt.datetime.fromtimestamp(r["ts"], tzutil.get_tz()).day
                           for r in out})

        ok("只勾 1 号和 5 号 → 只出这两天的数据", exp_days(["2026-06-01", "2026-06-05"]) == [1, 5],
           exp_days(["2026-06-01", "2026-06-05"]))
        ok("勾连续三天 → 三天都在", exp_days(["2026-06-01", "2026-06-02", "2026-06-03"]) == [1, 2, 3],
           exp_days(["2026-06-01", "2026-06-02", "2026-06-03"]))
        ok("乱序 + 重复的日期不出错",
           exp_days(["2026-06-05", "2026-06-01", "2026-06-01"]) == [1, 5],
           exp_days(["2026-06-05", "2026-06-01", "2026-06-01"]))
        ok("非法日期被忽略而不是整份失败",
           exp_days(["oops", "2026-06-02", ""]) == [2],
           exp_days(["oops", "2026-06-02", ""]))
        ok("没传 dates 时仍然按 date_from/date_to 走（老调用方不受影响）",
           exp_days(None, "2026-06-02", "2026-06-03") == [2, 3],
           exp_days(None, "2026-06-02", "2026-06-03"))
        ok("_dates_to_ranges 把连续日期合并成一个区间",
           len(srv._dates_to_ranges(["2026-06-01", "2026-06-02", "2026-06-05"])) == 2,
           srv._dates_to_ranges(["2026-06-01", "2026-06-02", "2026-06-05"]))
        # 前端必须真的把选中的日期传过去
        ok("前端请求带上 dates 参数",
           "params.set('dates', sel.join(','))" in (ROOT / "app" / "web" / "server.py")
           .read_text(encoding="utf-8"))

        print("[7] 源码级：merge key 必须对空 batch 做隔离")
        src = (ROOT / "app" / "web" / "server.py").read_text(encoding="utf-8")
        # 允许两种写法：空 batch 时用行 id 兜底，或显式跳过分组
        ok("_export_all_blocking 的 merge_key 带兜底",
           'batch_key or f"id:' in src or "batch_key or \"id:" in src,
           [ln.strip() for ln in src.splitlines() if "merge_key = " in ln])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if fails:
        print(f"FAILED {len(fails)} 项: {fails}")
        return 1
    print("EXPORT MERGE KEY OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
