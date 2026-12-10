"""扫码登录的凭据到底有没有被机器人读到。

用户反馈：「打开的时候如果遇到登录凭证失效，会有报错，而不是引导用户重新登录
恢复凭证」。按提示去扫码之后还是那句话 —— 因为**写进去的凭据不是机器人读的那一份**。

两条独立的断链：

  [A] `AuthManager._load_stored_credential()` 优先读 `accounts/<uid>/credential.json`，
      其次才降到 `auth.credential_store_path`。而 `/api/bili_login/save` 在
      accounts/ 写失败时（Windows 上很常见：杀软/云同步/另一个进程正在读，
      `atomic_write_text` 只给一次 10ms 的第二次机会）**照样返回
      `{"ok": true, "message": "凭据已保存"}`** —— 因为写兼容路径成功了。
      实测：接口 ok=True，磁盘 accounts/ 里还是 OLD_SESSDATA，机器人读到的
      也确实是 OLD_SESSDATA。用户会一直重扫。

  [B] 房间的 `account_uid` 为空时（新建房间默认就是空 —— 创建对话框里没选账号
      或者当时还没有任何账号），`_accounts_credential_path("")` 直接返回 None，
      于是机器人只读房间自己的 `data/credential.json`，而扫码永远不往那里写。
      第一次安装的用户就是这条路上的：创建房间 → 点启动 → 红条「请重新扫码」
      → 扫码 → 还是红条 → 再扫……

本脚本断言：
  [1] accounts/ 写失败且旧文件还在 → 接口必须失败（不能谎报已保存），可重试
  [2] accounts/ 写失败但没有旧文件 → 兼容路径真的能被读到，接口成功
  [3] 正常路径：accounts/ 被更新，机器人读到新的 SESSDATA
  [4] 房间没绑定账号 + 只有一个账号 → 机器人用那个账号的凭证（不再死循环）
  [5] 房间没绑定账号 + 多个账号 → 不猜（返回 None），界面要能说明
  [6] 凭据热更新：accounts/ 里的值变了 → try_pick_up_new_credential 拾取新凭证
  [7] 结构：save 接口区分 accounts/ 与兼容路径的写结果；banner 区分「未关联账号」

    ./.venv/Scripts/python.exe scripts/check_qr_credential_save.py
"""
from __future__ import annotations

import ast
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import app.process_manager as _pm_iso

PORT = 18971
UID = "3706957229722452"
UID2 = "11111111"
OLD = {"SESSDATA": "OLD_SESSDATA", "bili_jct": "OLD_JCT", "buvid3": "OLD_BUVID",
       "DedeUserID": UID, "ac_time_value": "OLD_AC"}
NEW = {"SESSDATA": "NEW_SESSDATA", "bili_jct": "NEW_JCT", "buvid3": "NEW_BUVID",
       "DedeUserID": UID, "ac_time_value": "NEW_AC"}


class FakeQR:
    def __init__(self, cookies: dict) -> None:
        self._cookies = cookies

    def has_done(self) -> bool:
        return True

    def get_credential(self):
        cookies = dict(self._cookies)

        class C:
            @staticmethod
            def get_cookies():
                return cookies
        return C()


