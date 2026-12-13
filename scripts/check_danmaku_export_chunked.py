"""弹幕导出分块拼 CSV：**输出必须与一次拼完逐字节一致**，只是不再卡事件循环。

## 现象

真 uvicorn + 2 万条弹幕实测：一个 `/api/rooms/{id}/danmaku/export` 让事件循环
最长停顿 **77ms**（后台每 1ms 打一次 `/favicon.ico` 量相邻响应间隔）。
`asyncio.to_thread` 只是把活挪走 —— CSV 拼接是纯 Python，在哪个线程都抢 GIL。

这条导出**不能**像「精美导出」那样提前停：它必须给全量数据，截断等于静默丢数据。

## 修法

取数整份丢线程（sqlite3 的 `fetchall` 是 C 实现，基本不抢 GIL），
拼接按 `_DANMAKU_EXPORT_CHUNK` 切块，每块一个 `to_thread` 并在块之间
`await asyncio.sleep(0)` 把循环还回去。导出内容完全不变。

## 本脚本覆盖

[1] 端点返回的 CSV 与 `_danmaku_export_blocking` 逐字节一致（BOM / 表头 / CRLF）
[2] `_danmaku_csv_block` 分块拼接 == 一次性拼接（逐字节）
[3] 空结果只给 BOM + 表头，不是 500、不是半行
[4] 多选日期（ranges）与 `asc=0` 也一致
[5] CSV 公式注入仍被处理（内容以 `=` 开头时加前导单引号）
[6] 结构断言：分块之间真的让出了循环，且没有退回「一次拼完」

    ./.venv/Scripts/python.exe scripts/check_danmaku_export_chunked.py
"""
from __future__ import annotations

import json
import os
import re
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

os.environ["AYABOT_TEST_GUARD"] = "1"

PORT = 19029
ROOM = "1946287911"
TOKEN = "dmchunk"
ROWS = 6000


def seed(db: Path) -> None:
    from app.storage import StatsStore

    store = StatsStore(str(db))
    base = 1767225600          # 2026-01-01
    batch = []
    for i in range(ROWS):
        ts = base + i * 30
        # 内容长度参差（真实弹幕就是这样），并且塞一条公式注入样本
        body = "=HYPERLINK(\"http://x\",\"点我\")" if i == 7 else ("说点什么吧" * (i % 5 + 1))
        batch.append((ts, 100000 + i % 300, f"u{i % 300}", body))
    store._conn.executemany(
        "INSERT INTO danmaku_log (ts, uid, uname, content) VALUES (?,?,?,?)", batch)
    store._conn.commit()
    store.close()


