"""日期参数传坏了必须是 400 + 中文，不能 500，更不能静默变成「不限」。

用户会真实这么干：手改 URL、浏览器书签里留着旧参数、日期控件拖到很远的年份。
以前 5 个统计接口全部 500，其中两个还各有一层不同的错：

  - `/api/rooms/{id}/guards`、`/danmaku/export`、`/api/danmaku_log`：
    抛 `BadDateError` 被端点自己的 `except Exception` 接住 → **500**；
  - `/api/rooms/{id}/ranking`：只 catch `ValueError`，`9999-12-31` 加一天溢出
    抛的是 `OverflowError` → 500 + `date value out of range`；
  - `/api/rooms/{id}/export_all`：`except ValueError: lo = hi = None` ——
    **坏日期静默变成「不限」**，返回 200 + 整个房间的全部记录，而页面上写着
    「按所选日期导出」。多给的这批数据用户不会发现，也不会去核对。

本脚本断言：
  [1] 5 个接口 × 3 个值：非法日期 → 400，合法但很远的日期（9999-12-31）→ 200
  [2] 响应体里不许出现英文内部异常原文（time data / does not match format /
      date value out of range）
  [3] 结构：`day_range` 抛 `BadDateError` 而不是裸 ValueError/OverflowError；
      有全局 400 处理器；`_error_response` 认 BadDateError

    ./.venv/Scripts/python.exe scripts/check_bad_date_params.py
"""
import json
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path("C:/Users/shinshi/ayabot_dir/Ayabot")
sys.path.insert(0, str(ROOT))
PORT = 18963
ROOM = "1946287911"
TOKEN = "revdate"

PATHS = [
    (f"/api/rooms/{ROOM}/guards", "rStart"),
    (f"/api/rooms/{ROOM}/ranking", "rStart"),
    (f"/api/rooms/{ROOM}/export_all", "date_from"),
    (f"/api/rooms/{ROOM}/danmaku/export", "date_from"),
    ("/api/danmaku_log", "date_from"),
]
BAD = ["abc", "9999-12-31", "2026-13-45"]


def main() -> int:
    import uvicorn

    import app.process_manager as pm
    from app.storage import GiftEvent, StatsStore
    from app.web import server as srv

    tmp = Path(tempfile.mkdtemp(prefix="revdate_"))
    (tmp / "data").mkdir(parents=True)
    ex = (ROOT / "config.example.yaml").read_text(encoding="utf-8")
    (tmp / "config.yaml").write_text(ex, encoding="utf-8")
    room = tmp / "rooms" / ROOM
    (room / "data").mkdir(parents=True)
    (room / "config.yaml").write_text(ex, encoding="utf-8")
    (tmp / "data" / "users.json").write_text("{}", encoding="utf-8")
    db = room / "data" / "bot.db"
    st = StatsStore(str(db))
    st.record_gift_event(GiftEvent(
        ts=int(time.time()), month=time.strftime("%Y-%m"), uid=1, uname="u",
        event_type="SEND_GIFT", gift_name="辣条", gift_num=1, is_blind_box=0,
        blind_box_cost=0, actual_value=100, profit_value=0,
        raw_json=json.dumps({"total_coin": 100})))
    st.close()

    srv._ROOMS_BASE_DIR = str(tmp)
    pm.set_rooms_base_dir(str(tmp))
    srv._ROOM_CFG_CACHE.clear()
    srv._ROOM_DB_PATH_CACHE.clear()
    srv._DB_PATH = str(db)
    srv._CONFIG_YAML_PATH = str(tmp / "config.yaml")
    srv._grant_session(TOKEN, "t", "admin", [])
    srv._rate_limited = lambda ip: False  # type: ignore[assignment]

    cfg = uvicorn.Config(srv.app, host="127.0.0.1", port=PORT, log_level="critical")
    server = uvicorn.Server(cfg)
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(160):
        if getattr(server, "started", False):
            break
        time.sleep(0.05)

    def get(url: str):
        req = urllib.request.Request(f"http://127.0.0.1:{PORT}{url}")
        req.add_header("Cookie", f"session={TOKEN}")
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, r.read(400).decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            try:
                return e.code, e.read(400).decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                return e.code, ""
        except Exception as exc:  # noqa: BLE001
            return 0, type(exc).__name__

    LEAKY = ("time data", "does not match format", "date value out of range")
    bad: list[str] = []
    for path, pname in PATHS:
        for val in BAD:
            qs = urllib.parse.urlencode({pname: val})
            code, text = get(f"{path}?{qs}")
            # 9999-12-31 是合法日期（只是年份很远），要 200
            expect = 200 if val == "9999-12-31" else 400
            why = ""
            if code != expect:
                why = f"期望 {expect} 实际 {code}"
            for leak in LEAKY:
                if leak in text:
                    why += f" | 漏英文: {leak}"
            print(f"  {'OK  ' if not why else 'FAIL'} {path}?{pname}={val} -> {code} {text[:60]}")
            if why:
                bad.append(f"{path}?{pname}={val}: {why}")

    server.should_exit = True
    time.sleep(0.6)
    shutil.rmtree(tmp, ignore_errors=True)

    # ── [3] 结构 ──
    print("[3] 结构：BadDateError 是 ValueError 子类 + 全局 400 处理器")
    from app import tzutil as _tz

    src = (ROOT / "app" / "web" / "server.py").read_text(encoding="utf-8")
    # **查代码不能连注释一起查**：解释「以前这里是 lo = hi = None」的注释
    # 本身就会命中子串（实测这一条就是这么假红的）。去掉整行注释再匹配。
    code_only = chr(10).join(ln for ln in src.splitlines()
                             if not ln.lstrip().startswith("#"))
    checks = [
        ("BadDateError 是 ValueError 子类（老的 except ValueError 仍有效）",
         issubclass(_tz.BadDateError, ValueError)),
        ("注册了 BadDateError 的全局处理器",
         "@app.exception_handler(tzutil.BadDateError)" in src),
        ("_error_response 认 BadDateError（端点自己的 except 也要给 400）",
         "isinstance(exc, tzutil.BadDateError)" in src),
        ("day_range 把 OverflowError 也转成 BadDateError",
         "except OverflowError" in (ROOT / "app" / "tzutil.py").read_text(encoding="utf-8")),
        ("export_all 不再把坏日期当「不限」（旧的 lo = hi = None 兜底必须消失）",
         "lo = hi = None" not in code_only),
        ("多选日期有上限（防止几千个 SQL OR 子句）",
         "_MAX_DATE_SELECTIONS" in src),
    ]
    for label, cond in checks:
        print(f"  {'OK  ' if cond else 'FAIL'} {label}")
        if not cond:
            bad.append(f"结构: {label}")

    print()
    if bad:
        print(f"FAILED {len(bad)}: {bad[:4]}")
        return 1
    print("BAD DATE -> 400 OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
