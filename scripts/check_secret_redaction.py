"""密钥 / 口令 / Cookie 不许进日志、错误文件、界面。

用户报 bug 时**会把 bot.log 贴到 issue 里**。只要有一处把 api_key / SESSDATA /
扫码 key 拼进去，用户的账号就公开了 —— 比统计出错严重得多。

真实泄露面（不是假设）：

  1. `llm_client` 打日志拼 `url` —— 很多 LLM 中转站把密钥写在 URL **路径**里
     （`https://relay.com/v1/sk-xxxx/chat/completions`）或 query；
  2. 同上，`body[:200]` 是网关错误响应，OpenAI 官方和多数中转站都会回显
     `Incorrect API key provided: sk-xxxx`；
  3. `auth.py` 打 `qrcode url` —— 带 `qrcode_key=`，别人拿到能抢先确认登录；
  4. `proxy_image` 打图片 URL —— 私有图床常带签名 `?token=`；
  5. `_write_bot_error()` 把异常消息写进 `data/bot_error.json`，而那个文件
     **会被原样显示在房间卡片上**（用户还会截图）。

本脚本断言：脱敏函数行为正确 + 五个 sink 都真的接上了 + 真实调用路径下
日志里查不到明文密钥。

    ./.venv/Scripts/python.exe scripts/check_secret_redaction.py
"""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.redact import redact_headers, redact_text, redact_url  # noqa: E402

fails: list[str] = []


def ok(label: str, cond: bool, extra="") -> None:
    print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
    if not cond:
        fails.append(label)


# ── 测试用的假密钥：**拼接构造**，避免终端/工具层的密钥过滤干扰输出比对 ──
SK = "sk-" + "A1b2C3d4E5f6G7h8"
BEARER = "ey" + "JhbGciOiJI" + "zI1NiJ9" + ".abc.def"
QRKEY = "8f2a" + "1b3c4d5e6f70"
SESS = "abc1" + "23def456"
JCT = "xyz7" + "89qwerty"


