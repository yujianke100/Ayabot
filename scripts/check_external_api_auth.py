"""外部 API 鉴权 + 查询参数形式的房间 ACL。

本轮（第 58 轮）实测发现的两个**真实绕过**：

1. **空 token 绕过外部 API 鉴权**
   `_verify_api_token()` 以前是 `web_ui.get("api_token") == token`。
   房间配置里 `api_enabled: true` 但 `api_token` 为空（用户手改 config.yaml、
   或从旧版本带过来的配置）时，比较退化成 `"" == ""` → 真。
   于是**不带任何 token** 访问 `/api/external/ranking?room_id=X` 返回 200 +
   完整统计（X 是公开的直播间号）。实测确认过。
   顺带：这个 room_id 来自**查询参数**，`rooms/<room_id>/config.yaml` 直接拼路径，
   `?room_id=../rooms/B` 能让 token 校验去读任意房间的配置（实测也通过）。

2. **查询参数 room_id 不受房间 ACL 约束（IDOR）**
   中间件只从**路径**里提 room_id。`allowed_rooms=[A]` 的主播账号访问
   `GET /api/danmaku_log?room_id=B` 拿到 B 房间的完整弹幕（实测 200 + 对方数据），
   `../rooms/B` 这种穿越同样通。

用法: ./.venv/Scripts/python.exe scripts/check_external_api_auth.py
"""
from __future__ import annotations

import hashlib
import http.cookiejar
import json
import os
import shutil
import sys
import urllib.error
import urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SCRATCH = Path("C:/Users/shinshi/AppData/Local/hermes/cache/scratch/ext_api_auth")
PORT = 18097
FAILS: list[str] = []
N = {"ok": 0}


def ok(name: str, cond: bool, extra=None) -> None:
    if cond:
        N["ok"] += 1
        print(f"  OK   {name}")
    else:
        FAILS.append(name)
        print(f"  FAIL {name}" + ("" if extra is None else f" -> {extra!r}"))


def sha(pw: str) -> str:
    return hashlib.sha256(pw.encode("utf-8")).hexdigest()


def write_room_config(preview: Path, room: str, *, enabled: bool, token: str,
                      source_room: str = "1946287911") -> None:
    """在隔离部署里造一个房间配置（以真实房间 config 为模板）。"""
    src = yaml.safe_load((ROOT / "rooms" / source_room / "config.yaml").read_text(encoding="utf-8"))
    src["room_display_id"] = int(room)
    src["storage"] = {"sqlite_path": "data/bot.db"}
    src["auth"] = dict(src.get("auth") or {}, credential_store_path="data/credential.json")
    src["web_ui"] = dict(src.get("web_ui") or {}, username="preview", password="preview123",
                         api_enabled=enabled, api_token=token)
    d = preview / "rooms" / room
    (d / "data").mkdir(parents=True, exist_ok=True)
    (d / "config.yaml").write_text(
        yaml.safe_dump(src, allow_unicode=True, sort_keys=False), encoding="utf-8")