def main() -> int:
    fails: list[str] = []

    def ok(label: str, cond: bool, extra="") -> None:
        print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
        if not cond:
            fails.append(label)

    src = (ROOT / "app" / "web" / "server.py").read_text(encoding="utf-8")
    tree = ast.parse(src)

    def find(name: str):
        for n in ast.walk(tree):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name:
                return n
        return None

    # ── [7] 结构 ───────────────────────────────────────────────
    print("[7] 结构：保存接口要区分两种写入，红条要区分「未关联账号」")
    save_fn = find("api_bili_login_save")
    ok("api_bili_login_save 存在", save_fn is not None)
    seg = ast.get_source_segment(src, save_fn) or "" if save_fn else ""
    ok("accounts/ 的写入结果单独记账（acc_ok 之类）",
       any(t in seg for t in ("acc_ok", "accounts_ok", "acc_written")), seg[:60])
    ok("accounts/ 写失败且旧文件还在时不能返回 ok: True",
       "exists()" in seg and ("ok\": False" in seg or "\"ok\": False" in seg))
    ok("红条区分「房间没关联账号」（否则用户会照着一句扫码提示死循环）",
       "还没关联 B站 账号" in src and "!selectedRoom.account_uid" in src)

    # ── 起真服务 ───────────────────────────────────────────────
    tmp = Path(tempfile.mkdtemp(prefix="qrsave_"))
    (tmp / "data").mkdir(parents=True, exist_ok=True)
    (tmp / "config.yaml").write_text("room_display_id: 1\nanchor_uid: 1\n", encoding="utf-8")
    acc = tmp / "accounts" / UID
    acc.mkdir(parents=True, exist_ok=True)

    import uvicorn

    from app.web import server as srv

    srv._ROOMS_BASE_DIR = str(tmp)

    _pm_iso.set_rooms_base_dir(str(tmp))
    srv._CONFIG_YAML_PATH = str(tmp / "config.yaml")
    srv._grant_session("qr", "t", "admin", [])
    srv._rate_limited = lambda ip: False  # type: ignore[assignment]

    ucfg = uvicorn.Config(srv.app, host="127.0.0.1", port=PORT, log_level="critical")
    server = uvicorn.Server(ucfg)
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(80):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/session_status", timeout=1)
            break
        except Exception:  # noqa: BLE001
            time.sleep(0.2)

    def save(session_id: str) -> tuple[int, dict]:
        req = urllib.request.Request(
            f"http://127.0.0.1:{PORT}/api/bili_login/save",
            data=json.dumps({"session_id": session_id}).encode(),
            method="POST", headers={"Content-Type": "application/json"})
        req.add_header("Cookie", "session=qr")
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                body = r.read().decode("utf-8", "replace")
                return r.status, json.loads(body or "{}")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            try:
                return exc.code, json.loads(body or "{}")
            except Exception:  # noqa: BLE001
                return exc.code, {"raw": body}

    def add_session(sid: str, cookies: dict) -> None:
        srv._BILI_LOGIN_SESSIONS[sid] = {"qr": FakeQR(cookies)}

    # ── [3] 正常路径 ───────────────────────────────────────────
    print("[3] 正常路径：accounts/ 被更新，机器人读到新的")
    add_session("s_ok", NEW)
    code, body = save("s_ok")
    ok("返回成功", code == 200 and body.get("ok") is True, f"{code} {body}")
    disk = json.loads((acc / "credential.json").read_text(encoding="utf-8"))
    ok("accounts/ 里是新 SESSDATA", disk.get("SESSDATA") == "NEW_SESSDATA", disk.get("SESSDATA"))

    # ── [1] accounts/ 写失败 + 旧文件还在 ──────────────────────
    print("[1] accounts/ 写失败且旧文件还在 → 必须报失败（否则用户一直重扫）")
    (acc / "credential.json").write_text(json.dumps(OLD), encoding="utf-8")
    real = srv.atomic_write_text

    def boom(path, text, **kw):
        if "accounts" in str(path).replace("\\", "/"):
            raise OSError("[WinError 5] 拒绝访问。")
        return real(path, text, **kw)

    srv.atomic_write_text = boom  # type: ignore[assignment]
    try:
        add_session("s_fail", NEW)
        code, body = save("s_fail")
    finally:
        srv.atomic_write_text = real  # type: ignore[assignment]
    ok("接口不是 200 ok", not (code == 200 and body.get("ok") is True), f"{code} {body}")
    ok("错误里提到账号目录/凭证没能更新", any(k in json.dumps(body, ensure_ascii=False)
                                        for k in ("账号目录", "credential", "没能更新")),
       json.dumps(body, ensure_ascii=False)[:120])
    ok("accounts/ 里仍是旧的（说明确实没写进去）",
       json.loads((acc / "credential.json").read_text(encoding="utf-8")).get("SESSDATA")
       == "OLD_SESSDATA")
    ok("登录会话没被弹掉（用户可以重试）", "s_fail" in srv._BILI_LOGIN_SESSIONS)

    # ── [2] accounts/ 写失败但没有旧文件 ───────────────────────
    print("[2] accounts/ 写失败但本来就没有文件 → 兼容路径能被读到，算成功")
    (acc / "credential.json").unlink(missing_ok=True)
    legacy = tmp / "data" / "credential.json"
    legacy.unlink(missing_ok=True)
    srv.atomic_write_text = boom  # type: ignore[assignment]
    try:
        add_session("s_legacy", NEW)
        code, body = save("s_legacy")
    finally:
        srv.atomic_write_text = real  # type: ignore[assignment]
    ok("返回成功", code == 200 and body.get("ok") is True, f"{code} {body}")
    ok("兼容路径真的有新凭据",
       legacy.exists() and json.loads(legacy.read_text(encoding="utf-8")).get("SESSDATA")
       == "NEW_SESSDATA")
    ok("响应说明了写的是兼容路径", "兼容" in json.dumps(body, ensure_ascii=False),
       json.dumps(body, ensure_ascii=False)[:120])
    (acc / "credential.json").write_text(json.dumps(NEW), encoding="utf-8")

    server.should_exit = True

    # ── [4][5] 未绑定账号的房间该读哪一份 ──────────────────────
    print("[4] 房间没绑定账号 + 只有一个账号 → 机器人要用那个账号的凭证")
    from app.auth import AuthManager
    from app.config import load_config

    def make_room(rid: str, account_uid: str) -> AuthManager:
        room = tmp / "rooms" / rid
        (room / "data").mkdir(parents=True, exist_ok=True)
        raw = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
        raw["room_display_id"] = int(rid)
        raw["anchor_uid"] = 111
        raw["storage"]["sqlite_path"] = "data/bot.db"
        raw["auth"]["credential_store_path"] = "data/credential.json"
        raw["auth"]["wait_for_login"] = True
        (room / "config.yaml").write_text(
            yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
        cfg = load_config(str(room / "config.yaml"))
        cfg.account_uid = account_uid
        return AuthManager(cfg)

    am = make_room("5000001", "")
    cred = am.load_credential_sync()
    ok("未绑定房间读到了账号目录里的凭证",
       cred is not None and cred.sessdata == "NEW_SESSDATA",
       getattr(cred, "sessdata", None) if cred else None)

    am2 = make_room("5000002", UID)
    cred2 = am2.load_credential_sync()
    ok("已绑定房间照旧读自己的账号",
       cred2 is not None and cred2.sessdata == "NEW_SESSDATA",
       getattr(cred2, "sessdata", None) if cred2 else None)

    # ── [6] 热更新（放在 [5] 之前：这时 accounts/ 里只有一个账号，
    #        正好验证「未绑定房间」的热更新要看那份唯一账号的签名）───────
    print("[6] 未绑定房间的热更新：唯一账号的凭证变了要能拾取")
    import asyncio

    async def hot() -> str:
        am4 = make_room("5000004", "")
        first = am4.load_credential_sync()
        base_sess = getattr(first, "sessdata", "") if first else ""
        am4._current_credential = first          # 现在生效的是旧的那一份
        am4.mark_validated()

        # 不打真实 B站 接口：这里只验证「值变了要拾取」，有效性由别的脚本管
        async def _always_valid(_cred):
            return True

        am4._is_valid = _always_valid  # type: ignore[assignment]
        later = dict(NEW, SESSDATA="ROTATED_SESSDATA", ac_time_value="ROTATED_AC")
        (acc / "credential.json").write_text(json.dumps(later), encoding="utf-8")
        got = await am4.try_pick_up_new_credential()
        if got is None:
            return f"{base_sess} -> None"
        # 值没变的那一轮必须返回 None（否则每 2 分钟断一次线）
        again = await am4.try_pick_up_new_credential()
        return (f"{base_sess} -> {got.sessdata}"
                f" | 同一份再来一次 = {'None' if again is None else 'REPEATED'}")

    try:
        detail = asyncio.run(hot())
        ok("值为真变了才返回新凭证，且是新值",
           "ROTATED_SESSDATA" in detail and "REPEATED" not in detail, detail)
    except Exception as exc:  # noqa: BLE001
        ok("值为真变了才返回新凭证，且是新值", False, f"{type(exc).__name__}: {exc}")

    print("[5] 有多个账号时不猜")
    acc2 = tmp / "accounts" / UID2
    acc2.mkdir(parents=True, exist_ok=True)
    (acc2 / "credential.json").write_text(json.dumps(
        {"SESSDATA": "OTHER_SESSDATA", "bili_jct": "x", "buvid3": "y",
         "DedeUserID": UID2, "ac_time_value": "z"}), encoding="utf-8")
    am3 = make_room("5000003", "")
    cred3 = am3.load_credential_sync()
    ok("多个账号时未绑定房间不瞎猜（返回 None 或配置里的凭证）",
       cred3 is None, getattr(cred3, "sessdata", None) if cred3 else None)


    # ── 收尾 ───────────────────────────────────────────────────
    for name in ("5000001", "5000002", "5000003", "5000004"):
        try:
            make_room(name, "")._conn.close()  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass
    shutil.rmtree(tmp, ignore_errors=True)

    print()
    if fails:
        print(f"FAILED {len(fails)} 项: {fails[:6]}")
        return 1
    print("QR CREDENTIAL SAVE OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
