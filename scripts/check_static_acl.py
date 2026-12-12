"""登录页能看见的每一个本地静态资源，未登录时都必须能取到（不许 302 到 /）。

## 为什么

`_auth_gate` 以前的白名单只有 `"/"`、`"/favicon.ico"`、`"/icon-192.png"`、
`"/vendor/"` 前缀。其余**非 /api** 路径在未登录时统一返回

    Response(302, content='<script>window.location.href="/"</script>')

登录页（`tab === 'help'`）里放了两个打赏二维码：

    <img src="/figs/alipay.jpg">
    <img src="/figs/wechat.png">

`<img>` 拿到 302 + 一坨 HTML 只会显示**裂图**。而 302 在日志里长这样：

    127.0.0.1:57798 - "GET /figs/alipay.jpg HTTP/1.1" 302

看图的人第一反应是「文件没打包进去 / exe 里丢了」，不会想到是鉴权挡的。

修法：把这两张静态图加进白名单（它们不带任何用户数据）。

## 这个脚本干什么

不靠手写白名单列表 —— 真的起 uvicorn，**匿名**请求 `/`，把返回的 HTML 里
所有 `src="/..."` / `href="/..."` 抠出来逐个匿名 GET，断言：

1. 不能是 302（更不能是 302 到 `/` 的 HTML）；
2. 图片要给 `image/*`，否则浏览器照样裂；
3. 同时确认鉴权没被放宽：`/api/general_config` 匿名仍然 401，
   `/api/proxy_image` 匿名仍然 401（它是开放代理 + SSRF 面，必须关着）。

    ./.venv/Scripts/python.exe scripts/check_static_acl.py
"""
from __future__ import annotations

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

fails: list[str] = []
PORT = 18975
TOKEN = "static-acl"


def ok(label: str, cond: bool, extra="") -> None:
    print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
    if not cond:
        fails.append(label)


def _get(path: str, cookie: str = "", timeout: int = 20):
    """返回 (status, content_type, body_bytes)。不自动跟随重定向。"""
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}")
    if cookie:
        req.add_header("Cookie", cookie)

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **kw):  # noqa: ANN002, ANN003, ANN204
            return None

    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, r.headers.get("Content-Type", ""), r.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("Content-Type", ""), exc.read()
    except OSError as exc:      # 连接被断开也算结果
        return 0, "", repr(exc).encode()


#: 从 HTML 里抠本地绝对路径引用（`src="/x"` / `href='/x'`）。
_REF_RE = re.compile(r"""(?:src|href)=["'](/[^"'?#{}]*)""")


def _local_refs(html: str) -> list[str]:
    out: list[str] = []
    for m in _REF_RE.finditer(html):
        p = m.group(1)
        if not p or p.startswith("/api/"):
            continue        # 接口另算（要求登录是对的）
        if p in out:
            continue
        out.append(p)
    return sorted(out)


def main() -> int:
    import app.process_manager as _pm
    import uvicorn
    from app.web import server as srv

    print("[1] 结构：白名单里必须有打赏二维码，且不能顺手把代理接口放开")
    src = (ROOT / "app" / "web" / "server.py").read_text(encoding="utf-8")
    m = re.search(r"_PUBLIC_STATIC = \(([^)]*)\)", src, re.S)
    ok("有 _PUBLIC_STATIC 元组（白名单是集中定义的一处）", bool(m))
    # 注意：只去引号和空白，**不能去斜杠** —— `strip('"/')` 会把 `"/"` 变成 `""`
    names = [x.strip().strip('"').strip() for x in (m.group(1).split(",") if m else [])]
    for want in ("/", "/favicon.ico", "/icon-192.png",
                 "/figs/alipay.jpg", "/figs/wechat.png"):
        ok(f"白名单含 {want}", want in names, names)
    ok("白名单不含 /api/proxy_image（开放代理必须要求登录）",
       "/api/proxy_image" not in names)

    print("[2] 真 HTTP：匿名取登录页，逐个资源必须能拿到")
    tmp = Path(tempfile.mkdtemp(prefix="staticacl_"))
    srv._ROOMS_BASE_DIR = str(tmp)
    _pm.set_rooms_base_dir(str(tmp))
    srv._ROOM_CFG_CACHE.clear()
    srv._grant_session(TOKEN, "staticacl", "admin", [])
    srv._rate_limited = lambda ip: False            # type: ignore[assignment]
    srv._image_rate_limited = lambda ip: False      # type: ignore[assignment]
    cfg = uvicorn.Config(srv.app, host="127.0.0.1", port=PORT, log_level="critical")
    server = uvicorn.Server(cfg)
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(80):
        if server.started:
            break
        time.sleep(0.25)
    try:
        if not server.started:
            ok("uvicorn 起来了", False)
            return 1
        ok("uvicorn 起来了", True)

        code, ctype, body = _get("/")
        ok("匿名 GET / 是 200", code == 200, code)
        html = body.decode("utf-8", "replace")
        refs = _local_refs(html)
        print(f"       HTML 里引用了 {len(refs)} 个本地路径：{refs}")
        ok("登录页确实引用了打赏二维码（否则这条测试没意义）",
           "/figs/alipay.jpg" in refs and "/figs/wechat.png" in refs, refs)

        blocked: list[str] = []
        for p in refs:
            c, ct, b = _get(p)
            if c == 302:
                blocked.append(f"{p}(302)")
                continue
            # 图片必须给 image/*，否则浏览器照样裂
            if p.endswith((".jpg", ".png", ".ico", ".svg", ".webp")):
                good = ct.startswith("image/") and b[:1] not in (b"<",)
                if not good:
                    blocked.append(f"{p}(type={ct!r},len={len(b)})")
                else:
                    ok(f"{p:28s} 拿到图片", True, f"{ct} {len(b)}B")
            elif c in (200, 204):
                ok(f"{p:28s} 可匿名获取", True, f"{c} {ct[:30]}")
            else:
                blocked.append(f"{p}({c})")
        ok("没有任何静态资源被鉴权挡成 302/错误类型", not blocked, blocked)

        print("[3] 鉴权没被放宽：接口仍然要求登录")
        for api in ("/api/general_config", "/api/proxy_image?url=https://i0.hdslb.com/a.jpg",
                    "/api/rooms", "/api/me"):
            c, _, _ = _get(api)
            ok(f"匿名 {api.split('?')[0]:24s} -> 401", c == 401, c)

        print("[4] 登录后同一批资源照样能取（没有反方向挡死）")
        c, _, _ = _get("/figs/alipay.jpg", cookie=f"session={TOKEN}")
        ok("已登录取二维码 200", c == 200, c)

        print("[5] 白名单是**精确匹配**，不是 `startswith('/figs/')`")
        # 未登录访问任何不在白名单里的非 /api 路径 → 302 回登录页（这是设计）。
        # 要紧的是不能为了图片顺手放开整个前缀：那样将来往 figs/ 放任何东西
        # （比如带用户信息的导出图）都会变成公开的。
        c, ct, b = _get("/figs/nope-not-here.jpg")
        ok("未登记的同前缀路径仍然 302（白名单是精确匹配）", c == 302, c)
        ok("302 的 body 不是 image/*", not ct.startswith("image/"), ct)
        ok("302 的 body 是回登录页的脚本", b"window.location" in b, b[:60])
    finally:
        server.should_exit = True
        time.sleep(0.4)
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if fails:
        print(f"FAILED {len(fails)} 项:")
        for f in fails:
            print("  -", f)
        return 1
    print("STATIC ACL OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
