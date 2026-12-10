# -*- coding: utf-8 -*-
"""数据目录写不进去时，用户必须看到「为什么 + 怎么办」，不是 Internal Server Error。

真实场景：用户把 exe 放在 `C:\\Program Files\\Ayabot`（或任何受保护目录），
平时一切正常（读得到配置、看得见统计），直到他点「改密码」「删账号」
「保存模板」—— 写 `users.json` / 模板文件时抛 `PermissionError`。

修之前的行为（真 uvicorn 实测）：

    POST /api/users/admin_password  -> 500 "Internal Server Error"（纯文本）
    DELETE /api/users/<name>        -> 500 "Internal Server Error"
    POST /api/templates             -> 200 {"ok": false, "error": "..."}？（各接口不一）

用户能看到的只有一句 `Internal Server Error`，没有任何指向
「程序装在只读目录」的线索，报告里只能说「点了报错」。

修法：`@app.exception_handler(PermissionError)` / `(OSError)` 统一兜底，
把 errno 翻译成可照做的说明（只读目录 / 磁盘满 / 其它 OSError）。

    ./.venv/Scripts/python.exe scripts/check_disk_write_errors.py
"""
from __future__ import annotations

import json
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
import app.process_manager as _pm_iso

PORT = 18927
TOKEN = "disk-err-token"
ROOM = "1000001"


