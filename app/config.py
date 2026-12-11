from __future__ import annotations

from dataclasses import dataclass, field
import itertools
import logging
import os
from pathlib import Path
import sys
import threading
from typing import Any

import yaml


@dataclass(slots=True)
class CredentialConfig:
    sessdata: str
    bili_jct: str
    buvid3: str
    dedeuserid: str


@dataclass(slots=True)
class AnchorExclusiveRule:
    trigger_keyword: str
    reply_template: str
    is_regex: bool = False


@dataclass(slots=True)
class FeatureConfig:
    welcome_enabled: bool
    welcome_template: str
    thanks_enabled: bool
    thanks_template: str
    blindbox_enabled: bool
    allow_admin_as_anchor: bool
    guard_thanks_enabled: bool
    guard_thanks_template_captain: str
    guard_thanks_template_commander: str
    guard_thanks_template_governor: str
    guard_thanks_template_default: str
    anchor_exclusive_reply: list[AnchorExclusiveRule]
    keyword_reply: KeywordReplyConfig
    connected_message: str
    connected_message_enabled: bool
    periodic_message_enabled: bool = True
    periodic_message_interval_seconds: int = 600
    periodic_message_template: str = ""
    # 新版多模板（支持随机+时段）
    welcome_templates_list: list[dict] | None = None       # [{"text":..., "time_start":0, "time_end":23}, ...]
    guard_welcome_templates_list: dict[str, list[dict]] | None = None  # {"captain":[...], "commander":[...], "governor":[...]}
    periodic_messages_list: list[dict] | None = None       # [{"text":..., "time_start":0, "time_end":23}, ...]
    welcome_templates_for_uids: dict[int, str] | None = None  # uid -> template
    guard_welcome_templates: dict[str, str] | None = None     # captain/commander/governor -> template
    danmaku_log_enabled: bool = False
    danmaku_log_max_entries: int = 10000
    danmaku_retention_days: int = 15
    gift_retention_days: int = 733  # 0=永久保留
    blindbox_no_gift: str = "无送礼记录"  # 无任何送礼时的回复
    blindbox_no_blindbox: str = "无盲盒记录"  # 有送礼但无盲盒时的回复
    blindbox_result_monthly: str = "本月盲盒共{count}个，花费{cost}，收益{profit}"  # 本月盲盒统计
    blindbox_result_today: str = "今日盲盒共{count}个，花费{cost}，收益{profit}"  # 今日盲盒统计
    blindbox_glassheart_enabled: bool = False  # 玻璃心模式：亏损时隐藏真实收益
    blindbox_glassheart_reply: str = "服务器繁忙，请稍后重试"  # 亏损时的回复
    use_chinese_numbers: bool = False  # 数字转中文（避开数字拦截）
    use_chinese_numbers_global: bool = False  # 全局数字转大写中文，所有回复都生效
    uid_configs: list[dict] | None = None  # list of {uid, welcome_template, keyword_rules}
    allow_bare_commands: bool = False  # 允许不带 # 前缀触发指令
    llm_bare_trigger: bool = False  # AI回复单独免#：弹幕开头匹配唤醒词即触发
    llm_keyword_trigger: bool = False  # 允许包含关键词就触发AI回复（需 AI免#前缀唤醒）
    pk_report_enabled: bool = True  # PK开始时汇报对手信息
    pk_end_report_enabled: bool = False  # PK结束汇报（默认关闭，胜利失败易报错）
    pk_report_template: str = "PK开始！对手{opponent}，{fans}粉，{guards}，{audience}观众，贡献{score}"  # PK汇报模板
    pk_end_template: str = "{result} 我方分数{score}"  # PK结束模板，{result}结果(胜利！/对方获胜/PK结束) {score}我方分数
    # 点赞感谢
    honor_welcome_enabled: bool = False
    honor_welcome_min_level: int = 20
    honor_welcome_template: str = "欢迎荣耀{uname}进入直播间~"
    honor_welcome_templates_list: list[dict] | None = None
    uid_blacklist: list[dict] | None = None  # [{"uid":int, "time_start":0, "time_end":23}, ...]
    keyword_filter: list[dict] | None = None  # [{"keyword":str, "match_mode":"contains"|"exact", "action":"block"|"censor"}, ...]
    like_thanks_enabled: bool = False
    like_thanks_template: str = "感谢 {uname} 的点赞~"
    # 转发感谢
    share_thanks_enabled: bool = False
    share_thanks_template: str = "感谢分享直播间~"
    # 关注感谢
    follow_thanks_enabled: bool = False
    follow_thanks_template: str = "感谢 {uname} 的关注~"


@dataclass(slots=True)
class CooldownConfig:
    welcome_user_seconds: int
    thanks_user_seconds: int


@dataclass(slots=True)
class RateLimitConfig:
    send_interval_seconds: float
    retry_count: int
    max_queue_size: int = 50
    reply_delay_seconds: float = 1.0
    # 单条弹幕的最大字符数。B站 2024-03 下线了 UL 成就的「30 字」特权：
    # 所有没拿过该成就的账号（几乎所有人）现在**只能发 20 字**，
    # 超长会被拒（code 1003212 超出限制长度）。以前这里写死 30，
    # 于是「感谢 <用户名> 的 <礼物> xN」「本月盲盒共…」这类默认文案在
    # 用户名/金额稍长时直接发送失败，用户看到的是「机器人不回复」。
    max_text_len: int = 20


@dataclass(slots=True)
class KeywordRule:
    keywords: list[str]
    reply: str
    match_mode: str = "contains"
    allowed_uids: list[int] | None = None  # None = all users
    time_start: int = 0    # 生效起始小时 0-23
    time_end: int = 23     # 生效结束小时 0-23（支持跨天）


@dataclass(slots=True)
class KeywordReplyConfig:
    enabled: bool
    cooldown_seconds: int
    rules: list[KeywordRule]


@dataclass(slots=True)
class RuntimeConfig:
    poll_interval_seconds: int
    timezone: str
    log_level: str


@dataclass(slots=True)
class StorageConfig:
    sqlite_path: str


@dataclass(slots=True)
class AuthConfig:
    credential_store_path: str
    auto_login: bool
    qr_poll_seconds: float
    refresh_interval_seconds: int
    # 凭证失效时是否保持进程运行、等待用户扫码重新登录（而不是直接退出报错）
    wait_for_login: bool = True


@dataclass(slots=True)
class WebUIConfig:
    enabled: bool
    host: str
    port: int
    username: str
    password: str
    session_timeout: int
    title: str
    bot_name: str = "ayabot"
    api_token: str = ""
    api_domain: str = ""
    api_enabled: bool = False


@dataclass(slots=True)
class LLMContextConfig:
    enabled: bool = True        # 上下文记忆是否开启
    mode: str = "isolated"       # "isolated"=单用户隔离, "merged"=所有用户合并
    content: str = "llm_only"    # "llm_only"=仅文文对话, "all"=所有弹幕
    max_messages: int = 10       # 保留的消息条数


@dataclass(slots=True)
class LLMConfig:
    enabled: bool = False
    provider: str = "openai"        # "openai" or "anthropic"
    api_key: str = ""
    base_url: str = "https://api.openai.com/v1"
    model: str = "gpt-4o-mini"
    wake_word: str = "ayabot"
    temperature: float = 0.7
    top_p: float = 0.9
    max_tokens: int = 150
    system_prompt: str = "你是ayabot，一个可爱温柔的虚拟主播助手。所有回复必须控制在40字以内。"
    context: LLMContextConfig = None    # type: ignore[assignment]


@dataclass(slots=True)
class AppConfig:
    room_display_id: int
    anchor_uid: int
    credential: CredentialConfig
    features: FeatureConfig
    cooldown: CooldownConfig
    rate_limit: RateLimitConfig
    runtime: RuntimeConfig
    storage: StorageConfig
    auth: AuthConfig
    web_ui: WebUIConfig
    llm: LLMConfig
    account_uid: str = ""
    custom_fortunes: dict = field(default_factory=dict)