def main() -> int:
    from app.storage import StatsStore

    if SCRATCH.exists():
        shutil.rmtree(SCRATCH)
    SCRATCH.mkdir(parents=True, exist_ok=True)
    preview = SCRATCH / "preview_root"
    A, B = "1946287911", "2000000002"

    # 房间 A：开启外部 API 但**密钥为空**（触发本轮的绕过）
    write_room_config(preview, A, enabled=True, token="")
    # 房间 B：只有它有真实密钥
    write_room_config(preview, B, enabled=True, token="B-REAL-KEY-0123456789")

    os.environ["AYABOT_PREVIEW_ROOT"] = str(preview)
    os.environ["AYABOT_PORT"] = "0"

    from app.config import load_config
    from app.web import server as srv

    cfg_path = preview / "rooms" / A / "config.yaml"
    srv.init_app(load_config(str(cfg_path)), config_path=str(cfg_path))
    srv._rate_limited = lambda ip: False  # type: ignore[assignment]
    srv._init_users()

    # 两个房间各写一条弹幕，用来判断「到底读到了谁的数据」
    for rid, text in ((A, "A房间的弹幕"), (B, "B房间的弹幕")):
        st = StatsStore(str(preview / "rooms" / rid / "data" / "bot.db"))
        st.record_danmaku(ts=1795940000, uid=1, uname="甲", content=text, max_entries=500)
        st.close()


    # ── 起真 uvicorn（本机没有 httpx，TestClient 用不了）──────────
    import threading
    import time

    import uvicorn

    now = time.time()
    LIM_TOK, ADM_TOK = "tok-limited", "tok-admin"
    srv._SESSIONS[LIM_TOK] = (now + 3600, "limited", "streamer", [A])
    srv._SESSIONS[ADM_TOK] = (now + 3600, "ayabot", "admin", [])
    LIM = {"Cookie": f"session={LIM_TOK}"}
    ADM = {"Cookie": f"session={ADM_TOK}"}

    cfg_server = uvicorn.Config(srv.app, host="127.0.0.1", port=PORT, log_level="critical")
    server = uvicorn.Server(cfg_server)
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(150):
        if getattr(server, "started", False):
            break
        time.sleep(0.1)
    if not server.started:
        print("FAILED: uvicorn 没起来")
        return 1

    def call(path: str, headers: dict | None = None, body: dict | None = None):
        req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}")
        if body is not None:
            req.data = json.dumps(body).encode()
            req.add_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            r = urllib.request.urlopen(req, timeout=10)
            return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def jget(path: str, headers: dict | None = None) -> tuple[int, dict]:
        st, raw = call(path, headers)
        try:
            return st, json.loads(raw)
        except Exception:
            return st, {"_raw": raw[:120].decode("utf-8", "replace")}

    print("[1] 空密钥不许通过（本轮的核心 bug）")
    for label, qs in (
        ("不带 token", f"?room_id={A}"),
        ("显式空 token", f"?room_id={A}&token="),
        ("只有空格", f"?room_id={A}&token=%20"),
    ):
        st, raw = call("/api/external/ranking" + qs)
        ok(f"{label} -> 401（以前是 200 + 全部统计）", st == 401, (st, raw[:80]))
    for path, label in (
        (f"/api/external/user_stats?room_id={A}&uid=1", "user_stats"),
        (f"/api/external/room_stats?room_id={A}", "room_stats"),
    ):
        st, raw = call(path)
        ok(f"{label} 不带 token -> 401", st == 401, st)

    print("[2] 正确密钥仍然可用；错误密钥不行")
    BKEY = "B-REAL-KEY-0123456789"
    st, raw = call(f"/api/external/ranking?room_id={B}&token={BKEY}")
    ok("房间 B 用自己的密钥 -> 200", st == 200, (st, raw[:80]))
    st, _ = call(f"/api/external/ranking?room_id={B}&token=wrong")
    ok("房间 B 错误密钥 -> 401", st == 401, st)
    st, _ = call(f"/api/external/ranking?room_id={A}&token={BKEY}")
    ok("拿 B 的密钥查 A（A 没密钥）-> 401", st == 401, st)
    st, _ = call(f"/api/external/ranking?room_id={B}",
                 {"Authorization": f"Bearer {BKEY}"})
    ok("Authorization: Bearer 也可以", st == 200, st)

    print("[3] room_id 非法标识符：不读目录外的配置")
    # 用百分号编码表示，别在 Python 字面量里写反斜杠（`"a"` 里的 `` 是退格，
    # urllib 会直接抛 InvalidURL —— 那是测试写错，不是服务器拒绝）
    # **必须同时用字面量斜杠和 %2F 两种写法**。
    # 上一版只用了 `%2F`：实测 Starlette 的 query_params 不会把 `%2F` 还原成
    # `/`，于是路径根本穿越不了 —— 去掉全部校验它照样是 401，断言「绿」得毫无意义
    # （又一次「因为错误的原因通过」）。字面量 `../rooms/B` 才真的会跳目录。
    # 注意 `B` 是**真实房间号变量**：上一版这里写成了字面量 `"../rooms/B"`，
    # 指向的目录根本不存在 → 401「因为房间不存在」，而不是「因为被拒绝」。
    # 穿越目标必须指到真有配置的那个房间，断言才有意义。
    for bad in ("..", "../rooms", f"../rooms/{B}", "a/b", "a%5Cb", f"..%2Frooms%2F{B}"):
        st, raw = call(f"/api/external/ranking?room_id={bad}&token={BKEY}")
        ok(f"room_id={bad!r} -> 400/401（不穿越）", st in (400, 401), (st, raw[:70]))
        if st not in (400, 401):
            print(f"        ↳ 实际 {st}: {raw[:100]!r}")

    print("[4] 查询参数形式的房间 ACL（IDOR）")
    st, body = jget(f"/api/danmaku_log?room_id={A}", LIM)
    rows = body.get("rows") or []
    ok("读自己房间 A -> 200 且拿到 A 的弹幕",
       st == 200 and any("A房间" in str(x.get("content")) for x in rows),
       (st, str(rows)[:120]))

    st, raw = call(f"/api/danmaku_log?room_id={B}", LIM)
    ok("读别人的房间 B -> 403（以前 200 + 对方弹幕）", st == 403, (st, raw[:80]))
    st, _ = call(f"/api/danmaku_log?room_id=../rooms/{B}", LIM)
    ok("穿越 ../rooms/B -> 400/403", st in (400, 403), st)
    st, _ = call("/api/danmaku_log", LIM)
    ok("不传 room_id（会读全局库）-> 403", st == 403, st)

    print("[5] 管理员不受影响")
    st, body = jget(f"/api/danmaku_log?room_id={B}", ADM)
    rows = body.get("rows") or []
    ok("管理员读任意房间 -> 200 且拿到 B 的弹幕",
       st == 200 and any("B房间" in str(x.get("content")) for x in rows),
       (st, str(rows)[:120]))

    print("[6] 结构：这些校验不许被「顺手简化」掉")
    SRC = (ROOT / "app" / "web" / "server.py").read_text(encoding="utf-8")
    verify = SRC.split("def _verify_api_token")[1].split("@app.get")[0]
    ok("空 token 早退", "if not token:" in verify and "return False" in verify)
    ok("房间密钥要求非空", "web_ui.get(\"api_enabled\") and expected and" in verify)
    ok("用常量时间比较", "secrets.compare_digest(str(_API_TOKEN), token)" in verify
       and "secrets.compare_digest(expected, token)" in verify)
    ok("token 校验前先验 room_id", "if not _valid_ident(room_id):" in verify)
    ok("中间件校验查询参数 room_id", 'qs_room = request.query_params.get("room_id", "")' in SRC)
    ok("danmaku_log 端点自己也判一次", 'path 里的 room_id 必须在自己名下' in SRC
       or "room_id not in set(allowed or [])" in SRC)
    # 只在**返回语句**上断言，不要断言整份源码 —— 函数 docstring 里引用了
    # 旧文案（"以前返回的是「外部查询已禁用」"），那种「带引号的解释」会把
    # 一条 grep 断言永远压红（上一版就是这么红的）。
    ok("清空密钥不再把旧文案当返回值",
       '"message": "API Key 已清空，外部查询已禁用"' not in SRC
       and "rooms_with_api" in SRC)
    # 更强的一条：真调一次，看它说的是不是实话
    st, raw = call("/api/external/clear_key", ADM, body={})
    try:
        payload = json.loads(raw)
    except Exception:
        payload = {}
    ok("清空全局密钥后如实报出还开着的房间",
       st == 200 and payload.get("ok") is True
       and B in (payload.get("rooms_with_api") or [])
       and "房间" in str(payload.get("message") or ""),
       (st, payload))

    print("[7] 空密码不许登录（同类错误：空 secret 被当成「匹配」）")
    orig_users, orig_pass = srv._load_users, srv.AUTH_PASS
    try:
        srv._load_users = lambda: {}          # 模拟 users.json 缺失 → 走旧配置分支
        srv.AUTH_USER = "ayabot"
        srv.AUTH_PASS = ""
        st, _ = call("/api/login", body={"username": "ayabot", "password": ""})
        ok("配置里密码为空 + 用空密码登录 -> 403", st == 403, st)
        st, _ = call("/api/login", body={"username": "ayabot", "password": "x"})
        ok("配置里密码为空 + 任意密码 -> 403", st == 403, st)
        srv.AUTH_PASS = "realpass"
        st, _ = call("/api/login", body={"username": "ayabot", "password": "realpass"})
        ok("有密码时正常登录 -> 200", st == 200, st)
    finally:
        srv._load_users = orig_users
        srv.AUTH_PASS = orig_pass

    print("[8] 审计：所有「room_id 不在路径里」的端点都必须自己校验")
    # 中间件只从**路径**里取房间号。任何把 room_id 放在查询参数/请求体里的端点，
    # 天然绕开房间 ACL，必须自己 `_valid_ident` + 归属校验（或 token 校验）。
    # 这条审计是枚举式的：新增这类端点会自动被看见，不依赖有人记得加测试。
    import ast as _ast
    tree = _ast.parse(SRC)
    found = []
    for node in tree.body:
        if not isinstance(node, (_ast.AsyncFunctionDef, _ast.FunctionDef)):
            continue
        route = None
        for dec in node.decorator_list:
            if isinstance(dec, _ast.Call) and getattr(dec.func, "attr", "") in (
                    "get", "post", "put", "delete"):
                if dec.args and isinstance(dec.args[0], _ast.Constant):
                    route = dec.args[0].value
        if route is None:
            continue
        args = [a.arg for a in node.args.args + node.args.kwonlyargs]
        if "room_id" not in args or "{room_id}" in route:
            continue
        body = chr(10).join(SRC.splitlines()[node.lineno - 1: node.end_lineno])
        found.append((node.name, route, "_valid_ident(room_id)" in body,
                      "_verify_api_token" in body or "_get_current_role" in body))
    ok("枚举到的「room_id 在参数里」端点数量与预期一致", len(found) == 4,
       [f[0] for f in found])
    for name, route, has_ident, has_authz in found:
        ok(f"{route} 校验 room_id 且校验身份/归属", has_ident and has_authz,
           (has_ident, has_authz))

    print()
    if FAILS:
        print(f"FAILED: {len(FAILS)}")
        for f in FAILS:
            print(" -", f)
        return 1
    print(f"EXTERNAL API AUTH OK ({N['ok']} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
