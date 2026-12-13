"""
Ayabot 跨平台进程管理器
────────────────────
统一管理 Bot 子进程的启动/停止/状态查询。

平台兼容：
  - Linux / macOS：Popen + signal
  - Windows：Popen + terminate()
  - Docker / Podman：容器外只需跟踪 PID
  - 无 root 依赖，零权限要求

冻结模式（PyInstaller .exe）：
  改用 in-process asyncio Task 运行 Bot，因为 .exe 无法作为 Python 解释器
  启动子进程。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("bili-live-robot.process_manager")

# ── 全局运行时状态 ──────────────────────────────────────────
# 进程 PID 持久化到 rooms/<id>/bot.pid，进程对象在 WebUI 生命周期内保持
_procs: dict[str, subprocess.Popen] = {}

# 房间根目录（可由 set_rooms_base_dir 覆盖，兼容 PyInstaller 打包）
_rooms_base_dir: Path | None = None

# 同进程 Bot 实例（PyInstaller 冻结模式）
# room_id -> (robot, auth_manager, asyncio.Task)
_inproc_bots: dict[str, tuple[Any, Any, asyncio.Task]] = {}

# 最近一次子进程退出码（用于向 WebUI 汇报崩溃原因）
_LAST_EXIT_CODE: dict[str, int] = {}

#: 启动**未经证实**的房间（进程还活着，但在 `_START_VERIFY_MAX` 内没写出
#: `config_ok` 阶段标记）。`/api/rooms/<id>/start` 靠它决定回「已启动」还是
#: 「启动中」—— 只凭「进程还活着」就报「已启动」是本项目反复踩的同一个坑。
_UNVERIFIED_START: set[str] = set()


def last_exit_code(room_id: str) -> Optional[int]:
    return _LAST_EXIT_CODE.get(room_id)



def set_rooms_base_dir(dir_path: str | Path) -> None:
    """设置 rooms/ 的基础目录路径（覆盖默认的自动检测）。"""
    global _rooms_base_dir
    _rooms_base_dir = Path(dir_path).resolve()


def _get_rooms_dir() -> Path:
    """返回 rooms/ 上级目录（项目根或自定义数据目录）。"""
    if _rooms_base_dir is not None:
        return _rooms_base_dir
    return Path(__file__).resolve().parent.parent


def _pidfile(room_id: str) -> Path:
    return _get_rooms_dir() / "rooms" / room_id / "bot.pid"


def _lockfile(room_id: str) -> Path:
    return _get_rooms_dir() / "rooms" / room_id / "bot.lock"


def _rooms_dir_path() -> Path:
    """返回 rooms/ 目录的绝对路径。"""
    return _get_rooms_dir() / "rooms"


#: 「心跳还算新鲜」的阈值：Bot 每 15 秒写一次心跳，90 秒没更新基本就死了。
_PIDFILE_HB_FRESH = 90.0

#: **一个心跳都没有**时，pidfile 还能算「刚启动」的时限。
#: 超过这个时间还没写出第一份心跳，那个 pid 基本就是被别的程序复用了。
_STALE_PIDFILE_GRACE = 600.0


def _heartbeat_candidates(room_dir: Path) -> list[Path]:
    """心跳文件可能出现的位置（**按优先级**）。

    心跳由 `LiveRobot._status_path()` / `AuthManager._write_waiting_heartbeat()`
    写在 `Path(storage.sqlite_path).parent`，标准部署下就是
    `rooms/<id>/data/bot_status.json`。而 WebUI 侧（`_room_data_file`）也只在
    `data/` 下找。

    这里以前**只找 `rooms/<id>/bot_status.json`（房间根目录）** —— 那个路径在
    任何部署形状下都不存在，于是 `_pidfile_owner_is_live()` 永远返回
    「没有心跳文件」→ 每次 WebUI 启动都把它当成残留 pidfile 删掉 →
    `_is_running()` 变 False → 界面显示「已停止」（而 Bot 正在收礼物）→
    自动恢复/用户点启动再起一个 → **同一个直播间两个 Bot**，
    而且旧那个的 pidfile 已经没了，「停止」永远停不掉它。
    实测在真实机器上攒出过 31 对孤儿进程。

    房间根目录那个位置一起保留：老数据/手工搬动过的部署里可能真有。
    """
    hb = "bot_status.json"
    try:
        from .config import HEARTBEAT_FILE as hb  # noqa: PLC0415
    except Exception:  # noqa: BLE001
        pass
    return [room_dir / "data" / hb, room_dir / hb]


def _read_heartbeat(room_dir: Path) -> Optional[dict]:
    for path in _heartbeat_candidates(room_dir):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if isinstance(data, dict):
            return data
    return None


def _heartbeat_pid(room_dir: Path) -> int:
    hb = _read_heartbeat(room_dir)
    if not hb:
        return 0
    try:
        return int(hb.get("pid") or 0)
    except (TypeError, ValueError):
        return 0


def _pidfile_owner_is_live(d: Path, pid: Optional[int]) -> tuple[bool, str]:
    """pidfile 指向的 Bot 现在**还活着吗**。返回 (是否活着, 原因)。

    为什么不只靠 `os.kill(pid, 0)`：Windows 上这个调用对**刚退出的进程**
    仍然返回成功（内核还留着进程对象），实测：子进程 `wait()` 之后立刻
    `os.kill(pid, 0)` 依然不抛异常。于是「Bot 崩了」会被判成「活着」，
    房间永远显示运行中、自动启动永远跳过它 —— 换成了一个更糟的死锁。

    所以主判据是**心跳新鲜度**：Bot 每 15 秒写一次，90 秒没更新基本就死了。

    `hb_pid` 与 pidfile 的 pid **允许不同**：
      - uv 建的 venv 里 `.venv/Scripts/python.exe` 是个 trampoline，
        它再拉起真正的解释器 —— `Popen.pid` 记的是 trampoline，
        `os.getpid()`（心跳里）记的是真正在跑的进程，两者**永远不同**。
      - 以前这里把「不一致」当成「PID 复用或残留」直接判死，于是每次
        WebUI 启动都把活着的 Bot 判成死的（见 `_heartbeat_candidates` 的注释）。
      - 防 PID 复用不需要这个比较：心跳文件是**每个房间一个**，
        只有这个房间的 Bot 会写它，`ts` 新鲜就等于「有 Bot 正在为这个房间干活」。

    判据表：
      - 有心跳且 `ts` 新鲜 → 只要 pidfile 的 pid 或心跳的 pid 有一个活着就算活着
      - 有心跳但 `ts` 过期 → 死了（崩溃留下的残留）
      - 没有心跳文件 → 只按 pidfile 的 pid 判断（老版本/刚启动还没写心跳）
    """
    if not pid:
        return False, "pidfile 内容不可解析"
    hb = _read_heartbeat(d)
    if not isinstance(hb, dict):
        # 没有心跳：要么刚启动（还没来得及写第一份），要么这个 pid 已经被别的
        # 程序复用了。
        # **不能一律判死**：`cleanup_all_stale_pidfiles()` 在 WebUI 启动 3 秒后
        # 就跑，而 Bot 进程从 Popen 到第一次写心跳之间有一个窗口 —— 删掉它
        # 就是「同一房间两个 Bot、旧那个停不掉」。
        # 也不能无限期判活：那样 PID 被复用时会永远显示「运行中」、自动启动
        # 永远跳过它。所以用 pidfile 的年龄做上界。
        if not _pid_alive(pid):
            return False, "没有心跳文件且进程已退出"
        try:
            age = time.time() - (d / "bot.pid").stat().st_mtime
        except OSError:
            age = 0.0
        if age <= _STALE_PIDFILE_GRACE:
            return True, (f"没有心跳文件，但 pid={pid} 存活且 pidfile 是 {int(age)}s "
                          f"前写的（可能刚启动，还没写出第一份心跳）")
        return False, (f"没有心跳文件，pid={pid} 虽存活但 pidfile 已 {int(age)}s "
                       f"没更新过（多半是 PID 被复用了）")
    try:
        hb_pid = int(hb.get("pid") or 0)
        hb_ts = float(hb.get("ts") or 0)
    except (TypeError, ValueError):
        return False, "心跳字段不可解析"
    age = time.time() - hb_ts
    if hb_ts <= 0 or age > _PIDFILE_HB_FRESH:
        return False, f"心跳已 {int(age)}s 未更新"
    # 心跳是本进程写的（冻结 exe 的同进程 Bot）：它证明不了「另有一个 Bot 子进程
    # 活着」。同进程 Bot 停掉之后心跳还在，若拿它当证据，房间会永远显示运行中。
    if hb_pid == os.getpid():
        if pid != os.getpid() and _pid_alive(pid):
            return True, f"pid={pid} 存活（心跳由本进程写入，不参与判断）"
        return False, "心跳来自本进程（同进程 Bot 已停止），pidfile 指向的进程也不是独立 Bot"
    if hb_pid and hb_pid != pid and _pid_alive(hb_pid):
        return True, f"心跳 pid={hb_pid}（与 pidfile={pid} 不同，启动器/解释器分离）心跳 {int(age)}s 前"
    if _pid_alive(pid):
        return True, f"pid={pid} 心跳 {int(age)}s 前"
    if hb_pid and _pid_alive(hb_pid):
        return True, f"心跳 pid={hb_pid} 心跳 {int(age)}s 前"
    return False, f"心跳 {int(age)}s 前，但进程都已退出（pid={pid} hb={hb_pid}）"


def cleanup_all_stale_pidfiles() -> int:
    """扫描 rooms/ 目录，清理**已经死掉的**进程留下的 bot.pid / bot.lock。

    名字里有 stale，但以前它**无条件删除所有 pidfile** —— 这是「统计翻倍」
    的一条真实路径：

      WebUI 重启（`web_serve.py` 被 systemd/nohup 重拉、或开发模式下关掉窗口）
      → 房间 Bot 是它的**子进程**，父进程死了子进程照样活着（Linux 上不会被带走）
      → 新进程 3 秒后跑这个函数，把还活着的 Bot 的 pidfile 删了
      → `_is_running()` 看不到 pidfile → 判定房间「已停止」
      → `_auto_start_rooms()` 再起一个 Bot
      → **同一个直播间两个 Bot**：礼物记两遍、弹幕回两遍，而且旧 Bot 谁也停不掉
        （界面上「停止」只会杀新那个）。

    现在只在「确实活着」时才保留，判据见 `_pidfile_owner_is_live()`。
    """
    rooms_dir = _rooms_dir_path()
    if not rooms_dir.exists():
        return 0
    cleaned = 0
    kept_live = 0
    for d in rooms_dir.iterdir():
        if not d.is_dir():
            continue
        pidf = d / "bot.pid"
        if pidf.exists():
            pid: Optional[int] = None
            try:
                pid = int(pidf.read_text(encoding="utf-8").strip() or 0) or None
            except (ValueError, OSError):
                pid = None
            alive, why = _pidfile_owner_is_live(d, pid)
            if alive:
                kept_live += 1
                logger.info("room %s 的 Bot 仍活着（%s），保留 pidfile 不重复启动",
                            d.name, why)
                continue
            logger.debug("room %s 清理残留 pidfile：%s", d.name, why)
            try:
                pidf.unlink()
                cleaned += 1
            except OSError as exc:
                logger.warning("cleanup pidfile %s failed: %s", pidf, exc)
        # lock 文件从来没有真正的持有者（没人创建它），残留就直接删
        lockf = d / "bot.lock"
        if lockf.exists():
            try:
                lockf.unlink()
                cleaned += 1
            except OSError as exc:
                logger.warning("cleanup lockfile %s failed: %s", lockf, exc)
    if cleaned or kept_live:
        logger.info("cleaned %d stale pid/lock files from %s (kept %d live bots)",
                    cleaned, rooms_dir, kept_live)
    return cleaned


# ── 自动检测是否使用同进程模式 ──


def _use_inprocess() -> bool:
    """冻结模式（PyInstaller .exe）下使用同进程运行 Bot。"""
    return getattr(sys, "frozen", False)


# ── 同进程 Bot 运行（冻结模式） ──────────────────────────────


def _atomic_write_state(path: Path, text: str) -> None:
    """状态文件原子写（`bot.pid` / `bot_error.json`）。

    **必须是原子的**：这些文件决定「房间是不是在跑」「它为什么退出」。
    直接 `write_text` 在写到一半被打断（断电、被杀软锁、磁盘满）会留下空文件：

      - `bot.pid` 截空 → `_read_pid()` 返回 None → 界面显示「已停止」
        （而 Bot 正在收礼物）→ 自动恢复再起一个 → 同一房间两个 Bot
      - `bot_error.json` 截空 → 「启动失败」的原因消失，只剩一句
        「请查看该房间的日志」

    `atomic_write_text` 在 Windows 上会因「有人正在读目标」抛 WinError 5/32，
    所以这里退回就地写（只有几十字节，读侧解析失败时按空值处理）。
    """
    try:
        from .config import atomic_write_text  # noqa: PLC0415
        atomic_write_text(path, text)
        return
    except Exception as exc:  # noqa: BLE001
        logger.debug("atomic write %s failed (%s)，退回就地写", path.name, exc)
    try:
        path.write_text(text, encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        logger.debug("write %s failed: %s", path.name, exc)


def _write_bot_error(data_dir: Path, exc: BaseException) -> None:
    """把 Bot 崩溃的「为什么」写进 data_dir/bot_error.json，留给守护进程展示。

    只留异常类型、消息和 traceback 最后三行 —— 完整堆栈在日志里，这里要的是
    用户在界面上能一眼看懂的一句话。

    **但「给人看的异常」不许拼 traceback**：`CredentialError` 的消息本身就是
    一句完整的话（「未找到 B站 登录凭证。请到 WebUI「用户管理 → B站账号」扫码登录…」），
    拼上栈尾之后实测长这样：

        CredentialError: 未找到 B站 登录凭证。请到 WebUI…扫码登录后重启房间。
        | f"{reason}。请到 WebUI「用户管理 → B站账号」扫码登录后重启房间。"
        / ) / app.auth.CredentialError: 未找到 B站 登录凭证。请到…

    同一条消息重复两遍，中间夹着源码行。`user_facing = True` 的异常只取消息。
    """
    try:
        import traceback

        # **必须脱敏**：这个文件会被原样显示在 WebUI 的房间卡片上（用户还会
        # 截图/贴到 issue）。aiohttp 的连接错误会把完整 URL 拼进异常消息，
        # 而很多 LLM 中转站把密钥写在 URL 路径里（`…/v1/sk-xxx/chat/…`），
        # 网关的 401 响应也常回显 `Incorrect API key provided: sk-xxx`。
        from app.redact import redact_text  # noqa: PLC0415

        if getattr(exc, "user_facing", False):
            detail = redact_text(exc, limit=280)
        else:
            tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
            tail = " / ".join(ln.strip() for ln in tb.strip().splitlines()[-3:])
            detail = redact_text(f"{type(exc).__name__}: {exc} | {tail}", limit=280)
        data_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_state(
            data_dir / "bot_error.json",
            json.dumps({"ts": int(time.time()), "reason": detail}, ensure_ascii=False))
    except Exception as exc2:  # noqa: BLE001
        logger.debug("write bot_error failed: %s", exc2)


def _write_bot_error_reason(data_dir: Path, reason: str) -> None:
    """已经有可读原因时直接写，不要再包一层 `RuntimeError: ... | traceback`。

    （`_write_bot_error` 会把异常类型和栈尾拼起来，对「进程秒退」这种
    本身就只有一句话的原因会变成同一个句子重复两遍。）
    """
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        from app.redact import redact_text  # noqa: PLC0415

        _atomic_write_state(
            data_dir / "bot_error.json",
            json.dumps({"ts": int(time.time()),
                        "reason": redact_text(reason, limit=400)}, ensure_ascii=False))
    except Exception as exc:  # noqa: BLE001
        logger.debug("write bot_error reason failed: %s", exc)


def _read_bot_error_reason(data_dir: Path) -> str:
    """读出 `bot_error.json` 里的原因（**不删除**）。

    和 server.py 的 `_take_bot_error()` 不同：那边是守护进程消费完就删，这里
    读的同时还要把同一句话交给 `/api/rooms/{id}/start` 的响应，删了就没人能说了。
    """
    try:
        path = data_dir / "bot_error.json"
        if not path.exists():
            return ""
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return str(data.get("reason") or "")
    except Exception as exc:  # noqa: BLE001
        logger.debug("read bot_error reason failed: %s", exc)
    return ""


async def start_bot_in_process(room_id: str) -> bool:
    """在当前进程内启动 Bot（asyncio Task）。

    返回 True = **验证过它真的活着**（`_START_VERIFY_SECONDS` 内没有退出），
    不是「Task 建出来了」。以前返回的是后者，于是启动即崩也报「已启动」。

    注意：启动不再阻塞等待凭证校验 —— 登录失效时 Bot 会保持运行并写
    auth_status.json，由 WebUI 引导用户重新扫码，登录后自动恢复。
    """
    # 同进程模式（冻结 exe）是另一条 spawn 路径，但危害一样：它会用真实凭证
    # 连真实直播间、把心跳写进用户目录。闸必须与 `start_room()` 完全一致。
    if _test_guard_blocks_spawn(_get_rooms_dir()):
        logger.error(
            "拒绝在当前进程内启动房间 %s：rooms 根目录就是仓库里的真实 rooms/。"
            "自检脚本必须先隔离 rooms 根目录（AYABOT_TEST_GUARD=1 生效中）。", room_id)
        return False
    # 检查是否已在运行
    if _inproc_is_running(room_id):
        logger.info("room %s in-process bot already running", room_id)
        return True

    from app.auth import AuthManager  # noqa: PLC0415
    from app.bot import LiveRobot  # noqa: PLC0415
    from app.config import ConfigError, load_config  # noqa: PLC0415

    root = _get_rooms_dir()
    rooms_dir = root / "rooms" / room_id
    config_path = rooms_dir / "config.yaml"
    if not config_path.exists():
        logger.error("room %s config not found: %s", room_id, config_path)
        return False

    try:
        config = load_config(str(config_path))
    except ConfigError as exc:
        # 配置写错了是**用户能自己修**的问题，不该报一个栈了事。
        # 同时也写进 bot_error.json，让 WebUI 的房间卡片直接把原因显示出来
        # （否则用户只看到「启动失败，请查看该房间的日志」，而 200 行配置里
        # 根本找不到是哪一项）。
        logger.error("room %s 配置有问题：%s", room_id, exc)
        _write_bot_error(rooms_dir / "data", exc)
        return False
    except Exception as exc:
        logger.error("room %s config load failed: %s", room_id, exc, exc_info=True)
        _write_bot_error(rooms_dir / "data", exc)
        return False

    auth = AuthManager(config)
    holder: dict[str, Any] = {"robot": None}

    # ── 房间自己的日志文件 ──
    # 冻结 exe 里 Bot 是同进程 Task，日志全落到托盘那个共享的 ayabot.log 上，
    # `rooms/<id>/bot.log` 从来不存在 —— 于是「日志」标签永远空白，用户报
    # 「机器人莫名其妙关了」时我们手里没有任何现场。子进程模式靠 stdout 重定向
    # 解决这件事，同进程模式必须自己挂 handler。
    from app.logutil import ROOM_CTX, drop_tracked, install_tracked
    room_log_path = rooms_dir / "bot.log"
    # **先把上一轮的 handler 摘干净，再截断**。
    # `truncate_log_file` 是 `write_text`（mode 'w'，从偏移 0 覆盖），而
    # `install_tracked` 内部才会 `drop_tracked`。顺序反了就有这么一段窗口：
    # 截断已经把文件改短，上一轮 handler 手里还有没 flush 的日志，它一 close
    # 就按**旧偏移**写回去 —— 结果就是 bot.log 里出现「行首被吃掉」的碎片
    # （实测真实文件里出现过 `62 [DEBUG] ...` 这种行，前后时间还倒退了 4 分钟）。
    # 日志是用户报「机器人莫名其妙关了」时唯一能拿到的现场，不能让它烂掉。
    try:
        drop_tracked(room_id)
    except Exception as exc:  # noqa: BLE001
        logger.debug("room %s drop previous log handler failed: %s", room_id, exc)
    try:
        truncate_log_file(room_log_path)   # 和子进程模式一样，先防无限增长
    except Exception as exc:  # noqa: BLE001
        logger.debug("truncate room log failed: %s", exc)
    # 同进程模式以前完全不读 config.runtime.log_level（界面上的「日志级别」
    # 在 exe 里从来没生效过）—— 用户想开 DEBUG 查「统计为什么是 0」时会发现
    # 什么也没多出来。这里按房间生效，并只下调根 logger 的级别。
    _want_level = getattr(logging, str(config.runtime.log_level or "INFO").upper(),
                          logging.INFO)
    install_tracked(room_id, room_log_path, level=_want_level)

    async def _supervised_run() -> None:
        # 上下文变量让同一个 logger 的日志能分清是哪个房间的
        ROOM_CTX.set(room_id)
        try:
            credential = await auth.prepare_credential()
            auth.start_refresh_loop(credential)
            robot = LiveRobot(config=config, credential=credential, auth=auth,
                              config_path=str(config_path))
            holder["robot"] = robot
            await robot.run()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            # 任何异常都不能让同进程 Bot 静默消失（Windows 冻结模式主要崩溃点）
            logger.error("room %s bot task crashed: %s", room_id, exc, exc_info=True)
            try:
                # 用 `write_error` 而不是 `write_status("error")`：凭证正在等扫码时
                # 不许把 needs_login 覆盖成 error，否则界面上「请重新扫码」整块消失。
                auth.write_error(f"机器人异常退出：{exc}"[:300])
            except Exception:  # noqa: BLE001
                pass
            # 把「为什么退出」留给守护进程展示。守护进程只看到 status!=running，
            # 会写一句「进程已退出」，用户完全不知道是代码 bug、网络问题还是被系统杀了。
            _write_bot_error(Path(config.storage.sqlite_path).parent, exc)
        finally:
            # 任务怎么结束的都要摘：崩溃重启一次就会再挂一组，
            # 不摘的话日志每行写两遍、三遍，用户会以为「机器人一直在崩」。
            drop_tracked(room_id)
            # **凭证刷新循环也必须收掉**。它在 `prepare_credential()` 之后就起来了，
            # 而 Bot 崩溃时走的是 `except Exception`（甚至什么都不走就结束了），
            # 以前没人 cancel 它 → 每崩一次就多一个循环，各自每 5 分钟刷同一个
            # B站 凭证。刷新是轮换语义，多个循环互相把对方的 cookie 作废 →
            # 用户看到「刚才还好好的，现在又说登录失效」。
            # 这里必须用同步版：finally 可能正在 CancelledError 展开中，await 会立刻再抛。
            auth.cancel_refresh_now()

    # 上一轮崩溃后 entry 还留在 `_inproc_bots` 里（`_supervised_run` 的 finally
    # 只摘了日志 handler）。不先收掉它，下面覆盖式赋值就把它的 AuthManager 弄丢了 ——
    # 连带那个还在跑的凭证刷新循环。实测连点三次「启动」能攒出 3 个。
    stale = _inproc_bots.pop(room_id, None)
    if stale is not None:
        try:
            await stale[1].stop()
        except Exception as exc:  # noqa: BLE001
            logger.debug("room %s 清理上一轮 auth 失败: %s", room_id, exc)

    task = asyncio.create_task(_supervised_run(), name=f"bot-{room_id}")
    _inproc_bots[room_id] = (holder, auth, task)

    # 和子进程模式一样的「真的起来了」验证（`start_room` 里那个 `_START_VERIFY_SECONDS`）。
    # `create_task` 成功 ≠ Bot 活着：`prepare_credential()` 抛异常、`LiveRobot.run()`
    # 立刻崩，都会让 Task 在 100ms 内结束，而这里以前从此 return True →
    # `/api/rooms/{id}/start` 返回 200 `{"ok": true, "status": "running"}`，
    # 用户看到「已启动」，刷新一下是「已停止」，并且永远不知道原因。
    # 冻结 exe 里 Bot 就是这个 Task，所以这条路上**没有任何**启动验证。
    deadline = time.time() + _START_VERIFY_SECONDS
    while time.time() < deadline:
        if task.done():
            break
        await asyncio.sleep(0.1)

    if task.done():
        _inproc_bots.pop(room_id, None)
        try:
            await auth.stop()
        except Exception:  # noqa: BLE001
            pass
        reason = _read_bot_error_reason(Path(config.storage.sqlite_path).parent)
        if not reason:
            try:
                exc = task.exception()
            except Exception:  # noqa: BLE001
                exc = None
            reason = (f"{type(exc).__name__}: {exc}" if exc
                      else "Bot 启动后立即退出（没有留下异常信息）")
        logger.error("room %s 启动后立即退出：%s", room_id, reason)
        return False

    logger.info("room %s in-process bot started", room_id)
    return True


async def stop_bot_in_process(room_id: str) -> bool:
    """停止当前进程内的 Bot Task。"""
    entry = _inproc_bots.pop(room_id, None)
    if entry is None:
        return True
    holder, auth, task = entry
    # 三步**各自独立兜底**：`robot.shutdown()` 抛了也必须继续 cancel 主 Task。
    # 以前整个函数体共用一个 try/except，于是 shutdown() 里任何一个异常
    # （最典型的是它 await 一个已经崩掉的后台任务）都会让 `task.cancel()` 被跳过 ——
    # 界面显示「已停止」，Bot 还在收礼物、还在写库，再点「启动」变成两个 Bot。
    robot = holder.get("robot")
    if robot is not None:
        try:
            await robot.shutdown()
        except Exception as exc:  # noqa: BLE001
            logger.warning("room %s robot.shutdown() 失败（继续强制停）：%s", room_id, exc)
    try:
        loop_closed = task.get_loop().is_closed()
        task.cancel()
        if not loop_closed:
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:  # noqa: BLE001
                logger.warning("room %s bot task 退出时异常：%s", room_id, exc)
    except Exception as exc:  # noqa: BLE001
        logger.warning("room %s cancel bot task failed: %s", room_id, exc)
    try:
        await auth.stop()
    except Exception as exc:  # noqa: BLE001
        logger.warning("room %s auth.stop failed: %s", room_id, exc)
    from app.logutil import drop_tracked  # noqa: PLC0415
    drop_tracked(room_id)   # 日志句柄必须关，否则 Windows 上删不掉房间目录
    logger.info("room %s in-process bot stopped", room_id)
    return True


def _inproc_is_running(room_id: str) -> bool:
    """检查同进程 Bot 是否存活（同步安全）。"""
    entry = _inproc_bots.get(room_id)
    if entry is None:
        return False
    _, _, task = entry
    if task.done():
        return False
    # Task 所在的事件循环已关闭 → 它永远不会再执行。典型成因：在别的线程里
    # new_event_loop() 之后立刻 close()（启动期自动恢复房间时的老写法）。
    # 这种「假运行的僵尸 Task」会让上层以为房间在跑，从而跳过真正的启动。
    loop = task.get_loop()
    if loop.is_closed() or not loop.is_running():
        logger.warning(
            "room %s in-process bot 的 Task 所在事件循环已关闭，判定为未运行并清理", room_id
        )
        _inproc_bots.pop(room_id, None)
        return False
    return True


# ── 子进程模式（常规 Python 运行） ──────────────────────────


def _test_guard_blocks_spawn(root: Path) -> bool:
    """自检/预览模式下的硬闸：不许对**仓库里的真实 rooms/** 起 Bot。

    为什么需要这一层（这是第二类同一事故）：
      `AYABOT_NO_AUTOSTART` 只挡住「启动时自动把房间拉起来」。但只要哪个自检脚本
      没隔离 `rooms` 根目录，任何一条 `/api/rooms/<id>/start`（或者直接
      `start_room()`）都会真的 spawn 一个 `python -m app.main --room <真实房号>` ——
      用用户**真实的 B站 凭证**连真实直播间，还把心跳/pidfile 写进用户目录。
      实测在用户机器上攒出过 6 个这样的孤儿进程（3 组父+venv转发），跑了 1 个多小时，
      自己都不知道。
      靠「每个脚本记得隔离」不可靠（116 个脚本），所以把闸放在唯一的 spawn 点上，
      判据是**目标目录是不是仓库里的那份真实 rooms/**。

    只在 `AYABOT_TEST_GUARD=1` 时生效（由 `run_all_checks` 给所有子进程设），
    正常运行（用户自己启动机器人）完全不受影响。
    """
    if os.environ.get("AYABOT_TEST_GUARD") != "1":
        return False
    try:
        target = (Path(root) / "rooms").resolve()
        repo_rooms = (Path(__file__).resolve().parent.parent / "rooms").resolve()
    except OSError:
        return False
    return target == repo_rooms


def start_room(room_id: str) -> bool:
    """启动房间 Bot 子进程。返回 True 表示成功启动。"""
    # 检查是否已在运行
    if _is_running(room_id):
        logger.info("room %s already running, skip start", room_id)
        return True

    root = _get_rooms_dir()
    if _test_guard_blocks_spawn(root):
        logger.error(
            "拒绝启动房间 %s：目标目录就是仓库里的真实 rooms/（%s）。"
            "自检脚本必须先把 rooms 根目录隔离到临时目录（AYABOT_TEST_GUARD=1 生效中）。",
            room_id, root)
        return False
    rooms_dir = root / "rooms" / room_id
    config_path = rooms_dir / "config.yaml"
    if not config_path.exists():
        logger.error("room %s config not found: %s", room_id, config_path)
        return False

    log_path = rooms_dir / "bot.log"
    # 追加前先截断，防止无限增长
    truncate_log_file(log_path)
    # 这次启动的日志从哪个偏移开始：`_last_error_from_log` 只看之后的字节，
    # 免得把上一轮失败留下的 ERROR 当成这次的死因报给用户。
    try:
        log_offset = log_path.stat().st_size
    except OSError:
        log_offset = 0
    try:
        log_fp = log_path.open("a", encoding="utf-8")
    except OSError as exc:
        logger.error("room %s cannot open log file: %s", room_id, exc)
        return False

    # 用 subprocess.Popen 启动子进程
    # 设置 PYTHONIOENCODING=utf-8 防止 Windows 下中文编码为 cp936 导致日志乱码
    env = os.environ.copy()
    if "PYTHONIOENCODING" not in env:
        env["PYTHONIOENCODING"] = "utf-8"
    try:
        proc = subprocess.Popen(
            [
                sys_executable(),
                "-m",
                "app.main",
                "--room",
                room_id,
            ],
            cwd=str(root),
            stdout=log_fp,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=env,
            # 跨平台：创建新进程组便于信号管理
            creationflags=_creation_flags(),
            start_new_session=True,
        )
    except Exception as exc:
        logger.error("room %s start failed: %s", room_id, exc)
        log_fp.close()
        return False

    # 记录 PID 到文件
    # **父进程必须立刻关掉这个句柄**：它只是给子进程用的 stdout。
    # 不关的话每重启一次就泄漏一个文件句柄，而且 Windows 上
    # 「删除房间」rmtree 会因为 bot.log 还被 WebUI 持有而报 WinError 32。
    try:
        log_fp.close()
    except Exception as exc:  # noqa: BLE001
        logger.debug("close log handle failed: %s", exc)
    _atomic_write_state(_pidfile(room_id), str(proc.pid))
    _procs[room_id] = proc

    # **Popen 成功 ≠ 启动成功**。配置写错、依赖缺失、端口冲突这些都会让子进程在
    # 一两秒内退出，而以前这里立刻 `return True` —— 界面弹「已启动」，用户看到的是
    # 「启动了但是没起来」，而且拿不到原因。（第 24 轮在托盘上修过同一类问题。）
    #
    # 但「等 1.5 秒还活着就算成功」也不够：子进程在 `import bilibili_api` 那几秒里
    # 一直活着，配置写错要到 `load_config()` 才炸 —— 机器负载高的时候（实测：同时
    # 在跑 PyInstaller 打包）1.5 秒根本进不到 load_config，于是「配置写错」被报成
    # 「已启动」，一两秒后房间又变回停止。用户看到的就是「点了启动，说起来了，
    # 刷新一下又是停的」。
    #
    # 现在等**可验证的阶段标记**（`data/bot_phase.json` 的 `config_ok`，
    # 由 `app/main.py` 在 load_config 成功后立刻写）：看到标记就是真的起来了，
    # 进程先死就是失败。两个都没有就等满 `_START_VERIFY_MAX` 秒 —— 仍然不能证明
    # 它死了（机器极慢 / 杀软扫描），返回 True 并打一条 warning。
    phase_file = rooms_dir / "data" / "bot_phase.json"
    try:
        phase_file.unlink(missing_ok=True)   # 上一轮的标记不许冒充这一轮
    except OSError:
        pass
    deadline = time.time() + _START_VERIFY_MAX
    while time.time() < deadline:
        if proc.poll() is not None:
            reason = (_last_error_from_log(log_path, since=log_offset)
                      or f"进程启动后立即退出（exit={proc.returncode}）")
            _procs.pop(room_id, None)
            _pidfile(room_id).unlink(missing_ok=True)
            _write_bot_error_reason(rooms_dir / "data", reason)
            logger.error("room %s 启动后立即退出：%s", room_id, reason)
            return False
        if _read_phase_marker(phase_file) == "config_ok":
            logger.info("room %s started, pid=%d（配置已加载）", room_id, proc.pid)
            _UNVERIFIED_START.discard(room_id)
            return True
        time.sleep(0.1)
    # 超时 ≠ 成功。机器负载高时（实测跑全量门禁时）子进程 8 秒都进不到
    # `load_config()`，配置写错的房间会在这里被报成「已启动」，几秒后又自己变回
    # 停止，而卡片上没有任何原因 —— 用户看到的就是「点了启动，闪一下又停了」。
    # 现在记下「未确认」，接口如实说「启动中」，并起一个后台观察者继续等结果：
    # 进程退出就把原因写进 `bot_error.json`，配置读通了就清掉标记。
    _UNVERIFIED_START.add(room_id)
    logger.warning(
        "room %s 启动确认超时（%ss 内进程还活着，但没写出阶段标记）—— 状态记为「启动中」，"
        "后台继续确认", room_id, _START_VERIFY_MAX)
    threading.Thread(
        target=_watch_start_result,
        args=(room_id, proc, phase_file, rooms_dir, log_path, rooms_dir / "data", log_offset),
        name=f"start-watch-{room_id}", daemon=True,
    ).start()
    return True


def _watch_start_result(room_id: str, proc, phase_file: Path, rooms_dir: Path,
                        log_path: Path, data_dir: Path, log_offset: int = 0,
                        budget: float = 300.0) -> None:
    """在 HTTP 已经返回「启动中」之后，继续确认这次启动到底成不成。

    **必须有人接着看**：超时返回后进程可能再过几秒才崩（还在 import 阶段），
    那时没人写 `bot_error.json`，房间卡片只剩「已停止」四个字，用户拿不到原因。
    """
    deadline = time.time() + budget
    try:
        while time.time() < deadline:
            if proc.poll() is not None:
                reason = (_last_error_from_log(log_path, since=log_offset)
                          or f"进程启动后立即退出（exit={proc.returncode}）")
                _write_bot_error_reason(data_dir, reason)
                _pidfile(room_id).unlink(missing_ok=True)
                _procs.pop(room_id, None)
                _UNVERIFIED_START.discard(room_id)
                logger.error("room %s 启动确认失败（后台复核）：%s", room_id, reason)
                return
            if _read_phase_marker(phase_file) == "config_ok":
                _UNVERIFIED_START.discard(room_id)
                logger.info("room %s 后台复核确认启动成功", room_id)
                return
            time.sleep(0.5)
    except Exception as exc:  # noqa: BLE001
        logger.debug("start watcher for %s stopped: %s", room_id, exc)


def start_verified(room_id: str) -> bool:
    """这次启动是否已被**证实**（看到 `config_ok` 阶段标记）。

    `/api/rooms/<id>/start` 用它决定回复「已启动」还是「启动中」：
    只凭「进程还活着」就报「已启动」是本项目反复踩的同一个坑。
    """
    return str(room_id) not in _UNVERIFIED_START



def _last_error_from_log(path: Path, max_bytes: int = 64 * 1024,
                         since: int = 0) -> str:
    """从 bot.log 尾部取出最后一条 ERROR（给「启动后立即退出」用）。

    子进程崩在 `load_config` 里时，bot.log 只有一行可读的 `[ERROR] ...`；
    把那一行返回给用户，比「启动失败，请查看日志」有用得多。

    `since`：**只看这次启动之后写进来的内容**。`truncate_log_file` 只在小文件
    超限时才真截断，于是上一次失败留下的 `[ERROR] ...` 还躺在文件末尾；新一次
    启动如果连 ERROR 都没来得及写（解释器层面就死了），这里会把它当成这次的
    原因报给用户 —— 一句张冠李戴的错，比没有原因更误导。

    **没有 `[ERROR]` 行时退回「最后一行非空输出」**。子进程可能有三种死法而
    一行 ERROR 都不留：

      - 解释器层面就死了（`No module named 'app'`、DLL 缺失、venv 被删）；
      - 抛了没人接的异常，最后一行是 `SomeError: 原因`（traceback 的末行）；
      - `os._exit()` / 被信号杀掉，只剩半行。

    以前这三种情况一律返回空串，用户看到的就是
    「启动失败：进程启动后立即退出（exit=1）」—— 一个只有退出码、没有任何线索的报错。
    """
    try:
        if not path.exists():
            return ""
        size = path.stat().st_size
        start = max(int(since or 0), size - max_bytes)
        if size <= start:
            return ""
        with path.open("rb") as fh:
            fh.seek(start)
            text = fh.read(size - start).decode("utf-8", errors="replace")
        lines = text.splitlines()
        for line in reversed(lines):
            if "[ERROR]" in line or "[CRITICAL]" in line:
                # 去掉时间戳前缀，保留人话部分
                idx = line.find("] ")
                text_part = (line[idx + 2:] if idx > 0 else line).strip()
                # 日志格式是 `时间 [级别] 记录器名: 消息`，把记录器名前缀去掉
                for prefix in ("bili-live-robot: ", "app.process_manager: "):
                    if text_part.startswith(prefix):
                        text_part = text_part[len(prefix):]
                return text_part[:400]
        # 没有 ERROR 行：最后一行非空内容通常就是异常消息本身
        for line in reversed(lines):
            stripped = line.strip()
            if not stripped:
                continue
            # 纯分隔符 / 进度点之类没有信息量的行跳过
            if set(stripped) <= set("-=*_ .#"):
                continue
            return stripped[:400]
    except Exception:  # noqa: BLE001
        pass
    return ""


def stop_room(room_id: str) -> bool:
    """停止房间 Bot 子进程。返回 True 表示已停止。"""
    proc = _procs.pop(room_id, None)
    # 明确停掉之后「启动中」的悬念就没有意义了，别再让 /start 报「启动中」
    _UNVERIFIED_START.discard(str(room_id))
    pid = _read_pid(room_id)

    # 先记下「心跳里的 pid」：trampoline 型解释器（uv venv）下它和 pidfile 的
    # pid 不同，只杀 pidfile 那个会留下真正的 Bot 继续收礼物 / 写 bot.db。
    room_dir = _rooms_dir_path() / room_id
    hb_pid = _heartbeat_pid(room_dir)

    # 尝试从进程对象终止
    if proc is not None and proc.poll() is None:
        _terminate_proc(proc, room_id, pid or proc.pid)

    # 如果进程对象不存在但 PID 文件还在，尝试查杀
    if pid:
        _kill_by_pid(pid, room_id)

    # 心跳里那个进程才是真正在跑的（可能 != pidfile 的 pid），也要杀掉
    if hb_pid and hb_pid != pid and hb_pid != os.getpid():
        alive, why = _pidfile_owner_is_live(room_dir, pid or hb_pid)
        if alive and _pid_alive(hb_pid):
            logger.warning(
                "room %s 心跳进程 pid=%d 与 pidfile pid=%s 不同（%s），一并停止",
                room_id, hb_pid, pid, why)
            _kill_by_pid(hb_pid, room_id)

    # 清理残留文件
    _pidfile(room_id).unlink(missing_ok=True)
    _lockfile(room_id).unlink(missing_ok=True)
    logger.info("room %s stopped", room_id)
    return True


def restart_room(room_id: str) -> bool:
    """重启房间 Bot。"""
    stop_room(room_id)
    # 等待进程完全退出
    for _ in range(10):
        if not _is_running(room_id):
            break
        time.sleep(0.3)
    return start_room(room_id)


def room_status(room_id: str) -> str:
    """查询房间 Bot 状态: 'running' 或 'stopped'."""
    return "running" if _is_running(room_id) else "stopped"


async def clean_room_async(room_id: str) -> None:
    """彻底清理房间：**先把同进程 Bot 停干净，再交回同步清理**。

    同步版 `clean_room()` 只能把 `_inproc_bots` 里的记账删掉，删不掉那个
    asyncio Task —— 而冻结 exe（绝大多数 Windows 用户）的 Bot 就是这个 Task，
    它开着 `bot.db`。删房间时 rmtree 于是撞上
    `PermissionError: [WinError 32] 另一个程序正在使用此文件` →
    接口 500、目录删一半、界面上房间还在但点进去报错。
    更糟的是 Task 还活着，继续往已删除的目录写统计。

    所以「删房间」这种破坏性动作必须走这个 async 版本：
    先 `await stop_bot_in_process()`（会 robot.shutdown() + cancel Task + auth.stop()），
    再删文件。
    """
    try:
        await stop_bot_in_process(room_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("room %s in-process stop before delete failed: %s", room_id, exc)
    # stop 里已经摘过了，但 Bot 早已不在 _inproc_bots 里（比如崩溃后被守护清账）
    # 时 handler 可能还开着 —— 那会让下面删目录报 WinError 32。再摘一次（幂等）。
    from app.logutil import drop_tracked  # noqa: PLC0415
    drop_tracked(room_id)
    clean_room(room_id)


def clean_room(room_id: str) -> None:
    """彻底清理房间的进程和文件（同步）。

    **只能清理「已经停下」的房间**。房间还在跑时请用 `clean_room_async`：
    这里删不掉同进程 Task，只会让记账和现实脱节（Task 仍在跑、文件仍被占用）。
    """
    entry = _inproc_bots.get(room_id)
    if entry is not None:
        _, _, task = entry
        if not task.done():
            logger.warning(
                "room %s 的同进程 Bot 仍在运行，clean_room() 只移除记账；"
                "调用方应先用 clean_room_async()", room_id)
        _inproc_bots.pop(room_id, None)
    stop_room(room_id)
    pidf = _pidfile(room_id)
    if pidf.exists():
        pidf.unlink()
    lockf = _lockfile(room_id)
    if lockf.exists():
        lockf.unlink()
    _procs.pop(room_id, None)


# ── Async API（自动选择子进程/同进程） ──────────────────────


async def start_room_async(room_id: str) -> bool:
    """启动房间 Bot：冻结模式用同进程 Task，否则用子进程。"""
    if _use_inprocess():
        return await start_bot_in_process(room_id)
    return start_room(room_id)


async def stop_room_async(room_id: str) -> bool:
    """停止房间 Bot：同时尝试同进程和子进程两种方式。"""
    await stop_bot_in_process(room_id)
    stop_room(room_id)
    return True


async def restart_room_async(room_id: str) -> bool:
    """重启房间 Bot（async 版本）。"""
    await stop_room_async(room_id)
    for _ in range(10):
        if not _is_running(room_id):
            break
        await asyncio.sleep(0.3)
    return await start_room_async(room_id)


# ── 内部实现 ────────────────────────────────────────────────


def _is_running(room_id: str) -> bool:
    """判断进程是否存活（检查同进程 Bot + 子进程 + PID 文件）。"""
    # 0) 检查同进程 Bot
    if _inproc_is_running(room_id):
        return True

    # 1) 检查内存中的进程对象
    proc = _procs.get(room_id)
    if proc is not None:
        alive = proc.poll() is None
        if alive:
            return True
        # 进程已退出，清理
        _procs.pop(room_id, None)
        _LAST_EXIT_CODE[room_id] = proc.returncode
        logger.warning("room %s process exited (code=%s)", room_id, proc.returncode)

    # 2) 检查 PID 文件
    pid = _read_pid(room_id)
    if pid is not None:
        if _pid_alive(pid):
            return True
        # PID 文件残留，清理
        _pidfile(room_id).unlink(missing_ok=True)

    # 3) pidfile 没了但心跳还新鲜 —— **不能**当成「已停止」。
    # 这正是上一版的破坏后果：`cleanup_all_stale_pidfiles()` 把活 Bot 的
    # pidfile 删掉之后，界面显示「已停止」、自动恢复又起一个，
    # 而旧 Bot 还在收礼物。用户升级到修好的版本后，机器上可能**已经**躺着
    # 这种孤儿（它们的 pidfile 早就被删了），所以这里必须能从心跳把它认回来，
    # 否则「停止」永远停不掉它（stop_room 里也要在没有 pidfile 时照样杀心跳进程）。
    #
    # 「心跳的 pid 是本进程」这一种不在这儿挡，由 `_pidfile_owner_is_live()` 负责：
    # 冻结 exe 里 Bot 是 WebUI 进程内的 asyncio Task，心跳的 pid 就是 WebUI 自己
    # 的 pid —— 那是永远活着的进程，不能当「有 Bot 在跑」的证据（同进程 Bot 的
    # 存活由上面的 `_inproc_is_running()` 管）。放在一处才有专属的反向验证。
    room_dir = _rooms_dir_path() / room_id
    hb_pid = _heartbeat_pid(room_dir)
    if hb_pid:
        alive, why = _pidfile_owner_is_live(room_dir, hb_pid)
        if alive and _pid_alive(hb_pid):
            logger.debug("room %s 没有 pidfile，但心跳显示 Bot 仍在运行（%s）",
                         room_id, why)
            return True
    return False


def _read_pid(room_id: str) -> Optional[int]:
    pidf = _pidfile(room_id)
    if not pidf.exists():
        return None
    try:
        pid = int(pidf.read_text(encoding="utf-8").strip())
        return pid if pid > 0 else None
    except (ValueError, OSError):
        return None


def _pid_alive(pid: int) -> bool:
    """跨平台检查 PID 是否存活。"""
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _terminate_proc(proc: subprocess.Popen, room_id: str, pid: int) -> None:
    """先 SIGTERM，等不到就 SIGKILL。"""
    try:
        if os.name == "nt":
            proc.terminate()  # Windows: TerminateProcess
        else:
            os.kill(pid, signal.SIGTERM)
        # 等待最多 5 秒
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        logger.warning("room %s pid=%d force kill", room_id, pid)
        try:
            if os.name == "nt":
                proc.kill()
            else:
                os.kill(pid, signal.SIGKILL)
            proc.wait(timeout=3)
        except Exception:
            pass
    except Exception:
        pass


def _kill_by_pid(pid: int, room_id: str) -> None:
    """仅通过 PID 号杀进程（进程对象不可用时）。

    Windows 上用 `taskkill /T`（**连子进程一起杀**）：uv 建的 venv 里
    `.venv/Scripts/python.exe` 是个 trampoline，真正跑 Bot 的是它的子进程。
    只杀 trampoline 的话，「停止」只剩一句日志。
    """
    if not _pid_alive(pid):
        return
    try:
        if os.name == "nt":
            out = subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True, timeout=10,
            )
            if out.returncode != 0:
                msg = (out.stderr or out.stdout or b"").decode("gbk", "replace").strip()
                logger.warning("room %s taskkill pid=%d 失败：%s", room_id, pid, msg[:120])
        else:
            os.kill(pid, signal.SIGTERM)
            # 等 3 秒，不行就 SIGKILL
            for _ in range(6):
                time.sleep(0.5)
                if not _pid_alive(pid):
                    return
            os.kill(pid, signal.SIGKILL)
    except Exception as exc:
        logger.warning("room %s kill pid=%d failed: %s", room_id, pid, exc)


def _creation_flags() -> int:
    """Windows 下创建新进程组，避免 Ctrl+C 传到子进程。"""
    if os.name == "nt":
        import subprocess as _sp
        return getattr(_sp, "CREATE_NEW_PROCESS_GROUP", 0)
    return 0


def sys_executable() -> str:
    """获取当前 Python 解释器路径（兼容虚拟环境）。"""
    import sys
    return sys.executable


# ── 日志清理（行数轮转 + 时间过期删除） ────────────────────

_MAX_LOG_LINES = 5000
#: `start_room()` 启动后等多久确认子进程真的起来了。
#: 太短会漏掉慢崩溃，太长会让「启动」按钮卡顿。
#: 判据不是「还活着」（子进程在 import bilibili_api 那几秒里一定活着，
#: 配置写错要到 load_config 才炸），而是 `data/bot_phase.json` 里的 `config_ok`
#: 标记。看到标记立刻返回；进程先死立刻失败；都没有就等满这个上限。
_START_VERIFY_MAX = 8.0
#: 兼容旧名字（同进程模式还在用「等一会儿没退出」这种弱判据）。
_START_VERIFY_SECONDS = 1.5


def _read_phase_marker(path: Path) -> str:
    """读 `bot_phase.json` 的 phase；文件不存在/半截/坏 JSON 一律返回空串。"""
    try:
        if not path.exists():
            return ""
        data = json.loads(path.read_text(encoding="utf-8"))
        return str(data.get("phase") or "") if isinstance(data, dict) else ""
    except Exception:  # noqa: BLE001
        return ""


#: 单个 bot.log 的字节上限。5000 行正常日志约 1MB；一行的极端情况（整段 traceback）
#: 靠这个上限兜住，否则行数永远不超、文件无限增长。
_MAX_LOG_BYTES = 8 * 1024 * 1024
_MAX_LOG_DAYS = 3
_LOG_CLEANUP_INTERVAL = 3600  # 每小时检查一次


#: 同一进程内两个 truncate 并发时，「读尾部」和「重写」会互相插队：后写的那份
#: 不会把文件截到自己的长度，先写那份的尾巴就留下来成了「行首被吃掉」的碎片
#: （真实日志里见过 `62 [DEBUG] ...`、时间还倒退几分钟）。
#: 调用点全在同一个进程里（WebUI / 守护 / 清理线程），一把模块级锁就够。
#: **不要把实现拆成内部函数**：现有自检按函数起点切片取函数体来断言。
_TRUNCATE_LOCK = threading.Lock()


def truncate_log_file(path: Path, max_lines: int = _MAX_LOG_LINES,
                      max_bytes: int = _MAX_LOG_BYTES) -> bool:
    """把日志截断到「最后 max_lines 行」且「不超过 max_bytes」，只读尾部。

    两个上限都必须有（和托盘日志同一个教训）：
    - **只按行数**：一行很长（整段 traceback、单行 JSON）时行数很少却几十 MB，
      文件永远不缩；
    - **读整个文件**：房间每次启动/重启都会调用这里，一个几百 MB 的 bot.log
      每次都被整份读进内存，WebUI 会卡住甚至 OOM。

    所以大文件按块从尾部读，凑够 max_lines 行或 max_bytes 字节就停。
    """
    if not path.exists():
        return True
    _TRUNCATE_LOCK.acquire()
    try:
        size = path.stat().st_size
        if size == 0:
            return True
        if size <= max_bytes:
            # 小文件：行数超了才动
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            if len(lines) <= max_lines:
                return True
            lines = lines[-max_lines:]
        else:
            # 大文件：只从尾部读，最多读到 max_bytes 的一倍多（留余量给不完整的首行）
            budget = min(size, max(int(max_bytes * 1.2), 64 * 1024))
            with path.open("rb") as fh:
                fh.seek(size - budget)
                raw = fh.read(budget)
            text = raw.decode("utf-8", errors="replace")
            if size > budget:
                # 只有换行后面**还有内容**时才丢首行。整块就是某一行超长尾巴时
                # （换行在末尾），丢首行会把内容全丢掉 —— 别再犯这个错。
                nl = text.find("\n")
                if nl >= 0 and nl + 1 < len(text):
                    text = text[nl + 1:]
            lines = text.splitlines()
            if len(lines) > max_lines:
                lines = lines[-max_lines:]
            # 行数没超但字节还超：继续从尾部裁
            kept: list[str] = []
            used = 0
            for ln in reversed(lines):
                cost = len(ln.encode("utf-8")) + 1
                if used + cost > max_bytes:
                    break
                kept.append(ln)
                used += cost
            lines = list(reversed(kept))
            if not lines:
                # 单行本身就超过上限：保留这一行的**尾部**（最后一行通常是
                # `RuntimeError: xxx`，比整段开头更有用），而不是丢掉全部内容
                last = (text.splitlines() or [""])[-1]
                # 留余量给行尾换行：Windows 上 write_text 会把 LF 写成 CRLF，
                # 按「字节数恰好等于上限」切会在落盘后超 1 字节。
                last_b = last.encode("utf-8")[-(max_bytes - 4):]
                lines = [last_b.decode("utf-8", errors="replace")]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        logger.info("truncated %s: %d B -> %d B (%d lines)",
                    path.name, size, path.stat().st_size, len(lines))
        return True
    except Exception as exc:
        logger.warning("truncate log failed %s: %s", path, exc)
        return False
    finally:
        _TRUNCATE_LOCK.release()


def cleanup_old_logs(max_days: int = _MAX_LOG_DAYS) -> int:
    """删除超过 max_days 的 bot.log，截断过大的 bot.log。返回清理的文件数。"""
    cutoff = time.time() - max_days * 86400
    cleaned = 0

    # 扫描 rooms/*/bot.log
    rooms_dir = _get_rooms_dir() / "rooms"
    if not rooms_dir.exists():
        return 0

    for d in rooms_dir.iterdir():
        if not d.is_dir():
            continue
        log_file = d / "bot.log"
        if not log_file.exists():
            continue
        # 按时间清理
        try:
            mtime = log_file.stat().st_mtime
            if mtime < cutoff:
                log_file.unlink(missing_ok=True)
                logger.info("deleted old log: %s (mtime=%s)", log_file,
                            datetime.fromtimestamp(mtime).isoformat())
                cleaned += 1
                continue
        except OSError:
            pass
        # 按行数截断 —— **正在被机器人写的日志不能截**。
        # 子进程模式下 bot.log 是子进程 stdout 的**打开着的句柄**：我们在外面
        # 把文件改短，它的写偏移还停在旧位置，下一次写会在中间拉出一大片
        # NUL 空洞（文件反而更大），Windows 上还可能直接 PermissionError。
        # 运行中的日志等它自己轮转：房间启动前会调用一次 truncate_log_file，
        # 那时没人持有句柄，是安全的。
        try:
            if _is_running(d.name):
                continue
        except Exception:  # noqa: BLE001
            pass
        truncate_log_file(log_file)

    return cleaned


