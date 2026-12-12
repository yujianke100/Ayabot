"""单进程多房间：任何「按房间」的状态都不能放在模块全局里（时区 / 唤醒词）。

## 为什么

冻结 exe（Windows 用户的默认形态）里，**所有房间机器人都是同一个进程里的 Task**。
而时区原本是模块级全局：

    app/tzutil.py  _TZ   ← set_config_timezone() 每次房间启动都写
    app/bot.py     _TZ   ← set_bot_timezone()    同上

后启动的房间覆盖先启动的。于是：

    房间 A（Asia/Shanghai）写入 2026-12-01 02:00 +08 的礼物 → month='2026-12'
    房间 B（UTC）随后启动 → 全局变 UTC
    按 ayabot_month(ts) 分组 → '2026-11'
    查 2026-12 的明细 → 命中 **0 条**

用户看到的就是「这个月统计全是 0」，而且只在跨月那几个小时的数据上丢，
最难查的一种形态。

## 这个脚本验什么

用**真实房间目录形状**（`rooms/<id>/config.yaml` + `rooms/<id>/data/bot.db`），
不连任何直播间，只验「时区有没有钉在房间/连接上」：

1. `tz_for_db_path()` 能从房间配置推出时区；非房间路径返回 None（不许报错）
2. `StatsStore` 记住 `self._tz`，且 `install_sqlite_functions` 用的是它
3. 写入后再把全局切成 UTC（模拟另一个房间启动），`_connect()` 的
   `ayabot_month` / `ayabot_date` 必须仍按房间时区
4. `_day_bounds(date, tz)` / `_parse_dates_param(dates, tz)` 的窗口按房间时区
5. `LiveRobot` 有实例方法 `self._now()` 和 `self._tz`，时段判断收 `current_hour`
6. 全局时区被切走之后，**房间 A 自己的库**查询结果不变

    ./.venv/Scripts/python.exe scripts/check_per_room_state.py
"""
from __future__ import annotations

import ast
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

fails: list[str] = []

#: 2026-12-01 02:00 +08:00 == 2026-11-30 18:00 UTC
#: Shanghai 口径是 2026-12 / 2026-12-01；UTC 口径是 2026-11 / 2026-11-30。
TS_EDGE = 1796061600
MONTH_SH = "2026-12"
MONTH_UTC = "2026-11"
DAY_SH = "2026-12-01"
DAY_UTC = "2026-11-30"

ROOM_CFG = """\
room_display_id: "{room}"
anchor_uid: 1946287911
bot_name: 测试
credential:
  sessdata: ""
runtime:
  timezone: {tz}
storage:
  sqlite_path: data/bot.db
"""


def ok(label: str, cond: bool, extra="") -> None:
    print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
    if not cond:
        fails.append(label)


