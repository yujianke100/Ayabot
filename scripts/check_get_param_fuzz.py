"""模糊测试：所有 GET 接口 × 一组敌意查询参数，找 500。

用户真的会这么干（或者浏览器书签/历史链接里留着旧参数）：
  - 日期框清空后残 `?rStart=&rEnd=`
  - 手改 URL 试一个 `?limit=999999999`
  - 从别处粘一个带 `%00` / 超长字符串的链接
  - `?uid=-1`、`?date=2026-13-45`（不存在的日期）

只要有一个 500，用户看到的就是「加载失败 / 后台报错」。

用法：./.venv/Scripts/python.exe scripts/fuzz_get_params.py [--verbose]
"""
from __future__ import annotations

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

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import app.process_manager as _pm_iso  # noqa: E402

PORT = 18951
ROOM = "1946287911"
TOKEN = "fuzz-admin"

#: 每个接口都会拿这些值把每个查询参数填一遍
HOSTILE = [
    "",
    "0",
    "-1",
    "-999999",
    "1e400",
    "Infinity",
    "NaN",
    "abc",
    "  ",
    "2026-13-45",
    "9999-12-31",
    "0000-00-00",
    "%00",
    "a" * 2000,
    "'; DROP TABLE gift_events; --",
    "1,2,3,,,",
    "[]",
    "{}",
    "true",
    "null",
]

#: 不参与（有副作用 / 会真的发网络请求）
SKIP = {
    "/api/proxy_image",
    "/api/logout",
    "/api/login",
    "/",
    "/favicon.ico",
    "/icon-192.png",
}


