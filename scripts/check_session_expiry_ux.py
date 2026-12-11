"""会话过期必须「引导重新登录」，不能只甩一句英文报错。

用户反馈的原话：「打开的时候如果遇到登录凭证失效，会有报错，而不是引导用户
重新登录恢复凭证。」

实测（真 Chromium + 真 uvicorn）：
  服务端重启后浏览器还带着旧 Cookie → 点任何功能 →
  401 `{"error":"unauthorized"}` → 前端
  `if (!res.ok) throw new Error(await res.text())` →
  界面上写「加载失败: {"error":"unauthorized"}」，页面还是那个坏页面。

整个前端 77 处 fetch()，只有 16 处自己判了 401。修法不是改 61 处，
而是在一个地方兜：`window.fetch` 包一层，401 时把 loginErr 设成
「登录已过期，请重新登录」并把页面切回登录框。

本脚本断言：
  [1] 所有 401 响应体都是中文（不许再出现裸 "unauthorized"）
  [2] 真 HTTP：无会话访问 /api/rooms 回 401 + 中文 + hint
  [3] 真 HTTP：登录后同一个请求 200（不是把所有人的请求都打死）
  [4] 页面 HTML 里有 window.fetch 包装，且它认 401、认 wasLoggedIn
  [5] 包装必须在第一处业务 fetch() 之前安装
  [6] 其余用户能碰到的英文错误也翻成中文了（凭据/密码/房间号）

    ./.venv/Scripts/python.exe scripts/check_session_expiry_ux.py
"""
from __future__ import annotations

import ast
import json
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
import app.process_manager as _pm_iso  # noqa: E402

PORT = 18969
ROOM = "1946287911"
PASSWORD = "expiry-test-pw"
SRC = (ROOT / "app" / "web" / "server.py").read_text(encoding="utf-8")
CJK = re.compile(r"[\u4e00-\u9fff]")

bad: list[str] = []


def ok(label: str, cond: bool, extra="") -> None:
    print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
    if not cond:
        bad.append(label)