class ConfigError(Exception):
    """配置文件内容有问题（**不是**代码 bug），带可读的定位信息。

    以前这里直接漏出 `KeyError: 'anchor_uid'` / `ValueError: invalid literal
    for int() with base 10: 'abc'` / `ScannerError: ...`：
    - 用户手改 config.yaml 打错一个字，界面上只看到「启动失败，请查看日志」；
    - 日志里那行异常**不说是哪个文件、哪个字段**，200 行的配置里没法找；
    - 子进程模式下还会把 traceback 打到 bot.log 然后被守护进程反复重启。

    这里把它变成「哪个文件、哪个字段、期望什么、当前是什么」。
    """

    def __init__(self, path: str | Path, message: str) -> None:
        self.path = str(path)
        self.message = message
        super().__init__(f"配置文件 {self.path}：{message}")


#: 必需的顶层数值字段（缺失/写错都是最常见的用户错误）
_REQUIRED_INT_FIELDS: tuple[tuple[str, str], ...] = (
    ("room_display_id", "直播间号"),
    ("anchor_uid", "主播 UID"),
)

#: 可选的数值字段：写错时也要点名（不打出来用户根本找不到）
_OPTIONAL_INT_PATHS: tuple[tuple[str, str], ...] = (
    ("features.periodic_message_interval_seconds", "定时消息间隔（秒）"),
    ("features.danmaku_log_max_entries", "弹幕日志上限条数"),
    ("features.danmaku_retention_days", "弹幕保留天数"),
    ("features.gift_retention_days", "礼物保留天数"),
    ("features.honor_welcome_min_level", "荣耀欢迎最低等级"),
    ("rate_limit.send_interval_seconds", "发送间隔（秒）"),
    ("rate_limit.max_queue_size", "队列长度"),
    ("rate_limit.max_text_len", "单条弹幕字数上限"),
    ("runtime.poll_interval_seconds", "轮询间隔（秒）"),
    ("web_ui.port", "WebUI 端口"),
    ("web_ui.session_timeout", "登录有效期（秒）"),
)

#: 可选的浮点字段
_OPTIONAL_FLOAT_PATHS: tuple[tuple[str, str], ...] = (
    ("rate_limit.send_interval_seconds", "发送间隔（秒）"),
    ("runtime.poll_interval_seconds", "轮询间隔（秒）"),
)


def _dig(raw: dict, dotted: str) -> tuple[bool, Any]:
    cur: Any = raw
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return False, None
        cur = cur[part]
    return True, cur


def _validate_config_values(p: Path, raw: dict) -> None:
    """在构造 AppConfig **之前**把最常见的用户错误点出来。

    只做「能给出好错误」的那部分校验；剩下的靠外层 try 兜住（至少带文件名）。
    """
    for key, label in _REQUIRED_INT_FIELDS:
        if key not in raw or raw[key] in (None, ""):
            raise ConfigError(p, f"缺少必填项 `{key}`（{label}）")
        try:
            int(raw[key])
        except (TypeError, ValueError, OverflowError):
            raise ConfigError(
                p, f"`{key}`（{label}）必须是数字，当前是 {raw[key]!r}") from None

    for dotted, label in _OPTIONAL_INT_PATHS:
        exists, val = _dig(raw, dotted)
        if not exists or val is None or val == "":
            continue
        try:
            int(val)
        except (TypeError, ValueError, OverflowError):
            raise ConfigError(
                p, f"`{dotted}`（{label}）必须是整数，当前是 {val!r}") from None

    # 端口范围：0 和 70000 这种写错会变成「服务起不来」而没有任何提示
    exists, port = _dig(raw, "web_ui.port")
    if exists and port not in (None, ""):
        try:
            pv = int(port)
        except (TypeError, ValueError, OverflowError):
            raise ConfigError(p, f"`web_ui.port` 必须是整数，当前是 {port!r}") from None
        if not (1 <= pv <= 65535):
            raise ConfigError(p, f"`web_ui.port` 必须在 1–65535 之间，当前是 {pv}")

    # 登录有效期：0/负数会让「登录后立刻失效」，过小会让用户在编辑时被踢下线
    exists, st = _dig(raw, "web_ui.session_timeout")
    if exists and st not in (None, ""):
        try:
            stv = int(st)
        except (TypeError, ValueError, OverflowError):
            raise ConfigError(p, f"`web_ui.session_timeout` 必须是整数秒，当前是 {st!r}") from None
        if stv < 60:
            raise ConfigError(
                p, f"`web_ui.session_timeout` 不能小于 60 秒（当前 {stv}），"
                   "否则登录后立刻失效、编辑到一半就被踢下线")

    # 轮询间隔：0 / 负数会被 `asyncio.sleep()` 当成「不用等」，变成死循环。
    # 后果不是卡一下那么简单 —— 每秒几百次 `get_room_play_info()` 会立刻撞上
    # B站 风控（-352），于是开播状态一直是「不知道」→ 永远不连弹幕 →
    # 不收礼物、关键词也不回，而界面上机器人显示「运行中」。
    #
    # 上界故意给得很松（1 天）：故意每半小时查一次开播是**合法选择**，
    # 只是「开播了要等一会儿才发现」。真正坏掉的是小于 1 秒这一端，
    # 所以只在这一端严格。超过一天就不叫轮询了（等于永远不知道开没开播）。
    exists, pi = _dig(raw, "runtime.poll_interval_seconds")
    if exists and pi not in (None, ""):
        try:
            piv = float(pi)
        except (TypeError, ValueError, OverflowError):
            piv = None  # 类型错误上面已经报过
        if piv is not None and not (1 <= piv <= 86400):
            raise ConfigError(
                p, f"`runtime.poll_interval_seconds`（轮询间隔）必须在 1–86400 秒之间，"
                   f"当前是 {pi!r}。小于 1 秒会变成死循环狂打 B站 接口（触发风控后"
                   f"收不到礼物、关键词也不回）；超过一天等于永远发现不了开播")

    # 数据库 / 凭证路径：写成空串或者指到一个**目录**，得到的是
    # `unable to open database file` / `未找到 B站 登录凭证` 这种指错方向的报错。
    cfg_dir = p.resolve().parent
    for dotted, label, default in (
        ("storage.sqlite_path", "数据库文件", "data/bot.db"),
        ("auth.credential_store_path", "凭证文件", "data/credential.json"),
    ):
        exists, val = _dig(raw, dotted)
        if not exists or val is None:
            continue
        if not isinstance(val, str) or not val.strip():
            raise ConfigError(
                p, f"`{dotted}`（{label}）不能是空值，留空会被解析成配置目录本身。"
                   f"删掉这一行用默认值 `{default}`，或填一个文件路径")
        target = Path(val.strip())
        if target.is_absolute():
            resolved = target
        else:
            resolved = cfg_dir / target
        if resolved.exists() and resolved.is_dir():
            raise ConfigError(
                p, f"`{dotted}`（{label}）指向了一个**目录**：{resolved}\n"
                   f"这里要的是文件路径（例如 `{default}`），不是目录")

    # 必须是非空字符串的关键字段
    for dotted, label in (("bot_name", "机器人昵称"),):
        exists, val = _dig(raw, dotted)
        if exists and isinstance(val, (dict, list)):
            raise ConfigError(p, f"`{dotted}`（{label}）应该是字符串，当前是 {type(val).__name__}")


#: config.yaml 里必须是「键值对」的顶级段落。
#: 用户手改时最常见的错误就是把整段缩进弄掉、或者写成一行字符串：
#: ```
#: features: 全开            # ← 想写 features: {welcome_enabled: true}
#: ```
#: 以前这种形状会在 `features.get(...)` 那里抛
#: `AttributeError: 'str' object has no attribute 'get'`，
#: 而那既不是 ConfigError（main.py 不接）、也完全没说是哪个字段 ——
#: 用户拿到的就是这一句，然后在 200 行配置里瞎找。
_CONFIG_SECTIONS = (
    "credential", "features", "cooldown", "rate_limit", "runtime",
    "storage", "auth", "web_ui", "llm",
)


