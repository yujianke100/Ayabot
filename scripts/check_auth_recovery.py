"""凭证失效路径验证：失效时保持存活、写 needs_login、扫码后自动恢复。

用法: ./.venv/Scripts/python.exe scripts/check_auth_recovery.py
"""
from __future__ import annotations

import asyncio
import json
import shutil
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SCRATCH = Path("C:/Users/shinshi/AppData/Local/hermes/cache/scratch/auth_test")
REAL_CRED = ROOT / "accounts" / "3706957229722452" / "credential.json"


def build_config(cred_path: Path, wait: bool) -> str:
    SCRATCH.mkdir(parents=True, exist_ok=True)
    base = yaml.safe_load((ROOT / "rooms" / "1946287911" / "config.yaml").read_text(encoding="utf-8"))
    base["storage"] = {"sqlite_path": "bot.db"}
    base["auth"] = {
        "auto_login": True,
        "credential_store_path": str(cred_path),
        "qr_poll_seconds": 1.0,
        "refresh_interval_seconds": 3600,
        "wait_for_login": wait,
    }
    base["credential"] = {"sessdata": "", "bili_jct": "", "buvid3": "", "dedeuserid": ""}
    path = SCRATCH / "config.yaml"
    path.write_text(yaml.safe_dump(base, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return str(path)


BOGUS = {
    "SESSDATA": "deadbeef%2C1790000000%2Cabcd1%2A11",
    "bili_jct": "0123456789abcdef0123456789abcdef",
    "buvid3": "ABCDEF12-3456-7890-ABCD-EF123456789012345infoc",
    "DedeUserID": "3706957229722452",
    "ac_time_value": "bogusacvalue",
}


async def main() -> int:
    from app.auth import AuthManager, CredentialError
    from app.config import load_config

    failures: list[str] = []

    # ── 场景 1: 凭证失效 + wait_for_login=true → 不抛错，等待，恢复后返回 ──
    if SCRATCH.exists():
        shutil.rmtree(SCRATCH)
    cred_path = SCRATCH / "cred.json"
    cred_path.parent.mkdir(parents=True, exist_ok=True)
    cred_path.write_text(json.dumps(BOGUS), encoding="utf-8")

    config = load_config(build_config(cred_path, wait=True))
    auth = AuthManager(config)

    async def relogin_after(delay: float) -> None:
        await asyncio.sleep(delay)
        shutil.copy2(REAL_CRED, cred_path)  # 模拟用户扫码成功，磁盘凭证被替换
        print(f"[+{delay:.1f}s] credential file replaced with a valid one")

    updater = asyncio.create_task(relogin_after(7.0))
    started = asyncio.get_running_loop().time()
    try:
        credential = await asyncio.wait_for(auth.prepare_credential(), timeout=90)
    except asyncio.TimeoutError:
        print("FAILED: prepare_credential 在凭证恢复后仍未返回")
        return 1
    waited = asyncio.get_running_loop().time() - started
    await updater
    status = auth.load_status()
    print(f"recovered after {waited:.1f}s, status={status}")
    if waited < 5:
        failures.append("没有真正等待重新登录（可能直接用了旧凭证）")
    if status.get("status") != "ok":
        failures.append(f"恢复后状态应为 ok，实际 {status}")
    if not credential.get_cookies().get("SESSDATA"):
        failures.append("恢复后的凭证缺少 SESSDATA")

    # needs_login 状态是否在等待期间写下过（文件里现在是 ok，用单独实例复核）
    print("auth_status.json:", (SCRATCH / "auth_status.json").read_text(encoding="utf-8"))

    # ── 场景 2: wait_for_login=false → 抛 CredentialError（fail-fast 部署） ──
    cred_path.write_text(json.dumps(BOGUS), encoding="utf-8")
    config2 = load_config(build_config(cred_path, wait=False))
    auth2 = AuthManager(config2)
    try:
        await asyncio.wait_for(auth2.prepare_credential(), timeout=60)
        failures.append("wait_for_login=false 时应当抛出 CredentialError")
    except CredentialError as exc:
        print("fail-fast ok:", str(exc)[:60])
    except asyncio.TimeoutError:
        failures.append("wait_for_login=false 时挂住了（应当立即抛错）")

    # ── 场景 3: 热更新（运行中换凭证） ──
    shutil.copy2(REAL_CRED, cred_path)
    config3 = load_config(build_config(cred_path, wait=True))
    auth3 = AuthManager(config3)
    cred3 = await auth3.prepare_credential()
    print("scenario3 initial:", auth3.load_status().get("status"))
    pick = await auth3.try_pick_up_new_credential()
    print("scenario3 no-change pick:", bool(pick))
    if pick is not None:
        failures.append("凭证文件未变化时不应判为新凭证")
    # 改写文件（模拟重新扫码）
    data = json.loads(REAL_CRED.read_text(encoding="utf-8"))
    cred_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    auth3._last_validated = 0  # 强制立即校验
    pick2 = await auth3.try_pick_up_new_credential()
    print("scenario3 mtime-only change pick:", bool(pick2))
    # **只改 mtime 不算换凭证**：`_MAX_VALIDATE_AGE` 到点后每 2 分钟重新校验一次，
    # 旧代码把「重新校验通过」也当成「换了凭证」→ 每个房间每 2 分钟重建弹幕连接
    # （实测用户日志 221 次 hot-swapped、间隔中位数 120s）。下面这条以前断言反了。
    if pick2 is not None:
        failures.append("只改 mtime 时不应判为新凭证（否则每 2 分钟断一次线）")

    # 真的换了值（模拟扫码拿到新凭证）→ 必须能拾取
    data2 = dict(data)
    data2["ac_time_value"] = str(data.get("ac_time_value", "")) + "-rescan"
    cred_path.write_text(json.dumps(data2, indent=2), encoding="utf-8")
    auth3._last_validated = 0
    pick3 = await auth3.try_pick_up_new_credential()
    print("scenario3 real change pick:", bool(pick3))
    if pick3 is None:
        failures.append("凭证内容真的变化后应能拾取新凭证（否则扫码后不生效）")

    # ── 场景 4: 礼物缺 uid → 判定凭证失效（「统计全是 0」的直接原因） ──
    import logging

    from app.bot import LiveRobot

    class _BotStub:
        """只带上 _warn_gift_without_uid 需要的属性。"""

        logger = logging.getLogger("bili-live-robot")

        def __init__(self, auth):
            self.auth = auth
            self._dropped_no_uid = 0
            self._no_uid_ts = []
            self._last_uid_warn_ts = 0.0

    auth4 = AuthManager(load_config(build_config(cred_path, wait=True)))
    auth4.mark_ok()
    stub = _BotStub(auth4)
    LiveRobot._warn_gift_without_uid(stub, "要***", "辣条")
    LiveRobot._warn_gift_without_uid(stub, "要***", "小花花")
    print("after 2 drops:", auth4.load_status().get("status"))
    if auth4.load_status().get("status") == "needs_login":
        failures.append("只丢 2 条礼物就误判凭证失效（太敏感）")
    LiveRobot._warn_gift_without_uid(stub, "要***", "情书")
    st4 = auth4.load_status()
    print("after 3 drops:", st4.get("status"), "|", str(st4.get("reason"))[:60])
    if st4.get("status") != "needs_login":
        failures.append("连续丢 3 条无 uid 的礼物后没有标记凭证失效")
    if "匿名" not in str(st4.get("reason")) and "未登录" not in str(st4.get("reason")):
        failures.append(f"凭证失效原因没说清是未登录/匿名连接: {st4.get('reason')}")
    if stub._dropped_no_uid != 3:
        failures.append(f"丢弃计数不对: {stub._dropped_no_uid}")

    # 已经 needs_login 之后，后续每条礼物不能再读 auth_status.json
    # （匿名连接下每秒几十条礼物 = 每秒几十次磁盘读）
    reads = {"n": 0}
    real_load = auth4.load_status

    def _counting_load():
        reads["n"] += 1
        return real_load()

    auth4.load_status = _counting_load  # type: ignore[assignment]
    for _ in range(50):
        LiveRobot._warn_gift_without_uid(stub, "要***", "辣条")
    auth4.load_status = real_load  # type: ignore[assignment]
    print(f"needs_login 之后丢弃 50 条礼物，读状态文件 {reads['n']} 次")
    if reads["n"]:
        failures.append(f"热路径仍在读磁盘: {reads['n']} 次")
    if stub._dropped_no_uid != 53:
        failures.append(f"丢弃计数应累加到 53，实际 {stub._dropped_no_uid}")

    # ── 场景 5: 凭证等扫码期间机器人又异常退出 → 不许把 needs_login 覆盖成 error ──
    #
    # 用户反馈的原话是「打开的时候如果遇到登录凭证失效，会有报错，而不是引导用户
    # 重新登录恢复凭证」。链路：`prepare_credential()` 写 needs_login →
    # 之后 `_supervised_run` 里任何异常都会 `write_status("error")` →
    # WebUI 的红条只认 needs_login（`v-if="r.auth_status === 'needs_login'"`）
    # → 引导整块消失，只剩一句「机器人异常退出」。
    print("\n[5] 凭证失效期间崩溃：needs_login 不许被 error 覆盖")
    import app.process_manager as _pm

    cred_path.write_text(json.dumps(BOGUS), encoding="utf-8")
    config5 = load_config(build_config(cred_path, wait=False))
    auth5 = AuthManager(config5)
    try:
        await auth5.prepare_credential()
    except CredentialError:
        pass
    before = auth5.load_status().get("status")
    print(f"    凭证失效后状态: {before}")
    if before != "needs_login":
        failures.append(f"凭证失效后状态应为 needs_login，实际 {before}")

    auth5.write_error("机器人异常退出：模拟")
    after = auth5.load_status()
    print(f"    异常退出后状态: {after.get('status')} / 原因={after.get('reason','')[:40]}")
    if after.get("status") != "needs_login":
        failures.append(
            f"异常退出把 needs_login 覆盖成了 {after.get('status')}（引导重新登录会消失）")
    if "扫码" not in str(after.get("reason", "")):
        failures.append("保留下来的原因里没有了「扫码」引导")

    # 反过来：状态本来是 ok 时，异常退出必须写成 error（不能一律吞成 needs_login）
    auth6 = AuthManager(load_config(build_config(cred_path, wait=True)))
    auth6.mark_ok()
    auth6.write_error("机器人异常退出：模拟")
    s6 = auth6.load_status().get("status")
    print(f"    ok 状态下异常退出后: {s6}")
    if s6 != "error":
        failures.append(f"正常状态下的异常退出应写成 error，实际 {s6}")

    # ── 场景 6: bot_error.json 里不许出现 traceback 源码片段 ──
    print("\n[6] bot_error.json：给人看的异常不拼 traceback")
    data_dir = SCRATCH / "errbox"
    data_dir.mkdir(parents=True, exist_ok=True)
    try:
        raise CredentialError("未找到 B站 登录凭证。请到 WebUI「用户管理 → B站账号」扫码登录后重启房间。")
    except CredentialError as exc:
        _pm._write_bot_error(data_dir, exc)
    stored = json.loads((data_dir / "bot_error.json").read_text(encoding="utf-8"))
    reason = str(stored.get("reason", ""))
    print(f"    写入: {reason}")
    if "CredentialError:" in reason:
        failures.append("user_facing 异常不该带异常类名前缀")
    if "f\"{reason}" in reason or "raise CredentialError" in reason or " / ) " in reason:
        failures.append(f"bot_error.json 里混进了 traceback 源码片段: {reason[:120]}")
    if reason.count("扫码登录") > 1:
        failures.append(f"同一条消息重复了 {reason.count('扫码登录')} 次")

    # 普通异常仍然要留栈尾（否则真崩了反而查不出是哪里）
    try:
        {}["k"]
    except KeyError as exc:
        _pm._write_bot_error(data_dir, exc)
    stored2 = json.loads((data_dir / "bot_error.json").read_text(encoding="utf-8"))
    r2 = str(stored2.get("reason", ""))
    print(f"    普通异常: {r2[:120]}")
    if "KeyError" not in r2 or "|" not in r2:
        failures.append("普通异常仍应保留「类型: 消息 | 栈尾」")

    # ── 场景 7: bot.log 里没有 [ERROR] 行时，报错不能只剩退出码 ──
    print("\n[7] 子进程秒退且日志无 [ERROR]：必须把最后一行带出来")
    logf = SCRATCH / "bot_no_error.log"
    logf.write_text(
        "Traceback (most recent call last):\n"
        '  File "<string>", line 1, in <module>\n'
        "ModuleNotFoundError: No module named 'app'\n",
        encoding="utf-8")
    got = _pm._last_error_from_log(logf)
    print(f"    取到: {got!r}")
    if "No module named 'app'" not in got:
        failures.append(f"没有退回到最后一行输出，取到的是 {got!r}")

    # 空文件 / 不存在 / 全是分隔符 → 空串（调用方会用自己的默认文案）
    empty = SCRATCH / "empty.log"
    empty.write_text("", encoding="utf-8")
    if _pm._last_error_from_log(empty) != "":
        failures.append("空日志应返回空串")
    if _pm._last_error_from_log(SCRATCH / "nope.log") != "":
        failures.append("不存在的日志应返回空串")
    specks = SCRATCH / "specks.log"
    specks.write_text("---\n...\n", encoding="utf-8")
    if _pm._last_error_from_log(specks) != "":
        failures.append("只有分隔符的日志应返回空串")

    # [ERROR] 行仍优先于「最后一行」
    mixed = SCRATCH / "mixed.log"
    mixed.write_text(
        "2026-12-10 21:00:00 [ERROR] bili-live-robot: 配置写错了\n"
        "后面一行普通日志\n", encoding="utf-8")
    got2 = _pm._last_error_from_log(mixed)
    if "配置写错了" not in got2:
        failures.append(f"[ERROR] 行应优先，取到 {got2!r}")

    if failures:
        print("\nFAILED:")
        for f in failures:
            print(" -", f)
        return 1
    print("\nAUTH RECOVERY OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