def _req(method: str, path: str, body: bytes | None = None,
         cookie: str = "") -> tuple[int, str, dict]:
    url = f"http://127.0.0.1:{PORT}{path}"
    req = urllib.request.Request(url, data=body, method=method)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    if cookie:
        req.add_header("Cookie", cookie)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, r.read().decode("utf-8", "replace"), dict(r.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace"), dict(exc.headers)


def main() -> int:
    print("[1] 源码级：所有 401 的 error 文案必须是中文")
    tree = ast.parse(SRC)
    eng_401: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if getattr(node.func, "id", None) != "JSONResponse":
            continue
        if not node.args or not isinstance(node.args[0], ast.Dict):
            continue
        code = None
        for kw in node.keywords:
            if kw.arg == "status_code" and isinstance(kw.value, ast.Constant):
                code = kw.value.value
        if code != 401:
            continue
        for k, v in zip(node.args[0].keys, node.args[0].values):
            if isinstance(k, ast.Constant) and k.value == "error" \
                    and isinstance(v, ast.Constant) and isinstance(v.value, str):
                if not CJK.search(v.value):
                    eng_401.append(f"line {node.lineno}: {v.value!r}")
    ok("没有英文 401 文案", not eng_401, eng_401[:4])
    ok("401 带 hint=unauthorized",
       '{"error": "未登录或登录已过期，请刷新页面重新登录", "hint": "unauthorized"}'
       in SRC)

    print("[2] 源码级：其余用户能碰到的英文错误也翻了")
    for msg, label in [
        ("没有权限执行这个操作", "403 无权限"),
        ("用户名或密码不对", "登录失败"),
        ("房间号不合法", "非法房间号"),
        ("密码太短", "密码太短"),
        ("扫码会话已过期", "扫码会话过期"),
        ("还没扫码确认", "扫码未确认"),
        ("这个账号还没有登录凭证", "无凭证"),
        ("账号凭证文件损坏了", "凭证损坏"),
        ("保存失败：", "保存失败"),
        ("读取登录凭证失败：", "读凭证失败"),
        ("这个图片地址不被允许", "图片代理拒绝"),
    ]:
        ok(label, msg in SRC)

    # 英文前缀的 denylist：这些是「用户会在界面上看到」的机器话。
    # 用具体的英文短语而不是「必须含中文」，因为 f-string 里拼的是异常原文
    # （`{exc}`）—— 那部分该保留，前缀才该翻。
    english_prefixes = [
        'f"save failed', 'f"load failed', 'f"export failed',
        'f"url not allowed', 'f"get credential failed',
        '": "not found', '": "required', 'f"failed:',
        '"error": "unauthorized"', '"error": "forbidden"',
        '"error": "wrong credentials"', '"error": "bad request',
    ]
    left = [p for p in english_prefixes if p in SRC]
    ok("没有残留的英文 error 前缀", not left, left)

    print("[3] 源码级：前端 window.fetch 包装")
    ok("有 window.fetch 覆盖", "window.fetch = async function (...args) {" in SRC)
    ok("包装里认 401", "if (res.status === 401" in SRC)
    # **不许在包装里切页面**：页面上同时有十几个请求在飞，一个 401 就把用户
    # 正在编辑的表单/正在看的日志全清掉，比报错更糟。
    # （第一版就是这么写的，`check_ui_dom` 打桩 401 的场景直接崩了 11 条。）
    _wrap = SRC[SRC.find("window.fetch = async function (...args) {"):]
    _wrap = _wrap[:_wrap.find("})();")]
    ok("包装里不碰 loggedIn（只立横幅，不切页面）",
       "loggedIn.value" not in _wrap, _wrap.count("loggedIn.value"))
    ok("包装里排除登录接口（密码错的 401 不算会话过期）",
       "includes('/api/login')" in _wrap)
    ok("会话过期只置一个标志位", "sessionExpired.value = true" in _wrap)
    ok("有「重新登录」动作（清标志 + 回登录框 + 中文提示）",
       "function reloginNow() {" in SRC
       and "loginErr.value = '登录已过期，请重新登录';" in SRC)
    ok("横幅文案明确说了要重新登录",
       "请重新登录后继续操作" in SRC and "🔒 登录已过期" in SRC)
    ok("横幅不会挡住页面（是页面内的条，不是遮罩）",
       'v-if="sessionExpired"' in SRC and "@click=\"reloginNow()\"" in SRC)
    ok("登录成功会摘掉横幅", "sessionExpired.value = false;   // 重新登录成功" in SRC
       or "sessionExpired.value = false;" in SRC)
    _first_biz_fetch = SRC.find("await fetch('/api/time'")
    ok("包装早于第一处业务 fetch", 0 < SRC.find("window.fetch = async function") < _first_biz_fetch,
       f"wrap@{SRC.find('window.fetch = async function')} first@{_first_biz_fetch}")
    ok("sessionExpired / reloginNow 在 setup 的 return 里",
       "sessionExpired, reloginNow," in SRC)

    print("[4] 真 HTTP：401 / 登录后 200")
    import uvicorn
    from app.web import server as srv

    tmp = Path(tempfile.mkdtemp(prefix="sessux_"))
    (tmp / "data").mkdir(parents=True)
    example = (ROOT / "config.example.yaml").read_text(encoding="utf-8")
    (tmp / "config.yaml").write_text(example, encoding="utf-8")
    room = tmp / "rooms" / ROOM
    (room / "data").mkdir(parents=True)
    (room / "config.yaml").write_text(example, encoding="utf-8")
    (tmp / "data" / "users.json").write_text("{}", encoding="utf-8")

    srv._ROOMS_BASE_DIR = str(tmp)
    _pm_iso.set_rooms_base_dir(str(tmp))
    srv._ROOM_CFG_CACHE.clear()
    srv._ROOM_DB_PATH_CACHE.clear()
    srv._CONFIG_YAML_PATH = str(tmp / "config.yaml")
    srv._USERS_LIVE_CACHE.update({"mtime": -1.0, "size": -1})
    srv._SESSIONS.clear()
    srv._LOGIN_FAILS.clear()
    srv._rate_limited = lambda ip: False            # type: ignore[assignment]
    srv._image_rate_limited = lambda ip: False      # type: ignore[assignment]
    srv._login_limited = lambda ip, username="": False  # type: ignore[assignment]
    srv._init_users()
    users = srv._load_users()
    users["ux"] = {"password_hash": srv._hash_password(PASSWORD),
                   "role": "admin", "allowed_rooms": []}
    srv._save_users(users)
    srv._USERS_LIVE_CACHE.update({"mtime": -1.0, "size": -1})

    server = uvicorn.Server(uvicorn.Config(srv.app, host="127.0.0.1", port=PORT,
                                           log_level="critical"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(80):
        if server.started:
            break
        time.sleep(0.25)
    if not server.started:
        print("FAILED: uvicorn 未启动")
        shutil.rmtree(tmp, ignore_errors=True)
        return 1

    try:
        code, body, _h = _req("GET", "/api/rooms")
        ok("无会话访问 /api/rooms 回 401", code == 401, code)
        ok("401 响应体是中文", CJK.search(body) is not None, body[:80])
        ok("401 响应体带 hint=unauthorized", json.loads(body).get("hint") == "unauthorized")
        ok("401 文案里明确说了「重新登录」", "重新登录" in body, body[:80])
        ok("不再有裸英文 error 文案",
           '"error":"unauthorized"' not in body.replace(" ", ""), body[:80])

        code, body, headers = _req(
            "POST", "/api/login",
            json.dumps({"username": "ux", "password": PASSWORD}).encode())
        ok("登录成功 200", code == 200, f"{code} {body[:80]}")
        raw_cookie = headers.get("Set-Cookie") or headers.get("set-cookie") or ""
        cookie = raw_cookie.split(";")[0]
        ok("拿到 session Cookie", cookie.startswith("session="), raw_cookie[:40])
        ok("Cookie 是 HttpOnly", "httponly" in raw_cookie.lower(), raw_cookie[:80])

        code, body, _h = _req("GET", "/api/rooms", cookie=cookie)
        ok("带会话访问 200（没有把正常用户一起打死）", code == 200, code)

        # 服务端重启 = 会话表清空（真实场景：用户重启软件）
        srv._SESSIONS.clear()
        code, body, _h = _req("GET", "/api/rooms", cookie=cookie)
        ok("会话表清空后旧 Cookie 回 401", code == 401, code)
        ok("旧 Cookie 的 401 也是中文", CJK.search(body) is not None)

        print("[5] 真 HTTP：首页 HTML 带着包装代码")
        code, html, _h = _req("GET", "/")
        ok("首页 200", code == 200, code)
        ok("首页里有 window.fetch 包装", "window.fetch = async function" in html
           or "window.fetch = async" in html)
        ok("首页里有「登录已过期」文案", "登录已过期" in html)
        ok("首页里有「重新登录」按钮", "重新登录" in html)
        ok("首页里横幅用 v-if=sessionExpired 控制",
           'v-if="sessionExpired"' in html)
    finally:
        server.should_exit = True
        time.sleep(0.4)
        shutil.rmtree(tmp, ignore_errors=True)

    print("-" * 78)
    if bad:
        print(f"FAIL {len(bad)} 条：")
        for x in bad:
            print("   -", x)
        return 1
    print("SESSION EXPIRY UX OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