def _validate_sections(data: dict[str, Any], path: Path) -> None:
    """检查顶级段落的形状；不对就抛带字段名和实际类型的 ConfigError。"""
    for name in _CONFIG_SECTIONS:
        if name not in data:
            continue
        value = data[name]
        if value is None:
            # `features:` 后面留空是合法的，等价于"这段没配置"
            data[name] = {}
            continue
        if not isinstance(value, dict):
            raise ConfigError(
                path,
                f"`{name}` 必须是「缩进的一组键值对」，当前是一个 "
                f"{type(value).__name__}（{str(value)[:40]!r}）。"
                f"常见原因：这一段下面的缩进被改掉了，或者把它写成了单行。",
            )


#: YAML 的**快速**加载器。PyYAML 的纯 Python scanner 解析一份 3.5KB 的
#: `config.yaml` 要 2.0ms，C 版只要 0.29ms（7 倍）。`/api/rooms` 每次请求都要解析
#: **每一个**房间的配置，30 个房间就是 60ms+，全部跑在 uvicorn 的事件循环上 ——
#: 冻结 exe 里 WebUI 和所有 Bot 共用一条循环，界面刷新一下所有直播间都哑一下。
#: `_yaml` 在 exe 里是打进去了的（`yaml\_yaml.cp314-win_amd64.pyd`），
#: 但仍然保留纯 Python 兜底：装的是不用 C 扩展的发行版时不能直接崩。
_YAML_FAST_LOADER = getattr(yaml, "CSafeLoader", None) or yaml.SafeLoader


def yaml_load_text(text: str) -> Any:
    """用最快的可用加载器解析 YAML 文本。"""
    return yaml.load(text, Loader=_YAML_FAST_LOADER)


def yaml_load_file(path: Path) -> Any:
    """用最快的可用加载器解析 YAML 文件。"""
    with path.open("r", encoding="utf-8") as f:
        return yaml.load(f, Loader=_YAML_FAST_LOADER)


def _read_yaml(path: Path) -> dict[str, Any]:
    """读 YAML，并把语法错误变成「哪个文件、第几行」。

    `yaml.ScannerError` 的原文是
    `while scanning for the next token found character '	' that cannot start any token`，
    用户看到这行完全不知道是自己的 config.yaml 缩进用了 tab。
    """
    try:
        data = yaml_load_file(path) or {}
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f"第 {mark.line + 1} 行第 {mark.column + 1} 列" if mark else ""
        problem = getattr(exc, "problem", None) or str(exc).splitlines()[0]
        hint = ""
        # 不能靠 problem 文本里有没有制表符来判断：YAML 的提示是
        # "found character '\\t' ..."，里面是转义后的两个字符。
        # 直接读出错那一行的真实内容最可靠。
        tab_hint = False
        if mark is not None:
            try:
                src_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
                if 0 <= mark.line < len(src_lines):
                    # column 是 0 基，且制表符本身就落在那一列上，所以要 +1
                    tab_hint = "	" in src_lines[mark.line][: max(mark.column + 1, 1)]
            except OSError:
                tab_hint = False
        if tab_hint or "tab" in str(problem).lower():
            hint = "（YAML 不允许用 Tab 缩进，请改成空格）"
        elif "mapping values are not allowed" in str(problem):
            hint = "（缩进层级不对：这一行比上一行多缩进了一个键）"
        raise ConfigError(path, f"YAML 语法错误{where}：{problem}{hint}") from None
    except UnicodeDecodeError as exc:
        raise ConfigError(
            path, f"文件不是 UTF-8 编码（{exc.reason}）。"
                  "如果用记事本另存过，请在「另存为」里把编码选成 UTF-8") from None
    if not isinstance(data, dict):
        raise ConfigError(path, f"配置的根节点必须是键值对，当前是 {type(data).__name__}")
    _validate_sections(data, path)
    return data


def load_config(path: str = "config.yaml") -> AppConfig:
    """加载配置文件（带可读错误）。

    真正的解析在 `_load_config_impl`；这里把任何「配置内容问题」统一变成
    `ConfigError`，让上层能打印/展示「哪个文件、哪个字段、当前是什么」，
    而不是漏出 `KeyError: 'anchor_uid'` 这种对用户毫无意义的栈。
    """
    try:
        return _load_config_impl(path)
    except ConfigError:
        raise
    except FileNotFoundError:
        raise
    except (KeyError, ValueError, TypeError, AttributeError,
            OverflowError, RecursionError) as exc:
        # 兜底：`_validate_config_values` 没覆盖到的字段类型错误。
        # KeyError 的 str() 自带引号，去掉更像人话。
        # **必须包含 AttributeError**：某个子段（features.keyword_reply 等）
        # 被写成字符串/列表时抛的就是它；漏掉的话用户拿到的是一句
        # `'str' object has no attribute 'get'` —— 既不知道是哪个字段，
        # main.py 也不认（它只 catch ConfigError），直接甩一整段 traceback。
        detail = str(exc).strip("'") if isinstance(exc, KeyError) else str(exc)
        raise ConfigError(path, f"配置项类型/取值不对：{detail}") from None


