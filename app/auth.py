from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from contextlib import suppress
from pathlib import Path
from typing import Optional

from bilibili_api import Credential, login_v2

from .redact import redact_text, redact_url
from .config import AppConfig, HEARTBEAT_FILE, atomic_write_text

# 账号 uid 会拼进文件路径（accounts/<uid>/credential.json），必须先白名单校验。
# B站 的 DedeUserID 一定是纯数字，所以不需要放宽成通用标识符规则。
_ACCOUNT_UID_RE = re.compile(r"^[0-9]{1,32}$")

# 凭证状态文件（写在房间 data 目录，WebUI 读取后引导用户重新登录）
AUTH_STATUS_FILE = "auth_status.json"
STATUS_OK = "ok"
STATUS_NEEDS_LOGIN = "needs_login"
STATUS_ERROR = "error"

# 等待扫码登录时的轮询间隔（秒）
_LOGIN_WAIT_POLL = 5.0
# 即使文件没变，也至少这么久重新校验一次凭证
_VALIDATE_ATTEMPTS = 3
_VALIDATE_RETRY_DELAY = 2.0
_MAX_VALIDATE_AGE = 120.0
#: 凭证文件在这么久之内被别人改过 → 认为「另一个房间刚刷过」，本轮不再刷新。
#: B站 的 cookie 刷新是**轮换**语义：用已被对方轮换作废的 sessdata 再刷一次，
#: 会把双方刚拿到的新凭证一起搞坏。两个房间可以共用同一个 account_uid
#: （实测部署里就有），所以这个跨进程让路是必需的。
_REFRESH_GRACE_SECONDS = 90.0


class CredentialError(RuntimeError):
    """凭证不可用且配置为不等待登录时抛出。

    `user_facing = True` 让上层（`_write_bot_error`）知道**这条消息本身
    就是给用户看的一句话**，不要再拼 traceback 尾巴 ——
    traceback 的最后三行是源码片段（`f"{reason}。请到 WebUI..."`、`raise CredentialError(`、
    `)`），拼上去用户看到的是
    `CredentialError: … | f"{reason}…" / ) / app.auth.CredentialError: …`，
    同一条消息重复两遍还夹着源码行。
    """

    user_facing = True


def _credential_fingerprint(cred: Optional[Credential]) -> tuple:
    """凭证的「身份指纹」：用来判断两份凭证是不是同一条。

    只看 sessdata + ac_time_value —— 前者是轮换的主体，后者是刷新票。
    两份对象的 fingerprint 相同就当作「没有变化」，不要惊动机器人去重连。
    """
    if cred is None:
        return ()
    try:
        cookies = cred.get_cookies()
    except Exception:  # noqa: BLE001
        return ()
    return (
        str(cookies.get("SESSDATA") or ""),
        str(cookies.get("ac_time_value") or ""),
    )


