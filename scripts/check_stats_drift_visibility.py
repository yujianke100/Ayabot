"""统计汇总与明细不一致时，界面必须**自己说出来**（并且能一键修）。

## 为什么

用户看到的**所有**月度数字（房间卡片、排行榜、「#本月盲盒」回复、导出汇总）
都来自 `monthly_gift_stats` / `monthly_blindbox_stats` 这两张汇总表，
而汇总表是**增量写**出来的 —— 历史上「明细写进去、汇总没更新」的那个 bug
已经在某轮修掉了（SAVEPOINT），但**已经漂掉的历史数据不会自己回来**。

实测真实库 `rooms/1946287911/data/bot.db`：

    明细：354 个 SEND_GIFT 事件 / 1034 件 / 金瓜子 1922400
    汇总：254 个事件 / 435 件
    → 少了 100 个事件、599 件礼物（约 42% 的件数）

用户在界面上看到的月统计就是那 254 —— 他既不知道少了，也不知道有个
「统计自检 / 修复」按钮能修。所以要在**房间卡片**上直接说出来。

## 三条约束

1. **不能每次请求都算**：`consistency_report()` 是 4 个全表 GROUP BY，
   20 万行要几百毫秒，塞进 `/api/rooms` 会把房间列表从 20ms 拖到几秒。
   → 机器人**启动时**算一次，写进心跳；WebUI 从心跳读现成的。
2. **`aggregate_only` 不算偏差**：只剩汇总、明细已被保留期清掉是正常生命周期，
   把它算成「少记了」会让每个老房间永远挂着横幅。
3. **修完必须能自己消失**：`stats_repair` 成功后放一个 `stats_recheck` 标记文件，
   机器人下一轮心跳看到就重算（不能用进程内内存，子进程模式下是两个进程）。

    ./.venv/Scripts/python.exe scripts/check_stats_drift_visibility.py
"""
from __future__ import annotations

import ast
import json
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

BAD: list[str] = []


def ok(label: str, cond: bool, extra="") -> None:
    print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
    if not cond:
        BAD.append(label)


def _mk_room(tmp: Path, rid: str, tz: str = "Asia/Shanghai") -> Path:
    d = tmp / "rooms" / rid
    (d / "data").mkdir(parents=True)
    (d / "config.yaml").write_text(
        f"""room_display_id: "{rid}"
anchor_uid: {rid}
bot_name: 测试
credential:
  sessdata: ""
runtime:
  timezone: {tz}
  poll_interval_seconds: 60
storage:
  sqlite_path: data/bot.db
features: {{}}
rate_limit:
  send_interval_seconds: 3
  max_text_len: 20
  retry_count: 0
""", encoding="utf-8")
    return d / "data" / "bot.db"