def _load_config_impl(path: str = "config.yaml") -> AppConfig:
    """加载配置文件，path 相对于项目根目录或绝对路径.

    Args:
        path: 配置文件路径。返回的 AppConfig 中，所有相对路径
              (storage.sqlite_path, auth.credential_store_path)
              会被解析为基于配置文件所在目录的绝对路径。
    """
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Config file not found: {path}. Copy config.example.yaml to config.yaml")

    raw = _read_yaml(p)
    _validate_config_values(p, raw)
    cfg_dir = p.resolve().parent

    credential = raw.get("credential", {})
    features = raw.get("features", {})
    cooldown = raw.get("cooldown", {})
    rate_limit = raw.get("rate_limit", {})
    runtime = raw.get("runtime", {})
    storage = raw.get("storage", {})
    auth = raw.get("auth", {})
    web_ui = raw.get("web_ui", {})
    llm = raw.get("llm", {})
    llm_ctx = llm.get("context", {})

    # 解析相对路径 → 基于配置文件的绝对路径
    sqlite_path = str(storage.get("sqlite_path", "data/bot.db"))
    if not Path(sqlite_path).is_absolute():
        sqlite_path = str(cfg_dir / sqlite_path)

    cred_store_path = str(auth.get("credential_store_path", "data/credential.json"))
    if not Path(cred_store_path).is_absolute():
        cred_store_path = str(cfg_dir / cred_store_path)

    return AppConfig(
        room_display_id=int(raw["room_display_id"]),
        anchor_uid=int(raw["anchor_uid"]),
        account_uid=str(raw.get("account_uid", "")),
        credential=CredentialConfig(
            sessdata=str(credential.get("sessdata", "")),
            bili_jct=str(credential.get("bili_jct", "")),
            buvid3=str(credential.get("buvid3", "")),
            dedeuserid=str(credential.get("dedeuserid", "")),
        ),
        features=FeatureConfig(
            welcome_enabled=bool(features.get("welcome_enabled", True)),
            welcome_template=str(features.get("welcome_template", "Welcome {uname}")),
            thanks_enabled=bool(features.get("thanks_enabled", True)),
            thanks_template=str(
                features.get(
                    "thanks_template",
                    "感谢 {uname} 送出的 {gift_name} x{gift_num}",
                )
            ),
            blindbox_enabled=bool(features.get("blindbox_enabled", True)),
            allow_admin_as_anchor=bool(features.get("allow_admin_as_anchor", False)),
            guard_thanks_enabled=bool(features.get("guard_thanks_enabled", True)),
            guard_thanks_template_captain=str(
                features.get(
                    "guard_thanks_template_captain",
                    "Thanks {uname} for buying Captain x{months}",
                )
            ),
            guard_thanks_template_commander=str(
                features.get(
                    "guard_thanks_template_commander",
                    "Thanks {uname} for buying Commander x{months}",
                )
            ),
            guard_thanks_template_governor=str(
                features.get(
                    "guard_thanks_template_governor",
                    "Thanks {uname} for buying Governor x{months}",
                )
            ),
            guard_thanks_template_default=str(
                features.get(
                    "guard_thanks_template_default",
                    "Thanks {uname} for guard support ({guard_type}) x{months}",
                )
            ),
            anchor_exclusive_reply=_parse_anchor_reply(features.get("anchor_exclusive_reply", {})),
            keyword_reply=_parse_keyword_reply(features.get("keyword_reply", {})),
            connected_message=str(features.get("connected_message", "")),
            connected_message_enabled=bool(features.get("connected_message_enabled", True)),
            periodic_message_enabled=bool(features.get("periodic_message_enabled", True)),
            periodic_message_interval_seconds=int(features.get("periodic_message_interval_seconds", 600)),
            periodic_message_template=str(features.get("periodic_message_template", "")),
            welcome_templates_for_uids=_ensure_int_keys(features.get("welcome_templates_for_uids", None) or None),
            guard_welcome_templates=features.get("guard_welcome_templates", None) or None,
            # 新版多模板（支持随机+时段）
            welcome_templates_list=_normalize_template_list(features.get("welcome_templates_list") or features.get("welcome_templates")),
            guard_welcome_templates_list=_normalize_guard_template_list(features.get("guard_welcome_templates_list") or features.get("guard_welcome_templates")),
            periodic_messages_list=_normalize_template_list(features.get("periodic_messages_list") or features.get("periodic_messages")),
            danmaku_log_enabled=bool(features.get("danmaku_log_enabled", False)),
            danmaku_log_max_entries=int(features.get("danmaku_log_max_entries", 10000)),
            danmaku_retention_days=int(features.get("danmaku_retention_days", 15)),
            gift_retention_days=int(features.get("gift_retention_days", 733)),
            uid_configs=features.get("uid_configs", None) or None,
            honor_welcome_enabled=bool(features.get("honor_welcome_enabled", False)),
            honor_welcome_min_level=int(features.get("honor_welcome_min_level", 20)),
            honor_welcome_template=str(features.get("honor_welcome_template", "欢迎荣耀{uname}进入直播间~")),
            honor_welcome_templates_list=_normalize_template_list(features.get("honor_welcome_templates_list")),
            uid_blacklist=features.get("uid_blacklist"),
            keyword_filter=features.get("keyword_filter"),
            allow_bare_commands=bool(features.get("allow_bare_commands", False)),
            llm_bare_trigger=bool(features.get("llm_bare_trigger", False)),
            llm_keyword_trigger=bool(features.get("llm_keyword_trigger", False)),
            blindbox_no_gift=str(features.get("blindbox_no_gift", "无送礼记录")),
            blindbox_no_blindbox=str(features.get("blindbox_no_blindbox", "无盲盒记录")),
            blindbox_result_monthly=str(features.get("blindbox_result_monthly", "本月盲盒共{count}个，花费{cost}，收益{profit}")),
            blindbox_result_today=str(features.get("blindbox_result_today", "今日盲盒共{count}个，花费{cost}，收益{profit}")),
            blindbox_glassheart_enabled=bool(features.get("blindbox_glassheart_enabled", False)),
            blindbox_glassheart_reply=str(features.get("blindbox_glassheart_reply", "服务器繁忙，请稍后重试")),
            use_chinese_numbers=bool(features.get("use_chinese_numbers", False)),
            use_chinese_numbers_global=bool(features.get("use_chinese_numbers_global", False)),
            pk_report_enabled=bool(features.get("pk_report_enabled", True)),
            pk_end_report_enabled=bool(features.get("pk_end_report_enabled", False)),
            pk_report_template=str(features.get("pk_report_template", "PK开始！对手{opponent}，{fans}粉，{guards}，{audience}观众，贡献{score}")),
            pk_end_template=str(features.get("pk_end_template", "{result} 我方分数{score}")),
            like_thanks_enabled=bool(features.get("like_thanks_enabled", False)),
            like_thanks_template=str(features.get("like_thanks_template", "感谢 {uname} 的点赞~")),
            share_thanks_enabled=bool(features.get("share_thanks_enabled", False)),
            share_thanks_template=str(features.get("share_thanks_template", "感谢分享直播间~")),
            follow_thanks_enabled=bool(features.get("follow_thanks_enabled", False)),
            follow_thanks_template=str(features.get("follow_thanks_template", "感谢 {uname} 的关注~")),
        ),
        cooldown=CooldownConfig(
            welcome_user_seconds=int(cooldown.get("welcome_user_seconds", 600)),
            thanks_user_seconds=int(cooldown.get("thanks_user_seconds", 0)),
        ),
        rate_limit=RateLimitConfig(
            send_interval_seconds=float(rate_limit.get("send_interval_seconds", 1.2)),
            retry_count=int(rate_limit.get("retry_count", 2)),
            # 这两项以前**没有从 config.yaml 读**，一直用 dataclass 默认值：
            # WebUI 里改 `reply_delay_seconds`（默认模板写的是 3.0）保存后界面显示 3.0，
            # 但机器人实际仍按 1.0 发 —— 发得比配置的快 3 倍，更容易撞「发送频率过快」，
            # 表现为「机器人有时不回」。UI 能改的字段必须在 load 时真读到。
            max_queue_size=int(rate_limit.get("max_queue_size", 50)),
            reply_delay_seconds=float(rate_limit.get("reply_delay_seconds", 1.0)),
            # B站 2024-03 起普通账号弹幕上限 20 字（旧的 UL 30 字特权已下线）
            max_text_len=int(rate_limit.get("max_text_len", 20)),
        ),
        runtime=RuntimeConfig(
            poll_interval_seconds=int(runtime.get("poll_interval_seconds", 20)),
            timezone=str(runtime.get("timezone", "Asia/Shanghai")),
            log_level=str(runtime.get("log_level", "INFO")),
        ),
        storage=StorageConfig(
            sqlite_path=sqlite_path,
        ),
        auth=AuthConfig(
            credential_store_path=cred_store_path,
            auto_login=bool(auth.get("auto_login", True)),
            qr_poll_seconds=float(auth.get("qr_poll_seconds", 1.0)),
            refresh_interval_seconds=int(auth.get("refresh_interval_seconds", 3600)),
            wait_for_login=bool(auth.get("wait_for_login", True)),
        ),
        web_ui=WebUIConfig(
            enabled=bool(web_ui.get("enabled", True)),
            host=str(web_ui.get("host", "0.0.0.0")),
            port=int(web_ui.get("port", 19810)),
            username=str(web_ui.get("username", "ayabot")),
            password=str(web_ui.get("password", "123456")),
            session_timeout=int(web_ui.get("session_timeout", 3600)),
            title=str(web_ui.get("title", "Ayabot")),
            bot_name=str(web_ui.get("bot_name", "bot")),
            api_token=str(web_ui.get("api_token", "")),
            api_domain=str(web_ui.get("api_domain", "")),
            api_enabled=bool(web_ui.get("api_enabled", False)),
        ),
        llm=LLMConfig(
            enabled=bool(llm.get("enabled", False)),
            provider=str(llm.get("provider", "openai")),
            api_key=str(llm.get("api_key", "")),
            base_url=str(llm.get("base_url", "https://api.openai.com/v1")),
            model=str(llm.get("model", "gpt-4o-mini")),
            wake_word=str(llm.get("wake_word", "ayabot")),
            temperature=float(llm.get("temperature", 0.7)),
            top_p=float(llm.get("top_p", 0.9)),
            max_tokens=int(llm.get("max_tokens", 150)),
            system_prompt=str(llm.get("system_prompt", "你是ayabot，一个可爱温柔的虚拟主播助手。所有回复必须控制在40字以内。")),
            context=LLMContextConfig(
                enabled=bool(llm_ctx.get("enabled", True)),
                mode=str(llm_ctx.get("mode", "isolated")),
                content=str(llm_ctx.get("content", "llm_only")),
                max_messages=int(llm_ctx.get("max_messages", 10)),
            ),
        ),
        custom_fortunes=raw.get("custom_fortunes", {}),
    )


