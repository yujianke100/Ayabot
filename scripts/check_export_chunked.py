"""「精美导出」不再把整张表读进内存（按时间排序时提前停）。

## 现象

`_export_all_blocking` 最多只返回 `_EXPORT_MAX_ROWS` 条，却先 `fetchall()`
整张表、再对每一行做 `json.loads`。逐行解析是纯 Python，`asyncio.to_thread`
只是把它挪到别的线程 —— **GIL 仍在主线程那边被抢**。

真 uvicorn + 8 万行库实测（后台每 1ms 打一次 `/favicon.ico`，量相邻响应间隔）：

    一个导出请求 → 事件循环最长停顿 406ms
    其余 30 个端点 → 全部 ≤ 28ms

exe（冻结）模式下 WebUI 和所有房间机器人共用一个事件循环，用户的感觉是
「一点导出，机器人就不说话了」。

## 修法

按 ts 顺序**分块**取（`_EXPORT_CHUNK_ROWS`），合并结果够上限就提前停。
只在「按时间排序」时提前停：合并只把同一个 `batch_combo_id` 的行并成一条、
结果按首次出现的 ts 排，所以前 N 条合并结果 == 全量扫再截断的前 N 条。
`value` / `uname` 排序必须全量扫（要的是「最贵的 N 条」）。

分块之间必须看到同一个快照，否则实时写入会让同一行在两批里各出现一次 ——
所以取数前 `BEGIN`。

提前停时 `total` 不能再报「扫到那批的合并条数」（会报成「至少 4000」），
改成 `COUNT(*)`（原始记录条数），并用 `X-Ayabot-Total-Exact` /
`X-Ayabot-Total-Raw` 告诉前端该怎么说这句话。

## 本脚本覆盖

[1] 按时间排序：与全量扫的前 N 条**逐行一致**（不能因为提前停就少东西）
[2] 提前停确实发生了（exact=False）且 total 是原始条数，不是分块下界
[3] value / uname 排序仍然全量扫（exact=True），且结果与 max_rows=0 一致
[4] 三种排序的排序语义本身没被破坏
[5] 合并语义没变（连击分片仍然合并），金额合计不因分批而丢
[6] 取数期间并发写入：不出现重复行（烟测）
[6b] 不加快照时 OFFSET 分页会重读同一行（证明 BEGIN 是必要的）

**[6] 只有烟测价值**：合并字典会把「同一行读两次」吸收掉（merge_key 相同），
所以它抓不到快照失效 —— 把 `_export_all_blocking` 里的 BEGIN 换成 SELECT 1，
本脚本仍然全绿（实测确认）。[6b] 用脚本自己的连接演示了机制，但它守的是
「OFFSET 分页不加快照会重读」这个事实，不是那一行生产代码。
[7] 端点层真的把两个新响应头带出来

    ./.venv/Scripts/python.exe scripts/check_export_chunked.py
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import app.process_manager as _pm_iso

# 自检闸必须在 import app.web.server 之前开（它会在 import 时读 data/ 下的缓存）
os.environ["AYABOT_TEST_GUARD"] = "1"

PORT = 19027
ROOM = "1946287911"
TOKEN = "exportchunk"
# 「默认最大存储量」的量级：默认保留期 733 天，热门房间两年下来几万条礼物。
N_ROWS = 40_000


def build_db(db_path: Path, n_rows: int) -> None:
    """造一份「有连击分片」的库：每 15 条里 9 条属于同一组连击。"""
    from app.storage import StatsStore

    store = StatsStore(str(db_path))
    base = 1767225600          # 2026-01-01
    batch = []
    for i in range(n_rows):
        ts = base + (i // 3) * 7
        month = time.strftime("%Y-%m", time.localtime(ts))
        in_combo = i % 15 < 9
        uid = 777000 + i // 15 if in_combo else 100000 + (i % 700)
        raw = ('{"total_coin": %d, "batch_combo_id": "%s",'
               ' "sender_uinfo": {"base": {"face": "f"}, "guard": {"level": 1}},'
               ' "gift_info": {"img_basic": "g.png"}}'
               % (100 + (i % 7) * 10, f"cb-{i // 15}" if in_combo else ""))
        batch.append((ts, month, uid, f"u{uid}", "SEND_GIFT",
                      "combo_gift" if in_combo else f"gift{i % 30}", 1 + i % 3,
                      1 if i % 11 == 0 else 0, 0, 0, 0, raw, f"k{i}", "xml:p.xml"))
    store._conn.executemany(
        "INSERT INTO gift_events (ts, month, uid, uname, event_type, gift_name, gift_num,"
        " is_blind_box, blind_box_cost, actual_value, profit_value, raw_json, dedupe_key, source)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", batch)
    store._conn.commit()
    store._conn.close()


def main() -> int:
    import uvicorn
    from app.storage import GiftEvent, StatsStore
    from app.web import server as srv

    fails: list[str] = []

    def ok(label: str, cond: bool, extra="") -> None:
        print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
        if not cond:
            fails.append(label)

    tmp = Path(tempfile.mkdtemp(prefix="exportchunk_"))
    try:
        example = (ROOT / "config.example.yaml").read_text(encoding="utf-8")
        (tmp / "data").mkdir(parents=True)
        (tmp / "config.yaml").write_text(example, encoding="utf-8")
        room = tmp / "rooms" / ROOM
        (room / "data").mkdir(parents=True)
        (room / "config.yaml").write_text(example, encoding="utf-8")
        db = room / "data" / "bot.db"

        print(f"造 {N_ROWS} 条礼物（含连击分片，会合并）")
        build_db(db, N_ROWS)

        srv._ROOMS_BASE_DIR = str(tmp)
        _pm_iso.set_rooms_base_dir(str(tmp))
        srv._ROOM_DB_PATH_CACHE.clear()
        srv._DB_PATH = str(tmp / "data" / "bot.db")
        srv._CONFIG_YAML_PATH = str(tmp / "config.yaml")
        srv._API_TOKEN = TOKEN
        srv._grant_session(TOKEN, "t", "admin", [])
        def _never_limited(ip: str) -> bool:      # 自检里不要限流
            return False

        # setattr：模块里 `_rate_limited` 是 def，直接赋值会被类型检查器挑刺
        setattr(srv, "_rate_limited", _never_limited)
        srv._GIFT_CACHE_BUILT = True

        # ── [1]/[2] 按时间排序 ──────────────────────────────────
        print("[1] 按时间排序：提前停，但内容与全量扫的前 N 条逐行一致")
        info: dict = {}
        fast_rows, fast_total = srv._export_all_blocking(
            db, "", "", "all", "ts", 0, srv._EXPORT_MAX_ROWS, None, info)
        full_rows, full_total = srv._export_all_blocking(
            db, "", "", "all", "ts", 0, 0, None)
        ok("返回条数等于上限", len(fast_rows) == srv._EXPORT_MAX_ROWS, len(fast_rows))
        ok("逐行一致（提前停不能少东西、不能错位）",
           fast_rows == full_rows[:srv._EXPORT_MAX_ROWS])
        ok("合并确实发生了（明细多于导出条数）", full_total < N_ROWS,
           f"{full_total} < {N_ROWS}")

        print("[1b] 带筛选条件时也要与全量扫一致（params 拼进 LIMIT/OFFSET 不能错位）")
        # 分块路径把 `select_sql` 和 `params` 拆开再拼 `LIMIT ? OFFSET ?`，
        # 只要有一处把参数顺序搞错，带筛选的导出就会「静默少几行」。
        # 三种筛选各验一次：盲盒 / 指定 uid / 指定日期区间（走 OR 分支）。
        filter_cases: list[tuple[str, str, int, list[str] | None]] = [
            ("gift_type=blindbox", "blindbox", 0, None),
            ("uid", "all", 100001, None),
            ("dates", "all", 0, ["2026-01-01", "2026-01-02"]),
        ]
        for label, gtype, fuid, fdates in filter_cases:
            part, ptot = srv._export_all_blocking(
                db, "", "", gtype, "ts", fuid, srv._EXPORT_MAX_ROWS, fdates, {})
            whole, _wtot = srv._export_all_blocking(
                db, "", "", gtype, "ts", fuid, 0, fdates)
            ok(f"{label}: 前 N 条一致", part == whole[:srv._EXPORT_MAX_ROWS],
               f"部分 {len(part)} / 全量 {len(whole)}")
            ok(f"{label}: total 不小于返回条数", ptot >= len(part),
               f"{ptot} vs {len(part)}")

        print("[2] 提前停的语义要如实回报")
        ok("exact=False（没有全量扫）", info.get("exact") is False, info)
        ok("total 是原始记录条数（不是分块下界 4000）", fast_total == N_ROWS,
           f"{fast_total} == {N_ROWS}")
        ok("total_is_raw=True（前端据此说「原始记录 N 条」）",
           info.get("total_is_raw") is True, info)

        # ── [3] 非时间排序不许提前停 ────────────────────────────
        print("[3] value / uname 排序必须全量扫（要的是「最贵的 N 条」）")
        for key in ("value", "uname"):
            inf: dict = {}
            part, _tot = srv._export_all_blocking(
                db, "", "", "all", key, 0, srv._EXPORT_MAX_ROWS, None, inf)
            whole, _t2 = srv._export_all_blocking(db, "", "", "all", key, 0, 0, None)
            ok(f"{key}: exact=True", inf.get("exact") is True, inf)
            ok(f"{key}: 结果与全量一致", part == whole[:srv._EXPORT_MAX_ROWS])

        # ── [4] 排序语义 ───────────────────────────────────────
        print("[4] 三种排序的语义没被破坏")
        by_val = srv._export_all_blocking(db, "", "", "all", "value", 0, 20, None)[0]
        vals = [r["actual_value"] for r in by_val]
        ok("value 递减", all(vals[i] >= vals[i + 1] for i in range(len(vals) - 1)), vals[:3])
        by_name = srv._export_all_blocking(db, "", "", "all", "uname", 0, 20, None)[0]
        names = [r["uname"] or "" for r in by_name]
        ok("uname 非递减",
           all(names[i] <= names[i + 1] for i in range(len(names) - 1)), names[:3])
        by_ts = srv._export_all_blocking(db, "", "", "all", "ts", 0, 20, None)[0]
        tss = [r["ts"] for r in by_ts]
        ok("ts 非递减", all(tss[i] <= tss[i + 1] for i in range(len(tss) - 1)), tss[:3])

        # ── [5] 金额不能因为分批/合并丢 ────────────────────────
        print("[5] 金额合计与库内 total_coin 一致（分批不能丢金额）")
        export_sum = sum(r["actual_value"] for r in full_rows)
        st = StatsStore(str(db))
        try:
            raw_sum = st._conn.execute(
                "SELECT SUM(CAST(json_extract(raw_json,'$.total_coin') AS INTEGER))/1000.0"
                " FROM gift_events WHERE event_type='SEND_GIFT' AND is_blind_box = 0"
            ).fetchone()[0]
        finally:
            st._conn.close()
        ok("误差 < 0.05 元", abs(export_sum - raw_sum) < 0.05,
           f"{export_sum:.2f} vs {raw_sum:.2f}")

        # ── [6] 取数期间并发写入 ───────────────────────────────
        print("[6] 分块取数期间实时写入：不报错、不重复（烟测）")
        stop = threading.Event()
        written = {"n": 0}

        def writer():
            w = StatsStore(str(db))
            try:
                i = 0
                while not stop.is_set():
                    # **ts 故意往「更早」写**：落在已读区间之前，OFFSET 分页的窗口
                    # 会整体后移 → 没有快照时同一行会被读两次。
                    # （第一版把 ts 写成 base+10M 落在末尾，怎么插都不会重，是假绿）
                    ts = 1767225600 - 100_000 - i
                    w.record_gift_event(
                        GiftEvent(ts=ts, month=time.strftime("%Y-%m", time.localtime(ts)),
                                  uid=999999, uname="w", event_type="SEND_GIFT",
                                  gift_name="live", gift_num=1, is_blind_box=0,
                                  blind_box_cost=0, actual_value=0, profit_value=0,
                                  raw_json='{"total_coin": 100}'),
                        dedupe_key=f"live{i}", source="live")
                    w._conn.commit()
                    written["n"] += 1
                    i += 1
            except Exception:  # noqa: BLE001
                pass
            finally:
                w._conn.close()

        th = threading.Thread(target=writer, daemon=True)
        th.start()
        time.sleep(0.2)
        dup_rounds = 0
        for _ in range(20):
            rr = srv._export_all_blocking(db, "", "", "all", "ts", 0,
                                         srv._EXPORT_MAX_ROWS, None)[0]
            ids = [r["id"] for r in rr]
            if len(ids) != len(set(ids)):
                dup_rounds += 1
        stop.set()
        th.join(timeout=5)
        ok("20 轮导出 / 期间实时写入 %d 条 → 零重复行" % written["n"],
           dup_rounds == 0, f"重复 {dup_rounds} 轮")

        # ── [6b] 快照隔离的**定向**用例 ─────────────────────────
        # [6] 只是烟测（合并字典会吸收重复读，见文件头说明）。
        # [6b] 演示机制本身：在两批之间插一条 ts 更小的行，OFFSET 窗口后移一格
        # → 同一行被读两次。这里**不覆盖**生产代码里的那行 BEGIN。
        print("[6b] 不加快照时 OFFSET 分页会重读同一行（证明 BEGIN 必要）")
        snap_db = room / "data" / "snap.db"
        snap_db.unlink(missing_ok=True)

        def build_snap() -> None:
            # 第二遍要重建：不清掉会撞 dedupe_key 唯一索引
            for suffix in ("", "-wal", "-shm"):
                Path(str(snap_db) + suffix).unlink(missing_ok=True)
            s2 = StatsStore(str(snap_db))
            try:
                s2._conn.executemany(
                    "INSERT INTO gift_events (ts, month, uid, uname, event_type, gift_name,"
                    " gift_num, is_blind_box, blind_box_cost, actual_value, profit_value,"
                    " raw_json, dedupe_key, source) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    [(1767225600 + i, "2026-01", 1, "u", "SEND_GIFT", "g", 1, 0, 0, 0, 0,
                      '{"total_coin":100}', f"s{i}", "live") for i in range(1000)])
                s2._conn.commit()
            finally:
                s2._conn.close()

        def run_snap(use_begin: bool, hook_on_call: int) -> list[int]:
            conn = srv._connect(snap_db)
            try:
                if use_begin:
                    conn.execute("BEGIN")
                real = conn.cursor()
                calls = {"n": 0}
                seen: list[int] = []

                class _H:
                    """代理 cursor：第 N 次 execute 之前插入一条 ts 更小的行。"""
                    def execute(self, sql, params=()):
                        calls["n"] += 1
                        if calls["n"] == hook_on_call:
                            w = StatsStore(str(snap_db))
                            try:
                                w._conn.execute(
                                    "INSERT INTO gift_events (ts, month, uid, uname,"
                                    " event_type, gift_name, gift_num, is_blind_box,"
                                    " blind_box_cost, actual_value, profit_value, raw_json,"
                                    " dedupe_key, source) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                    (1767225000, "2025-12", 9, "intruder", "SEND_GIFT",
                                     "x", 1, 0, 0, 0, 0, '{"total_coin":100}',
                                     "intruder", "live"))
                                w._conn.commit()
                            finally:
                                w._conn.close()
                        return real.execute(sql, params)

                    def fetchall(self):
                        return real.fetchall()

                for row in srv._iter_export_rows(
                        _H(),  # type: ignore[arg-type]
                        "SELECT uid, uname, gift_name, gift_num, actual_value, ts,"
                              " is_blind_box, id, raw_json FROM gift_events"
                              " WHERE event_type = 'SEND_GIFT' ORDER BY ts ASC",
                        [], 10_000_000,
                        {"fast": True, "merged": 0, "exact": True}):
                    seen.append(row[7])
                return seen
            finally:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass

        old_chunk = srv._EXPORT_CHUNK_ROWS
        srv._EXPORT_CHUNK_ROWS = 100          # type: ignore[assignment]
        try:
            build_snap()
            with_begin = run_snap(use_begin=True, hook_on_call=2)
            build_snap()
            no_begin = run_snap(use_begin=False, hook_on_call=2)
        finally:
            srv._EXPORT_CHUNK_ROWS = old_chunk
            snap_db.unlink(missing_ok=True)

        ok("加了快照：恰好读到 1000 行（不多不少）", len(with_begin) == 1000,
           len(with_begin))
        ok("加了快照：零重复", len(with_begin) == len(set(with_begin)),
           f"{len(with_begin)} vs {len(set(with_begin))}")
        # 负对照：不开快照时这套夹具必须能抓到重复，否则它就是个摆设
        # 机制验证：不开快照一定会重读（这一条守的是「为什么要有 BEGIN」，
        # 不是「生产代码里有没有 BEGIN」—— 后者靠 code review 与探针）
        ok("不开 BEGIN 时确实会重读同一行（机制成立）",
           len(no_begin) != len(set(no_begin)),
           f"{len(no_begin)} 行 / 去重后 {len(set(no_begin))}")

        # ── [7] 端点层要带出两个新头 ───────────────────────────
        print("[7] 端点层把 exact / raw 两个头带出来（前端要靠它说人话）")
        cfg = uvicorn.Config(srv.app, host="127.0.0.1", port=PORT, log_level="critical")
        server = uvicorn.Server(cfg)
        threading.Thread(target=server.run, daemon=True).start()
        for _ in range(150):
            if getattr(server, "started", False):
                break
            time.sleep(0.1)
        if not getattr(server, "started", False):
            print(f"  FAIL uvicorn 没起来（端口 {PORT} 被占？）")
            fails.append("uvicorn started")
            return 1

        def get(path: str):
            req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}",
                                         headers={"Cookie": f"session={TOKEN}"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, r.headers, r.read()

        code, hdrs, body = get(f"/api/rooms/{ROOM}/export_all?sort=ts")
        rows = json.loads(body)
        # [6] 段并发写入会往库里加行，所以这里要跟**当前**的 COUNT(*) 比，
        # 不能拿 N_ROWS 比（第一版就是这么写错的：49056 != 40000）
        st = StatsStore(str(db))
        try:
            live_count = int(st._conn.execute(
                "SELECT COUNT(*) FROM gift_events WHERE event_type='SEND_GIFT'"
            ).fetchone()[0])
        finally:
            st._conn.close()
        ok("HTTP 200", code == 200, code)
        ok("响应体仍是裸数组（旧前端不用改）", isinstance(rows, list))
        ok("X-Ayabot-Truncated=1", hdrs.get("X-Ayabot-Truncated") == "1",
           hdrs.get("X-Ayabot-Truncated"))
        ok("X-Ayabot-Total-Exact=0（提前停过）",
           hdrs.get("X-Ayabot-Total-Exact") == "0", hdrs.get("X-Ayabot-Total-Exact"))
        ok("X-Ayabot-Total-Raw=1（total 是原始记录条数）",
           hdrs.get("X-Ayabot-Total-Raw") == "1", hdrs.get("X-Ayabot-Total-Raw"))
        ok("total 头等于库里当前的原始记录条数",
           hdrs.get("X-Ayabot-Total-Rows") == str(live_count),
           f"{hdrs.get('X-Ayabot-Total-Rows')} == {live_count}")

        code, hdrs, _ = get(f"/api/rooms/{ROOM}/export_all?sort=value")
        ok("按价值排序时 X-Ayabot-Total-Exact=1",
           hdrs.get("X-Ayabot-Total-Exact") == "1", hdrs.get("X-Ayabot-Total-Exact"))

        server.should_exit = True
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if fails:
        print(f"FAILED {len(fails)} 项: {fails}")
        return 1
    print("EXPORT CHUNKED OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