def main() -> int:
    import uvicorn

    from app.storage import StatsStore
    from app.web import server as srv

    fails: list[str] = []

    def ok(label: str, cond: bool, extra="") -> None:
        print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
        if not cond:
            fails.append(label)

    tmp = Path(tempfile.mkdtemp(prefix="dmchunk_"))
    try:
        example = (ROOT / "config.example.yaml").read_text(encoding="utf-8")
        (tmp / "data").mkdir(parents=True)
        (tmp / "config.yaml").write_text(example, encoding="utf-8")
        room = tmp / "rooms" / ROOM
        (room / "data").mkdir(parents=True)
        (room / "config.yaml").write_text(example, encoding="utf-8")
        db = room / "data" / "bot.db"

        print(f"造 {ROWS} 条弹幕")
        seed(db)

        srv._ROOMS_BASE_DIR = str(tmp)
        _pm_iso.set_rooms_base_dir(str(tmp))
        srv._ROOM_DB_PATH_CACHE.clear()
        srv._DB_PATH = str(tmp / "data" / "bot.db")
        srv._CONFIG_YAML_PATH = str(tmp / "config.yaml")
        srv._API_TOKEN = TOKEN
        srv._grant_session(TOKEN, "t", "admin", [])

        def _never_limited(ip: str) -> bool:
            return False

        setattr(srv, "_rate_limited", _never_limited)
        srv._GIFT_CACHE_BUILT = True

        # ── [2] 分块拼接 vs 一次拼接（先测纯函数，不依赖服务）────────
        print("[2] _danmaku_csv_block 分块拼接 == 一次性拼接")
        from app import tzutil
        tz = tzutil.tz_for_db_path(db) or tzutil.get_tz()
        one_shot = srv._danmaku_export_blocking(db, "", "", True, None)
        rows: list = []
        off = 0
        while True:
            page = srv._danmaku_fetch_page(db, "", "", True, None, off, 1000)
            if not page:
                break
            rows.extend(page)
            off += len(page)
            if len(page) < 1000:
                break
        glued = "".join(
            srv._danmaku_csv_block(rows[i:i + 1000], tz)
            for i in range(0, len(rows), 1000))
        # 一次性实现自带 BOM + 表头，分块只拼数据行
        ok("取到全部行", len(rows) == ROWS, len(rows))
        ok("分块结果在一次性输出里（去掉 BOM+表头后逐字节相同）",
           one_shot.startswith("\ufeff"), one_shot[:3].encode("unicode_escape"))
        body = one_shot[1:].split("\r\n", 1)[1]
        ok("数据行逐字节一致", body == glued,
           f"{len(body)} vs {len(glued)} 字节")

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

        def get(path: str) -> tuple[int, bytes, dict]:
            req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}",
                                         headers={"Cookie": f"session={TOKEN}"})
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    return r.status, r.read(), dict(r.headers)
            except urllib.error.HTTPError as exc:
                return exc.code, exc.read(), dict(exc.headers)

        # ── [1] 端点输出与一次性实现一致 ─────────────────────────
        print("[1] 端点返回的 CSV 与一次性实现逐字节一致")
        code, body_bytes, hdrs = get(f"/api/rooms/{ROOM}/danmaku/export")
        text = body_bytes.decode("utf-8")
        ok("HTTP 200", code == 200, code)
        ok("逐字节一致", text == one_shot, f"{len(text)} vs {len(one_shot)} 字符")
        ok("带 UTF-8 BOM（Excel 否则按 GBK 解释成乱码）", text.startswith("\ufeff"))
        ok("行数 = 表头 + 数据", len(text.splitlines()) == ROWS + 1,
           len(text.splitlines()))
        # 头名大小写不敏感：Starlette 输出小写，dict() 之后就变成大小写敏感了
        cd = {k.lower(): v for k, v in hdrs.items()}.get("content-disposition", "")
        ok("Content-Disposition 是 attachment 且纯 ASCII",
           "attachment" in cd and all(ord(c) < 128 for c in cd), cd)

        # ── [3] 空结果 ──────────────────────────────────────────
        print("[3] 没有数据时只给 BOM + 表头")
        code, empty, _ = get(f"/api/rooms/{ROOM}/danmaku/export?date_from=2020-01-01&date_to=2020-01-02")
        et = empty.decode("utf-8")
        ok("HTTP 200（不是 500）", code == 200, code)
        ok("只有 BOM + 表头两行", len(et.splitlines()) == 1, et.splitlines())
        ok("表头字段齐全", et.lstrip("\ufeff").startswith("时间,用户,UID,内容"), et[:40])

        # ── [4] 多选日期 / 倒序 ─────────────────────────────────
        print("[4] ranges（多选日期）与 asc=0 也与一次性实现一致")
        day = time.strftime("%Y-%m-%d", time.localtime(1767225600))
        ranges = srv._parse_dates_param(day, tz)
        expect = srv._danmaku_export_blocking(db, "", "", True, ranges)
        code, got, _ = get(f"/api/rooms/{ROOM}/danmaku/export?dates={day}")
        ok("多选日期逐字节一致", got.decode("utf-8") == expect,
           f"{len(got)} vs {len(expect.encode('utf-8'))} 字节")
        expect_desc = srv._danmaku_export_blocking(db, "", "", False, None)
        code, got_desc, _ = get(f"/api/rooms/{ROOM}/danmaku/export?asc=0")
        ok("倒序逐字节一致", got_desc.decode("utf-8") == expect_desc)

        # ── [5] CSV 公式注入 ────────────────────────────────────
        print("[5] 公式注入样本仍被加前导单引号")
        ok("=HYPERLINK 被前缀 ' 中和",
           "'=HYPERLINK" in text, [ln for ln in text.splitlines() if "HYPERLINK" in ln][:1])

        # ── [6] 结构：分块之间确实让出循环 ──────────────────────
        print("[6] 结构断言：分块 + sleep(0)，且没有退回一次拼完")
        src = (ROOT / "app" / "web" / "server.py").read_text(encoding="utf-8")
        # 先剥注释行，否则说明文字里的符号会被数进去（踩过）
        code_lines = [ln for ln in src.splitlines() if not ln.lstrip().startswith("#")]
        code_src = chr(10).join(code_lines)
        seg_start = code_src.index("async def api_room_danmaku_export_dates")
        seg_end = code_src.index("@app.delete", seg_start)
        seg = code_src[seg_start:seg_end]
        ok("端点按块循环", "_DANMAKU_EXPORT_CHUNK" in seg)
        ok("块之间 await asyncio.sleep(0)", "asyncio.sleep(0)" in seg)
        ok("端点不再调用一次拼完的实现",
           "_danmaku_export_blocking" not in seg, seg.count("_danmaku_export_blocking"))
        ok("取数走 _danmaku_fetch_page（按页丢线程）",
           "to_thread(" in seg and "_danmaku_fetch_page" in seg)
        ok("分页取数和拼接各在自己的线程里（两个 to_thread）",
           seg.count("asyncio.to_thread") >= 2, seg.count("asyncio.to_thread"))

        # ── [7] 事件循环停顿：分块路径必须明显好于一次拼完 ──────
        # 不做绝对阈值（机器快慢差太多），比的是**同一次运行里**两种实现的最长停顿：
        # 一次拼完跑在本进程线程里 = 老行为；端点分块 = 新行为。
        print("[7] 事件循环停顿：分块路径 vs 一次拼完（同机同数据）")
        stop_ev = threading.Event()
        gaps: list[float] = []
        lock = threading.Lock()

        def sampler():
            import http.client
            conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=30)
            last = time.perf_counter()
            while not stop_ev.is_set():
                try:
                    conn.request("GET", "/favicon.ico")
                    conn.getresponse().read()
                except Exception:  # noqa: BLE001
                    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=30)
                    continue
                now = time.perf_counter()
                with lock:
                    gaps.append(now - last)
                last = now
                time.sleep(0.001)

        def worst_gap(fn) -> float:
            with lock:
                mark = len(gaps)
            fn()
            time.sleep(0.08)
            with lock:
                window = gaps[mark:]
            return max(window) * 1000 if window else 0.0

        th = threading.Thread(target=sampler, daemon=True)
        th.start()
        time.sleep(0.6)                       # 让采样器进入稳态
        try:
            old_ms = worst_gap(lambda: srv._danmaku_export_blocking(db, "", "", True, None))
            new_ms = worst_gap(lambda: get(f"/api/rooms/{ROOM}/danmaku/export"))
        finally:
            stop_ev.set()
            th.join(timeout=3)

        print(f"       一次拼完 {old_ms:.0f}ms / 分块 {new_ms:.0f}ms")
        # 允许 60% 或绝对 15ms 以内 —— 机器太快时两者都只有几毫秒，绝对阈值兜底
        ok("分块路径的停顿明显更小（<60% 或 <15ms）",
           new_ms < old_ms * 0.6 or new_ms < 15.0,
           f"{new_ms:.0f}ms vs {old_ms:.0f}ms")

        server.should_exit = True
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if fails:
        print(f"FAILED {len(fails)} 项: {fails}")
        return 1
    print("DANMAKU EXPORT CHUNKED OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