def _parse_anchor_reply(raw: Any) -> list[AnchorExclusiveRule]:
    if not isinstance(raw, list):
        return []
    
    rules: list[AnchorExclusiveRule] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        rules.append(AnchorExclusiveRule(
            trigger_keyword=str(item.get("trigger_keyword", "")),
            reply_template=str(item.get("reply_template", "")),
            is_regex=bool(item.get("is_regex", False)),
        ))
    return rules


def _ensure_int_keys(d: Any, field: str = "features.welcome_templates_for_uids") -> dict[int, str] | None:
    """把 `{uid: 模板}` 映射的键统一成 int，并丢掉不是「uid: 文本」的条目。

    这个函数以前有三个能一路冒到 `load_config` 外面的形状，全都只得到一句
    `配置项类型/取值不对：invalid literal for int() with base 10: ...` ——
    既没说是哪个字段，也没说错在哪一行：

      - 键不是数字（`张三: 欢迎`）→ except 分支里**又** `int(k)` 一次 → ValueError
      - 整段写成列表 / 数字（`welcome_templates_for_uids: [a, b]`）→ `.items()` → AttributeError
      - 值是 `None`（YAML 里 `123: ` 留空）→ `str(None)` = `"None"` →
        **真的会在弹幕里发出 "None"**，而且没有任何报错

    现在的行为：形状不对就跳过那一条（回落到默认模板），并留一条点名了字段的
    warning。宁可少一条自定义欢迎语，也不能让整份配置加载失败或者发出 "None"。
    """
    if not d:
        return None
    if not isinstance(d, dict):
        logging.getLogger("config").warning(
            "%s 应该是「uid: 模板」的键值对，当前是 %s，已忽略整段",
            field, type(d).__name__)
        return None
    result: dict[int, str] = {}
    skipped: list[str] = []
    for k, v in d.items():
        try:
            uid = int(k)
        except (ValueError, TypeError):
            skipped.append(str(k))
            continue
        # None / 空串 / 容器都不能当模板用（`str(None)` 会变成字面量 "None"）
        if v is None or isinstance(v, (dict, list)) or not str(v).strip():
            skipped.append(str(k))
            continue
        result[uid] = str(v)
    if skipped:
        logging.getLogger("config").warning(
            "%s 里这些键不是「数字 uid: 文本模板」，已忽略：%s（其余 %d 条正常生效）",
            field, ", ".join(skipped[:10]), len(result))
    return result or None


def _normalize_template_list(raw: Any) -> list[dict] | None:
    """标准化模板列表为统一格式 [{"text":..., "time_start":0, "time_end":23}, ...]
    支持输入：单字符串、dict列表、None
    """
    if raw is None:
        return None
    if isinstance(raw, str):
        # 单字符串 → 转为一条全天候模板
        return [{"text": raw, "time_start": 0, "time_end": 23}]
    if isinstance(raw, list):
        result = []
        for item in raw:
            if isinstance(item, str):
                result.append({"text": item, "time_start": 0, "time_end": 23})
            elif isinstance(item, dict):
                entry = {
                    "text": str(item.get("text", "")),
                    "time_start": int(item.get("time_start", 0)),
                    "time_end": int(item.get("time_end", 23)),
                }
                if entry["text"]:
                    result.append(entry)
        return result if result else None
    return None


def _normalize_guard_template_list(raw: Any) -> dict[str, list[dict]] | None:
    """标准化大航海欢迎模板。
    旧格式: {"captain": "模板", "commander": "模板", "governor": "模板"}
    新格式: {"captain": [{"text":"模板","time_start":0,"time_end":23}], ...}
    """
    if raw is None:
        return None
    if isinstance(raw, dict):
        result = {}
        for level in ("captain", "commander", "governor"):
            val = raw.get(level)
            if val is None:
                continue
            if isinstance(val, str):
                result[level] = [{"text": val, "time_start": 0, "time_end": 23}]
            elif isinstance(val, list):
                entries = []
                for item in val:
                    if isinstance(item, str):
                        entries.append({"text": item, "time_start": 0, "time_end": 23})
                    elif isinstance(item, dict):
                        entry = {
                            "text": str(item.get("text", "")),
                            "time_start": int(item.get("time_start", 0)),
                            "time_end": int(item.get("time_end", 23)),
                        }
                        if entry["text"]:
                            entries.append(entry)
                if entries:
                    result[level] = entries
        return result if result else None
    return None


def config_to_dict(config: AppConfig) -> dict[str, Any]:
    """将 AppConfig 序列化为 dict, 用于 Web UI 前端展示."""
    return {
        "bot_name": config.web_ui.bot_name,
        "room_display_id": config.room_display_id,
        "anchor_uid": config.anchor_uid,
        "cooldown": {
            "welcome_user_seconds": config.cooldown.welcome_user_seconds,
            "thanks_user_seconds": config.cooldown.thanks_user_seconds,
        },
        "rate_limit": {
            "send_interval_seconds": config.rate_limit.send_interval_seconds,
            "max_text_len": config.rate_limit.max_text_len,
            "retry_count": config.rate_limit.retry_count,
            "max_queue_size": config.rate_limit.max_queue_size,
            "reply_delay_seconds": config.rate_limit.reply_delay_seconds,
        },
        "features": {
            "welcome_enabled": config.features.welcome_enabled,
            "welcome_template": config.features.welcome_template,
            "thanks_enabled": config.features.thanks_enabled,
            "thanks_template": config.features.thanks_template,
            "blindbox_enabled": config.features.blindbox_enabled,
            "guard_thanks_enabled": config.features.guard_thanks_enabled,
            "guard_thanks_template_captain": config.features.guard_thanks_template_captain,
            "guard_thanks_template_commander": config.features.guard_thanks_template_commander,
            "guard_thanks_template_governor": config.features.guard_thanks_template_governor,
            "guard_thanks_template_default": config.features.guard_thanks_template_default,
            "connected_message": config.features.connected_message,
            "connected_message_enabled": config.features.connected_message_enabled,
            "periodic_message_enabled": config.features.periodic_message_enabled,
            "periodic_message_interval_seconds": config.features.periodic_message_interval_seconds,
            "periodic_message_template": config.features.periodic_message_template,
            "welcome_templates_for_uids": config.features.welcome_templates_for_uids,
            "guard_welcome_templates": config.features.guard_welcome_templates,
            "welcome_templates_list": config.features.welcome_templates_list,
            "guard_welcome_templates_list": config.features.guard_welcome_templates_list,
            "periodic_messages_list": config.features.periodic_messages_list,
            "danmaku_log_enabled": config.features.danmaku_log_enabled,
            "danmaku_log_max_entries": config.features.danmaku_log_max_entries,
            "danmaku_retention_days": config.features.danmaku_retention_days,
            "gift_retention_days": config.features.gift_retention_days,
            "uid_configs": config.features.uid_configs,
            "allow_bare_commands": config.features.allow_bare_commands,
            "llm_bare_trigger": config.features.llm_bare_trigger,
            "llm_keyword_trigger": config.features.llm_keyword_trigger,
            "blindbox_no_gift": config.features.blindbox_no_gift,
            "blindbox_no_blindbox": config.features.blindbox_no_blindbox,
            "blindbox_result_monthly": config.features.blindbox_result_monthly,
            "blindbox_result_today": config.features.blindbox_result_today,
            "blindbox_glassheart_enabled": config.features.blindbox_glassheart_enabled,
            "blindbox_glassheart_reply": config.features.blindbox_glassheart_reply,
            "use_chinese_numbers": config.features.use_chinese_numbers,
            "use_chinese_numbers_global": config.features.use_chinese_numbers_global,
            "honor_welcome_enabled": config.features.honor_welcome_enabled,
            "honor_welcome_min_level": config.features.honor_welcome_min_level,
            "honor_welcome_template": config.features.honor_welcome_template,
            "honor_welcome_templates_list": config.features.honor_welcome_templates_list,
            "uid_blacklist": config.features.uid_blacklist,
            "keyword_filter": config.features.keyword_filter,
            "pk_report_enabled": config.features.pk_report_enabled,
            "pk_end_report_enabled": config.features.pk_end_report_enabled,
            "pk_report_template": config.features.pk_report_template,
            "pk_end_template": config.features.pk_end_template,
            "like_thanks_enabled": config.features.like_thanks_enabled,
            "like_thanks_template": config.features.like_thanks_template,
            "share_thanks_enabled": config.features.share_thanks_enabled,
            "share_thanks_template": config.features.share_thanks_template,
            "follow_thanks_enabled": config.features.follow_thanks_enabled,
            "follow_thanks_template": config.features.follow_thanks_template,
        },
        "keyword_reply": {
            "enabled": config.features.keyword_reply.enabled,
            "cooldown": config.features.keyword_reply.cooldown_seconds,
            "rules": [
                {
                    "keywords": rule.keywords,
                    "reply": rule.reply,
                    "match_mode": rule.match_mode,
                    "allowed_uids": rule.allowed_uids,
                }
                for rule in config.features.keyword_reply.rules
            ],
        },
        "runtime": {
            "poll_interval_seconds": config.runtime.poll_interval_seconds,
            "timezone": config.runtime.timezone,
            "log_level": config.runtime.log_level,
        },
        "custom_fortunes": config.custom_fortunes,
        "web_ui": {
            "host": config.web_ui.host,
            "port": config.web_ui.port,
            "api_domain": config.web_ui.api_domain,
            # 登录有效期：运行时会真的按它算（server._SESSION_TIMEOUT），但以前
            # 不在这里输出 —— 用户在界面上看不到、也改不了「老是要重新登录」。
            "session_timeout": config.web_ui.session_timeout,
        },
        "llm": {
            "enabled": config.llm.enabled,
            "provider": config.llm.provider,
            "api_key": config.llm.api_key,
            "base_url": config.llm.base_url,
            "model": config.llm.model,
            "wake_word": config.llm.wake_word,
            "temperature": config.llm.temperature,
            "top_p": config.llm.top_p,
            "max_tokens": config.llm.max_tokens,
            "system_prompt": config.llm.system_prompt,
            "context": {
                "enabled": config.llm.context.enabled,
                "mode": config.llm.context.mode,
                "content": config.llm.context.content,
                "max_messages": config.llm.context.max_messages,
            },
        },
    }


