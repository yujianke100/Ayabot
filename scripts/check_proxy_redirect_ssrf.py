"""`/api/proxy_image` 的重定向必须逐跳校验（SSRF 绕过）+ 302 不许带控制字符。

## 为什么

`_check_proxy_image_url()` 只校验**最初的** URL（scheme / host 白名单 / 禁 IP
字面量 / 禁 localhost）。而 `aiohttp` 的 GET **默认 `allow_redirects=True`**：

    /api/proxy_image?url=https://<白名单域名>/<一个开放重定向>

aiohttp 会跟到 `http://127.0.0.1:<port>/api/general_config`，把内网响应原样
返回给调用方 —— 白名单完全失效。这个接口对**所有已登录用户**开放
（主播账号也算），等于给他们一个能读内网任意 HTTP 服务的代理。

修法：`allow_redirects=False` + 手动跟随，**每一跳都跑 `_check_proxy_image_url`**，
最多 `_MAX_IMAGE_REDIRECTS` 跳。

另一半：失败时 `Response(status_code=302, headers={"Location": url})` 把
**外部输入原样放进响应头**。Starlette **不**校验 header 里的 CRLF
（实测 `raw_headers` 里原样保留 `b'...\\r\\nX-Injected: 1'`），
能不能挡住全看下游 http 解析器。现在先剔控制字符。

    ./.venv/Scripts/python.exe scripts/check_proxy_redirect_ssrf.py
"""
from __future__ import annotations

import asyncio
import shutil
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

fails: list[str] = []
PORT = 18971
ROOM = "1946287911"
TOKEN = "proxy-ssrf"


def ok(label: str, cond: bool, extra="") -> None:
    print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
    if not cond:
        fails.append(label)


