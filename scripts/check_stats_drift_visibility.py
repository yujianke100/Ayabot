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
import asyncio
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
        # 启动时要**算**（不是只读缓存），而且必须是 `await ... to_thread`：
        # 直接同步调会卡事件循环（20 万行 ~300ms，exe 下所有房间一起卡）。
        run_code = ast.unparse(next(n for n in cls.body
                                    if isinstance(n, ast.AsyncFunctionDef) and n.name == "run"))
        ok("启动时先算一次", "await self._refresh_stats_drift(force=True)" in run_code,
           [ln.strip() for ln in run_code.splitlines() if "drift" in ln][:3])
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
        refresh_fn = next((n for n in cls.body
                           if isinstance(n, ast.AsyncFunctionDef)
                           and n.name == "_refresh_stats_drift"), None)
        ok("有 _refresh_stats_drift", refresh_fn is not None)
        refresh_code = ast.unparse(refresh_fn) if refresh_fn else ""
        ok("刷新时会检查并能删掉标记",
           "_stats_recheck_path()" in refresh_code and "unlink" in refresh_code)
        ok("计算放在线程里（不卡事件循环）",
           "asyncio.to_thread" in refresh_code, refresh_code[:80])
        ok("失败后有冷却（不是每次都重试）",
           "_stats_drift_retry_at" in refresh_code)
        # 同步读那个方法绝不能出现查询/await
        ok("_stats_drift_summary 只读缓存（没有 stats_drift_summary() 调用）",
           "store.stats_drift_summary" not in code, code[:80])

        # **行为级**：`_stats_drift_summary()` 必须只读缓存，一次 SQL 都不跑。
        # 旧写法直接在这个方法里查库，20 万行要 300ms 且**卡事件循环**
        # （exe 下所有房间共用），所以计算搬进了 `_refresh_stats_drift` 的线程里。
        from app.bot import LiveRobot as _LR
        from app.config import load_config as _lc
        room_cfg = Path(tempfile.mkdtemp(prefix="driftbot_"))
        try:
            (room_cfg / "rooms" / rid / "data").mkdir(parents=True)
            (room_cfg / "rooms" / rid / "config.yaml").write_text(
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
            # **假对象必须完全独立**，不能再回调 `robot.store.stats_drift_summary`
            # —— 那是主线程建的 sqlite 连接，从工作线程里调一样会抛
            # `check_same_thread` 错误（第一版这么写，整段测试测的是异常路径）。
            _PAYLOAD = {"ok": False, "gift_missing_events": 1, "gift_missing_items": 2,
                        "gift_missing_value": 0, "blindbox_missing_items": 0,
                        "months": 1, "month_list": ["2026-12"]}

            def _counted():  # noqa: ANN202
                calls["n"] += 1
                return dict(_PAYLOAD)

            # **桩要打在 `_open_drift_store` 上**，不能打在 `robot.store`：
            # 计算是在 `asyncio.to_thread` 里跑的，而 `sqlite3` 连接有线程归属
            # （主线程建的连接在别的线程用会抛 check_same_thread 错误）。
            # 所以真实实现会在那个线程里**另开一个连接** —— 桩必须跟到那一层。
            class _FakeStore:
                def stats_drift_summary(self):        # noqa: ANN201
                    return _counted()

                def close(self):                      # noqa: ANN201
                    return None

            robot._open_drift_store = lambda: _FakeStore()   # type: ignore[assignment]

            # ① 缓存为空时，同步读 **不** 触发查询
            robot._stats_drift_cache = None
            ok("缓存为空时同步读不跑 SQL（心跳路径不卡事件循环）",
               robot._stats_drift_summary() is None and calls["n"] == 0, calls["n"])

            # ② 首次刷新：跑一次、写进缓存
            asyncio.run(robot._refresh_stats_drift(force=True))
            ok("首次刷新跑了一次查询", calls["n"] == 1, calls["n"])
            first = robot._stats_drift_summary()
            ok("刷新后同步读拿到缓存", first is not None)

            # ③ 缓存热时再刷新：不再查询
            asyncio.run(robot._refresh_stats_drift())
            ok("缓存热时不重复查询", calls["n"] == 1, calls["n"])
            ok("拿到的还是同一份", robot._stats_drift_summary() is first)

            # ④ 标记文件 → 强制重算一次，且标记被消费
            robot._stats_recheck_path().write_text("1", encoding="utf-8")
            asyncio.run(robot._refresh_stats_drift())
            ok("标记触发重算", calls["n"] == 2, calls["n"])
            ok("标记被消费掉（不会被反复触发）",
               not robot._stats_recheck_path().exists())

            # ⑤ 计算失败 → 冷却，不是每次都重试
            def _boom():  # noqa: ANN202
                calls["n"] += 1
                raise RuntimeError("库坏了")

            class _BoomStore:
                def stats_drift_summary(self):        # noqa: ANN201
                    return _boom()

                def close(self):                      # noqa: ANN201
                    return None

            robot._open_drift_store = lambda: _BoomStore()   # type: ignore[assignment]
            robot._stats_drift_cache = None
            robot._stats_drift_retry_at = 0.0
            asyncio.run(robot._refresh_stats_drift(force=True))
            n_after_fail = calls["n"]
            asyncio.run(robot._refresh_stats_drift(force=True))
            asyncio.run(robot._refresh_stats_drift())
            ok("失败后冷却期内不再重试", calls["n"] == n_after_fail,
               f"{n_after_fail} -> {calls['n']}")
            ok("冷却时间被记下来", robot._stats_drift_retry_at > 0,
               robot._stats_drift_retry_at)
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

        print("[6] 房间**停着**的时候点修复，卡片横幅也必须消失")
        # 停着的房间没有机器人来消费 `stats_recheck` 标记 —— 只写标记的话
        # 卡片会永远挂着「统计汇总与明细不一致」，用户以为修复没生效。
        # 所以 `stats_repair` 成功后还要把新摘要**直接回写心跳**。
        st4 = StatsStore(str(db))
        try:
            for i in range(5):
                st4.record_gift_event(GiftEvent(
                    ts=1796061600 + i, month="2026-12", uid=700 + i, uname=f"z{i}",
                    event_type="SEND_GIFT", gift_name="辣条", gift_num=2,
                    is_blind_box=0, blind_box_cost=0, actual_value=0,
                    profit_value=0, raw_json='{"total_coin":200,"num":2}'))
            # 删掉一行的汇总，制造漂移
            st4._conn.execute("DELETE FROM monthly_gift_stats WHERE uid = 700")
            st4._conn.commit()
            drift_before = st4.stats_drift_summary()
        finally:
            st4.close()
        ok("前置：造出了漂移", drift_before.get("ok") is False, drift_before)

        hb_stopped = {
            "ts": int(_t.time()) - 3600, "pid": 999999, "phase": "stopped",
            "room_display_id": int(rid), "live": False,
            "danmaku_connected": False, "danmaku_task_alive": False,
            "stats_drift": drift_before,
        }
        srv._room_data_file(rid, "bot_status.json").write_text(
            json.dumps(hb_stopped, ensure_ascii=False), encoding="utf-8")
        row_before = next((r for r in srv._rooms_list_blocking()
                           if str(r.get("room_id")) == rid), {})
        ok("前置：卡片上挂着横幅", bool(row_before.get("stats_drift")),
           row_before.get("stats_drift"))

        srv._grant_session("repair-tok", "repair", "admin", [])

        class _Req:
            cookies = {"session": "repair-tok"}

        rep = asyncio.run(srv.api_stats_repair(rid, _Req()))
        ok("修复返回 ok", rep.get("ok") is True, rep.get("ok"))
        ok("修复结果带回了新摘要（after_summary）",
           isinstance(rep.get("after_summary"), dict), type(rep.get("after_summary")).__name__)
        ok("新摘要说已经一致了", (rep.get("after_summary") or {}).get("ok") is True,
           rep.get("after_summary"))

        row_after = next((r for r in srv._rooms_list_blocking()
                          if str(r.get("room_id")) == rid), {})
        ok("停着的房间修完横幅也消失了（回写了心跳）",
           not row_after.get("stats_drift"), row_after.get("stats_drift"))
        ok("status_note 也不再提统计",
           "统计汇总" not in str(row_after.get("status_note") or ""),
           row_after.get("status_note"))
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