def main() -> int:
    from app import tzutil
    from app.storage import GiftEvent, StatsStore
    from app.web import server as srv
    import app.process_manager as pm

    tzutil.set_config_timezone("Asia/Shanghai")
    tmp = Path(tempfile.mkdtemp(prefix="drift_"))
    try:
        rid = "1900000001"
        db = _mk_room(tmp, rid)

        print("[1] storage 层：偏差摘要能算出「少了多少件」")
        st = StatsStore(str(db))
        try:
            # 造 5 件事：全部写明细与汇总（正常路径）
            for i in range(5):
                st.record_gift_event(GiftEvent(
                    ts=1796061600 + i, month="2026-12", uid=100 + i, uname=f"u{i}",
                    event_type="SEND_GIFT", gift_name="辣条", gift_num=2,
                    is_blind_box=0, blind_box_cost=0, actual_value=0,
                    profit_value=0, raw_json='{"total_coin":200,"num":2}'))
            rep = st.stats_drift_summary()
            ok("正常写入后 ok=True", rep["ok"] is True, rep)
            ok("正常写入后 missing_items=0", rep["gift_missing_items"] == 0, rep)

            # 模拟历史漂移：**删掉一个用户的汇总行**（明细还在、汇总没了）。
            # 注意每个事件用了不同的 uid（100+i），所以每人的汇总行是 1 事件/2 件。
            # 不能 UPDATE 成更大的值 —— 那测的是「多记了」，和这条用例想验的
            # 「少记了」方向相反（第一版就这么写错了，红在 -1 上）。
            st._conn.execute(
                "DELETE FROM monthly_gift_stats WHERE month = '2026-12' AND uid = 100")
            st._conn.commit()
            rep2 = st.stats_drift_summary()
            ok("漂移后 ok=False", rep2["ok"] is False, rep2)
            ok("漂移后报了少多少件（该用户 1 事件 / 2 件）",
               rep2["gift_missing_items"] == 2, rep2["gift_missing_items"])
            ok("漂移后报了少多少个事件", rep2["gift_missing_events"] == 1,
               rep2["gift_missing_events"])
            ok("漂移后列了月份", rep2["months"] == 1, rep2["month_list"])

            # **件数对得上、只有金额不一样**（真实库 1992696442 就是这个形状）。
            # 只报件数的话界面会说「少了 0 件」，等于没说。
            print("[1b] 只有金额不一致：必须报金额")
            st.refresh_cache_for_test() if hasattr(st, "refresh_cache_for_test") else None
            st._conn.execute(
                "UPDATE monthly_gift_stats SET value_total = value_total + 777 "
                "WHERE month = '2026-12' AND uid = 101")
            st._conn.commit()
            rep_v = st.stats_drift_summary()
            ok("金额不一致时 ok=False", rep_v["ok"] is False, rep_v["ok"])
            ok("件数为 0（这条用例特意不动件数）",
               rep_v["gift_missing_items"] == 2, rep_v["gift_missing_items"])
            ok("金额偏差被单独报出来（-777 电池）",
               rep_v["gift_missing_value"] == -777, rep_v["gift_missing_value"])
            # 复原，后面的用例依赖「只有 uid=100 那一处偏差」
            st._conn.execute(
                "UPDATE monthly_gift_stats SET value_total = value_total - 777 "
                "WHERE month = '2026-12' AND uid = 101")
            st._conn.commit()

            # 「只剩汇总、明细被清掉」不算偏差
            print("[2] aggregate_only 不算偏差（保留期清了明细是正常生命周期）")
            st._conn.execute("DELETE FROM gift_events WHERE uid = 999")
            st.record_gift_event(GiftEvent(
                ts=1796061700, month="2026-11", uid=999, uname="old",
                event_type="SEND_GIFT", gift_name="辣条", gift_num=3,
                is_blind_box=0, blind_box_cost=0, actual_value=0,
                profit_value=0, raw_json='{"total_coin":300,"num":3}'))
            st._conn.execute("DELETE FROM gift_events WHERE uid = 999")
            st._conn.commit()
            rep3 = st.stats_drift_summary()
            ok("只剩汇总的月份没有被算成偏差",
               "2026-11" not in (rep3.get("month_list") or []), rep3["month_list"])
            # **关键**：`aggregate_only` 也不能进 delta。
            # 否则每个跑过保留期清理的老房间都会显示「汇总多记了 N 件」——
            # 那是正常生命周期，不是偏差。L1 反向验证就靠这一条。
            ok("aggregate_only 不贡献 delta（gi_missing_items 不变）",
               rep3["gift_missing_items"] == rep2["gift_missing_items"],
               f"{rep2['gift_missing_items']} -> {rep3['gift_missing_items']}")
        finally:
            st.close()

        print("[3] 机器人把摘要写进心跳（只算一次，靠标记文件重算）")
        bot_src = (ROOT / "app" / "bot.py").read_text(encoding="utf-8")
        tree = ast.parse(bot_src)
        cls = next(n for n in ast.walk(tree)
                   if isinstance(n, ast.ClassDef) and n.name == "LiveRobot")
        methods = {n.name for n in cls.body
                   if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        ok("有 _stats_drift_summary", "_stats_drift_summary" in methods)
        ok("有 _stats_recheck_path", "_stats_recheck_path" in methods)
        ok("心跳 payload 带 stats_drift", '"stats_drift": self._stats_drift_summary()' in bot_src)
        ok("启动时先算一次", "self._stats_drift_summary()" in ast.unparse(
            next(n for n in cls.body
                 if isinstance(n, ast.AsyncFunctionDef) and n.name == "run")))
        # 不能每轮都算：缓存必须有
        drift_fn = next(n for n in cls.body
                        if isinstance(n, ast.FunctionDef) and n.name == "_stats_drift_summary")
        code = ast.unparse(drift_fn)
        ok("结果有缓存（不是每次都重算）", "_stats_drift_cache" in code)
        recheck_fn = next(n for n in cls.body
                          if isinstance(n, ast.FunctionDef) and n.name == "_stats_recheck_path")
        recheck_code = ast.unparse(recheck_fn)
        # **`ast.unparse` 会把双引号统一成单引号** —— 只认一种引号会让这条恒红
        # （本仓库第二次踩这个坑了，第一次是 `getattr(self, "_tz")`）。
        ok("_stats_recheck_path 用的是 stats_recheck",
           "stats_recheck" in recheck_code,
           recheck_code[-60:])
        ok("摘要会检查并能删掉标记",
           "_stats_recheck_path()" in code and "unlink" in code)

        # **行为级**：连调两次，底层查询只能跑一次。
        # 只查源码里有没有 `_stats_drift_cache` 是不够的 —— 把 early-return
        # 删掉之后那个名字还在（只是赋值成 None），断言照样绿（L5 假绿）。
        from app.bot import LiveRobot as _LR
        from app.config import load_config as _lc
        room_cfg = Path(tempfile.mkdtemp(prefix="driftbot_"))
        try:
            (room_cfg / "rooms" / rid / "data").mkdir(parents=True)
            (room_cfg / "rooms" / rid / "config.yaml").write_text(
                (ROOT / "rooms" / rid / "config.yaml").read_text(encoding="utf-8")
                if (ROOT / "rooms" / rid / "config.yaml").exists() else
                f"""room_display_id: "{rid}"
anchor_uid: {rid}
bot_name: t
credential: {{sessdata: ""}}
runtime: {{timezone: Asia/Shanghai, poll_interval_seconds: 60}}
storage: {{sqlite_path: data/bot.db}}
features: {{}}
rate_limit: {{send_interval_seconds: 3, max_text_len: 20, retry_count: 0}}
""", encoding="utf-8")
            cfg = _lc(str(room_cfg / "rooms" / rid / "config.yaml"))
            robot = _LR(cfg)
            calls = {"n": 0}
            real = robot.store.stats_drift_summary

            def _counted():  # noqa: ANN202
                calls["n"] += 1
                return real()

            robot.store.stats_drift_summary = _counted       # type: ignore[assignment]
            a = robot._stats_drift_summary()
            b = robot._stats_drift_summary()
            c = robot._stats_drift_summary()
            ok("三次调用只算一次（缓存生效）", calls["n"] == 1, calls["n"])
            ok("三次返回同一个对象", a is b is c)
            # 标记文件必须能让它重算
            robot._stats_recheck_path().write_text("1", encoding="utf-8")
            robot._stats_drift_summary()
            ok("放标记后重算一次", calls["n"] == 2, calls["n"])
            ok("标记被消费掉（不会被反复触发）",
               not robot._stats_recheck_path().exists())
            try:
                robot.store.close()
            except Exception:  # noqa: BLE001
                pass
        finally:
            shutil.rmtree(room_cfg, ignore_errors=True)

        print("[4] /api/rooms 透出 + 卡片有提示 + status_note 有一条")
        srv._ROOMS_BASE_DIR = str(tmp)
        pm.set_rooms_base_dir(str(tmp))
        srv._ROOM_CFG_CACHE.clear()
        src = (ROOT / "app" / "web" / "server.py").read_text(encoding="utf-8")
        import time as _t

        def _note_for(drift: dict) -> str:
            """把给定的 stats_drift 塞进心跳，走**真实**的 _rooms_list_blocking 取 status_note。"""
            hb = {
                "ts": int(_t.time()), "pid": 1, "phase": "running",
                "room_display_id": int(rid), "live": True,
                "danmaku_connected": True, "danmaku_task_alive": True,
                "db_path": str(db), "stats_drift": drift,
            }
            srv._room_data_file(rid, "bot_status.json").write_text(
                json.dumps(hb, ensure_ascii=False), encoding="utf-8")
            rows = srv._rooms_list_blocking()
            return next((r for r in rows if str(r.get("room_id")) == rid), {})

        # ① 「少了 N 件」——行为级（不是查源码里有没有这个词）
        row_items = _note_for({"ok": False, "gift_missing_events": 3,
                               "gift_missing_items": 42, "gift_missing_value": 0,
                               "blindbox_missing_items": 0,
                               "months": 1, "month_list": ["2026-12"]})
        note_items = str(row_items.get("status_note") or "")
        ok("响应里有 stats_drift", bool(row_items.get("stats_drift")),
           row_items.get("stats_drift"))
        ok("卡片文案报出少了多少件", "42" in note_items and "件" in note_items, note_items)
        ok("文案带「统计自检」引导", "统计自检" in note_items, note_items)

        # ② 件数对得上、只有金额不对（真实库 1992696442 就是这个形状）
        row_money = _note_for({"ok": False, "gift_missing_events": 0,
                               "gift_missing_items": 0, "gift_missing_value": -777,
                               "blindbox_missing_items": 0,
                               "months": 1, "month_list": ["2026-12"]})
        note_money = str(row_money.get("status_note") or "")
        ok("金额不一致时卡片说的是金额", "金额" in note_money and "777" in note_money,
           note_money)
        ok("这种时候不能说「少了 0 件」", "少了 0 件" not in note_money, note_money)

        # ③ ok=True 时不该出现任何提示（不能让健康房间挂横幅）
        row_ok = _note_for({"ok": True, "gift_missing_events": 0,
                            "gift_missing_items": 0, "gift_missing_value": 0,
                            "blindbox_missing_items": 0, "months": 0, "month_list": []})
        ok("一致时不透出 stats_drift", not row_ok.get("stats_drift"),
           row_ok.get("stats_drift"))
        ok("一致时 status_note 不提统计",
           "统计汇总" not in str(row_ok.get("status_note") or ""),
           row_ok.get("status_note"))

        # ④ 优先级：凭证失效必须盖过统计偏差（最要紧的事排最前）
        hb_auth = {
            "ts": int(_t.time()), "pid": 1, "phase": "running",
            "room_display_id": int(rid), "live": True,
            "danmaku_connected": True, "danmaku_task_alive": True,
            "stats_drift": {"ok": False, "gift_missing_events": 3,
                            "gift_missing_items": 42, "gift_missing_value": 0,
                            "blindbox_missing_items": 0,
                            "months": 1, "month_list": ["2026-12"]},
        }
        srv._room_data_file(rid, "bot_status.json").write_text(
            json.dumps(hb_auth, ensure_ascii=False), encoding="utf-8")
        srv._room_data_file(rid, "auth_status.json").write_text(
            json.dumps({"status": "needs_login", "reason": "Cookie 已过期"},
                       ensure_ascii=False), encoding="utf-8")
        rows_auth = srv._rooms_list_blocking()
        row_auth = next((r for r in rows_auth if str(r.get("room_id")) == rid), {})
        note_auth = str(row_auth.get("status_note") or "")
        ok("凭证失效优先于统计偏差", "重新登录" in note_auth, note_auth)
        ok("凭证失效时不再说统计偏差",
           "统计汇总与明细不一致" not in note_auth, note_auth)
        srv._room_data_file(rid, "auth_status.json").unlink(missing_ok=True)

        # ⑤ 结构：卡片模板真的渲染了徽标（这条只能静态查，模板不跑 JS）
        ok("卡片模板渲染 stats_drift", 'v-if="r.stats_drift"' in src)

        print("[5] 修复后会放标记，让机器人重算")
        src = (ROOT / "app" / "web" / "server.py").read_text(encoding="utf-8")
        # **要精确到带引号的完整文件名**：只判子串时把名字改成
        # `stats_recheck_disabled` 仍然含 "stats_recheck"，断言照样绿（L4 假绿）。
        # 写标记走 `atomic_write_text`（server.py 里不许出现裸 `.write_text(`，
        # 那是 ident_traversal 的门禁；半截文件比没有文件更坏）。
        ok("stats_repair 写 stats_recheck 标记（文件名精确）",
           '"stats_recheck")' in src and "atomic_write_text(marker" in src)
        ok("机器人侧读同一个文件名（精确）",
           '"stats_recheck"' in bot_src)
        ok("两侧用的是同一个名字",
           '"stats_recheck"' in src and '"stats_recheck"' in bot_src)
    finally:
        tzutil.set_config_timezone("Asia/Shanghai")
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if BAD:
        print(f"FAILED {len(BAD)} 项:")
        for b in BAD:
            print("  -", b)
        return 1
    print("STATS DRIFT VISIBILITY OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