#: 除了清日志，还要定期做的事（图片缓存清理等）。由 server 注册。
_PERIODIC_TASKS: list[tuple[object, str]] = []


def register_periodic_task(fn, name: str = "") -> None:
    """注册「每小时跑一次」的维护任务。

    为什么需要这个入口：图片代理缓存原来只在 `init_app` 里清一次。
    exe 用户的正常形态是开几周不重启，于是缓存目录只涨不清 ——
    一场热门直播能缓存上千张头像，几个月下来是几个 GB。
    """
    _PERIODIC_TASKS.append((fn, name or getattr(fn, "__name__", "task")))


def start_periodic_log_cleanup() -> None:
    """启动后台线程，定期清理过期/过大的日志文件与缓存。"""
    thread = threading.Thread(target=_log_cleanup_loop, daemon=True, name="log-cleanup")
    thread.start()
    logger.info("periodic log cleanup started (interval=%ds, max_days=%d)",
                _LOG_CLEANUP_INTERVAL, _MAX_LOG_DAYS)


def _log_cleanup_loop() -> None:
    """定时清理循环（日志 + 所有注册进来的维护任务）。"""
    while True:
        try:
            count = cleanup_old_logs()
            if count:
                logger.info("log cleanup: removed %d old log files", count)
        except Exception as exc:
            logger.warning("log cleanup error: %s", exc)
        # 注册进来的任务各自 try：一个坏了不能把日志清理也带下去
        for fn, name in list(_PERIODIC_TASKS):
            try:
                fn()
            except Exception as exc:  # noqa: BLE001
                logger.warning("periodic task %s failed: %s", name, exc)
        time.sleep(_LOG_CLEANUP_INTERVAL)