def main() -> int:
    import app.process_manager as _pm_iso
    import uvicorn
    from app.web import server as srv

    print("[1] 白名单本身：内网 / IP 字面量 / 非 http(s) 必须拒")
    cases = [
        ("http://127.0.0.1:19810/api/general_config", "ip literal not allowed"),
        ("http://169.254.169.254/latest/meta-data/", "ip literal not allowed"),
        ("http://[::1]:19810/api/llm_config", "ip literal not allowed"),
        ("http://localhost:19810/", "localhost not allowed"),
        ("file:///etc/passwd", "scheme not allowed"),
        ("javascript:alert(1)", "scheme not allowed"),
        ("http://evil-hdslb.com/x.jpg", "host not allowed"),
        ("http://attacker.com/api/general_config", "host not allowed"),
    ]
    for url, want in cases:
        got = srv._check_proxy_image_url(url)
        ok(f"拒绝 {url[:52]:52s}", want in got, got)
    ok("放行正常 B站图床",
       srv._check_proxy_image_url("https://i0.hdslb.com/bfs/face/a.jpg") == "")
    ok("放行子域名", srv._check_proxy_image_url("https://x.hdslb.com/a.jpg") == "")

    print("[2] 结构：GET 必须 allow_redirects=False，且每跳都校验")
    src = (ROOT / "app" / "web" / "server.py").read_text(encoding="utf-8")
    ok("有 _fetch_image_checked", "async def _fetch_image_checked(" in src)
    ok("关闭了自动跟随", "allow_redirects=False" in src)
    ok("逐跳都跑白名单校验",
       src.count("_check_proxy_image_url(nxt)") >= 1)
    ok("有跳数上限常量", "_MAX_IMAGE_REDIRECTS = 3" in src)
    ok("重定向被拒时记日志并中止",
       "重定向被拒绝" in src and "_ImageFetchError(resp.status" in src)
    ok("302 的 Location 剔控制字符", '_CTRL_CHARS.sub("", str(url))' in src)

    print("[3] 端到端：假 session 里重定向到内网必须被拦")
    calls: list[str] = []

    class _Resp:
        def __init__(self, status: int, headers: dict, body: bytes = b"") -> None:
            self.status = status
            self.headers = headers
            self.content_type = "image/jpeg"
            self._body = body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a) -> None:
            return None

        @property
        def content(self):
            body = self._body

            async def _iter(n):
                yield body

            class _C:
                def iter_chunked(self, size):
                    return _iter(size)

            return _C()

    class _Sess:
        """模拟 aiohttp 的真实行为。

        **关键**：`allow_redirects` 缺失（默认 True）时，aiohttp 会**自己跟到内网
        并把内网响应返回给我们** —— 这里必须如实模拟，否则「拿掉
        allow_redirects=False」这条反向验证会假绿（实测第一次就假绿了：
        假 session 不管参数一律返回 302，代码跟不跟都一样）。

        只有显式 `allow_redirects=False` 时，302 才会原样交回来由
        `_fetch_image_checked` 自己逐跳校验。
        """

        def get(self, url, **kw):  # noqa: ANN201
            calls.append(url)
            if "127.0.0.1" in url or "localhost" in url:
                return _Resp(200, {}, b"SECRET-INTERNAL")
            if kw.get("allow_redirects") is False:
                return _Resp(302, {"Location": "http://127.0.0.1:19810/api/general_config"})
            # 默认自动跟随：直接给出内网的最终响应（这就是 SSRF 成功的样子）
            return _Resp(200, {}, b"SECRET-INTERNAL")

    async def _run() -> str:
        # 统一返回字符串：成功时把「拿到的内容」也带出来，否则
        # 「没有把内网内容交给调用方」这条断言在成功路径上没法检出
        # （out 是 tuple 时 `str in tuple` 永远为真 —— 实测假绿）。
        try:
            body, _ct = await srv._fetch_image_checked(_Sess(), "https://i0.hdslb.com/x.jpg")
            return f"fetched:{body[:40]!r}"
        except srv._ImageFetchError as e:
            return f"blocked:{e.status}:{e}"
        except Exception as e:  # noqa: BLE001
            return f"other:{type(e).__name__}:{e}"

    out = asyncio.run(_run())
    ok("重定向到 127.0.0.1 被拒绝", out.startswith("blocked:"), out)
    ok("只发了第一跳（没有真的去请求内网）",
       all("127.0.0.1" not in u for u in calls), calls)
    ok("没有把内网内容交给调用方", "SECRET-INTERNAL" not in out, out[:80])

    print("[4] 端到端：多跳后回到白名单要能通过（不能把正常 CDN 跳转也打死）")
    calls.clear()

    class _Sess2:
        def get(self, url, **kw):  # noqa: ANN201
            calls.append(url)
            if url.endswith("/final.jpg"):
                return _Resp(200, {}, b"IMG")
            return _Resp(301, {"Location": "https://i1.hdslb.com/final.jpg"})

    async def _run2() -> tuple[bytes, str] | str:
        try:
            return await srv._fetch_image_checked(_Sess2(), "https://i0.hdslb.com/x.jpg")
        except srv._ImageFetchError as e:
            return f"blocked:{e}"

    out2 = asyncio.run(_run2())
    ok("白名单内的跳转能跟到底", isinstance(out2, tuple) and out2[0] == b"IMG", out2)
    ok("跟了 2 跳", len(calls) == 2, calls)

    print("[5] 端到端：无限重定向必须停下来")
    calls.clear()

    class _Sess3:
        def get(self, url, **kw):  # noqa: ANN201
            calls.append(url)
            return _Resp(302, {"Location": "https://i0.hdslb.com/loop.jpg"})

    async def _run3() -> str:
        try:
            await srv._fetch_image_checked(_Sess3(), "https://i0.hdslb.com/x.jpg")
            return "NO_ERROR"
        except srv._ImageFetchError as e:
            return f"blocked:{e}"

    out3 = asyncio.run(_run3())
    ok("重定向环被上限拦住", out3.startswith("blocked:") and "次数过多" in out3, out3)
    ok("请求次数不超过上限+1", len(calls) <= srv._MAX_IMAGE_REDIRECTS + 1, len(calls))

    print("[6] 真 HTTP：302 的 Location 里没有控制字符")
    tmp = Path(tempfile.mkdtemp(prefix="ssrf_"))
    srv._ROOMS_BASE_DIR = str(tmp)
    _pm_iso.set_rooms_base_dir(str(tmp))
    srv._ROOM_CFG_CACHE.clear()
    srv._grant_session(TOKEN, "ssrf", "admin", [])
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
        else:
            evil = "https://i0.hdslb.com/a.jpg\r\nX-Injected: 1"
            q = urllib.parse.quote(evil, safe="")
            req = urllib.request.Request(
                f"http://127.0.0.1:{PORT}/api/proxy_image?url={q}",
                headers={"Cookie": f"session={TOKEN}"})
            try:
                with urllib.request.urlopen(req, timeout=20) as r:
                    hdrs = dict(r.headers)
                    code = r.status
                    r.read()
            except urllib.error.HTTPError as exc:
                code, hdrs = exc.code, dict(exc.headers)
            ok("带 CRLF 的 URL 不会造成响应头注入",
               "X-Injected" not in hdrs, list(hdrs)[:6])
            ok("请求有明确结果（不是连接被搞坏）", code in (200, 302, 400, 404),
               code)

            print("[7] 文件名里的外部输入：Content-Disposition 不许被注入")
            # `?dates=` 的**原文**会被拼进 `Content-Disposition`（head/tail），
            # 而 `_dates_to_ranges` 只跳过非法日期、不报错 —— 只要混一个合法日期，
            # 恶意串就原样进了响应头。Starlette 不校验 CRLF，实测
            # raw_headers 里原样保留。`date_from` / `date_to` 同理。
            from app.storage import StatsStore  # noqa: PLC0415

            room_dir = tmp / "rooms" / "1946287911"
            (room_dir / "data").mkdir(parents=True, exist_ok=True)
            (room_dir / "config.yaml").write_text(
                (ROOT / "config.example.yaml").read_text(encoding="utf-8"),
                encoding="utf-8")
            st = StatsStore(str(room_dir / "data" / "bot.db"))
            st.record_danmaku(ts=int(time.time()), uid=1, uname="甲", content="hi")
            st.close()
            srv._ROOM_DB_PATH_CACHE.clear()

            evil_parts = [
                ("dates", "2026-01-01," + chr(34) + chr(13) + chr(10) + "X-Injected: 1"),
                ("date_from", "2026-01-01" + chr(34) + chr(13) + chr(10) + "X-Injected: 1"),
                ("date_to", "2026-01-01" + chr(34) + chr(13) + chr(10) + "X-Injected: 1"),
            ]
            for param, evil in evil_parts:
                q = urllib.parse.urlencode({param: evil})
                req2 = urllib.request.Request(
                    f"http://127.0.0.1:{PORT}/api/rooms/1946287911/danmaku/export?{q}",
                    headers={"Cookie": f"session={TOKEN}"})
                try:
                    with urllib.request.urlopen(req2, timeout=20) as r2:
                        h2 = dict(r2.headers)
                        cd = h2.get("Content-Disposition", "")
                        c2 = r2.status
                        r2.read()
                except urllib.error.HTTPError as exc:
                    h2, cd, c2 = dict(exc.headers), exc.headers.get("Content-Disposition", ""), exc.code
                    exc.read()
                except OSError as exc:
                    # 真注入成功时 h11 会直接拒掉整个响应 → 连接被断开。
                    # 这不是「脚本崩了」，就是**结果**，必须记成 FAIL 而不是让
                    # 整个自检带 traceback 退出（那样看起来像测试写错了）。
                    h2, cd, c2 = {}, "", 0
                    ok(f"{param} 的响应没被连接断开吃掉", False, repr(exc)[:80])
                ok(f"{param} 注入不生效（响应头里没有 X-Injected）",
                   "X-Injected" not in h2, list(h2)[:6])
                ok(f"{param} 的 Content-Disposition 只含安全字符",
                   all(ch.isalnum() or ch in "._-;= \"" for ch in cd),
                   cd[:120])
                ok(f"{param} 请求有明确结果", c2 in (200, 400), c2)

            # 文件名安全化函数本身
            ok("_safe_filename_part 去掉引号与换行",
               srv._safe_filename_part('a"' + chr(13) + chr(10) + 'X: 1')
               == "a_X_1",
               srv._safe_filename_part('a"' + chr(13) + chr(10) + 'X: 1'))
            ok("_safe_filename_part 保留日期原样",
               srv._safe_filename_part("2026-01-01") == "2026-01-01")
            ok("_safe_filename_part 有长度上限",
               len(srv._safe_filename_part("a" * 200)) <= 40)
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
    print("PROXY REDIRECT SSRF OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