def main() -> int:
    verbose = "--verbose" in sys.argv
    import uvicorn
    from fastapi.routing import APIRoute
    from starlette.routing import Route

    from app.storage import GiftEvent, StatsStore
    from app.web import server as srv

    tmp = Path(tempfile.mkdtemp(prefix="fuzz_"))
    (tmp / "data").mkdir(parents=True)
    example = (ROOT / "config.example.yaml").read_text(encoding="utf-8")
    (tmp / "config.yaml").write_text(example, encoding="utf-8")
    room = tmp / "rooms" / ROOM
    (room / "data").mkdir(parents=True)
    (room / "config.yaml").write_text(example, encoding="utf-8")
    (tmp / "data" / "users.json").write_text("{}", encoding="utf-8")

    # 要有真数据，否则很多路径走的是「空库」分支，糊不到深处
    db = room / "data" / "bot.db"
    st = StatsStore(str(db))
    now = int(time.time())
    for i in range(120):
        st.record_gift_event(GiftEvent(
            ts=now - i * 3600, month=time.strftime("%Y-%m", time.localtime(now)),
            uid=1000 + (i % 5), uname=f"u{i % 5}", event_type="SEND_GIFT",
            gift_name="辣条", gift_num=1 + (i % 3), is_blind_box=0,
            blind_box_cost=0, actual_value=100, profit_value=0,
            raw_json=json.dumps({"total_coin": 100})))
    st.record_guard_event(ts=now - 7200, month=time.strftime("%Y-%m", time.localtime(now)),
                          uid=2001, uname="g", guard_level=3, guard_name="舰长",
                          months=1, price_coin=198000)
    st.record_danmaku(now - 60, 1001, "u1", "hello")
    st.close()

    srv._ROOMS_BASE_DIR = str(tmp)
    _pm_iso.set_rooms_base_dir(str(tmp))
    srv._ROOM_CFG_CACHE.clear()
    srv._ROOM_DB_PATH_CACHE.clear()
    srv._DB_PATH = str(db)
    srv._CONFIG_YAML_PATH = str(tmp / "config.yaml")
    srv._grant_session(TOKEN, "fuzz", "admin", [])
    srv._rate_limited = lambda *a, **k: False  # type: ignore[assignment]

    cfg = uvicorn.Config(srv.app, host="127.0.0.1", port=PORT, log_level="critical")
    server = uvicorn.Server(cfg)
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(160):
        if getattr(server, "started", False):
            break
        time.sleep(0.05)

    # 收集 GET 路由 + 查询参数名
    targets: list[tuple[str, list[str]]] = []
    for r in srv.app.routes:
        if not isinstance(r, (APIRoute, Route)):
            continue
        path = getattr(r, "path", "")
        methods = getattr(r, "methods", set()) or set()
        if "GET" not in methods:
            continue
        if path in SKIP or not path.startswith("/api/"):
            continue
        params = []
        di = getattr(r, "dependant", None)
        if di is not None:
            for q in getattr(di, "query_params", []):
                params.append(q.name)
        concrete = path.replace("{room_id}", ROOM)
        targets.append((concrete, params))

    print(f"GET 路由 {len(targets)} 条，每条把每个查询参数填 {len(HOSTILE)} 种敌意值")
    print("-" * 78)

    def get(url: str):
        req = urllib.request.Request(f"http://127.0.0.1:{PORT}{url}")
        req.add_header("Cookie", f"session={TOKEN}")
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                return r.status, r.read(200).decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            try:
                return e.code, e.read(300).decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                return e.code, ""
        except Exception as exc:  # noqa: BLE001
            return 0, f"{type(exc).__name__}: {exc}"

    bad: list[str] = []
    english: list[str] = []
    date_400: list[str] = []
    total = 0
    #: 这些英文片段说明「内部异常原文漏给了用户」—— 用户看不懂，也不知道
    #: 该改什么。以前 `/api/danmaku_log`、`danmaku/export`、`guards`、
    #: `export_all`、`ranking` 都会把 `time data 'abc' does not match
    #: format '%Y-%m-%d'` / `date value out of range` 原样回给前端。
    LEAKY = ("time data", "does not match format", "date value out of range",
             "Invalid isoformat", "Out of range float")
    for path, params in targets:
        # 先打一次「原样」（无参数），当作基线
        code, text = get(path)
        total += 1
        if code >= 500 or code == 0:
            bad.append(f"{path} (无参数) -> {code} {text[:100]}")
        for pname in params:
            is_date = "date" in pname.lower() or pname in ("rStart", "rEnd")
            for val in HOSTILE:
                qs = urllib.parse.urlencode({pname: val})
                url = f"{path}?{qs}" if "?" not in path else f"{path}&{qs}"
                code, text = get(url)
                total += 1
                if code >= 500 or code == 0:
                    bad.append(f"{path}?{pname}={val[:24]!r} -> {code} {text[:120]}")
                    if verbose:
                        print(f"  [{code}] {url[:120]}\n        {text[:150]}")
                for leak in LEAKY:
                    if leak in text:
                        english.append(f"{path}?{pname}={val[:16]!r} -> {leak}")
                        break
                # 日期参数传坏了 = 用户传错，必须是 400（不是 500、不是 422）
                if is_date and code == 500:
                    date_400.append(f"{path}?{pname}={val[:16]!r}")
    print(f"共发出 {total} 个请求")

    server.should_exit = True
    time.sleep(0.8)
    shutil.rmtree(tmp, ignore_errors=True)

    print("-" * 78)
    ok = True
    if bad:
        ok = False
        print(f"FAIL 发现 {len(bad)} 个 5xx/异常：")
        seen = set()
        for b in bad:
            key = b.split(" -> ")[0].split("?")[0] + b.split("?")[-1][:30] if "?" in b else b
            if key in seen:
                continue
            seen.add(key)
            print(f"  {b}")
    if date_400:
        ok = False
        print(f"FAIL 有 {len(date_400)} 个日期参数错误回了 500（应为 400）："
              f"{date_400[:4]}")
    if english:
        ok = False
        seen2 = set()
        print(f"FAIL 有 {len(english)} 处把内部异常原文漏给用户（应为中文 + 400）：")
        for e in english:
            key = e.split(" -> ")[1]
            if key in seen2:
                continue
            seen2.add(key)
            print(f"  {e}")
    if not ok:
        return 1
    print("FUZZ GET PARAMS OK：没有任何接口返回 5xx，也没有英文内部错误漏出去")
    return 0


if __name__ == "__main__":
    sys.exit(main())
