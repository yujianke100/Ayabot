"""全路由冒烟：把每一条路由都以管理员身份打一遍，任何 5xx 都算失败。

目的：抓「平时没人点、一调就 500」的接口 —— 前端 e2e 和针对性 check 脚本
都覆盖不到它们，只有枚举路由表才能发现。

（这轮就是用它对出来的：`POST /api/rooms/{不存在的id}/start` 返回
500「启动失败，请检查配置」，而 `restart` 更糟 —— 200 + {"ok": false}，
前端 `if (res.ok)` 会当成重启成功。）

    ./.venv/Scripts/python.exe scripts/check_all_routes.py
"""
import json
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path("C:/Users/shinshi/ayabot_dir/Ayabot")
sys.path.insert(0, str(ROOT))
import app.process_manager as _pm_iso
import uvicorn  # noqa: E402
from fastapi.routing import APIRoute  # noqa: E402
from app.web import server as srv  # noqa: E402

TOKEN = "smoke-admin"
PORT = 18943
ROOM = "1946287911"
GHOST = "9000000001"          # 不存在的房间：DELETE 打它，不碰真数据
GHOST_ACC = "9000000001"


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="smoke_"))
    (tmp / "data").mkdir(parents=True)
    room = tmp / "rooms" / ROOM
    (room / "data").mkdir(parents=True)
    (room / "config.yaml").write_text(
        (ROOT / "config.example.yaml").read_text(encoding="utf-8"), encoding="utf-8")

    from app.storage import GiftEvent, StatsStore
    st = StatsStore(str(room / "data" / "bot.db"))
    now = int(time.time())
    st.record_gift_event(GiftEvent(
        ts=now, month=StatsStore.month_of_ts(now), uid=42, uname="甲",
        event_type="SEND_GIFT", gift_name="辣条", gift_num=2, is_blind_box=False,
        blind_box_cost=0, actual_value=200, profit_value=0,
        raw_json=json.dumps({"total_coin": 200, "giftName": "辣条", "num": 2})))
    st.record_danmaku(ts=now, uid=42, uname="甲", content="测试")
    st.close()

    # 根 config.yaml 必须真实存在：general_config / llm_config / api_token 这些
    # 保存类接口都要写它，缺了会一律 500 —— 那是测试环境问题，会淹没真 bug
    (tmp / "config.yaml").write_text(
        (ROOT / "config.example.yaml").read_text(encoding="utf-8"), encoding="utf-8")

    srv._ROOMS_BASE_DIR = str(tmp)

    _pm_iso.set_rooms_base_dir(str(tmp))
    srv._ROOM_DB_PATH_CACHE.clear()
    srv._DB_PATH = str(tmp / "data" / "bot.db")
    srv._CONFIG_YAML_PATH = str(tmp / "config.yaml")
    srv._API_TOKEN = TOKEN
    srv._grant_session(TOKEN, "smoke", "admin", [])
    srv._rate_limited = lambda ip: False  # type: ignore[assignment]
    srv._GIFT_CACHE_BUILT = True
    srv._GIFT_PRICE_CACHE = {"辣条": (100, "silver")}

    cfg = uvicorn.Config(srv.app, host="127.0.0.1", port=PORT, log_level="critical")
    server = uvicorn.Server(cfg)
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(120):
        if getattr(server, "started", False):
            break
        time.sleep(0.1)

    today = time.strftime("%Y-%m-%d")
    # 每条路由用什么参数/方法去打（只读优先，破坏性只打不存在的对象）
    def concrete(method: str, path: str) -> tuple[str, str, dict | None]:
        p = (path
             .replace("{room_id}", ROOM if method == "GET" else GHOST)
             .replace("{uid}", GHOST_ACC)
             .replace("{name}", "favicon.ico"))
        body = None
        if method in ("POST", "PUT", "PATCH"):
            body = {}
            lo = p.lower()
            if "login" in lo:
                body = {"username": "ayabot", "password": "123456"}
            elif "/start" in lo or "/stop" in lo or "/restart" in lo:
                body = {"room_id": GHOST}
            elif "delete_old" in lo:
                body = {"date": today, "type": "gift"}
            elif "password" in lo:
                body = {"old_password": "", "new_password": ""}
            elif "verify" in lo:
                body = {}
            elif "nickname" in lo:
                body = {"nickname": "x"}
            elif "api_token" in lo:
                body = {}
            elif "stats_repair" in lo:
                body = {}
            elif "danmaku/clear" in lo:
                body = {}
            elif "import/danmaku-xml" in lo:
                body = None
        # 查询串按接口补最小必需参数
        qs = []
        if "ranking" in p or "guards" in p or "export_all" in p:
            qs.append(f"rStart={today}&rEnd={today}")
        if "user_gifts" in p:
            qs.append(f"uid=42&date={today}")
        if "user_dates" in p:
            qs.append("uid=42")
        if "danmaku_log" in p:
            qs.append(f"room_id={ROOM}")
        if "/ranking" in p and "rooms" not in p:
            qs.append(f"start={today}&end={today}")
        if "/guards" in p and "rooms" not in p:
            qs.append(f"rStart={today}&rEnd={today}")
        if p.endswith("/api/update/check"):
            qs.append("force=0")
        if qs:
            p = p + ("&" if "?" in p else "?") + "&".join(qs)
        return method, p, body

    routes = []
    for r in srv.app.routes:
        if not isinstance(r, APIRoute):
            continue
        for m in sorted(r.methods):
            if m in ("HEAD", "OPTIONS"):
                continue
            routes.append((m, r.path))
    routes.sort(key=lambda x: (x[0], x[1]))

    print(f"共 {len(routes)} 条路由，逐条以管理员身份调用")
    print("-" * 78)
    bad: list[tuple[str, str, int, str]] = []
    for method, path in routes:
        m, p, body = concrete(method, path)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"http://127.0.0.1:{PORT}{p}", data=data, method=m)
        req.add_header("Cookie", f"session={TOKEN}")
        req.add_header("Content-Type", "application/json")
        if p.endswith("import/danmaku-xml"):
            req.add_header("X-Filename", "probe.xml")
            req.data = b'<?xml version="1.0"?><i></i>'
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                code, text = resp.status, resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            code, text = exc.code, exc.read().decode("utf-8", "replace")
        except Exception as exc:  # noqa: BLE001
            code, text = 0, f"{type(exc).__name__}: {exc}"
        flag = ""
        if code >= 500 or code == 0:
            flag = "  <<< 500/异常"
            bad.append((method, p, code, text[:200]))
        print(f"  {code:3d}  {method:6s} {p[:70]:70s}{flag}")

    # ── 新房间：目录在、config 在，但**还没有 bot.db** ──────────────
    # 这是用户建完房间、还没开播时立刻打开详情页的真实状态：
    # 前端会并发打 ranking / all_dates / export_all / guards / danmaku/dates。
    # 这些 blocking 函数在「没有 gift_events 表」时是直接抛 OperationalError 的，
    # 靠端点层的 `except Exception` 兜成空结果 —— 所以必须端到端验一遍，
    # 万一谁把某个端点的兜底改了，用户看到的就是一屏报错。
    print("\n新房间（目录在、还没有 bot.db）：")
    # 上面的路由枚举里**包含 `/api/logout`**，跑完当前会话就没了。
    # 不重新发一个，这一节会全部 401 —— 而 401 < 500，会被当成"通过"（实测假绿）。
    srv._grant_session(TOKEN, "smoke", "admin", [])
    fresh = "888001"
    (tmp / "rooms" / fresh / "data").mkdir(parents=True, exist_ok=True)
    (tmp / "rooms" / fresh / "config.yaml").write_text(
        (ROOT / "config.example.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    fresh_paths = [
        f"/api/rooms/{fresh}/ranking",
        f"/api/rooms/{fresh}/all_dates",
        f"/api/rooms/{fresh}/export_all",
        f"/api/rooms/{fresh}/guards",
        f"/api/rooms/{fresh}/danmaku/dates",
        f"/api/rooms/{fresh}/imports",
        f"/api/rooms/{fresh}/stats_check",
        f"/api/rooms/{fresh}/config",
        f"/api/rooms/{fresh}/user_gifts?uid=1&date={today}",
        f"/api/rooms/{fresh}/user_dates?uid=1",
    ]
    for pth in fresh_paths:
        req = urllib.request.Request(f"http://127.0.0.1:{PORT}{pth}",
                                     headers={"Cookie": f"session={TOKEN}"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                code, text = r.status, r.read(300).decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            code, text = exc.code, exc.read(300).decode("utf-8", "replace")
        print(f"  {code}  {pth.split('?')[0]}   {text[:60]}")
        # 必须是 200：401 说明会话/ACL 出问题，404 说明房间没被认出来 ——
        # 两者都 < 500，只判「不是 5xx」会把它们放过去（实测就是全 401 还报 OK）。
        if code != 200:
            bad.append(("GET", pth, code, text))

    # ── 带 body 的请求被中间件早返回时，必须给状态码而不是 RST ──────────
    # 这个脚本以前偶发 FLAKY，报的就是
    #   ConnectionResetError: [WinError 10054] 远程主机强迫关闭了一个现有的连接
    # 根因：鉴权中间件在没读完请求体时就返回 401/403，uvicorn 随后关连接 →
    # 客户端拿到 RST。实测无会话 POST 200KB body：12 次里 10 次是 RST，
    # 也就是说**用户登录过期后点任何「保存/启动」按钮，浏览器显示的是网络错误**，
    # 根本看不到「请重新登录」。
    print("\n中间件早返回 + 带 body：必须给状态码，不许 RST")
    big = b'{"pad":"' + b"x" * 200_000 + b'"}'
    rst: list[str] = []
    codes_seen: dict[int, int] = {}
    for i in range(8):
        req = urllib.request.Request(f"http://127.0.0.1:{PORT}/api/rooms",
                                     data=big, method="POST")
        req.add_header("Content-Type", "application/json")
        # 交替：完全不带会话 / 带一个不存在的会话（两条不同的 401 路径）
        if i % 2:
            req.add_header("Cookie", "session=definitely-not-a-real-token")
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                code, text = r.status, r.read(200).decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            try:
                code, text = exc.code, exc.read(200).decode("utf-8", "replace")
            except Exception as e2:  # noqa: BLE001
                code, text = exc.code, f"BODY-{type(e2).__name__}: {e2}"
        except Exception as exc:  # noqa: BLE001
            code, text = 0, f"{type(exc).__name__}: {exc}"
        codes_seen[code] = codes_seen.get(code, 0) + 1
        if code == 0 or code != 401:
            rst.append(f"#{i} -> {code} {text[:80]}")
    print(f"  8 次结果: {codes_seen}")
    if rst:
        bad.append(("POST", "/api/rooms（无会话 + 200KB body）", 0, "; ".join(rst[:3])))
    # 有效会话 + 同一个 body 仍然要能正常走完（别为了丢 body 把正常请求也断了）
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}/api/rooms", data=big, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Cookie", f"session={TOKEN}")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            ok_code = r.status
    except urllib.error.HTTPError as exc:
        ok_code = exc.code
    except Exception as exc:  # noqa: BLE001
        ok_code = 0
        print(f"  有效会话 POST 异常: {type(exc).__name__}: {exc}")
    print(f"  有效会话 + 200KB body -> {ok_code}（400 = 参数校验，正常）")
    if ok_code != 400:
        bad.append(("POST", "/api/rooms（有效会话）", ok_code, "应当 400"))

    server.should_exit = True
    print("-" * 78)
    if bad:
        print(f"发现 {len(bad)} 个 500/异常：")
        for method, p, code, text in bad:
            print(f"\n  [{code}] {method} {p}")
            print(f"      {text[:300]}")
        shutil.rmtree(tmp, ignore_errors=True)
        return 1
    shutil.rmtree(tmp, ignore_errors=True)
    print("ROUTE SMOKE OK：没有任何接口返回 5xx")
    return 0


if __name__ == "__main__":
    sys.exit(main())
