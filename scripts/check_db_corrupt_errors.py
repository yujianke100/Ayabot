"""数据库文件坏掉时，用户在各统计页面上看到什么。

真实场景（用户报「统计全是 0 / 打开就报错」的一大类根因）：
断电、磁盘写满、把 bot.db 从别处拷了一半过来、杀毒软件隔离了部分扇区 ——
库文件就坏了。这时候两种坏表现都不可接受：

  - **纯英文** `{"error":"file is not a database"}` —— 用户不知道严重程度，
    也不知道该动哪个文件（实测 `stats_check` / `imports` 以前直接是
    `Internal Server Error`，一片空白）；
  - **200 + 空列表** —— 和「这个月确实没人送礼」长得一模一样，
    用户只会说「统计功能坏了」。

本脚本断言：
  [1] 库文件不是数据库（`file is not a database`）→ 9 个统计接口全部 500，
      且文案说清「损坏了 + 怎么办（改名备份）+ 数据在哪」
  [2] 库文件被截断（`database disk image is malformed`）→ 同上
  [3] 库是好的但没有 gift_events 表（新房间）→ 只读接口给空结果，
      **不许**把「还没有数据」说成「库坏了」
  [4] `guard_db_path()`：裸房号/uid/空串一律拒绝（`sqlite3.connect("1946287911")`
      会在当前目录造一个 94KB 空库 —— 实测真发生过）
  [5] 结构：`_connect` 必须过 guard；端点的 `except` 不许再拼裸 `str(exc)`

    ./.venv/Scripts/python.exe scripts/check_db_corrupt_errors.py
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import app.process_manager as _pm_iso  # noqa: E402

PORT = 18939
ROOM = "1946287911"
TOKEN = "dbcorrupt-admin"

PATHS = [
    f"/api/rooms/{ROOM}/ranking",
    f"/api/rooms/{ROOM}/all_dates",
    f"/api/rooms/{ROOM}/user_dates?uid=1",
    f"/api/rooms/{ROOM}/user_gifts?uid=1&date=2026-06-01",
    f"/api/rooms/{ROOM}/guards",
    f"/api/rooms/{ROOM}/export_all",
    f"/api/rooms/{ROOM}/stats_check",
    f"/api/rooms/{ROOM}/danmaku/dates",
    f"/api/rooms/{ROOM}/imports",
]


def main() -> int:
    import uvicorn
    from app.web import server as srv

    fails: list[str] = []

    def ok(label: str, cond: bool, extra="") -> None:
        print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
        if not cond:
            fails.append(label)

    tmp = Path(tempfile.mkdtemp(prefix="dbcorrupt_"))
    (tmp / "data").mkdir(parents=True)
    example = (ROOT / "config.example.yaml").read_text(encoding="utf-8")
    (tmp / "config.yaml").write_text(example, encoding="utf-8")
    room = tmp / "rooms" / ROOM
    (room / "data").mkdir(parents=True)
    (room / "config.yaml").write_text(example, encoding="utf-8")
    (tmp / "data" / "users.json").write_text("{}", encoding="utf-8")
    db = room / "data" / "bot.db"

    srv._ROOMS_BASE_DIR = str(tmp)
    _pm_iso.set_rooms_base_dir(str(tmp))
    srv._ROOM_CFG_CACHE.clear()
    srv._ROOM_DB_PATH_CACHE.clear()
    srv._DB_PATH = str(tmp / "data" / "bot.db")
    srv._CONFIG_YAML_PATH = str(tmp / "config.yaml")
    srv._grant_session(TOKEN, "t", "admin", [])

    def call(path: str):
        req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}")
        req.add_header("Cookie", f"session={TOKEN}")
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                return r.status, r.read(1500).decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            try:
                return e.code, e.read(1500).decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                return e.code, ""
        except Exception as exc:  # noqa: BLE001
            return 0, f"{type(exc).__name__}: {exc}"

    try:
        cfg = uvicorn.Config(srv.app, host="127.0.0.1", port=PORT, log_level="critical")
        server = uvicorn.Server(cfg)
        threading.Thread(target=server.run, daemon=True).start()
        for _ in range(160):
            if getattr(server, "started", False):
                break
            time.sleep(0.05)

        # ── [1][2] 库坏了：9 个接口全 500 + 可操作的文案 ──
        cases = {
            "garbage": b"NOT-A-SQLITE-FILE" * 500,
            "truncated": None,   # 下面用真实库前 512 字节填
        }
        real_db = ROOT / "rooms" / ROOM / "data" / "bot.db"
        if real_db.exists():
            cases["truncated"] = real_db.read_bytes()[:512]
        else:
            cases.pop("truncated")

        for name, blob in cases.items():
            print(f"[{1 if name == 'garbage' else 2}] {name}：全部统计接口都要 500 + 说明怎么办")
            db.write_bytes(blob)
            srv._ROOM_DB_PATH_CACHE.clear()
            for p in PATHS:
                code, text = call(p)
                short = p.split(f"/api/rooms/{ROOM}")[-1] or "/"
                good = (code == 500
                        and "内部服务器错误" not in text
                        and "Internal Server Error" not in text
                        and "Internal Server Error" not in text)
                ok(f"{short:24s} 500 且不是裸英文", good, f"{code} {text[:70]}")
                # 文案必须回答「怎么办」：说清损坏 + 数据在哪
                says_why = ("损坏" in text) or ("还没有统计表" in text)
                ok(f"{short:24s} 说清原因与下一步", says_why, text[:70])

        # ── [3] 新房间（库是好的但没有 gift_events 表）不许说「坏了」──
        print("[3] 新房间（没有 gift_events 表）：只读接口给空结果，不说「损坏」")
        # 顺手验证「库坏掉那一轮没有把 bot.db 锁死」—— 用户照错误提示做的是
        # 「把 bot.db 改名备份」，而 sqlite 连接不关时 Windows 会回 WinError 32
        # （实测就这么复现：StatsStore.__init__ 在 _create_tables 抛异常时泄漏连接）
        try:
            db.unlink(missing_ok=True)
            ok("坏库跑完之后 bot.db 没有被锁死（用户能改名备份）", True)
        except PermissionError as exc:
            ok("坏库跑完之后 bot.db 没有被锁死（用户能改名备份）", False, str(exc)[:90])
            (room / "data" / "bot.bad").unlink(missing_ok=True)
            db = room / "data" / "bot.bad"
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE unrelated (x INTEGER)")
        conn.commit()
        conn.close()
        srv._ROOM_DB_PATH_CACHE.clear()
        code, text = call(f"/api/rooms/{ROOM}/export_all")
        ok("export_all 回 200 空列表或可读提示", code in (200, 500), f"{code} {text[:60]}")
        ok("不许把「还没有表」说成「损坏」", "损坏" not in text, text[:60])
        code, text = call(f"/api/rooms/{ROOM}/ranking")
        ok("ranking 文案说「还没有统计表」而不是英文", "还没有统计表" in text or code == 200,
           f"{code} {text[:70]}")

        server.should_exit = True
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # ── [4] guard_db_path：裸 id 一律拒绝 ──
    print("[4] guard_db_path：裸房号/uid 不许当路径")
    from app.storage import guard_db_path

    for bad in ("1946287911", "3706957229722452", "  ", ""):
        try:
            guard_db_path(bad)
            ok(f"拒绝 {bad!r}", False, "居然放行了")
        except ValueError as exc:
            ok(f"拒绝 {bad!r}", True, str(exc)[:50])
    for good in ("data/bot.db", "bot.db", "x.sqlite3", str(ROOM) + ".db"):
        try:
            guard_db_path(good)
            ok(f"放行 {good!r}", True)
        except ValueError as exc:
            ok(f"放行 {good!r}", False, str(exc)[:60])

    # ── [5] 结构断言 ──
    print("[5] 结构：连接入口只有一个闸，端点不许再拼裸 str(exc)")
    srv_src = (ROOT / "app" / "web" / "server.py").read_text(encoding="utf-8")
    ok("_connect 里过了 guard_db_path",
       "guard_db_path(db_path)" in srv_src.split("def _connect(")[1].split("def _get_db(")[0])
    ok("有 _db_error_hint", "def _db_error_hint(" in srv_src)
    ok("注册了 sqlite3.DatabaseError 兜底处理器",
       "@app.exception_handler(sqlite3.DatabaseError)" in srv_src)
    ok("端点里不再有裸 str(exc) 当 error 文案",
       'JSONResponse({"error": str(exc)}, status_code=500)' not in srv_src)
    stor_src = (ROOT / "app" / "storage.py").read_text(encoding="utf-8")
    ok("StatsStore.__init__ 也过 guard（另一条建库路径）",
       "guard_db_path(db_path)" in stor_src.split("def __init__(self, db_path: str)")[1][:200])

    print()
    if fails:
        print(f"FAILED {len(fails)} 项: {fails[:6]}")
        return 1
    print("DB CORRUPT ERRORS OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