def norm_path(value: Any) -> str:
    """路径归一成「可比较」的字符串。

    Windows 上同一个文件有大小写 / 分隔符 / 相对与绝对多种写法，直接字符串比较
    会把「同一个文件」判成不一致。**WebUI 与机器人对比「配置有没有变」时必须用它**：
    机器人写进心跳的是启动时那份配置的路径，WebUI 拿到的是刚从 YAML 读出来的，
    两边写法不同但指向同一文件时不该报「配置不同步」。
    任何异常都退回原样字符串（它跑在心跳里，绝不能因此抛异常）。
    """
    try:
        return os.path.normcase(os.path.abspath(str(value)))
    except Exception:  # noqa: BLE001
        return str(value)


#: 临时文件名的递增序号（配合 pid + 线程 id，保证每次调用唯一）。
_TMP_SEQ = itertools.count()


#: 每个目标文件一把锁：同一个文件的并发写必须串行，否则 A 的 `os.replace`
#: 会把 B 正在写的临时文件搬走（内容变成 B 的、或者直接 FileNotFoundError）。
#: 用**固定数量的锁池**而不是「按路径建字典」：字典方案要么无界增长，要么在
#: 满了之后 `clear()` —— 而 `clear()` 会让两个线程各自拿到一把新锁去写同一个文件，
#: 等于把要防的问题又放回来。池化之后不同文件偶尔共用一把锁，只是多排一次队。
_ATOMIC_WRITE_LOCK_POOL = [threading.RLock() for _ in range(64)]


def _atomic_write_lock(path: Path) -> threading.RLock:
    key = norm_path(path)
    return _ATOMIC_WRITE_LOCK_POOL[hash(key) % len(_ATOMIC_WRITE_LOCK_POOL)]


def atomic_write_text(path: str | Path, text: str, backup: bool = False) -> None:
    """原子写文本文件：先写同目录临时文件，再 rename 覆盖。

    config.yaml 是「一坏就全废」的文件（房间起不来、关键词/签文全丢）。
    直接 `write_text` 在写到一半时被打断（进程被杀、断电、Windows 上杀软锁文件、
    磁盘满）会留下一个**截断的 YAML**。更阴的是：截断后的 YAML 有时**仍然能解析**
    （只是尾巴上整段整段没了），于是 load_config 不报错、房间照常启动，
    但关键词回复/签文这些配置**静默消失** —— 实测截断到 70% 时 keyword_reply
    变成 False 而加载完全正常。
    `os.replace` 在 Windows / POSIX 上都是原子的，要么旧内容、要么新内容。
    backup=True 时把替换前的文件留成 `.bak`，给用户一条手工恢复的路。
    """
    import os as _os
    import time as _time

    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    # **临时名必须「每进程 + 每线程 + 每次调用」唯一**。
    # 以前只有 pid：同一个进程里两个线程写同一个文件时会撞名 ——
    #   A 写 tmp（内容 A） → B 写 tmp（内容 B，覆盖 A）
    #   → A replace(tmp, p)：**p 里变成 B 的内容**（A 的保存被静默丢弃）
    #   → B replace(tmp, p)：tmp 已经被 A 移走 → FileNotFoundError
    # 实测 8 线程并发写 users.json：直接抛
    #   `FileNotFoundError: ... .users.json.tmp28676 -> users.json`
    # 冻结 exe 里托盘看门狗线程和 uvicorn 循环线程就是两个线程，
    # 它们都会写 users.json / room_states.json。
    tmp = p.with_name(
        f".{p.name}.tmp{_os.getpid()}.{threading.get_ident()}.{next(_TMP_SEQ)}")
    try:
        # 同一个目标文件的多线程写入串行化：不是为了让「最后写的人赢」，
        # 而是防止 A 的 replace 把 B 正在写的 tmp 搬走。
        with _atomic_write_lock(p):
            _atomic_write_body(p, tmp, text, backup, _os, _time)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _atomic_write_body(p: Path, tmp: Path, text: str, backup: bool,
                       _os, _time) -> None:
    """`atomic_write_text` 的实际写入步骤（已持有该目标文件的锁）。"""
    tmp.write_text(text, encoding="utf-8")
    if backup and p.exists():
        try:
            Path(str(p) + ".bak").write_text(p.read_text(encoding="utf-8"),
                                            encoding="utf-8")
        except OSError:
            pass  # 备份失败不能挡住保存本身
    # **`os.replace` 在 Windows 上会因为「有人正在读目标文件」而失败**。
    # Python 的 `open()` 不带 `FILE_SHARE_DELETE`，所以另一个进程/线程只要
    # 在这一瞬间读着目标（WebUI 每几秒轮询一次 `bot_status.json`），
    # `os.replace` 就抛 `WinError 5/32`。实测 400 次并发读写里失败 57 次。
    #
    # 但**不能在这里退避重试**：持续争用下重试几乎都失败，实测把单次写入
    # 从 0.3ms 拖到 55ms —— 这函数在事件循环里被心跳调用，55ms 的阻塞
    # 比写失败本身有害得多。所以只给一次很短的第二次机会，
    # 真正的容错交给调用方（心跳那边会退回就地写，见 `write_heartbeat`）。
    try:
        _os.replace(tmp, p)
    except OSError:
        _time.sleep(0.01)
        _os.replace(tmp, p)


#: 界面回传密钥时的掩码。前端拿到的是 `********`，原样 POST 回来表示「没改」。
#: **绝不能把它当真实值写进配置文件** —— 那会把用户的密钥永久替换成 8 个星号，
#: 而且界面上显示的还是掩码，用户根本看不出已经被改坏了。
_SECRET_MASK = "********"
#: 会被掩码回传的字段名（出现在可写段里时，值等于掩码就不写）。
_SECRET_KEYS = frozenset({"api_key", "api_token", "password", "sessdata",
                          "bili_jct", "buvid3", "ac_time_value"})


