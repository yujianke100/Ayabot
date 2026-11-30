#!/usr/bin/env python3
"""
Ayabot 管理员密码重置工具
────────────────────────
用法：
    python -m app.reset_admin                    # 重置为随机密码（打印到终端）
    python -m app.reset_admin --password mypass  # 重置为指定密码
    python -m app.reset_admin --username myadmin # 重置指定用户（默认 ayabot）
    python -m app.reset_admin --no-reset-flag    # 不添加 must_reset_password 标记
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import string
import sys
from pathlib import Path


def _hash_password(password: str) -> str:
    return hashlib.sha256(password.encode("utf-8")).hexdigest()


def _find_users_file() -> Path:
    """从项目根目录查找 data/users.json。兼容 PyInstaller 冻结模式。"""
    # 冻结模式下，使用平台特定的数据目录
    if getattr(sys, "frozen", False):
        if sys.platform == "win32":
            data_root = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
        elif sys.platform == "darwin":
            data_root = Path.home() / "Library" / "Application Support"
        else:
            # Linux / BSD: $XDG_DATA_HOME/ayabot 或 ~/.local/share/ayabot
            data_root = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share")))
        data_dir = data_root / "Ayabot"
        p = data_dir / "data" / "users.json"
        if p.exists():
            return p
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    candidates = [
        Path("data/users.json"),
        Path(__file__).resolve().parent.parent / "data" / "users.json",
    ]
    for p in candidates:
        if p.exists():
            return p
    # 不存在则创建
    p = candidates[-1]
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def generate_password(length: int = 12) -> str:
    """生成随机密码。"""
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def reset_admin(
    username: str = "ayabot",
    password: str | None = None,
    must_reset: bool = True,
) -> str:
    """重置管理员密码。返回新密码。

    **users.json 读不出来时绝不能继续往下写**。这里原来是：

        try:    users = json.loads(...)
        except: users = {}

    文件被截断 / 记事本存成 GBK / 手工改坏时，那个空 dict 会被当成「当前用户表」，
    紧接着把**整个文件**覆盖成只剩这一个账号 —— 其他账号（主播、运营）永久丢失。
    而 WebUI 侧读到坏 users.json 时是**故意不重建默认账号**的（避免静默降级成
    弱口令），所以用户从界面上完全看不到「还有个账号」。

    写文件也必须原子写并留备份：截断等于所有账号丢失、直接把自己锁在门外。
    """
    if password is None:
        password = generate_password()

    from app.config import atomic_write_text  # noqa: PLC0415

    users_file = _find_users_file()
    users: dict = {}
    if users_file.exists():
        try:
            raw = users_file.read_text(encoding="utf-8")
        except OSError as exc:
            raise RuntimeError(
                f"读不出 {users_file}：{exc}。为避免覆盖掉其中已有的账号，已中止。"
                f"请检查文件权限后重试") from exc
        if raw.strip():
            try:
                parsed = json.loads(raw)
            except ValueError as exc:
                backup = users_file.with_name(users_file.name + ".bak")
                raise RuntimeError(
                    f"{users_file} 不是合法的 JSON（{exc}）。为避免把它里面已有的账号"
                    f"覆盖掉，已中止，文件未改动。"
                    + (f"上一次的备份在 {backup}，可以把它复制回 {users_file.name} 后重试。"
                       if backup.exists() else "请手工修好这个文件（或先移走它）再重试。")
                ) from exc
            if not isinstance(parsed, dict):
                raise RuntimeError(
                    f"{users_file} 的顶层不是「用户名: 账号信息」的键值对"
                    f"（当前是 {type(parsed).__name__}）。为避免覆盖，已中止。")
            users = parsed

    users[username] = {
        "password_hash": _hash_password(password),
        "role": "admin",
        "allowed_rooms": [],
    }
    if must_reset:
        users[username]["must_reset_password"] = True

    # 和 WebUI 的 `_save_users()` 同口径：原子写 + 保留上一份为 .bak
    atomic_write_text(
        users_file, json.dumps(users, ensure_ascii=False, indent=2), backup=True
    )
    print(f"✅ 用户 '{username}' 密码已重置")
    print(f"   新密码: {password}")
    if must_reset:
        print(f"   下次登录将强制要求修改密码")
    print(f"   文件: {users_file.resolve()}")
    return password


def main() -> None:
    parser = argparse.ArgumentParser(description="Ayabot 管理员密码重置工具")
    parser.add_argument(
        "--password", "-p", type=str, default=None,
        help="指定新密码（不指定则自动生成随机密码）",
    )
    parser.add_argument(
        "--username", "-u", type=str, default="ayabot",
        help="要重置的用户名（默认: ayabot）",
    )
    parser.add_argument(
        "--no-reset-flag", action="store_true",
        help="不添加 must_reset_password 标记（首次登录不强制改密码）",
    )
    args = parser.parse_args()

    reset_admin(
        username=args.username,
        password=args.password,
        must_reset=not args.no_reset_flag,
    )


if __name__ == "__main__":
    main()
