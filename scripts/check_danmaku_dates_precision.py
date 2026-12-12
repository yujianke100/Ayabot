"""多选日期不能取 min/max —— 这一条在第 49 轮只修了「导出」，弹幕链路还留着。

导出页允许只勾 1 号和 5 号。前端三处（列表 / 导出 / 清空）都把选中日期取
`sel[0]..sel[last]` 当单一区间发给后端，于是：

  列表：显示中间没勾的日子（用户以为筛选没生效）
  导出：文件里多出中间所有天
  清空：**删掉用户没勾的日子的弹幕** —— 不可恢复的数据丢失

本轮把三个端点都加上 `dates=`（逗号分隔），后端 `_dates_to_ranges()` 只合并
**连续段**，非连续的选择生成多个 ts 区间。

顺带：清空弹幕以前没有备份（界面上写着「此操作不可恢复」），现在和
delete_old / 撤销导入 / 重算统计一致，先 `backup_before_destructive`。

用法: ./.venv/Scripts/python.exe scripts/check_danmaku_dates_precision.py
"""
from __future__ import annotations

import json
import shutil
import sys
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import app.process_manager as _pm_iso

SCRATCH = Path("C:/Users/shinshi/AppData/Local/hermes/cache/scratch/dm_dates")
ROOM = "1946287911"
FAILS: list[str] = []
N = {"ok": 0}


def ok(name: str, cond: bool, extra=None) -> None:
    if cond:
        N["ok"] += 1
        print(f"  OK   {name}")
    else:
        FAILS.append(name)
        print(f"  FAIL {name}" + ("" if extra is None else f" -> {extra!r}"))


def build_db(path: Path) -> dict[str, str]:
    """造 5 天弹幕：06-01、06-02、06-03、06-05、06-06（**故意缺 06-04**）。

    这样「取 min/max 的 06-01..06-06」和「只勾 1 号和 5 号」在数据上可区分。
    """
    from app.storage import StatsStore
    from app import tzutil

    # **先清空**：这个夹具会被调用多次，不清就会叠加出重复行，
    # 后面每一组的「删了几条」全部错位（实测：删 2 条却报 3 条）。
    if path.exists():
        import sqlite3 as _sq
        _c = _sq.connect(str(path))
        try:
            _c.execute("DELETE FROM danmaku_log")
            _c.commit()
        finally:
            _c.close()

    st = StatsStore(str(path))
    marks = {}
    for day in ("2026-06-01", "2026-06-02", "2026-06-03", "2026-06-05", "2026-06-06"):
        ts = tzutil.day_range(day)[0] + 3600      # 当天 01:00，落在区间内
        st.record_danmaku(ts=ts, uid=1, uname="甲", content=f"弹幕-{day}", max_entries=0)
        marks[day] = f"弹幕-{day}"
    st.close()
    return marks


def remaining(path: Path) -> set[str]:
    import sqlite3
    conn = sqlite3.connect(str(path))
    try:
        return {str(r[0]) for r in conn.execute("SELECT content FROM danmaku_log")}
    finally:
        conn.close()