def _drop_masked_secrets(section: dict[str, Any]) -> dict[str, Any]:
    """把「值仍是掩码」的密钥字段从待写入内容里去掉。

    真实踩到的路径：**非管理员**打开房间「机器人配置」→ 后端按角色把
    `llm.api_key` 脱敏成 `********` → 前端 `saveRoomConfig()` 把整个对象原样
    POST 回来 → 这里以前直接 `_section(existing, "llm").update(raw["llm"])`
    → **磁盘上的 api_key 变成 `********`**，这个房间的 AI 回复从此失效，
    而界面上一切正常（显示的就是 `********`）。
    """
    if not isinstance(section, dict):
        return section
    return {k: v for k, v in section.items()
            if not (k in _SECRET_KEYS and isinstance(v, str) and v.strip() == _SECRET_MASK)}


def _section(cfg: dict[str, Any], name: str) -> dict[str, Any]:
    """取出 cfg[name]，不是 dict 就换成空 dict 并写回。

    手改 config.yaml 写成 `web_ui:`（空值 → None）或粘成字符串是常见事。
    以前 `setdefault("web_ui", {})` 拿到的是那个坏值，紧接着 `.update()` 就抛
    `'NoneType' object has no attribute 'update'` —— 于是这个房间的配置
    **在界面上永远存不上**，用户只能自己去翻 yaml。这里把形状修好再写。
    """
    sec = cfg.get(name)
    if not isinstance(sec, dict):
        sec = {}
        cfg[name] = sec
    return sec


def _merge_section(cfg: dict[str, Any], name: str, values: Any,
                   drop_secrets: bool = False) -> None:
    """把 `values` merge 进 `cfg[name]` 这个段（对畸形形状更宽容，但不静默吞掉）。

    以前的写法是 `_section(cfg, name).update(raw[name])`：

      - `xxx: null` → `update(None)` 抛 TypeError → 外层吞成 `return False`
        （保存失败，但用户看不到任何原因）；
      - `xxx: []` → `update([])` 是**空操作**，返回 True —— 界面说「已保存」，
        磁盘上什么都没变；
      - 更危险的是 `_section()` 在段不是 dict 时会先把它**换成空 dict** 再写回去：
        一次畸形请求就能把整段（欢迎词、关键词、致谢模板、LLM 密钥）全部清空，
        然后 dump 落盘。

    现在：dict 正常 merge；None 明确跳过并记 warning（用户的直觉是「没写」，
    不是「清空这一整段」）；其它非 dict 抛 ValueError 让调用方回 500。
    """
    if values is None:
        logging.getLogger("config").warning(
            "配置保存：%s 段是 null，已跳过（不会清空现有设置）", name)
        return
    if not isinstance(values, dict):
        raise ValueError(f"{name} 段必须是键值对，收到 {type(values).__name__}")
    payload = _drop_masked_secrets(values) if drop_secrets else values
    _section(cfg, name).update(payload)


def _apply_feature_section(cfg: dict[str, Any], feats: Any) -> None:
    """`features` 段的 merge（见 `_merge_section`）。保留这个名字给自检脚本认。"""
    _merge_section(cfg, "features", feats)


#: config.yaml「读-改-写」的进程内互斥锁（按文件路径）。
#:
#: 为什么必须有：`update_config_from_dict` 是「读全文 → merge → 全量重写」。
#: 两个请求同时进来时，后写的那个基于**旧内容**覆盖前一个的结果 —— 实测 4 个
#: 线程各写一个 features 键，**丢了 2 个**（写成功了、界面说保存了、磁盘上是别人的值）。
#:
#: 这条路径现在比过去更热：保存房间配置会顺带热应用、保存「全局配置」会一次写
#: 4 个房间、弹幕 `#欢迎:关` 也会写同一个文件。所以必须串行化。
_CONFIG_WRITE_LOCKS: dict[str, Any] = {}
_CONFIG_WRITE_LOCKS_GUARD = __import__("threading").Lock()


def _config_write_lock(path: str) -> Any:
    """取某个 config.yaml 的互斥锁（惰性创建）。"""
    import threading

    key = str(__import__("os").path.abspath(path))
    with _CONFIG_WRITE_LOCKS_GUARD:
        lock = _CONFIG_WRITE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _CONFIG_WRITE_LOCKS[key] = lock
        return lock


#: 写配置文件时自动加在顶部的说明。
#: PyYAML 的 `dump` **不保留注释**（要保留得上 ruamel.yaml）。用户在手改的
#: config.yaml 里写的说明、自己排的键顺序，每从界面保存一次就全没了 ——
#: 实测 3 行注释全丢、`anchor_uid` 被挪到最前面、`features` 里的键按字母重排。
#: 既然做不到保留，至少要**告诉用户**，别让他们以为文件被别的程序搞坏了。
_CONFIG_AUTOGEN_HEADER = (
    "# ⚠️ 这个文件由 Ayabot 自动维护：从网页界面保存配置时会**整份重写**，\n"
    "#    手写的注释和键顺序不会被保留。要留备注请写在同目录的 NOTES.md。\n"
    "#    本文件每次改写前会把上一版备份成 config.yaml.bak。\n"
)


def update_config_from_dict(raw: dict[str, Any], cfg_path: str) -> bool:
    """从 dict 更新 config.yaml（覆盖写入）。

    配置文件本身读不出来（YAML 语法错、根节点不是键值对）时抛 `ConfigError`，
    消息里带文件名/行号 —— 这种不能"静默失败"，否则用户会以为按钮没反应。
    其它意外返回 False。

    三条硬约束（都是实测出来的）：

    1. **整个「读-改-写」必须在锁里**：否则并发保存互相覆盖（4 线程丢 2 个更新）。
    2. **没有实际变化就不要写盘**：写盘会改 mtime → 触发热重载 → 又会重读配置。
       无谓重写还会把 `.bak` 覆盖成「和现在一样的内容」，用户的最后一版好配置就没了。
    3. **写盘前必须重新读一次**：锁保证同一进程内串行；重读保证「上一次写进来
       的内容」不会被我这次基于旧快照的写覆盖掉。
    """
    lock = _config_write_lock(cfg_path)
    with lock:
        try:
            import yaml
            from pathlib import Path

            # _read_yaml 会校验「根节点必须是键值对」并把 YAMLError 变成可读的 ConfigError
            # **必须在锁内读**：锁外读进来的可能是别的线程马上要覆盖掉的旧内容。
            existing = _read_yaml(Path(cfg_path))

            if "cooldown" in raw:
                _merge_section(existing, "cooldown", raw["cooldown"])
            if "rate_limit" in raw:
                _merge_section(existing, "rate_limit", raw["rate_limit"])
            if "features" in raw:
                _apply_feature_section(existing, raw["features"])
            if "templates" in raw:
                _merge_section(existing, "features", raw["templates"])
            if "room_display_id" in raw:
                existing["room_display_id"] = raw["room_display_id"]
            if "anchor_uid" in raw:
                existing["anchor_uid"] = raw["anchor_uid"]
            if "bot_name" in raw:
                _section(existing, "web_ui")["bot_name"] = raw["bot_name"]
            if "account_uid" in raw:
                existing["account_uid"] = raw["account_uid"]
            if "room_name" in raw:
                existing["room_name"] = raw["room_name"]
            if "web_ui" in raw:
                _merge_section(existing, "web_ui", raw["web_ui"], drop_secrets=True)
            if "keyword_reply" in raw:
                _section(existing, "features")["keyword_reply"] = raw["keyword_reply"]
            if "custom_fortunes" in raw:
                existing["custom_fortunes"] = raw["custom_fortunes"]
            if "llm" in raw:
                _merge_section(existing, "llm", raw["llm"], drop_secrets=True)
            if "runtime" in raw:
                _merge_section(existing, "runtime", raw["runtime"])

            body = yaml.dump(existing, default_flow_style=False, allow_unicode=True,
                             sort_keys=False)
            new_text = _CONFIG_AUTOGEN_HEADER + body
            # 内容没变就不写：省一次 mtime 抖动（会触发机器人热重载）、
            # 也避免把 .bak 刷成「和现在一样」而丢掉用户最后一版好配置。
            try:
                old_text = Path(cfg_path).read_text(encoding="utf-8")
            except OSError:
                old_text = ""
            if old_text == new_text:
                return True
            atomic_write_text(cfg_path, new_text, backup=True)
            return True
        except ConfigError:
            # 配置文件本身是坏的：交给调用方变成可读的 4xx，别吞成 False
            raise
        except Exception as exc:
            logger = logging.getLogger("config")
            logger.warning("config save failed: %s", exc)
            return False