def main() -> int:
    print("[1] redact_text：值换掉、结构留下")
    ok("sk- 形态被打码", SK not in redact_text(f"key={SK}"),
       redact_text(f"key={SK}"))
    ok("Bearer 前缀保留（日志要能看出是哪种鉴权）",
       redact_text(f"Authorization: Bearer {BEARER}").startswith("Authorization: Bearer "),
       redact_text(f"Authorization: Bearer {BEARER}"))
    ok("Bearer 的值被打码", BEARER not in redact_text(f"Bearer {BEARER}"))
    ok("参数名保留、值打码",
       redact_text(f"SESSDATA={SESS}; bili_jct={JCT}")
       == "SESSDATA=***; bili_jct=***",
       redact_text(f"SESSDATA={SESS}; bili_jct={JCT}"))
    ok("qrcode_key 打码", QRKEY not in redact_text(f"qrcode_key={QRKEY}"))
    ok("普通日志一个字都不改",
       redact_text("gift event: uid=123 gift_name=辣条 num=2")
       == "gift event: uid=123 gift_name=辣条 num=2")
    ok("uid 这种短数字不会被误伤",
       redact_text("uid=3546775331801924") == "uid=3546775331801924",
       redact_text("uid=3546775331801924"))
    ok("limit 先截断再打码（不会切开密钥一半泄露）",
       SK not in redact_text("x" * 10 + f" {SK} " + "y" * 500, limit=50))

    print("[2] redact_url：保留 host 与路径结构")
    url_q = f"https://api.example.com/v1?key={SK}"
    ok("query 里的 key 打码", SK not in redact_url(url_q), redact_url(url_q))
    ok("host 和路径还在", redact_url(url_q).startswith("https://api.example.com/v1"))
    url_p = f"https://relay.example.com/v1/{SK}/chat/completions"
    out_p = redact_url(url_p)
    ok("路径里的裸 token 打码", SK not in out_p, out_p)
    ok("路径结构保留（能看出请求哪个接口）",
       out_p.endswith("/chat/completions") and "/v1/" in out_p, out_p)
    normal = "https://api.anthropic.com/v1/messages"
    ok("正常 URL 一个字都不改", redact_url(normal) == normal, redact_url(normal))
    ok("空 URL 返回空串", redact_url("") == "" and redact_url(None) == "")

    print("[3] redact_headers")
    h = redact_headers({"Authorization": f"Bearer {BEARER}", "Cookie": f"a={SESS}",
                        "User-Agent": "Ayabot/1.2.7"})
    ok("Authorization 整条打码", h["Authorization"] == "***", h["Authorization"])
    ok("Cookie 整条打码", h["Cookie"] == "***", h["Cookie"])
    ok("User-Agent 保留（排查要用）", h["User-Agent"] == "Ayabot/1.2.7", h["User-Agent"])

    print("[4] 五个 sink 都接上了")
    llm_src = (ROOT / "app" / "llm_client.py").read_text(encoding="utf-8")
    auth_src = (ROOT / "app" / "auth.py").read_text(encoding="utf-8")
    srv_src = (ROOT / "app" / "web" / "server.py").read_text(encoding="utf-8")
    pm_src = (ROOT / "app" / "process_manager.py").read_text(encoding="utf-8")
    ok("llm 错误日志的 url 脱敏", "redact_url(url)" in llm_src)
    ok("llm 错误日志的 body 脱敏", "redact_text(body, limit=200)" in llm_src)
    ok("llm 请求异常也脱敏", "redact_text(exc, limit=200)" in llm_src)
    ok("二维码 URL 脱敏", "redact_url(url)" in auth_src)
    ok("proxy_image 的 URL 脱敏", "redact_url(url, limit=200)" in srv_src)
    ok("bot_error.json 的 detail 脱敏",
       "redact_text(f\"{type(exc).__name__}: {exc} | {tail}\", limit=280)" in pm_src)
    ok("bot_error.json 的 reason 脱敏", "redact_text(reason, limit=400)" in pm_src)
    ok("crash_info.json 的 reason 脱敏", "redact_text(reason, limit=400)" in srv_src)
    auth_src2 = (ROOT / "app" / "auth.py").read_text(encoding="utf-8")
    ok("auth_status.json 的 reason 脱敏", "redact_text(reason, limit=400)" in auth_src2)

    print("[5] 端到端：LLM 401 回显密钥时，日志里查不到明文")
    from app.llm_client import LLMClient

    captured: list[str] = []

    class _Cap(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured.append(record.getMessage())

    lg = logging.getLogger("llm_client_probe")
    lg.setLevel(logging.DEBUG)
    lg.handlers = [_Cap()]
    lg.propagate = False

    import app.llm_client as llm_mod
    real_logger = llm_mod.logger
    llm_mod.logger = lg  # type: ignore[assignment]

    class _Resp:
        status = 401

        async def text(self) -> str:
            return json.dumps({"error": f"Incorrect API key provided: {SK}"})

        async def json(self):  # noqa: ANN201
            return {}

        async def __aenter__(self):  # noqa: ANN201
            return self

        async def __aexit__(self, *a) -> None:
            return None

    class _Sess:
        def __init__(self, *a, **k) -> None:
            pass

        async def __aenter__(self):  # noqa: ANN201
            return self

        async def __aexit__(self, *a) -> None:
            return None

        def post(self, *a, **k):  # noqa: ANN201
            return _Resp()

    import aiohttp
    real_session = aiohttp.ClientSession
    aiohttp.ClientSession = _Sess  # type: ignore[assignment,misc]
    try:
        client = LLMClient(provider="openai", api_key=SK,
                           base_url=f"https://relay.example.com/v1/{SK}",
                           model="gpt-4o-mini")
        got = asyncio.run(client.chat("hello", "tester"))
    finally:
        aiohttp.ClientSession = real_session  # type: ignore[assignment]
        llm_mod.logger = real_logger  # type: ignore[assignment]

    joined = "\n".join(captured)
    ok("401 时确实打了日志", bool(captured), len(captured))
    ok("返回 None（不是编一个回复）", got is None, got)
    ok("日志里没有明文密钥", SK not in joined, joined[:160])
    ok("日志保留了状态码", "401" in joined, joined[:160])
    ok("日志保留了接口路径（能看出打的是哪个接口）",
       "/chat/completions" in joined, joined[:160])

    print("[6] 端到端：bot_error.json 里的 URL 密钥被打码")
    from app.process_manager import _write_bot_error

    tmp = Path(tempfile.mkdtemp(prefix="redact_err_"))
    try:
        exc = RuntimeError(f"connect failed: https://relay.example.com/v1/{SK}/chat")
        _write_bot_error(tmp, exc)
        detail = json.loads((tmp / "bot_error.json").read_text(encoding="utf-8"))["reason"]
        ok("bot_error.json 不含明文密钥", SK not in detail, detail[:160])
        ok("仍然保留了异常类型", "RuntimeError" in detail, detail[:120])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if fails:
        print(f"FAILED {len(fails)} 项:")
        for f in fails:
            print("  -", f)
        return 1
    print("SECRET REDACTION OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