def main() -> int:
    from app import tzutil
    from app.storage import StatsStore
    from app.web import server as srv

    if SCRATCH.exists():
        shutil.rmtree(SCRATCH)
    (SCRATCH / "rooms" / ROOM / "data").mkdir(parents=True, exist_ok=True)
    src = yaml.safe_load((ROOT / "rooms" / ROOM / "config.yaml").read_text(encoding="utf-8"))
    src["storage"] = {"sqlite_path": "data/bot.db"}
    src["auth"] = dict(src.get("auth") or {}, credential_store_path="data/credential.json")
    cfg_path = SCRATCH / "rooms" / ROOM / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(src, allow_unicode=True, sort_keys=False), encoding="utf-8")
    tzutil.set_config_timezone("Asia/Shanghai")

    srv._ROOMS_BASE_DIR = str(SCRATCH)

    _pm_iso.set_rooms_base_dir(str(SCRATCH))
    srv._ROOM_DB_PATH_CACHE.clear()
    srv._CONFIG_YAML_PATH = str(cfg_path)
    srv._DB_PATH = str(SCRATCH / "rooms" / ROOM / "data" / "bot.db")

    db = Path(srv._DB_PATH)
    build_db(db)

    # ── [1] 纯函数：只合并连续段 ────────────────────────────
    print("[1] _dates_to_ranges 只合并连续段")
    ranges = srv._dates_to_ranges(["2026-06-01", "2026-06-05"])
    ok("两个不连续的日期 -> 2 段", ranges is not None and len(ranges) == 2, ranges)
    ranges2 = srv._dates_to_ranges(["2026-06-01", "2026-06-02", "2026-06-03"])
    ok("三个连续的日期 -> 1 段", ranges2 is not None and len(ranges2) == 1, ranges2)
    ranges3 = srv._dates_to_ranges(["2026-06-01", "2026-06-02", "2026-06-05"])
    ok("连续 + 远隔 -> 2 段", ranges3 is not None and len(ranges3) == 2, ranges3)
    ok("_parse_dates_param 空串 -> None", srv._parse_dates_param("") is None)
    ok("_parse_dates_param 全非法 -> None",
       srv._parse_dates_param("abc,def") is None, srv._parse_dates_param("abc,def"))

    # ── [2] 读取：只返回勾中的天 ────────────────────────────
    print("[2] /api/danmaku_log 列表：只返回勾中的天")
    out = srv._danmaku_log_blocking(db, 1000, 0, "", "", True,
                                    srv._parse_dates_param("2026-06-01,2026-06-05"))
    contents = {r["content"] for r in out["rows"]}
    ok("只返回 06-01 与 06-05", contents == {"弹幕-2026-06-01", "弹幕-2026-06-05"}, contents)
    ok("total 也是 2（不是 min/max 区间的 4）", out["total"] == 2, out["total"])

    # ── [3] 导出：同上 ──────────────────────────────────────
    print("[3] 导出 CSV：行数等于勾中天数")
    csv_text = srv._danmaku_export_blocking(db, "", "", True,
                                            srv._parse_dates_param("2026-06-01,2026-06-06"))
    body = [ln for ln in csv_text.splitlines()[1:] if ln.strip()]
    ok("导出 2 行（勾中 2 天）", len(body) == 2, len(body))
    # CSV 第一列是 `YYYY-MM-DD HH:MM:SS`，可以直接断言日期。
    # （第一版这里写的是 `... or True` —— 恒真，又是占位断言。）
    ok("导出里正好是 06-01 和 06-06 两天",
       any(ln.startswith("2026-06-01") for ln in body)
       and any(ln.startswith("2026-06-06") for ln in body), body)
    ok("中间没勾的 06-03 不在导出里", not any("06-03" in ln for ln in body), body)

    # ── [4] 清空：绝不能删掉没勾的日子 ──────────────────────
    print("[4] 清空弹幕：只删勾中的天（以前会删掉中间的）")
    before = remaining(db)
    ok("清空前 5 天都在", len(before) == 5, before)
    res = srv._danmaku_clear_blocking(db, "", "", srv._parse_dates_param("2026-06-01,2026-06-05"))
    after = remaining(db)
    ok("删了 2 条", int(res.get("deleted") or 0) == 2, res)
    ok("06-01 与 06-05 已删",
       not ({"弹幕-2026-06-01", "弹幕-2026-06-05"} & after), after)
    ok("**中间没勾的 06-02 / 06-03 / 06-06 都还在**",
       {"弹幕-2026-06-02", "弹幕-2026-06-03", "弹幕-2026-06-06"} <= after, after)
    ok("返回里带 backup_path", bool(res.get("backup_path")), res)
    # `Path("")` 是 `.`，**它存在** —— 只写 `.exists()` 时「没有备份」也会通过。
    # 必须先断言路径非空。
    _bp = str(res.get("backup_path") or "")
    ok("备份文件真的存在（路径非空且存在）", bool(_bp) and Path(_bp).is_file(), _bp)

    # 备份里的行数应是清空**之前**的 5 条（一致性快照）
    import sqlite3
    bp = str(res.get("backup_path") or "")
    if bp and Path(bp).exists():
        conn = sqlite3.connect(f"file:{bp}?mode=ro", uri=True)
        try:
            n_bk = int(conn.execute("SELECT COUNT(1) FROM danmaku_log").fetchone()[0])
        finally:
            conn.close()
        ok("备份里是清空前的 5 条", n_bk == 5, n_bk)

    # ── [5] 不传日期 = 清空全部（既有功能，不能改坏）────────
    print("[5] 不传日期仍然清空全部（前端有二次确认）")
    res2 = srv._danmaku_clear_blocking(db, "", "", None)
    ok("删掉剩下的 3 条", int(res2.get("deleted") or 0) == 3, res2)
    ok("表已空", not remaining(db), remaining(db))

    # ── [6] 老参数（date_from/date_to）仍然可用 ────────────
    print("[6] 兼容：date_from/date_to 老调用方式不变")
    build_db(db)
    res3 = srv._danmaku_clear_blocking(db, "2026-06-01", "2026-06-03", None)
    left = remaining(db)
    ok("区间 [06-01,06-03] 删了 3 条", int(res3.get("deleted") or 0) == 3, res3)
    ok("06-05 / 06-06 未受影响",
       {"弹幕-2026-06-05", "弹幕-2026-06-06"} <= left, left)

    # ── [6b] 端点接线：`dates=` 真的被端点接住了 ────────────
    # 上面几组都是直接调 blocking 函数，绕过了 FastAPI 的参数解析 ——
    # 如果端点忘了接 `dates`，前端发什么都白搭，而那些断言仍然全绿。
    print("[6b] 端点层：dates= 参数真的生效")
    import asyncio as _aio

    build_db(db)
    replies = _aio.run(srv.api_room_danmaku_clear_dates(
        ROOM, dates="2026-06-01,2026-06-05"))
    left = remaining(db)
    ok("端点删了 2 条（按 dates 精确）", int(replies.get("deleted") or 0) == 2, replies)
    ok("端点也没动中间没勾的日子",
       {"弹幕-2026-06-02", "弹幕-2026-06-03", "弹幕-2026-06-06"} <= left, left)

    csv_resp = _aio.run(srv.api_room_danmaku_export_dates(
        ROOM, dates="2026-06-02,2026-06-06"))
    raw_body = getattr(csv_resp, "body", b"")
    body_txt = bytes(raw_body).decode("utf-8", "replace")
    # **CSV 必须带 UTF-8 BOM**：Windows 上双击用 Excel 打开时，没有 BOM 就按系统 ANSI
    # 代码页（简中 = GBK）解释，中文全是乱码。断言直接看字节，不看解码结果 ——
    # `decode("utf-8-sig")` 会把 BOM 悄悄吃掉，看起来和没有一样。
    ok("导出的 CSV 带 UTF-8 BOM（Excel 打开不乱码）",
       bytes(raw_body).startswith(bytes([0xEF, 0xBB, 0xBF])),
       repr(bytes(raw_body)[:3]))
    plain = body_txt.lstrip(chr(0xFEFF))
    if not plain.startswith("时间"):
        print("        ↳ 导出返回不是 CSV：", body_txt[:200])
    rows = [ln for ln in body_txt.splitlines()[1:] if ln.strip()]
    ok("导出端点按 dates 精确过滤（2 行）", len(rows) == 2, len(rows))
    # Content-Disposition 只能放 latin-1 —— 中文文件名会让整个导出 500。
    # 这是本轮自己引入又自己抓到的 bug（`{n}段选中日期`），留一条断言守住。
    cd = ""
    try:
        cd = csv_resp.headers.get("content-disposition", "")
    except Exception:
        pass
    ok("导出文件名是 ASCII 可编码的", bool(cd) and cd.isascii(), cd)
    ok("端点 csv 返回 200（不是 JSON 错误）", plain.startswith("时间"), body_txt[:80])

    # ── [7] 结构：前端不许再取 min/max ─────────────────────
    print("[7] 前端结构断言")
    SRC = (ROOT / "app" / "web" / "server.py").read_text(encoding="utf-8")
    ok("列表按 dates= 发", "&dates=${encodeURIComponent(sel.join(','))}" in SRC)
    ok("导出按 dates= 发", "danmaku/export?dates=${encodeURIComponent(sel.join(','))}" in SRC)
    ok("清空按 dates= 发", "danmaku/clear`;\n                if (sel.length) url += `?dates=" in SRC)
    ok("清空弹幕的 confirm 不再说「不可恢复」（有备份了）",
       "此操作不可恢复！`)) return;\n            danmakuErr.value" not in SRC)
    ok("三个端点都接了 dates 参数",
       SRC.count("dates: str = \"\"") >= 3, SRC.count("dates: str = \"\""))

    print()
    if FAILS:
        print(f"FAILED: {len(FAILS)}")
        for f in FAILS:
            print(" -", f)
        return 1
    print(f"DANMAKU DATES PRECISION OK ({N['ok']} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