def _parse_keyword_reply(raw: Any) -> KeywordReplyConfig:
    if not isinstance(raw, dict):
        return KeywordReplyConfig(enabled=False, cooldown_seconds=30, rules=[])
    enabled = bool(raw.get("enabled", False))
    cooldown = int(raw.get("cooldown", 30))
    rules_raw = raw.get("rules", [])
    rules: list[KeywordRule] = []
    if isinstance(rules_raw, list):
        for item in rules_raw:
            if not isinstance(item, dict):
                continue
            keywords = item.get("keywords")
            if not isinstance(keywords, list) or not keywords:
                continue
            reply = str(item.get("reply", ""))
            if not reply:
                continue
            allowed_raw = item.get("allowed_uids")
            allowed_uids = None
            if isinstance(allowed_raw, list):
                allowed_uids = [int(u) for u in allowed_raw if isinstance(u, (int, str)) and str(u).isdigit()]
            rules.append(KeywordRule(
                keywords=[str(k) for k in keywords],
                reply=reply,
                match_mode=str(item.get("match_mode", "contains")),
                allowed_uids=allowed_uids,
                time_start=int(item.get("time_start", 0)),
                time_end=int(item.get("time_end", 23)),
            ))
    return KeywordReplyConfig(
        enabled=enabled,
        cooldown_seconds=cooldown,
        rules=rules,
    )


# ── 房间隔离支持 ──

DEFAULT_ROOMS_DIR = "rooms"

#: 机器人心跳文件名（房间 data 目录下）。
#: bot.py 写、WebUI 与守护进程读、auth.py 在等待扫码期间也要写 ——
#: 三处必须用同一个名字，所以放在这里而不是各自定义。
HEARTBEAT_FILE = "bot_status.json"


#: `get_room_path` 的绝对路径解析缓存。
#: Windows 上 `Path.resolve()` 每次都要 `nt._getfinalpathname`（每个路径分量一次
#: 系统调用）—— 实测 `/api/rooms` 里 1240 次 resolve 占了整次请求 **63%** 的时间
#: （6 个房间 26ms/次里 16ms 是它）。房间数是固定的，这个解析结果一辈子不会变。
#: 只缓存**绝对路径**：相对路径依赖 cwd，cwd 可能变。
_ROOM_BASE_CACHE: dict[str, Path] = {}
_ROOM_BASE_CACHE_MAX = 64


def _resolved_base(base_dir: str | Path | None) -> Path:
    """把 rooms 根的父目录解析成绝对路径（带缓存）。"""
    raw = base_dir if base_dir is not None else "."
    p0 = Path(raw)
    if not p0.is_absolute():
        return p0.resolve()          # 相对路径不能缓存（依赖 cwd）
    key = str(raw)
    hit = _ROOM_BASE_CACHE.get(key)
    if hit is not None:
        return hit
    resolved = p0.resolve()
    if len(_ROOM_BASE_CACHE) >= _ROOM_BASE_CACHE_MAX:
        _ROOM_BASE_CACHE.clear()
    _ROOM_BASE_CACHE[key] = resolved
    return resolved


def get_room_path(room_id: str | int, base_dir: str | Path | None = None) -> Path:
    """返回房间目录路径: <base_dir>/rooms/<room_id>/"""
    base = _resolved_base(base_dir)
    return base / DEFAULT_ROOMS_DIR / str(room_id)


def load_room_config(room_id: str | int, base_dir: str | Path | None = None) -> AppConfig:
    """按房间加载配置: rooms/<room_id>/config.yaml"""
    room_dir = get_room_path(room_id, base_dir)
    cfg_path = room_dir / "config.yaml"
    if not cfg_path.exists():
        raise FileNotFoundError(
            f"Room config not found: {cfg_path}. "
            f"Create room config first or use '--room init'."
        )
    return load_config(str(cfg_path))


def ensure_room_dirs(room_id: str | int, base_dir: str | Path | None = None) -> Path:
    """
    确保房间目录结构存在，返回房间目录 Path。

    目录结构:
        rooms/<room_id>/
            config.yaml     ← 房间配置（由外部或模板创建）
            data/
                bot.db      ← 房间专用数据库
                credential.json
    """
    room_dir = get_room_path(room_id, base_dir)
    (room_dir / "data").mkdir(parents=True, exist_ok=True)
    return room_dir


def find_template_config(base_dir: str | Path | None = None) -> Path | None:
    """找一份可用的配置模板，供「新建房间」复制。

    历史问题：新建房间时只去 base_dir 下找 config.yaml / config.example.yaml，
    一旦运行布局不同（冻结版把配置放在 %LOCALAPPDATA%\\Ayabot、从别的目录启动、
    用户手动删过根配置），就直接报「根目录 config.yaml 不存在」而失败。

    这里把搜索范围放到所有可能的位置，顺序按「越通用越优先」：
      1. PyInstaller 解包目录（exe 里嵌的模板，最可靠）
      2. 包根目录（源码运行时 = 仓库根）
      3. 调用方给的 base_dir
      4. 当前工作目录
    """
    cands: list[Path] = []

    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        cands += [Path(meipass) / "config.example.yaml", Path(meipass) / "config.yaml"]

    pkg_root = Path(__file__).resolve().parent.parent
    cands += [pkg_root / "config.example.yaml", pkg_root / "config.yaml"]

    if base_dir:
        base = Path(base_dir).resolve()
        cands += [base / "config.example.yaml", base / "config.yaml"]

    cwd = Path.cwd()
    cands += [cwd / "config.example.yaml", cwd / "config.yaml"]

    for p in cands:
        try:
            if p.is_file() and p.stat().st_size > 0:
                return p
        except OSError:
            continue
    return None


def write_default_config(dst: str | Path) -> Path:
    """写一份最小可用的配置（找不到任何模板时的最终兜底）。

    这样「新建房间」永远不会因为缺模板而失败：哪怕用户的配置文件被删了，
    也能生成一份 load_config() 能解析的配置，其余字段全部走内置默认值。
    （不要试图 AppConfig() 再 dump —— 它的每个子配置都是必填参数。）
    """
    import yaml as _yaml

    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {
        "room_display_id": 0,
        "anchor_uid": 0,
        "storage": {"sqlite_path": "data/bot.db"},
        "auth": {"credential_store_path": "data/credential.json"},
        "web_ui": {"port": 8000},
    }
    dst.write_text(_yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return dst


def migrate_legacy_data(room_id: str | int, base_dir: str | Path | None = None) -> bool:
    """
    如果检测到旧的 data/bot.db，自动迁移到 rooms/<room_id>/data/bot.db。
    返回 True 表示执行了迁移。
    """
    base = Path(base_dir or ".").resolve()
    old_db = base / "data" / "bot.db"
    old_credential = base / "data" / "credential.json"
    target_dir = get_room_path(room_id, base) / "data"
    target_dir.mkdir(parents=True, exist_ok=True)

    migrated = False
    if old_db.exists() and not (target_dir / "bot.db").exists():
        import shutil
        shutil.move(str(old_db), str(target_dir / "bot.db"))
        logging.getLogger("config").info("migrated data/bot.db → %s", target_dir / "bot.db")
        migrated = True

    if old_credential.exists() and not (target_dir / "credential.json").exists():
        import shutil
        shutil.move(str(old_credential), str(target_dir / "credential.json"))
        logging.getLogger("config").info("migrated data/credential.json → %s", target_dir / "credential.json")
        migrated = True

    return migrated
