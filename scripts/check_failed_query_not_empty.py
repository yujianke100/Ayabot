"""「查库失败」不能长得像「没有数据」。

三个只读接口以前都是裸 `except Exception: return []`：

    /api/rooms/{id}/user_gifts    某个用户某天的礼物明细
    /api/rooms/{id}/user_dates    某个用户有数据的日期（导出页日历）
    /api/rooms/{id}/all_dates     整个房间有数据的日期（导出页日历）

库损坏、文件被别的进程独占、磁盘权限变了 —— 任何一种失败都返回 200 + `[]`，
前端于是显示「暂无记录」/「这个月一条都没有」。用户看到的现象和「统计真的丢了」
一模一样，而日志里**一个字都没有**（`user_gifts` / `user_dates` 连 warning 都没打）。

现在三个接口失败时返回 500 + `{"error": "..."}`，并且都写 warning 日志；
导出页日历也会把原因显示在 errExport 里，而不是静默全灰。

    ./.venv/Scripts/python.exe scripts/check_failed_query_not_empty.py
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import app.process_manager as _pm_iso

ROOM = "1946287911"
PORT = 18866
TOKEN = "failedquery-token"


def main() -> int:
    fails: list[str] = []

    def ok(label: str, cond: bool, extra=None) -> None:
        print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra is not None else ""))
        if not cond:
            fails.append(label)

    import uvicorn
    import yaml
    from app.web import server as srv

    tmp = Path(tempfile.mkdtemp(prefix="failedq_"))
    try:
        room = tmp / "rooms" / ROOM
        (room / "data").mkdir(parents=True)
        raw = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
        raw["room_display_id"] = int(ROOM)
        raw["storage"] = {"sqlite_path": "data/bot.db"}
        (room / "config.yaml").write_text(
            yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")

        # 重要的不是「库不存在」（那会被当成空），而是**存在但读不出来**
        bad_db = room / "data" / "bot.db"
        bad_db.write_bytes(b"this is definitely not a sqlite database" * 40)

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

        def get(path: str) -> tuple[int, str]:
            r = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}")
            r.add_header("Cookie", f"session={TOKEN}")
            try:
                with urllib.request.urlopen(r, timeout=30) as resp:
                    return resp.status, resp.read().decode("utf-8", "replace")
            except urllib.error.HTTPError as exc:
                return exc.code, exc.read().decode("utf-8", "replace")

        today = time.strftime("%Y-%m-%d")

        print("[1] 库读不出来时，三个接口必须报错而不是返回空")
        for path, label in (
            (f"/api/rooms/{ROOM}/all_dates", "all_dates"),
            (f"/api/rooms/{ROOM}/user_dates?uid=42", "user_dates"),
            (f"/api/rooms/{ROOM}/user_gifts?uid=42&date={today}", "user_gifts"),
        ):
            code, body = get(path)
            ok(f"{label} 返回 500（不是 200 + []）", code == 500, f"HTTP {code}")
            ok(f"{label} 响应里带 error 字段",
               '"error"' in body and len(body) < 2000, body[:100])
            # 关键：不能是一个裸空数组
            ok(f"{label} 不是空数组", body.strip() != "[]", body[:60])

        print("[2] 库正常时不能误报")
        # 换成合法空库
        bad_db.unlink()
        from app.storage import StatsStore
        st = StatsStore(str(bad_db))
        st.close()
        code, body = get(f"/api/rooms/{ROOM}/all_dates")
        ok("正常空库 → 200", code == 200, code)
        ok("正常空库 → 返回 []", json.loads(body) == [], body[:60])

        print("[3] 源码级：不能再有裸 `except: return []` 的三个端点")
        src = (ROOT / "app" / "web" / "server.py").read_text(encoding="utf-8")
        for fn in ("api_room_user_gifts", "api_room_user_dates"):
            i = src.find(f"async def {fn}(")
            j = src.find("\n@app.", i)
            body_txt = src[i:j if j > 0 else i + 4000]
            # 「失败时给 5xx」现在有两种合法写法：
            #   - 直接 `JSONResponse(..., status_code=500)`；
            #   - `_error_response(exc, ...)`（统一入口：数据库错误翻中文，
            #     日期错误给 400，其余给 500）。
            # 只认第一种会让一次正当重构被当成回归（实测就是这样假红的）。
            # 真正的行为在 [1] 段验过（库坏掉时确实是 500）。
            ok(f"{fn} 失败时返回 5xx",
               "status_code=500" in body_txt or "_error_response(exc" in body_txt,
               [ln.strip() for ln in body_txt.splitlines() if "except Exception" in ln][:2])
        ok("前端日历加载失败会提示用户",
           "读取有数据的日期失败" in src)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if fails:
        print(f"FAILED {len(fails)} 项: {fails}")
        return 1
    print("FAILED QUERY NOT EMPTY OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
