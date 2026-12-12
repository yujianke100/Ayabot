"""把 URL / 文本里的密钥、口令、会话凭证打码。

为什么需要：用户报 bug 时**会把 bot.log 贴到 issue 里**。
只要有一处把 api_key / SESSDATA / 扫码 key 拼进日志，用户的账号就公开了。

真实泄露面（不是假设）：

  - `llm_client` 打日志时拼 `url` —— 很多中转站的密钥就写在 URL 路径里
    （`https://relay.com/v1/sk-xxxx/chat/completions`）或 query（`?key=`）；
  - 同上，`body[:200]` 是网关的错误响应，OpenAI 官方和多数中转站都会回显
    `Incorrect API key provided: sk-xxxx`；
  - `auth.py` 打 `qrcode url` —— 里面带 `qrcode_key=`，那是扫码会话凭证，
    别人拿到就能抢先确认登录；
  - `proxy_image` 打图片 URL —— 私有图床常带签名 `?token=`。

打码的目标是「保留排查需要的信息，去掉可被冒用的部分」：
  host / 路径结构 / 状态码 / 参数名 全保留，只把**值**换掉。
"""
from __future__ import annotations

import re

MASK = "***"

#: 形如密钥的片段：sk-xxx / Bearer xxx / 20 位以上 base64ish
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    # OpenAI / 中转站常见的 sk- 前缀
    re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}", re.I),
    # Authorization: Bearer xxx
    re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]{8,}", re.I),
    # key=xxx / token=xxx / password=xxx / api_key=xxx（query 或 JSON 都覆盖）
    re.compile(
        r"\b(api[_-]?key|apikey|access[_-]?token|token|secret|password|passwd|"
        r"sessdata|bili_jct|buvid3|ac_time_value|qrcode_key)\b(\s*[=:]\s*)"
        r"[\"']?([A-Za-z0-9._~+/=\-]{4,})[\"']?",
        re.I),
    # 长的十六进制 / base64 串（>= 32 位）—— Cookie 值、签名常见这个形状。
    # 只在**参数位置**替换，避免把普通长单词也打掉。
    re.compile(r"([?&][A-Za-z0-9_\-]{2,30}=)([A-Za-z0-9._~+/=\-]{32,})"),
)

#: URL 路径里像密钥的一段：sk-xxx，或 20 位以上的 base64ish（不含常见词）
_PATH_TOKEN = re.compile(r"^[A-Za-z0-9._~+/=\-]{20,}$")


def redact_text(text: object, limit: int | None = None) -> str:
    """把一段文本里的密钥形态打码。`limit` 先截断再打码（避免截断切开密钥）。"""
    s = "" if text is None else str(text)
    if limit is not None and limit > 0 and len(s) > limit:
        s = s[:limit] + "…"
    for pat in _SECRET_PATTERNS:
        # 统一按「有几个捕获组」决定保留什么，**不要**去猜 pattern 里写了什么：
        #   groups == 0 → 整体换成 MASK（`sk-xxxx` 这种自带标识的）
        #   groups == 1 → 保留前缀（`Bearer `）
        #   groups == 2 → 保留第一个（`?key=`）
        #   groups == 3 → 保留前两个（`SESSDATA` + `=`）
        # 之前写成 `if pat.groups == 2 and "sk-" not in pat.pattern`，
        # 结果 `Bearer xxx` 被整段换成 `***`，日志里看不出是哪种鉴权失败。
        if pat.groups == 0:
            s = pat.sub(lambda m: MASK, s)
        elif pat.groups == 1:
            s = pat.sub(lambda m, _p=pat: (m.group(1) or "") + MASK, s)
        elif pat.groups == 2:
            s = pat.sub(lambda m: (m.group(1) or "") + MASK, s)
        else:
            s = pat.sub(lambda m: (m.group(1) or "") + (m.group(2) or "") + MASK, s)
    return s


def redact_url(url: object, limit: int = 300) -> str:
    """把 URL 里的密钥打码，但保留 host / 路径结构，方便排查。

    >>> redact_url("https://api.openai.com/v1?key=sk-abc123456789")
    'https://api.openai.com/v1?key=***'
    >>> redact_url("https://relay.com/v1/sk-abcdef1234567890/chat/completions")
    'https://relay.com/v1/***/chat/completions'
    """
    s = "" if url is None else str(url).strip()
    if not s:
        return ""
    # 先按通用规则打码（覆盖 query 里的 key=/token= 和正文里的 sk-）
    s = redact_text(s, limit=None)
    # 再处理路径段里的裸 token（没有参数名可依）
    if "://" in s:
        scheme, _, rest = s.partition("://")
        head, sep, query = rest.partition("?")
        host, slash, path = head.partition("/")
        if slash:
            parts = path.split("/")
            parts = [MASK if _PATH_TOKEN.match(p) and not p.startswith(MASK) else p
                     for p in parts]
            path = "/".join(parts)
        s = f"{scheme}://{host}{slash}{path}{sep}{query}"
    if limit and len(s) > limit:
        s = s[:limit] + "…"
    return s


def redact_headers(headers: dict | None) -> dict:
    """把请求头里的鉴权字段打码（日志/诊断输出用）。"""
    if not isinstance(headers, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in headers.items():
        if str(k).lower() in ("authorization", "cookie", "x-api-key", "api-key",
                              "set-cookie", "proxy-authorization"):
            out[str(k)] = MASK
        else:
            out[str(k)] = redact_text(v, limit=120)
    return out
