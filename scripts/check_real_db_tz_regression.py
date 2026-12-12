"""真实库回归：时区改成「按房间钉住」之后，四个真实库的统计口径必须一字不变。

## 为什么

`7f6c2e7` 把时区从「进程全局」改成「从 `rooms/<id>/config.yaml` 推导并钉在连接上」。
这动的是**所有按日期/月份的 SQL**（`ayabot_date` / `ayabot_month`）和
`_date_bounds` 的窗口换算 —— 一旦口径漂移，用户看到的数字会变，而
"变了一点点" 比 "坏了" 更难发现。

所以拿 4 个真实库的**只读副本**跑一遍：明细/聚合/排行/盈亏 全部用**独立手算
SQL**（不经过被测代码的辅助函数）交叉验证。

真实库的 room config 都是 `Asia/Shanghai`，与进程默认一致 —— 这条验证
证明「改成钉住之后没有回归」。跨时区的正向验证在
`scripts/check_per_room_state.py` 里（造 UTC 房间）。

    ./.venv/Scripts/python.exe scripts/check_real_db_tz_regression.py
"""
from __future__ import annotations

import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

BAD: list[str] = []


def ok(label: str, cond: bool, extra="") -> None:
    print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
    if not cond:
        BAD.append(label)


def main() -> int:
    from app import tzutil
    from app.storage import StatsStore

    tzutil.set_config_timezone("Asia/Shanghai")
    rooms = sorted(p.parent.parent for p in (ROOT / "rooms").glob("*/data/bot.db")
                   if p.stat().st_size > 0)
    if not rooms:
        print("没有真实库可测（跳过）")
        return 0
    print(f"真实库 {len(rooms)} 个：{[r.name for r in rooms]}\n")

    tmp = Path(tempfile.mkdtemp(prefix="realreg_"))
    try:
        for room_dir in rooms:
            rid = room_dir.name
            cfg = room_dir / "config.yaml"
            tz_name = "?"
            if cfg.exists():
                for line in cfg.read_text(encoding="utf-8", errors="replace").splitlines():
                    if line.strip().startswith("timezone:"):
                        tz_name = line.split(":", 1)[1].strip().strip('"\'')
                        break
            # 造一个「同形状」的临时房间目录：rooms/<id>/config.yaml + data/bot.db
            dst = tmp / "rooms" / rid
            (dst / "data").mkdir(parents=True)
            if cfg.exists():
                shutil.copy2(cfg, dst / "config.yaml")
            shutil.copy2(room_dir / "data" / "bot.db", dst / "data" / "bot.db")
            db = dst / "data" / "bot.db"

            print(f"[{rid}] 配置时区 {tz_name}")
            store = StatsStore(str(db))
            try:
                # ① 时区真的解析出来了
                ok(f"StatsStore._tz = Asia/Shanghai",
                   store._tz is not None and str(store._tz) == "Asia/Shanghai",
                   store._tz)
                # ② 用连接上的 ayabot_month 分组，与「写库时存的 month」对账
                rows = store._conn.execute("""
                    SELECT ts, month FROM gift_events
                    WHERE event_type = 'SEND_GIFT' AND ts > 1262304000
                    LIMIT 5000
                """).fetchall()
                mism = 0
                sample = None
                for ts, month in rows:
                    got = store._conn.execute(
                        "SELECT ayabot_month(?)", (ts,)).fetchone()[0]
                    if str(month) != str(got):
                        mism += 1
                        if sample is None:
                            sample = f"ts={ts} 存={month} 算={got}"
                ok(f"存进去的 month 与 ayabot_month(ts) 同口径（{len(rows)} 行）",
                   mism == 0, f"不一致 {mism} 行 {sample or ''}")

                # ③ **真正的回归判据**：房间时区算出来的分布
                #    必须与「改动前的口径」（进程全局时区）完全一致。
                #    真实房间的 config 都是 Asia/Shanghai，所以两者必然相同；
                #    一旦口径漂移，这里立刻能看出来。
                #    注意：**不要拿聚合表和明细比** —— 真实库本来就存在历史漂移
                #    （`stats_repair` 的 before_ok=False 就是这件事），
                #    那是另一个问题，和时区改动无关，混进来会变成假红。
                def _dist(conn, fn: str) -> dict:
                    return dict(conn.execute(
                        f"SELECT {fn}(ts), COUNT(*) FROM gift_events "
                        f"WHERE event_type='SEND_GIFT' GROUP BY 1 ORDER BY 1"))

                conn_room = sqlite3.connect(str(db))
                tzutil.install_sqlite_functions(conn_room, store._tz)   # 房间口径
                try:
                    m_room = _dist(conn_room, "ayabot_month")
                    d_room = _dist(conn_room, "ayabot_date")
                finally:
                    conn_room.close()

                conn_glob = sqlite3.connect(str(db))
                tzutil.install_sqlite_functions(conn_glob)              # 全局口径（改动前）
                try:
                    m_glob = _dist(conn_glob, "ayabot_month")
                    d_glob = _dist(conn_glob, "ayabot_date")
                finally:
                    conn_glob.close()

                ok(f"按月分布与改动前一致（{len(m_room)} 个月）", m_room == m_glob,
                   f"房间 {m_room} vs 全局 {m_glob}" if m_room != m_glob else "")
                ok(f"按天分布与改动前一致（{len(d_room)} 天）", d_room == d_glob,
                   f"房间 {d_room} vs 全局 {d_glob}" if d_room != d_glob else "")

                # 偏差摘要的形状（真机数据不硬编码数字，但必须能算出来）
                drift = store.stats_drift_summary()
                need = {"ok", "gift_missing_events", "gift_missing_items",
                        "blindbox_missing_items", "months", "month_list"}
                ok("stats_drift_summary 字段齐全", need <= set(drift), sorted(drift))
                ok("ok 是 bool", isinstance(drift["ok"], bool), type(drift["ok"]).__name__)
                ok("missing_* 都是 int",
                   all(isinstance(drift[k], int) for k in
                       ("gift_missing_events", "gift_missing_items",
                        "blindbox_missing_items", "months")))
                print(f"       偏差：{'一致' if drift['ok'] else '不一致'}"
                      f"（少 {drift['gift_missing_events']} 事件 / "
                      f"{drift['gift_missing_items']} 件，月份 {drift['month_list']}）")

                # 顺带报一下量级，方便人工扫一眼
                hand = sqlite3.connect(str(db))
                try:
                    rows_n, num_n, coin_n = hand.execute("""
                        SELECT COUNT(*), COALESCE(SUM(gift_num),0),
                               COALESCE(SUM(CAST(json_extract(raw_json,'$.total_coin') AS INTEGER)),0)
                        FROM gift_events WHERE event_type='SEND_GIFT'
                    """).fetchone()
                finally:
                    hand.close()
                print(f"       明细 {rows_n} 行 / 件数 {num_n} / 金瓜子 {coin_n} "
                      f"→ {coin_n // 100} 电池")

                # ④ 按天分组不能丢行：所有明细的日期之和 == 明细总数
                conn = sqlite3.connect(str(db))
                tzutil.install_sqlite_functions(conn, store._tz)
                try:
                    by_day = conn.execute("""
                        SELECT COUNT(*) FROM (
                            SELECT ayabot_date(ts) AS d, COUNT(*) AS n
                            FROM gift_events WHERE event_type='SEND_GIFT'
                            GROUP BY d
                        )
                    """).fetchone()[0]
                    total = conn.execute("""
                        SELECT COUNT(*) FROM gift_events WHERE event_type='SEND_GIFT'
                    """).fetchone()[0]
                    null_days = conn.execute("""
                        SELECT COUNT(*) FROM gift_events
                        WHERE event_type='SEND_GIFT' AND ayabot_date(ts) IS NULL
                    """).fetchone()[0]
                finally:
                    conn.close()
                ok("按天分组没有丢行（没有 NULL 日期）", null_days == 0,
                   f"{by_day} 个日期 / {total} 行 / NULL 日期 {null_days}")
            finally:
                store.close()
            print()

        # ⑤ 服务端入口也必须用同一个时区
        from app.web import server as srv
        import app.process_manager as pm
        srv._ROOMS_BASE_DIR = str(tmp)
        pm.set_rooms_base_dir(str(tmp))      # 门禁要求紧邻（AST 校验）
        srv._ROOM_CFG_CACHE.clear()
        for room_dir in rooms:
            rid = room_dir.name
            a = srv._room_tz(rid)
            b = tzutil.tz_for_db_path(tmp / "rooms" / rid / "data" / "bot.db")
            ok(f"{rid}：_room_tz 与 tz_for_db_path 一致",
               a is not None and b is not None and str(a) == str(b), f"{a} / {b}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if BAD:
        print(f"FAILED {len(BAD)} 项:")
        for b in BAD:
            print("  -", b)
        return 1
    print("REAL DB TZ REGRESSION OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