class AuthManager:
    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.logger = logging.getLogger("bili-live-robot.auth")
        self._refresh_task: Optional[asyncio.Task[None]] = None
        self._status: str = STATUS_OK
        self._reason: str = ""
        # **当前**凭证对象。`_refresh_loop` 不能闭包捕获启动时那一个：
        # 运行中用户重新扫码后 `_swap_credential` 会换掉新对象，而刷新循环
        # 还在盯旧的（已经失效的）那个 → 每到 interval 就重新写一次
        # needs_login，界面上的红条「修好了又冒出来」，而且新凭证永远不会
        # 被刷新（ac_time_value 一过期就彻底失效）。
        self._current_credential: Optional[Credential] = None
        # 上次校验时的凭证文件签名，避免每次轮询都打 B 站接口
        self._last_signature: Optional[tuple] = None
        self._last_validated: float = 0.0
        #: 刷新循环从磁盘采用的凭证，等着交给机器人去 `_swap_credential()`。
        self._adopted_for_swap: Optional[Credential] = None

    # ── 凭证状态（供 WebUI 展示/引导重新登录） ────────────────

    def status_path(self) -> Path:
        """房间 data 目录下的 auth_status.json。"""
        try:
            base = Path(self.config.storage.sqlite_path).parent
        except Exception:  # pragma: no cover - 配置异常兜底
            base = Path("data")
        return base / AUTH_STATUS_FILE

    def write_status(self, status: str, reason: str = "") -> None:
        self._status = status
        self._reason = reason
        payload = {
            "status": status,
            # 这个文件的内容会原样显示在 WebUI 的红条上（用户会截图/贴 issue）。
            # reason 可能是异常消息，而 aiohttp 的连接错误会拼上完整 URL ——
            # 中转站的密钥就在 URL 路径里。
            "reason": redact_text(reason, limit=400),
            "account_uid": self.config.account_uid,
            "room_id": str(self.config.room_display_id),
            "ts": int(time.time()),
            "pid": __import__("os").getpid(),
        }
        try:
            path = self.status_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(path, json.dumps(payload, ensure_ascii=False))
        except Exception as exc:  # noqa: BLE001
            self.logger.debug("write auth status failed: %s", exc)

    def mark_needs_login(self, reason: str) -> None:
        if self._status != STATUS_NEEDS_LOGIN or self._reason != reason:
            self.logger.warning("credential unusable: %s (等待重新登录)", reason)
        self.write_status(STATUS_NEEDS_LOGIN, reason)

    def mark_ok(self) -> None:
        if self._status != STATUS_OK:
            self.logger.info("credential restored")
        self.write_status(STATUS_OK, "")

    def write_error(self, reason: str) -> None:
        """机器人异常退出时写状态 —— 但**不许覆盖「等待重新登录」**。

        凭证失效 → `prepare_credential()` 写 `needs_login` → 之后任何异常
        （`wait_for_relogin()` 里读文件失败、刷新循环里的意外、`CredentialError`
        的 fail-fast 分支）都会走到这里。以前这里无条件 `write_status("error")`，
        于是 `auth_status.json` 从 `needs_login` 变成 `error`：

          - WebUI 的红条只认 `needs_login`（`v-if="r.auth_status === 'needs_login'"`）
            → **引导重新扫码的提示整块消失**；
          - 用户只剩一句「机器人异常退出：…」，也就是「打开的时候报个错，
            而不是引导我重新登录」；
          - 账号管理页那个「扫码恢复」的入口也不再被高亮。

        凭证本来就没好，这时候报「异常退出」既没用又误导 —— 保留 needs_login
        和原来那条原因，让用户继续看到「请重新扫码」。
        """
        if self._status == STATUS_NEEDS_LOGIN and self._reason:
            self.write_status(STATUS_NEEDS_LOGIN, self._reason)
            return
        self.write_status(STATUS_ERROR, reason)

    @property
    def status(self) -> str:
        """当前状态（**内存值**，不读磁盘）。

        热路径要用这个：`_warn_gift_without_uid` 里每条礼物都会判断一次
        「是不是已经提示过重新登录了」，调 `load_status()` 会读一遍 JSON 文件；
        匿名连接下每秒几十条礼物就是每秒几十次磁盘读。
        """
        return self._status

    def load_status(self) -> dict:
        try:
            path = self.status_path()
            if path.exists():
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception:  # noqa: BLE001
            pass
        return {"status": STATUS_OK, "reason": ""}

    # ── 凭证加载 ────────────────────────────────────────────

    async def prepare_credential(self) -> Credential:
        """加载凭证：有效则直接返回；失效则保持进程运行等待用户重新扫码。

        旧行为是直接抛 RuntimeError，导致房间进程启动即退出、WebUI 只显示
        「启动失败」，用户不知道要重新登录。现在改为写入 auth_status.json
        并在后台轮询 accounts/<uid>/credential.json，扫码成功后自动恢复。
        """
        credential = self.load_credential_sync()
        self._current_credential = credential
        # 三态判定：True 直接用；False 才要求重新扫码；None 先重试几次。
        checked: Optional[bool] = None
        if credential is not None:
            for attempt in range(_VALIDATE_ATTEMPTS):
                checked = await self._is_valid(credential)
                if checked is not None:
                    break
                if attempt + 1 < _VALIDATE_ATTEMPTS:
                    await asyncio.sleep(_VALIDATE_RETRY_DELAY * (attempt + 1))

        if credential is not None and checked is True:
            self.logger.info("loaded valid credential")
            self.mark_ok()
            self._save_credential(credential)
            self.mark_validated()
            return credential

        if credential is not None and checked is None:
            # 连试几次都问不到 B站 —— 这**不是**凭证失效，是网络/接口不可用。
            # 硬说「请重新扫码」会逼用户白扫一次（而且扫完还是一样问不到）。
            # 先按有效用起来：真失效的话发弹幕会被拒、收礼物会缺 uid，
            # 那两个路径都会 mark_needs_login 并给出准确原因。
            self.logger.warning(
                "无法验证凭证（网络或 B站 接口不可用），先按有效凭证启动；"
                "若之后发送失败会自动提示重新登录")
            self.mark_ok()
            self.mark_validated()
            return credential

        reason = (
            "B站登录凭证已失效（Cookie 过期或被踢下线）"
            if credential is not None
            else "未找到 B站 登录凭证"
        )
        # 界面上的红条正文取的就是这句 `reason`（`auth_status.json` 的 reason 字段）。
        # 以前 fail-fast 分支只写短句、把「去哪儿扫码」留在抛出的异常消息里 ——
        # 结果界面上写着「凭证已失效」，用户在页面上找不到下一步该做什么。
        reason_actionable = (
            f"{reason}。请到 WebUI「用户管理 → B站账号」扫码登录后重启房间。"
        )
        self.mark_needs_login(reason_actionable)

        if not self.config.auth.wait_for_login:
            raise CredentialError(reason_actionable)

        self.logger.warning(
            "%s — 房间保持运行，等待扫码登录（WebUI → 用户管理 → B站账号）", reason
        )
        self._write_waiting_heartbeat()
        return await self.wait_for_relogin()

    def _write_waiting_heartbeat(self) -> None:
        """等待扫码期间也要写心跳 —— 这是「机器人被守护进程无限重启」的根因。

        `prepare_credential()` 在凭证失效且 `wait_for_login=True` 时进入
        `wait_for_relogin()` 阻塞。此时 `LiveRobot.run()` 还没开始跑，
        所以 `bot_status.json` **一个字节都没写**。守护进程看到
        「room_status=running 但从未写过心跳」，等够 120s 就判定为僵尸任务、
        写一条「疑似僵尸任务」的崩溃横幅并重启进程；重启后又是同样状态，
        于是每 10 分钟重启一次，永远好不了 —— 用户看到的就是
        「机器人莫名其妙关了 / 又自己起来了」，而真正的原因是「等你扫码」。
        """
        try:
            path = Path(self.config.storage.sqlite_path).parent / HEARTBEAT_FILE
            payload = {
                "ts": int(time.time()),
                "pid": __import__("os").getpid(),
                "phase": "waiting_login",
                "room_display_id": self.config.room_display_id,
                "live": False,
                # 关键：明确告诉 WebUI/守护进程「还没连上，因为还没登录」
                "danmaku_connected": False,
                "danmaku_task_alive": False,
                "waiting_login": True,
            }
            atomic_write_text(path, json.dumps(payload, ensure_ascii=False))
        except Exception as exc:  # noqa: BLE001
            self.logger.debug("write waiting heartbeat failed: %s", exc)

    async def wait_for_relogin(self) -> Credential:
        """阻塞轮询，直到磁盘上出现有效凭证。"""
        last_reason = self._reason or "登录凭证不可用"
        while True:
            # 先写心跳再睡：没有这一步，守护进程会把「等扫码」当成僵尸任务重启
            self._write_waiting_heartbeat()
            await asyncio.sleep(_LOGIN_WAIT_POLL)
            credential = self.load_credential_sync()
            if credential is None:
                continue
            _ok = await self._is_valid(credential)
            if _ok is False:
                self.mark_needs_login(last_reason)
                continue
            if _ok is None:
                # 问不到就不下结论，下一轮继续问（保持 needs_login 提示不变）
                continue
            self.logger.info("扫码登录成功，凭证已恢复，机器人继续运行")
            self.mark_ok()
            self._current_credential = credential
            self._save_credential(credential)
            self.mark_validated()
            return credential

    def load_credential_sync(self) -> Optional[Credential]:
        """从账号目录/房间目录读取凭证（不做有效性校验）。"""
        credential = self._load_stored_credential()
        if credential is not None:
            return credential
        return self._credential_from_config()

    # ── 凭证热更新（运行中失效后重新登录的场景） ─────────────

    def _signature(self) -> tuple:
        """凭证文件的 (路径, mtime, size) 签名，用于判断磁盘上是否有新凭证。"""
        sig: list[tuple] = []
        for path in self._credential_candidate_paths():
            try:
                st = path.stat()
                sig.append((str(path), int(st.st_mtime), st.st_size))
            except OSError:
                continue
        return tuple(sig)

    def _credential_candidate_paths(self) -> list[Path]:
        paths: list[Path] = []
        # 必须是 str：`Path / int` 会抛 TypeError，而这里在**凭证恢复链路**上
        # （每次心跳都会走），一旦抛异常，用户扫完码也恢复不了登录。
        # 配置加载已经 str() 过一次，但脚本/插件可能直接赋值 int。
        # 路径形状和 `_load_stored_credential` / `_save_credential` 共用同一个构造器，
        # 三处必须指向同一个文件（历史 bug：读写分别是 accounts/ 和 rooms/）。
        p = self._accounts_credential_path(str(self.config.account_uid or ""))
        if p is not None:
            paths.append(p)
        else:
            # 没绑定账号时读的是「唯一那个账号」的文件，签名/热更新也必须看它，
            # 否则用户扫码后这里永远认为「文件没变」→ 不拾取 → 只能重启房间。
            only = self._single_account_credential_path()
            if only is not None:
                paths.append(only)
        paths.append(Path(self.config.auth.credential_store_path))
        return paths

    async def try_pick_up_new_credential(self) -> Optional[Credential]:
        """磁盘凭证**真的变了**且有效时返回新凭证，否则 None。

        用于「运行中凭证失效 → 用户重新扫码 → 机器人自动恢复」的场景。

        **「重新校验」不等于「换了凭证」** —— 这条曾经让每个运行中的房间
        每 2 分钟把弹幕连接重建一次（实测用户日志里 221 次 hot-swapped、
        间隔中位数正好 120 秒 = `_MAX_VALIDATE_AGE`）：

          - `_MAX_VALIDATE_AGE` 的本意是「即使文件没变，也每 2 分钟确认一次还在线」；
          - 但旧代码在重新校验通过后**照原样把同一份凭证 return 出去**；
          - `_credential_watch_loop` 把「拿到了凭证」理解成「换登录了」→
            `_swap_credential()` → `_restart_danmaku()`。

        后果：直播间每次都被踢掉重连一次，断开那几秒里的礼物和弹幕直接丢，
        而日志上写着「检测到重新登录」，看起来完全正常。这就是「统计比实际少」
        最难查的一种 —— 连接是好的，只是每 2 分钟断一次。
        """
        # 刷新循环从磁盘采用过一份新凭证（共用账号的另一个房间刷的，或用户刚扫码）
        # 时，优先把它交出去 —— 那才是「新凭证真正生效」的入口
        # （机器人会 `_swap_credential()` 并**重建弹幕连接**）。
        if self._adopted_for_swap is not None:
            credential = self._adopted_for_swap
            self._adopted_for_swap = None
            return credential
        sig = self._signature()
        if sig == self._last_signature and time.time() - self._last_validated < _MAX_VALIDATE_AGE:
            return None
        credential = self.load_credential_sync()
        if credential is None:
            return None
        if await self._is_valid(credential) is not True:
            return None
        # 校验通过 → 记下时间和签名（避免每轮都打接口），但**只有值真的变了**
        # 才算「新凭证」，否则什么都不做（见上面的 docstring）。
        self._last_signature = sig
        self._last_validated = time.time()
        if _credential_fingerprint(credential) == _credential_fingerprint(self._current_credential):
            return None
        return credential

    def mark_validated(self) -> None:
        self._last_signature = self._signature()
        self._last_validated = time.time()

    def update_credential(self, credential: Credential) -> None:
        """热更新后让后台刷新循环盯住**新**对象。

        `LiveRobot._swap_credential()` 换完凭证必须调这个。否则刷新循环还在
        校验启动时那一个（已经失效的）→ 每隔一个 interval 就把 needs_login
        重新写回磁盘，用户看到的红条「修好了又自己冒出来」；同时新凭证的
        `ac_time_value` 永远不会被刷新，到期后彻底失效。

        另外把 `_last_signature` 一起对齐：这是「现在生效的就是它」的宣告，
        不这样做的话刷新循环下一轮会认为「磁盘变了」→ 又用磁盘上那份覆盖回来，
        把刚扫码拿到的对象换掉（值通常一样，但会白打一次接口、也会让
        `_adopted_for_swap` 排队一个无意义的交换）。
        """
        self._current_credential = credential
        self._adopted_for_swap = None
        try:
            self._last_signature = self._signature()
            self._last_validated = time.time()
        except Exception as exc:  # noqa: BLE001
            self.logger.debug("update_credential: signature failed: %s", exc)

    # ── 后台刷新 ────────────────────────────────────────────

    def start_refresh_loop(self, credential: Credential) -> None:
        if self._refresh_task is not None:
            return
        self._current_credential = credential
        self._refresh_task = asyncio.create_task(self._refresh_loop(credential))

    async def stop(self) -> None:
        if self._refresh_task is None:
            return
        self._refresh_task.cancel()
        with suppress(asyncio.CancelledError):
            await self._refresh_task
        self._refresh_task = None

    def cancel_refresh_now(self) -> None:
        """**同步**取消刷新循环，用于「Bot 崩溃」的 finally。

        崩溃路径不能 `await`：`_supervised_run` 的 finally 可能正处在
        CancelledError 展开过程中，任何 `await` 都会立刻再抛一次 CancelledError，
        刷新循环就永远留着。

        留给后果：一个 `AuthManager` 的刷新循环每 `refresh_interval_seconds`
        调一次 `cred.refresh()`，而 B站 的 cookie 刷新是**轮换**的 ——
        多个循环同时刷同一个账号会互相作废，用户看到的就是
        「明明能用的登录凭证，过一会儿又说失效了」。所以这里只 cancel 不 await，
        `_refresh_task` 故意保留，让后续 `stop()` 还能 await 它拿干净。
        """
        task = self._refresh_task
        if task is not None and not task.done():
            task.cancel()

    def _credential_from_config(self) -> Optional[Credential]:
        # `getattr` 而不是 `self.config.credential`：凭证恢复链路（刷新循环、
        # 扫码等待）会在**任何**配置形状上被调用，缺这一段就 AttributeError 把
        # 整个后台任务打死 —— 用户看到的是「登录了也没用」。
        c = getattr(self.config, "credential", None)
        if c is None:
            return None
        if not c.sessdata or not c.bili_jct:
            return None
        return Credential(
            sessdata=c.sessdata,
            bili_jct=c.bili_jct,
            buvid3=c.buvid3 or None,
            dedeuserid=c.dedeuserid or None,
        )

    def _load_stored_credential(self) -> Optional[Credential]:
        # 优先从统一的 accounts/<uid>/credential.json 加载
        accounts_path = self._accounts_credential_path(str(self.config.account_uid or ""))
        if accounts_path is not None and accounts_path.exists():
            return self._load_credential_file(accounts_path)

        # **房间没绑定账号时**（新建房间默认 `account_uid` 就是空：创建对话框里
        # 没选账号，或者当时还没有任何账号）上面那个路径根本算不出来，于是只读
        # 房间自己的 `data/credential.json` —— 而扫码登录写的是
        # `accounts/<uid>/credential.json`。用户按红条提示扫了码、界面说
        # 「凭据已保存」，机器人还是「未找到登录凭证」，再扫还是这样。
        # 只有一个账号时直接用它（这就是用户的意图）；有多个账号时必须让用户
        # 明确选一个 —— 瞎猜会拿别的号去发弹幕。
        only = self._single_account_credential_path()
        if only is not None:
            return self._load_credential_file(only)

        # 降级到旧的 per-room 路径
        path = Path(self.config.auth.credential_store_path)
        if path.exists():
            return self._load_credential_file(path)
        return None

    def _accounts_root(self) -> Optional[Path]:
        """`<root>/accounts/`；路径形状不是标准部署时返回 None。"""
        store_path = Path(self.config.auth.credential_store_path)
        if not store_path.is_absolute():
            return None
        # 和 `_accounts_credential_path` 用同一个形状判断：
        #   <root>/rooms/<room>/data/credential.json  →  上 4 级 = <root>
        if store_path.parent.name != "data" or store_path.parent.parent.parent.name != "rooms":
            return None
        return store_path.parent.parent.parent.parent / "accounts"

    def _single_account_credential_path(self) -> Optional[Path]:
        """`accounts/` 下**恰好只有一个**账号时返回它的 credential.json。"""
        root = self._accounts_root()
        if root is None:
            return None
        try:
            found = [d / "credential.json" for d in root.iterdir()
                     if d.is_dir() and (d / "credential.json").is_file()]
        except OSError:
            return None
        return found[0] if len(found) == 1 else None

    def _load_credential_file(self, path: Path) -> Optional[Credential]:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return None
            cookies = {
                "SESSDATA": raw.get("SESSDATA", ""),
                "bili_jct": raw.get("bili_jct", ""),
                "buvid3": raw.get("buvid3", ""),
                "DedeUserID": raw.get("DedeUserID", ""),
                "ac_time_value": raw.get("ac_time_value", ""),
            }
            cred = Credential.from_cookies(cookies)
            self.logger.debug("credential loaded from %s", path)
            return cred
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("failed to load credential store: %s", exc)
            return None

    def _accounts_credential_path(self, uid: str) -> Optional[Path]:
        """`accounts/<uid>/credential.json`；uid/路径形状不对时返回 None。"""
        if not _ACCOUNT_UID_RE.match(str(uid or "")):
            return None
        store_path = Path(self.config.auth.credential_store_path)
        if not store_path.is_absolute():
            return None
        # 只有**标准部署形状**才认为 accounts/ 在项目根：
        #   <root>/rooms/<room>/data/credential.json  →  上 4 级 = <root>
        # 其它形状（隔离夹具把 credential_store_path 指到 scratch 里、或者用户
        # 自定义了一个单文件路径）爬 4 级会爬到共享目录，凭空造出一个
        # accounts/<uid>/ 并让下一次启动读到错的文件 —— 宁可退化成只用 legacy。
        if store_path.parent.name != "data" or store_path.parent.parent.parent.name != "rooms":
            return None
        return store_path.parent.parent.parent.parent / "accounts" / str(uid) / "credential.json"

    def _credential_write_paths(self, credential: Credential) -> list[Path]:
        """凭证必须落盘的**每一个**位置（去重，保持优先级顺序）。

        `_load_stored_credential` 有两条路：`accounts/<uid>/credential.json` **优先**，
        其次才是 `auth.credential_store_path`。而这里以前只写后者 —— 于是
        `Credential.refresh()` 换到的**新 SESSDATA / ac_time_value 只落进了没人优先读的
        那个文件**，`accounts/` 里永久停在旧值上。B站 的 cookie 刷新是**轮换**的
        （旧 refresh_token/SESSDATA 立即作废），所以下一次启动会读到那份旧凭证 →
        `check_valid` 返回 False → 界面报「登录凭证已失效，请重新扫码」。

        用户看到的正好是「上次还好好的，这次打开就说凭证失效，只能重扫」——
        而磁盘上明明躺着一份刚刷新过的有效凭证。写路径必须和读路径一样全。
        """
        paths: list[Path] = []
        # 用**凭证自己**的 DedeUserID 定位 accounts/ 目录（WebUI 扫码写的也是这个），
        # 只有它缺失时才退回配置里的 account_uid。
        #
        # 绝不能把「配置 uid」和「凭证自称 uid」两个目录都写一遍：房间配的账号
        # 万一不是这份凭证的账号（用户换绑过、或旧 per-room 文件是另一个号拷来的），
        # 就会把**别人的**凭证覆盖掉 —— 同账号的其它房间一起被顶下线。
        own_uid = str(credential.dedeuserid or "")
        fallback_uid = str(self.config.account_uid or "")
        uid = own_uid if _ACCOUNT_UID_RE.match(own_uid) else fallback_uid
        p = self._accounts_credential_path(uid)
        if p is not None:
            paths.append(p)
        legacy = Path(self.config.auth.credential_store_path)
        if legacy not in paths:
            paths.append(legacy)
        return paths

    def _save_credential(self, credential: Credential) -> None:
        cookies = credential.get_cookies()
        payload = {
            "SESSDATA": cookies.get("SESSDATA", ""),
            "bili_jct": cookies.get("bili_jct", ""),
            "buvid3": cookies.get("buvid3", ""),
            "DedeUserID": cookies.get("DedeUserID", ""),
            "ac_time_value": cookies.get("ac_time_value", ""),
        }

        # 原子写：凭证文件被截断 = 这个房间**永远**登录不上，
        # 而报错信息看起来是「登录凭证失效」，用户会一直重新扫码也没用
        # （扫完写进去的还是可能被下一次刷新截断）。
        #
        # 每个位置单独 try：某一级目录不可写（只读挂载 / 权限变更）不能连累另一级，
        # 否则「刷新成功但落盘失败」会被静默吞掉。
        written: list[str] = []
        for path in self._credential_write_paths(credential):
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))
                written.append(str(path))
            except Exception as exc:  # noqa: BLE001
                self.logger.warning("persist credential to %s failed: %s", path, exc)
        if not written:
            self.logger.warning(
                "凭证没能写到任何位置 —— 下次启动仍会读到旧凭证，可能会被要求重新扫码")

    async def _is_valid(self, credential: Credential) -> Optional[bool]:
        """凭证是否有效：**三态**。

          - True  : B站 明确说 isLogin=true
          - False : B站 明确说 isLogin=false（真的过期/被踢）
          - None  : 根本没问成（网络不通、DNS 污染、B站 接口 5xx、限流）

        以前这里把「没问成」也当成 False，后果很严重：国内网络抖动、
        DNS 污染、或者 B站 接口临时抽风时，**每一次**启动都会显示
        「B站 登录凭证已失效（Cookie 过期或被踢下线）」并把用户引去重新扫码 ——
        而 cookie 其实完好无损。重扫一遍能用，用户就以为「确实是过期了」。
        """
        try:
            valid = bool(await credential.check_valid())
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("credential validity check failed (网络/接口问题): %s", exc)
            return None
        self._last_validated = time.time()
        return valid

    async def _qr_login(self) -> Credential:
        """WebUI 账号管理已接管 QR 登录，此方法保留仅作兜底。"""
        qr_login = login_v2.QrCodeLogin(platform=login_v2.QrCodeLoginChannel.WEB)
        await qr_login.generate_qrcode()

        self.logger.info("qr login started — scan via WebUI → B站账号")
        url = qr_login.get_qrcode_url()
        # URL 里带 `qrcode_key=`，那是扫码会话凭证：别人拿到就能抢先确认登录。
        # 日志会被用户贴到 issue 里，必须脱敏（只保留 host/路径）。
        self.logger.info("qrcode url: %s", redact_url(url))

        last_state = None
        while not qr_login.has_done():
            state = await qr_login.check_state()
            if state != last_state:
                self.logger.info("qr login state: %s", state.value)
                last_state = state

            if state == login_v2.QrCodeLoginEvents.TIMEOUT:
                raise RuntimeError("QR code timeout, please restart and scan again")

            await asyncio.sleep(max(self.config.auth.qr_poll_seconds, 0.5))

        credential = qr_login.get_credential()
        self.logger.info("qr login success")
        return credential

    async def _adopt_disk_credential(self, *, force: bool = False,
                                     validate: bool = True) -> Optional[Credential]:
        """磁盘上的凭证变了（另一个房间刷过 / 用户刚重新扫码）就换成它。

        为什么必须有这一步：**多个房间可以共用同一个 B站 账号**
        （实测部署里 `1732021585` 和 `1946287911` 就是同一个 `account_uid`），
        每个房间有自己独立的 `AuthManager` 和独立的 `_refresh_loop`。
        B站 的 cookie 刷新是**轮换**语义：A 房间刷新成功后，B 房间内存里那份
        旧 sessdata 立刻作废。以前 B 房间下一轮 `check_valid()` 拿到
        `isLogin=false` 就 `mark_needs_login()` —— 于是**磁盘上的凭证明明是好的，
        界面上却说「登录凭证已失效，请重新扫码」**；用户扫完码能用一阵，
        下次轮换又坏，来回反复。

        `force=True` 时忽略签名比对（用于「已经判定失效、但先确认一下磁盘」）。
        `validate=False` 时不打接口（刷新前的快速路径，反正调用方自己会校验）。
        """
        try:
            sig = self._signature()
        except Exception as exc:  # noqa: BLE001
            self.logger.debug("adopt: signature failed: %s", exc)
            return None
        if not force and sig == self._last_signature:
            return None
        credential = self.load_credential_sync()
        if credential is None:
            return None
        if validate:
            try:
                ok = await self._is_valid(credential)
            except Exception as exc:  # noqa: BLE001
                self.logger.debug("adopt: validate failed: %s", exc)
                return None
            if ok is not True:
                # 磁盘上这份也不行（用户还没扫完/扫了别的号）→ 记下签名，
                # 免得每轮都去问一次接口把人问限流。
                self._last_signature = sig
                return None
        self._last_signature = sig
        self._last_validated = time.time()
        prev = self._current_credential
        self._current_credential = credential
        # 机器人（LiveRobot）手里另有一份 credential，用于发弹幕和已建立的连接。
        # 这里换掉 auth 的对象但它并不知道 → 让它能在下一轮
        # `try_pick_up_new_credential()` 里拿到这份新凭证去 `_swap_credential()`
        # （那一步会重建弹幕连接，这才是新凭证真正生效的地方）。
        #
        # 只在**真的换了值**时才登记：`_last_signature` 初始是 None，第一轮必然
        # 走进这里；无脑登记会让机器人在启动 300 秒后白白重建一次弹幕连接。
        if _credential_fingerprint(prev) != _credential_fingerprint(credential):
            self._adopted_for_swap = credential
        self.logger.info("adopted credential from disk (另一个房间刷新或用户重新扫码)")
        return credential

    def _refreshed_by_other_process(self) -> bool:
        """凭证文件在最近 `_REFRESH_GRACE_SECONDS` 内被别人改过 → 让出去。

        这是跨进程的「谁先刷谁刷」消歧：两个房间在同一轮里都判定
        `need_refresh=True`，谁先写谁就算数；另一个看到 mtime 很新就不再刷，
        避免拿已被轮换作废的 sessdata 再刷一次（那会让双方互相作废）。
        """
        newest = 0.0
        for path in self._credential_candidate_paths():
            try:
                newest = max(newest, path.stat().st_mtime)
            except OSError:
                continue
        if not newest:
            return False
        return (time.time() - newest) < _REFRESH_GRACE_SECONDS

    async def _refresh_loop(self, credential: Credential) -> None:
        interval = max(self.config.auth.refresh_interval_seconds, 300)
        while True:
            await asyncio.sleep(interval)

            # 每一轮都用**当前**对象，不是启动时闭包捕获的那个。
            # 运行中重新扫码后 `_swap_credential()` → `update_credential()` 会换掉它；
            # 继续校验旧对象的话，这里会一直判失效并重写 needs_login。
            cred = self._current_credential or credential

            # ① 先看磁盘：共用账号的另一个房间可能已经刷过（轮换会让我们的作废）
            adopted = await self._adopt_disk_credential(validate=False)
            if adopted is not None:
                cred = adopted

            try:
                valid = await cred.check_valid()
            except Exception as exc:  # noqa: BLE001
                self.logger.warning("periodic valid check failed: %s", exc)
                continue

            if not valid:
                # ② **下结论之前先回查磁盘**。轮换刷新后旧 sessdata 立刻作废，
                # 而磁盘上很可能已经有一份新的 —— 直接报警就是那条
                # 「界面说凭证失效、其实磁盘上是好的」的假警报。
                adopted = await self._adopt_disk_credential(force=True, validate=True)
                if adopted is not None:
                    cred = adopted
                    try:
                        valid = await cred.check_valid()
                    except Exception:  # noqa: BLE001
                        valid = False
                if valid:
                    self.mark_ok()
                else:
                    self.mark_needs_login("B站登录凭证已失效（Cookie 过期或被踢下线）")
                    continue

            # 凭证恢复（用户已重新扫码）→ 清掉告警
            if self._status != STATUS_OK:
                self.mark_ok()

            if not cred.has_ac_time_value():
                self.logger.debug("skip refresh check: no ac_time_value")
                continue

            try:
                need_refresh = await cred.check_refresh()
            except Exception as exc:  # noqa: BLE001
                self.logger.warning("refresh check failed: %s", exc)
                continue

            if not need_refresh:
                continue

            # ③ 另一个进程刚刷过就不再刷（否则拿已作废的 sessdata 再刷一次）
            if self._refreshed_by_other_process():
                self.logger.info("skip refresh: 凭证文件刚被另一个房间更新过，先采用磁盘版本")
                await self._adopt_disk_credential(force=True, validate=False)
                continue

            try:
                await cred.refresh()
                self._save_credential(cred)
                # 刷新后必须同步签名：否则下一轮 `_adopt_disk_credential` 会发现
                # 「磁盘变了」→ 反复重新读取 + 校验，白打接口。
                self.mark_validated()
                self.logger.info("credential refreshed and persisted")
            except Exception as exc:  # noqa: BLE001
                self.logger.warning("credential refresh failed: %s", exc)
