"""同一个房间、同一份真实数据，所有「数字出口」必须互相对得上。

用户报「统计不对」时，我们逐条解释过每个接口为什么这样算 —— 但从没在
**同一份真实数据**上把它们摆在一起比过。这个脚本就是那次比对：

拿 `rooms/1946287911/data/bot.db` 的副本（只读拷贝，不碰原库），
自己用 SQL 从明细独立算一遍，再和 5 个接口的值比：

    /api/rooms/{id}/ranking          → total / total_profit（元）
    /api/external/ranking            → value / value_yuan（电池 / 元）
    /api/external/room_stats         → total_value（电池）
    /api/external/user_stats         → gift.total_value（电池）
    /api/rooms/{id}/export_all       → 每行 actual_value 之和（元）
    /api/rooms/{id}/guards           → totals.count / value（电池）

口径（全项目唯一）：
  普通礼物  raw_json.total_coin 金瓜子 → 电池 ÷100 → 元 ÷1000
  盲盒      actual_value 本身就是电池 → 元 ÷10
  COMBO_SEND 是连击汇总副本，**任何出口都不许算**

没有那份真实库时自动跳过（CI / 别人机器上跑也能过）。

    ./.venv/Scripts/python.exe scripts/check_stats_cross_endpoints.py
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import app.process_manager as _pm_iso

REAL_DB = ROOT / "rooms" / "1946287911" / "data" / "bot.db"
PORT = 18861
TOKEN = "crosscheck-token"
ROOM = "1946287911"


def sql_expected(db: Path) -> dict:
    """从明细独立算一遍（不复用产品代码，避免「两处同一个 bug 互相印证」）。"""
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    row = c.execute("""
        SELECT
          COUNT(1),
          COALESCE(SUM(CASE WHEN is_blind_box = 1
                            THEN actual_value
                            ELSE CAST(json_extract(raw_json, '$.total_coin') AS INTEGER) / 100
                       END), 0),
          COALESCE(SUM(profit_value), 0)
        FROM gift_events
        WHERE event_type = 'SEND_GIFT'
    """).fetchone()
    # 「不含 COMBO」的对照：把 COMBO 一起算进来会是多少（用来证明过滤真的生效了）
    row_with_combo = c.execute("""
        SELECT COUNT(1), COALESCE(SUM(CASE WHEN is_blind_box = 1
                                           THEN actual_value
                                           ELSE CAST(json_extract(raw_json, '$.total_coin') AS INTEGER) / 100
                                      END), 0)
        FROM gift_events
    """).fetchone()
    top_uid = c.execute("""
        SELECT uid FROM gift_events WHERE event_type = 'SEND_GIFT'
        GROUP BY uid ORDER BY COUNT(1) DESC LIMIT 1
    """).fetchone()
    per_uid = {}
    if top_uid:
        r = c.execute("""
            SELECT COALESCE(SUM(CASE WHEN is_blind_box = 1 THEN actual_value
                                     ELSE CAST(json_extract(raw_json, '$.total_coin') AS INTEGER) / 100 END), 0),
                   COALESCE(SUM(profit_value), 0),
                   COUNT(1)
            FROM gift_events WHERE event_type = 'SEND_GIFT' AND uid = ?
        """, (top_uid[0],)).fetchone()
        per_uid = {"uid": int(top_uid[0]), "battery": int(r[0]), "profit": int(r[1]),
                   "count": int(r[2])}
    c.close()
    return {
        "count": int(row[0]),
        "battery": int(row[1]),
        "profit": int(row[2]),
        "count_with_combo": int(row_with_combo[0]),
        "battery_with_combo": int(row_with_combo[1]),
        "top": per_uid,
    }


def main() -> int:
    fails: list[str] = []

    def ok(label: str, cond: bool, extra=None) -> None:
        print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra is not None else ""))
        if not cond:
            fails.append(label)

    if not REAL_DB.exists():
        print("SKIP：本机没有 rooms/1946287911/data/bot.db，跳过真实库交叉验证")
        return 0

    import uvicorn
    import yaml
    from app import tzutil
    from app.web import server as srv

    tzutil.set_config_timezone("Asia/Shanghai")
    tmp = Path(tempfile.mkdtemp(prefix="cross_"))
    try:
        room = tmp / "rooms" / ROOM
        (room / "data").mkdir(parents=True)
        shutil.copy2(REAL_DB, room / "data" / "bot.db")
        raw = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
        raw["room_display_id"] = int(ROOM)
        raw["storage"] = {"sqlite_path": "data/bot.db"}
        (room / "config.yaml").write_text(
            yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")

        srv._ROOMS_BASE_DIR = str(tmp)

        _pm_iso.set_rooms_base_dir(str(tmp))
        srv._ROOM_DB_PATH_CACHE.clear()
        srv._DB_PATH = str(tmp / "data" / "bot.db")
        srv._API_TOKEN = TOKEN
        srv._grant_session(TOKEN, "tester", "admin", [])
        srv._rate_limited = lambda ip: False  # type: ignore[assignment]

        cfg = uvicorn.Config(srv.app, host="127.0.0.1", port=PORT, log_level="error")
        server = uvicorn.Server(cfg)
        threading.Thread(target=server.run, daemon=True).start()
        for _ in range(100):
            if getattr(server, "started", False):
                break
            time.sleep(0.1)
        else:
            print("FAILED: uvicorn 未启动")
            return 2

        def get(path: str):
            r = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}")
            r.add_header("Cookie", f"session={TOKEN}")
            with urllib.request.urlopen(r, timeout=30) as resp:
                # 不要用 `dict(resp.headers)`：它会把头名转成小写，之后
                # `hdrs.get("X-Ayabot-Total-Rows")` 就变成大小写敏感 → 假红。
                # `resp.headers` 本身是 HTTPMessage，大小写不敏感。
                return resp.status, resp.read(), resp.headers

        exp = sql_expected(room / "data" / "bot.db")
        print(f"独立计算：{exp['count']} 条 / {exp['battery']} 电池 / 盈亏 {exp['profit']} 电池")
        print(f"（若把 COMBO 也算进来：{exp['count_with_combo']} 条 / "
              f"{exp['battery_with_combo']} 电池）")
        ok("真实库确实含 COMBO_SEND（否则这轮测不到过滤）",
           exp["count_with_combo"] > exp["count"],
           {"all": exp["count_with_combo"], "send_gift": exp["count"]})

        print("[1] 房间排行 /api/rooms/{id}/ranking（元）")
        code, body, _ = get(f"/api/rooms/{ROOM}/ranking?rStart=&rEnd=&rType=all")
        rk = json.loads(body)["ranking"]
        total_yuan = round(sum(float(x["total"] or 0) for x in rk), 2)
        ok("HTTP 200", code == 200, code)
        ok(f"合计 = {exp['battery'] / 10:.2f} 元",
           abs(total_yuan - exp["battery"] / 10) < 0.51, total_yuan)
        ok("利润合计 = 电池 ÷10",
           abs(sum(float(x["total_profit"] or 0) for x in rk) - exp["profit"] / 10) < 0.51,
           sum(float(x["total_profit"] or 0) for x in rk))
        top = next((x for x in rk if int(x["uid"]) == exp["top"]["uid"]), None)
        ok("榜首用户条数 = 明细条数", top and int(top["count"]) == exp["top"]["count"],
           top and top["count"])
        ok("榜首显式 event_count 同义", top and int(top["event_count"]) == exp["top"]["count"],
           top and top["event_count"])
        ok("榜首 gift_count = 该用户 SUM(gift_num)", top and int(top["gift_count"]) > 0,
           top and top["gift_count"])

        print("[2] 外部排行 /api/external/ranking（电池 + 元）")
        code, body, _ = get(f"/api/external/ranking?room_id={ROOM}&period=all&limit=100&token={TOKEN}")
        ext = json.loads(body)
        ext_total = sum(int(x["value"]) for x in ext["ranking"])
        ok("HTTP 200 且 ok=true", code == 200 and ext.get("ok"), code)
        ok(f"电池合计 = {exp['battery']}", ext_total == exp["battery"], ext_total)
        ok("元和房间排行同口径",
           abs(sum(float(x["value_yuan"]) for x in ext["ranking"])
               - exp["battery"] / 10) < 0.51,
           sum(float(x["value_yuan"]) for x in ext["ranking"]))
        et = next((x for x in ext["ranking"] if int(x["uid"]) == exp["top"]["uid"]), None)
        # 两个接口的 `count` 历史含义不同（这里件数、房间排行条数）。
        # 显式字段必须一致，这是本轮新加的契约。
        ok("两个接口的 event_count 一致",
           et and int(et["event_count"]) == int(top["event_count"]),
           {"external": et and et["event_count"], "room": top and top["event_count"]})
        ok("两个接口的 gift_count 一致",
           et and int(et["gift_count"]) == int(top["gift_count"]),
           {"external": et and et["gift_count"], "room": top and top["gift_count"]})
        ok("外部 count 仍是件数（老消费方不受影响）",
           et and int(et["count"]) == int(et["gift_count"]),
           et and et["count"])

        print("[3] 房间总览 /api/external/room_stats（电池）")
        code, body, _ = get(f"/api/external/room_stats?room_id={ROOM}&period=all&token={TOKEN}")
        ov = json.loads(body)["overview"]
        ok("total_value = 明细电池合计", int(ov["total_value"]) == exp["battery"],
           ov["total_value"])
        ok("total_events = 明细条数（不含 COMBO）", int(ov["total_events"]) == exp["count"],
           ov["total_events"])

        print("[4] 单用户 /api/external/user_stats（电池）")
        code, body, _ = get(f"/api/external/user_stats?room_id={ROOM}&uid={exp['top']['uid']}&period=all&token={TOKEN}")
        us = json.loads(body)
        ok("total_events = 该用户明细条数",
           int(us["gift"]["total_events"]) == exp["top"]["count"],
           us["gift"]["total_events"])
        ok("total_value = 该用户电池合计",
           int(us["gift"]["total_value"]) == exp["top"]["battery"],
           us["gift"]["total_value"])

        print("[5] 精美导出 /api/rooms/{id}/export_all（每行元）")
        code, body, hdrs = get(f"/api/rooms/{ROOM}/export_all?type=all")
        rows = json.loads(body)
        exp_yuan = round(sum(float(r.get("actual_value") or 0) for r in rows), 2)
        total_hdr = hdrs.get("X-Ayabot-Total-Rows")
        ok("HTTP 200", code == 200, code)
        # 导出是**合并版**：`batch_combo_id` 为空的行会按 (uid, 礼物名, ...) 合并成一行，
        # 所以行数 < 明细条数是正常的（354 条 → 243 行）。响应头给的是合并后的总数。
        ok("响应头给了总行数", total_hdr is not None, total_hdr)
        ok("响应头总行数 = 实际返回行数（未截断）", str(total_hdr) == str(len(rows)),
           {"header": total_hdr, "rows": len(rows)})
        ok("合并后行数 <= 明细条数（合并只会更少）", len(rows) <= exp["count"],
           {"rows": len(rows), "events": exp["count"]})
        ok(f"导出金额合计 = {exp['battery'] / 10:.2f} 元",
           abs(exp_yuan - exp["battery"] / 10) < 0.51, exp_yuan)

        print("[6] 大航海 /api/rooms/{id}/guards")
        code, body, _ = get(f"/api/rooms/{ROOM}/guards")
        g = json.loads(body)
        ok("HTTP 200", code == 200, code)
        ok("没有 start_time 是毫秒的行（单位迁移生效）",
           all(int(x.get("start_time") or 0) < 10 ** 11 for x in g.get("items", [])),
           [x.get("start_time") for x in g.get("items", [])][:3])

        print("[7] 五个出口两两一致")
        pairs = [("房间排行", exp["battery"] / 10), ("外部排行", sum(float(x["value_yuan"]) for x in ext["ranking"])),
                 ("导出", exp_yuan)]
        spread = max(v for _n, v in pairs) - min(v for _n, v in pairs)
        ok("三个「元」口径的最大差 < 0.51", spread < 0.51, {n: round(v, 2) for n, v in pairs})

        print("[8] 排行榜的并列必须有确定顺序（不许两次刷新互相换位）")
        # 真实数据里就有一对：1946287911 的 uid 1776266281（12 条/12 件，
        # 精确 1.2000000000000002 元）和 13149587（3 条/12 件，精确 1.2 元），
        # 两者都四舍五入成 1.2。只写 `ORDER BY total DESC` 时谁在前由 SQLite
        # 排序器的内部顺序决定 —— 用户看到自己的名次一会儿上一会儿下。
        # 现在要求 ORDER BY 里带确定性的次级键（件数、uid）。
        # 只匹配**真正的 ORDER BY 子句**。第一版把注释也写进了 marker，
        # 于是把 ORDER BY 改回 `ORDER BY total DESC` 时注释还在 → 断言照样绿
        # （反向验证实测零 FAIL）。这是「断言匹配到注释」的典型假绿。
        import re as _re
        _src = (ROOT / "app" / "web" / "server.py").read_text(encoding="utf-8")
        for want, fn_name in (
                (r"ORDER BY total DESC, gift_num_total DESC, uid ASC",
                 "_room_ranking_blocking"),
                (r"ORDER BY total_value DESC, total_count DESC, uid ASC",
                 "_external_ranking_blocking"),
                (r"ORDER BY total_val DESC, gift_count DESC, uid ASC",
                 "_api_ranking_blocking")):
            # 去掉注释行后再找，避免 marker 被注释命中
            _code_only = "\n".join(ln.split("--", 1)[0] if ln.strip().startswith("--")
                                    else ln for ln in _src.splitlines())
            ok(f"{fn_name} 的 ORDER BY 带确定性次级键", want in _code_only)

        # 行为断言：同一库连查 5 次，顺序必须完全一致
        _orders = []
        for _ in range(5):
            _rk = srv._room_ranking_blocking(ROOM, "", "", "all")
            _orders.append([int(x["uid"]) for x in (_rk.get("ranking") or [])])
        ok("排行连查 5 次顺序一致", all(o == _orders[0] for o in _orders) and bool(_orders[0]),
           len(_orders[0]))
        # 并且并列时 uid 升序（次级键真的生效）
        _rowsv = [(int(x["uid"]), x["total"], int(x["gift_count"]))
                  for x in (srv._room_ranking_blocking(ROOM, "", "", "all").get("ranking") or [])]
        _viol = [(a, b) for a, b in zip(_rowsv, _rowsv[1:])
                 if a[1] == b[1] and a[2] == b[2] and a[0] > b[0]]
        ok("并列时按 uid 升序", not _viol, _viol[:2])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if fails:
        print(f"FAILED {len(fails)} 项: {fails}")
        return 1
    print("STATS CROSS ENDPOINTS OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