def main() -> int:
    import uvicorn

    from app.config import load_config
    from app.web import server as srv

    tmp = Path(tempfile.mkdtemp(prefix="diskerror_"))
    fails: list[str] = []

    def ok(label: str, cond: bool, extra="") -> None:
        print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
        if not cond:
            fails.append(label)

    try:
        ex = (ROOT / "config.example.yaml").read_text(encoding="utf-8")
        (tmp / "data").mkdir(parents=True)
        (tmp / "config.yaml").write_text(ex, encoding="utf-8")
        d = tmp / "rooms" / ROOM
        (d / "data").mkdir(parents=True)
        (d / "config.yaml").write_text(ex, encoding="utf-8")

        srv._ROOMS_BASE_DIR = str(tmp)

        _pm_iso.set_rooms_base_dir(str(tmp))
        srv._ROOM_DB_PATH_CACHE.clear()
        srv._ROOM_CFG_CACHE.clear()
        srv._CONFIG_YAML_PATH = str(tmp / "config.yaml")
        srv._grant_session(TOKEN, "ayabot", "admin", [])
        srv._rate_limited = lambda ip: False  # type: ignore[assignment]
        srv._init_users()

        server = uvicorn.Server(uvicorn.Config(srv.app, host="127.0.0.1", port=PORT,
                                              log_level="critical"))
        th = threading.Thread(target=server.run, daemon=True)
        th.start()
        for _ in range(160):
            if server.started:
                break
            time.sleep(0.2)
        if not server.started:
            print("FAILED: uvicorn 没起来")
            return 1

        def call(path: str, method: str = "GET", body: dict | None = None) -> tuple[int, str]:
            data = json.dumps(body).encode() if body is not None else None
            req = urllib.request.Request(
                f"http://127.0.0.1:{PORT}{path}", data=data, method=method,
                headers={"Cookie": f"session={TOKEN}",
                         "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    return r.status, r.read().decode("utf-8", "replace")
            except urllib.error.HTTPError as exc:
                return exc.code, exc.read().decode("utf-8", "replace")
            except Exception as exc:  # noqa: BLE001
                return 0, str(exc)

        # 造一个「数据目录不可写」的现场：只让 atomic_write_text 失败。
        # 用注入而不是 chmod —— Windows 上 chmod 对目录基本无效，
        # 而这里要验的是「写入失败时接口怎么答」，不是文件系统本身。
        import app.config as C
        real_awt = C.atomic_write_text

        def deny(path, text, backup=False):
            raise PermissionError(13, "Access is denied")

        # 再补一个「磁盘满」
        def nodisk(path, text, backup=False):
            raise OSError(28, "No space left on device")

        print("[1] 环境正常时这些接口都成功（否则下面的失败断言没有意义）")
        code, body = call("/api/templates")
        ok("GET /api/templates 200", code == 200, code)
        code, body = call("/api/users")
        ok("GET /api/users 200", code == 200, code)
        # 造一个可以删的账号：删除自己会被守卫拦住（400），测不到写盘失败那条路
        code, body = call("/api/admin/users", "POST",
                          {"username": "victim", "password": "pw12345", "role": "user"})
        ok("正常状态下能建一个 victim 账号", code == 200, f"{code} {body[:80]}")

        srv.atomic_write_text = deny         # type: ignore[assignment]
        C.atomic_write_text = deny           # type: ignore[assignment]
        try:
            print("[2] 只读数据目录：改密码")
            code, body = call("/api/users/admin_password", "POST",
                              {"password": "newpass123"})
            ok("改密码不是裸 500 文本", code == 500 and not body.strip().startswith(
                "Internal Server Error"), f"{code} {body[:80]}")
            ok("改密码的错误里有「不可写」", "不可写" in body, body[:120])
            ok("改密码的错误里指明了路径类做法", "Ayabot" in body or "目录" in body, body[:120])
            ok("带 hint=disk_not_writable", "disk_not_writable" in body)

            print("[3] 只读数据目录：删账号")
            code, body = call("/api/admin/users/victim", "DELETE")
            ok("删账号不是裸 500 文本", code == 500 and "Internal Server Error" not in body,
               f"{code} {body[:80]}")
            ok("删账号的错误里有「不可写」", "不可写" in body, body[:120])

            print("[4] 只读数据目录：保存模板")
            code, body = call("/api/templates", "POST",
                              {"type": "bot", "name": "t1", "config": {"a": 1}})
            ok("保存模板不是裸 500 文本", "Internal Server Error" not in body,
               f"{code} {body[:80]}")
            ok("保存模板的错误里有「不可写」", "不可写" in body, body[:120])

            print("[5] 只读数据目录：新建用户")
            code, body = call("/api/admin/users", "POST",
                              {"username": "u1", "password": "pw12345", "role": "user"})
            ok("新建用户不是裸 500 文本", "Internal Server Error" not in body,
               f"{code} {body[:80]}")
            ok("新建用户的错误里有「不可写」", "不可写" in body, body[:120])
        finally:
            srv.atomic_write_text = real_awt  # type: ignore[assignment]
            C.atomic_write_text = real_awt    # type: ignore[assignment]

        C.atomic_write_text = nodisk          # type: ignore[assignment]
        srv.atomic_write_text = nodisk        # type: ignore[assignment]
        try:
            print("[6] 磁盘满：文案要指向磁盘空间 / 分区")
            code, body = call("/api/users/admin_password", "POST",
                              {"password": "newpass123"})
            ok("磁盘满的错误里有「已满」", "已满" in body, body[:120])
            ok("磁盘满的错误里提到了分区/磁盘", "磁盘" in body, body[:120])
        finally:
            C.atomic_write_text = real_awt    # type: ignore[assignment]
            srv.atomic_write_text = real_awt  # type: ignore[assignment]

        print("[7] 恢复写能力后必须真的能写（不能把 handler 当成「以后都失败」）")
        code, body = call("/api/users/admin_password", "POST", {"password": "newpass123"})
        _parsed = {}
        try:
            _parsed = json.loads(body)
        except Exception:  # noqa: BLE001
            pass
        ok("改密码成功 200", code == 200 and _parsed.get("ok") is True,
           f"{code} {body[:80]}")

        print("[8] 结构断言：两个 handler 都在、且用同一份文案")
        src = (ROOT / "app" / "web" / "server.py").read_text(encoding="utf-8")
        ok("注册了 PermissionError handler", "@app.exception_handler(PermissionError)" in src)
        ok("注册了 OSError handler", "@app.exception_handler(OSError)" in src)
        ok("文案函数 _disk_error_hint 存在", "def _disk_error_hint(" in src)
        ok("只读目录的建议里提到 Program Files",
           "Program Files" in src.split("def _disk_error_hint(")[1].split("async def")[0])
        ok("磁盘满单独一支（errno == 28）",
           "errno == 28" in src.split("def _disk_error_hint(")[1].split("async def")[0])

        server.should_exit = True
        th.join(timeout=10)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if fails:
        print(f"FAILED {len(fails)} 项: {fails[:8]}")
        return 1
    print("DISK WRITE ERRORS OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