def main() -> int:
    from app import tzutil
    from app.storage import GiftEvent, StatsStore
    from app.web import server as srv
    import app.process_manager as pm

    tmp = Path(tempfile.mkdtemp(prefix="rooomtz_"))
    room = "1946287911"
    room_dir = tmp / "rooms" / room
    (room_dir / "data").mkdir(parents=True)
    (room_dir / "config.yaml").write_text(
        ROOM_CFG.format(room=room, tz="Asia/Shanghai"), encoding="utf-8")
    db = room_dir / "data" / "bot.db"

    print("[1] tz_for_db_path：从房间配置推出时区，非房间路径不许报错")
    tz = tzutil.tz_for_db_path(db)
    ok("房间库解析出时区", tz is not None, tz)
    from datetime import datetime
    ok("解析出来的就是 Asia/Shanghai",
       tz is not None and datetime.fromtimestamp(TS_EDGE, tz).strftime("%Y-%m") == MONTH_SH,
       datetime.fromtimestamp(TS_EDGE, tz).strftime("%Y-%m-%d %H:%M") if tz else None)
    ok("非房间路径返回 None（旧版全局库走这条，不能抛）",
       tzutil.tz_for_db_path(tmp / "loose" / "bot.db") is None)
    ok("裸目录不抛异常", tzutil.tz_for_db_path(tmp) is None)

    print("[2] StatsStore 记住自己的时区，SQL 函数钉在连接上")
    tzutil.set_config_timezone("Asia/Shanghai")
    store = StatsStore(str(db))
    try:
        ok("StatsStore 有 _tz", getattr(store, "_tz", None) is not None, store._tz)
        store.record_gift_event(GiftEvent(
            ts=TS_EDGE, month=MONTH_SH, uid=123, uname="甲",
            event_type="SEND_GIFT", gift_name="辣条", gift_num=1,
            is_blind_box=0, blind_box_cost=0, actual_value=0, profit_value=0,
            raw_json='{"total_coin":100,"num":1}'))
    finally:
        store.close()

    print("[3] 把全局切成 UTC（模拟另一个房间启动），房间库的查询必须不变")
    tzutil.set_config_timezone("UTC")
    conn = srv._connect(db)
    try:
        m_sh = conn.execute("SELECT COUNT(*) FROM gift_events WHERE ayabot_month(ts) = ?",
                            (MONTH_SH,)).fetchone()[0]
        m_utc = conn.execute("SELECT COUNT(*) FROM gift_events WHERE ayabot_month(ts) = ?",
                             (MONTH_UTC,)).fetchone()[0]
        d_sh = conn.execute("SELECT COUNT(*) FROM gift_events WHERE ayabot_date(ts) = ?",
                            (DAY_SH,)).fetchone()[0]
        d_utc = conn.execute("SELECT COUNT(*) FROM gift_events WHERE ayabot_date(ts) = ?",
                             (DAY_UTC,)).fetchone()[0]
    finally:
        conn.close()
    ok(f"按月查 {MONTH_SH} 命中 1（房间时区）", m_sh == 1, m_sh)
    ok(f"按月查 {MONTH_UTC} 命中 0（没被全局带偏）", m_utc == 0, m_utc)
    ok(f"按天查 {DAY_SH} 命中 1", d_sh == 1, d_sh)
    ok(f"按天查 {DAY_UTC} 命中 0", d_utc == 0, d_utc)

    print("[4] 服务端日期窗口按房间时区（_room_tz + _day_bounds + _parse_dates_param）")
    srv._ROOMS_BASE_DIR = str(tmp)
    pm.set_rooms_base_dir(str(tmp))
    srv._ROOM_CFG_CACHE.clear()
    room_tz = srv._room_tz(room)
    ok("_room_tz 解析出房间时区", room_tz is not None, room_tz)
    lo, hi = srv._day_bounds(DAY_SH, DAY_SH, room_tz)
    ok("_day_bounds 窗口包含边界 ts", lo is not None and hi is not None and lo <= TS_EDGE <= hi,
       f"{lo}..{hi}")
    ranges = srv._parse_dates_param(DAY_SH, room_tz)
    ok("_parse_dates_param 走房间时区",
       bool(ranges) and any(a <= TS_EDGE <= b for a, b in ranges), ranges)
    # 不传 tz 时退化到全局（此时是 UTC）→ 窗口不包含那个 ts，证明 tz 参数真的在起作用
    lo_g, hi_g = srv._day_bounds(DAY_SH, DAY_SH, None)
    ok("不传房间时区时窗口不含该 ts（证明 tz 参数真的生效）",
       lo_g is not None and hi_g is not None and not (lo_g <= TS_EDGE <= hi_g),
       f"{lo_g}..{hi_g}")

    print("[5] LiveRobot：实例持有自己的时区，时段判断收 current_hour")
    bot_src = (ROOT / "app" / "bot.py").read_text(encoding="utf-8")
    tree = ast.parse(bot_src)
    cls = next((n for n in ast.walk(tree)
                if isinstance(n, ast.ClassDef) and n.name == "LiveRobot"), None)
    ok("找到 LiveRobot", cls is not None)
    if cls is not None:
        methods = {n.name for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        ok("LiveRobot 有实例方法 _now", "_now" in methods, sorted(methods & {"_now", "_tz"}))
        # **不能只数「有 self._tz 赋值」**：把其中一处改成 `self._tz = None` 之后
        # 赋值次数不变，断言照样绿（反向验证 L5 实测假绿）。要验「右值是不是真的
        # 从配置解析出来的」—— 写成 `self._tz = _parse_tz(...)` 才算数。
        assigns_tz = [n for n in ast.walk(cls)
                      if isinstance(n, ast.Attribute) and n.attr == "_tz"
                      and isinstance(n.ctx, ast.Store)]
        real = [n for n in ast.walk(cls)
                if isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Attribute) and t.attr == "_tz" for t in n.targets)
                and isinstance(n.value, ast.Call)
                and isinstance(n.value.func, ast.Name) and n.value.func.id == "_parse_tz"]
        ok("LiveRobot 的 self._tz 是从配置解析的（_parse_tz(...)，不是 None）",
           len(real) >= 2, f"赋值 {len(assigns_tz)} 处 / 真解析 {len(real)} 处")

        # 实例方法 _now 必须**读** self._tz，否则它和模块级 _now() 没区别
        now_fn = next((n for n in cls.body
                       if isinstance(n, ast.FunctionDef) and n.name == "_now"), None)
        # 读法有两种：`self._tz` 直接取，或 `getattr(self, "_tz", None)`
        # （后者是为了兼容老对象上没有这个属性）。用 `ast.unparse` 取**可执行代码**
        # 再判，注释不会参与 —— 直接搜源码子串会被注释命中。
        now_src = ast.unparse(now_fn) if now_fn else ""
        # 注意 `ast.unparse` 会把字符串字面量统一成**单引号**（`getattr(self, '_tz')`），
        # 所以两种引号都要认 —— 只写双引号会让这条断言恒红（假红）。
        reads_tz = ("self._tz" in now_src
                    or "getattr(self, '_tz'" in now_src
                    or 'getattr(self, "_tz"' in now_src)
        ok("_now() 真的读 self._tz", reads_tz, now_src[:90])

    sig = None
    for n in ast.walk(tree):
        if isinstance(n, ast.FunctionDef) and n.name == "_is_in_time_slot":
            sig = [a.arg for a in n.args.args]
    ok("_is_in_time_slot 收 current_hour（不许函数内部读全局）",
       sig is not None and "current_hour" in sig, sig)

    kw = None
    for n in ast.walk(tree):
        if isinstance(n, ast.FunctionDef) and n.name == "_match_keyword_rule":
            kw = [a.arg for a in n.args.args]
    ok("_match_keyword_rule 收 current_hour", kw is not None and "current_hour" in kw, kw)

    # 实例内调用点必须用 self._now()，不能再散落模块级 _now()
    calls = [n for n in ast.walk(cls) if isinstance(n, ast.Call)] if cls else []
    self_now = sum(1 for c in calls
                   if isinstance(c.func, ast.Attribute) and c.func.attr == "_now")
    ok("实例内至少 5 处用 self._now()", self_now >= 5, self_now)

    print("[6] 唤醒词也必须是按房间的（同一类：模块全局被后启动的房间覆盖）")
    # `_CURRENT_WAKE_WORD` 是进程全局，`#唤醒词` / `#<唤醒词>` 命令都读它。
    # 两个房间配了不同唤醒词时，后启动的会把前面的覆盖掉 → 房间 A 配的
    # `#小A` 不认，反而把 `#小B` 当成自己的 AI 聊天指令（静默串房间）。
    wake_sig = None
    for n in ast.walk(tree):
        if isinstance(n, ast.FunctionDef) and n.name == "_match_hash_command":
            wake_sig = [a.arg for a in n.args.args]
    ok("_match_hash_command 收 wake_word", wake_sig is not None and "wake_word" in wake_sig, wake_sig)
    pc_sig = None
    for n in ast.walk(tree):
        if isinstance(n, ast.FunctionDef) and n.name == "_parse_command":
            pc_sig = [a.arg for a in n.args.args]
    ok("_parse_command 收 wake_word", pc_sig is not None and "wake_word" in pc_sig, pc_sig)
    if cls is not None:
        wmethods = {n.name for n in cls.body
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        ok("LiveRobot 有实例方法 _wake", "_wake" in wmethods)
        # **实例体内不许再直接读模块全局**：`_wake()` 自己的兜底除外。
        bare = []
        for n in ast.walk(cls):
            if not isinstance(n, ast.Name) or n.id != "_CURRENT_WAKE_WORD":
                continue
            # 找到它所在的最内层函数：`_wake` 里的兜底是允许的
            allowed = False
            for f in ast.walk(cls):
                if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) and f.name == "_wake":
                    if any(x is n for x in ast.walk(f)):
                        allowed = True
                        break
            if not allowed:
                bare.append(getattr(n, "lineno", "?"))
        ok("LiveRobot 体内不直接读 _CURRENT_WAKE_WORD（只走 self._wake()）",
           not bare, bare[:5])
    ok("解析命令时把唤醒词传进去",
       "wake_word=self._wake()" in bot_src)

    print("[7] 两个房间同时活着（exe 真实形态）：交叉写入各按各的月份")
    # 上面各节都是「一个房间 + 全局被改掉」。exe 里真实发生的是**两个 LiveRobot
    # 同时活着**、交叉写各自的库；这一节用两个真实 StatsStore 模拟。
    tmp2 = Path(tempfile.mkdtemp(prefix="tworoom_"))
    pair = {}
    try:
        for rid, tzname in (("1000000001", "Asia/Shanghai"), ("1000000002", "UTC")):
            d = tmp2 / "rooms" / rid
            (d / "data").mkdir(parents=True)
            (d / "config.yaml").write_text(
                ROOM_CFG.format(room=rid, tz=tzname), encoding="utf-8")
            pair[rid] = {"tz": tzname, "db": d / "data" / "bot.db"}

        stores2 = {rid: StatsStore(str(info["db"])) for rid, info in pair.items()}
        try:
            for rid, info in pair.items():
                tzp = stores2[rid]._tz
                ok(f"房间 {rid}（{info['tz']}）解析到 {tzp}",
                   tzp is not None and str(tzp) == info["tz"], tzp)

            seq = 0
            for _ in range(10):                      # 交替写，两个 Bot 同时收到事件
                for rid in pair:
                    seq += 1
                    st = stores2[rid]
                    mon = datetime.fromtimestamp(TS_EDGE, st._tz).strftime("%Y-%m")
                    st.record_gift_event(GiftEvent(
                        ts=TS_EDGE, month=mon, uid=900000 + seq, uname=f"u{seq}",
                        event_type="SEND_GIFT", gift_name="辣条", gift_num=2,
                        is_blind_box=0, blind_box_cost=0, actual_value=0,
                        profit_value=0, raw_json='{"total_coin":200,"num":2}'))

            for rid, info in pair.items():
                tzp = stores2[rid]._tz
                mine = datetime.fromtimestamp(TS_EDGE, tzp).strftime("%Y-%m")
                other = MONTH_UTC if mine == MONTH_SH else MONTH_SH
                c2 = srv._connect(info["db"])
                try:
                    hit = c2.execute(
                        "SELECT COUNT(*) FROM gift_events WHERE ayabot_month(ts) = ?",
                        (mine,)).fetchone()[0]
                    miss = c2.execute(
                        "SELECT COUNT(*) FROM gift_events WHERE ayabot_month(ts) = ?",
                        (other,)).fetchone()[0]
                    # 10 条事件 10 个 uid → 聚合表按 (month, uid) 一行 = 10 行
                    agg = c2.execute(
                        "SELECT COUNT(*) FROM monthly_gift_stats WHERE month = ?",
                        (mine,)).fetchone()[0]
                    # **没有 GROUP BY 的 COUNT(*) 永远返回一行**（没匹配到就是
                    # (None, 0)），所以判据是计数为 0，不是「结果为空」。
                    stray = c2.execute("""
                        SELECT COUNT(*) FROM monthly_gift_stats m
                        WHERE m.month NOT IN
                              (SELECT DISTINCT ayabot_month(ts) FROM gift_events)
                    """).fetchone()[0]
                finally:
                    c2.close()
                ok(f"房间 {rid}：明细按 {mine} 命中 10 条", hit == 10, hit)
                ok(f"房间 {rid}：按 {other} 命中 0 条", miss == 0, miss)
                ok(f"房间 {rid}：聚合表 month={mine} 有 10 行", agg == 10, agg)
                ok(f"房间 {rid}：没有落错月份的聚合行", stray == 0, stray)
        finally:
            for st in stores2.values():
                try:
                    st.close()
                except Exception:  # noqa: BLE001
                    pass
    finally:
        shutil.rmtree(tmp2, ignore_errors=True)

    print("[8] 恢复全局时区（不许把进程留在一个奇怪的状态）")
    tzutil.set_config_timezone("Asia/Shanghai")
    ok("全局时区已复原",
       datetime.fromtimestamp(TS_EDGE, tzutil.get_tz()).strftime("%Y-%m") == MONTH_SH)

    shutil.rmtree(tmp, ignore_errors=True)
    print()
    if fails:
        print(f"FAILED {len(fails)} 项:")
        for f in fails:
            print("  -", f)
        return 1
    print("PER-ROOM STATE OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
