"""状态文件被截断时会发生什么（账号丢失 / Bot 双开 / 原因消失）。

这一轮扫的是「裸 `write_text` 写状态文件」这一整类。三个真实后果：

  [A] `app/reset_admin.py` 写 `data/users.json`
      原来有两处致命：
        1. `except: users = {}` —— 文件解析失败时把空 dict 当成当前用户表，
           紧接着**整个文件**只写这一个账号 → 其他账号永久丢失
        2. 裸 `write_text` 无备份 —— 写一半被打断 → users.json 损坏，
           而 WebUI 侧读到坏 users.json 是**故意不重建默认账号**的（防止静默
           降级成弱口令）→ 用户被锁在门外，界面上连「还有个账号」都看不到

  [B] `app/process_manager.py` 写 `rooms/<id>/bot.pid`
      截空 → `_read_pid()` 返回 None → 界面「已停止」（其实在收礼物）→
      自动恢复再起一个 → 同一房间两个 Bot

  [C] `app/process_manager.py` 写 `rooms/<id>/data/bot_error.json`
      截空 → 「启动失败」的原因消失，用户只剩一句「请查看该房间的日志」

本脚本断言：
  [1] reset_admin：users.json 损坏时**必须中止**且不改动文件
  [2] reset_admin：顶层不是 dict 时也中止
  [3] reset_admin：正常路径保留其他账号、留 .bak、原子写
  [4] reset_admin：文件不存在时正常创建
  [5] bot.pid / bot_error.json 走原子写（结构 + 注入失败退回就地写）
  [6] tray 的 running_rooms.json 走原子写（结构）
  [7] 读侧对「空文件 / 半截 JSON」不抛异常（不能把一次坏写变成崩溃）

    ./.venv/Scripts/python.exe scripts/check_state_file_writes.py
"""
from __future__ import annotations

import ast
import json
import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def main() -> int:
    fails: list[str] = []

    def ok(label: str, cond: bool, extra="") -> None:
        print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
        if not cond:
            fails.append(label)

    # ── 结构：没有裸 write_text 写这些文件 ──────────────────────
    print("[5a] 结构：bot.pid / bot_error.json / users.json 不许裸 write_text")
    pm_src = (ROOT / "app" / "process_manager.py").read_text(encoding="utf-8")
    ra_src = (ROOT / "app" / "reset_admin.py").read_text(encoding="utf-8")
    tray_src = (ROOT / "scripts" / "tray_win.py").read_text(encoding="utf-8")

    def bare_writes(src: str, needles: tuple[str, ...]) -> list[str]:
        tree = ast.parse(src)
        out: list[str] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) else (
                fn.id if isinstance(fn, ast.Name) else "")
            if name != "write_text":
                continue
            seg = ast.get_source_segment(src, node) or ""
            if any(n in seg for n in needles):
                out.append(seg[:70])
        return out

    bad_pm = bare_writes(pm_src, ("bot.pid", "_pidfile", "bot_error"))
    ok("process_manager 里没有裸写 bot.pid / bot_error.json", not bad_pm, bad_pm[:2])
    ok("process_manager 有原子写辅助函数", "_atomic_write_state" in pm_src)
    bad_ra = bare_writes(ra_src, ("users_file",))
    ok("reset_admin 里没有裸写 users.json", not bad_ra, bad_ra[:2])
    ok("reset_admin 用 atomic_write_text 且带 backup",
       "atomic_write_text(" in ra_src and "backup=True" in ra_src)
    bad_tray = bare_writes(tray_src, ("_RUNNING_ROOMS_FILE",))
    ok("tray 里没有裸写 running_rooms.json", not bad_tray, bad_tray[:2])

    # ── 行为：reset_admin ──────────────────────────────────────
    from app import reset_admin as ra

    # 真实房间目录里「本来就有」的 bot.pid 先记下来：不能把它算成这次跑出来的
    # （一次被 kill 掉的批量检查可能留下残骸，那会让这条断言永久假红）。
    _real_rooms = ROOT / "rooms"
    _baseline_pids = (sorted(p.as_posix() for p in _real_rooms.glob("*/bot.pid"))
                      if _real_rooms.exists() else [])

    tmp = Path(tempfile.mkdtemp(prefix="state_"))
    users_file = tmp / "data" / "users.json"
    users_file.parent.mkdir(parents=True, exist_ok=True)

    # 让 reset_admin 在这个临时目录里工作（不改它对外暴露的参数）
    _real_find = ra._find_users_file
    ra._find_users_file = lambda: users_file  # type: ignore[assignment]

    print("[1] users.json 损坏时必须中止，且不改动文件")
    corrupt = '{"ayabot": {"password_hash": "abc", "role": "adm'   # 半截
    users_file.write_text(corrupt, encoding="utf-8")
    before_bytes = users_file.read_bytes()
    try:
        ra.reset_admin(username="ayabot", password="newpass", must_reset=False)
        ok("损坏时抛异常（不能静默重建）", False, "没有抛")
    except RuntimeError as exc:
        msg = str(exc)
        ok("损坏时抛 RuntimeError", True, msg[:90])
        ok("错误里说了「已中止/文件未改动」", "中止" in msg or "未改动" in msg, msg[:90])
        ok("错误里点名了 users.json", "users.json" in msg)
    except Exception as exc:  # noqa: BLE001
        ok("损坏时抛 RuntimeError", False, f"{type(exc).__name__}: {exc}")
    ok("文件一个字节都没变", users_file.read_bytes() == before_bytes)

    print("[2] 顶层不是键值对时也要中止")
    users_file.write_text('["ayabot"]', encoding="utf-8")
    before_bytes = users_file.read_bytes()
    try:
        ra.reset_admin(username="ayabot", password="x", must_reset=False)
        ok("列表顶层抛异常", False, "没有抛")
    except RuntimeError as exc:
        ok("列表顶层抛异常", True, str(exc)[:80])
    ok("文件未改动", users_file.read_bytes() == before_bytes)

    print("[3] 正常路径：保留其他账号 + 留 .bak")
    good = {
        "ayabot": {"password_hash": "oldhash", "role": "admin", "allowed_rooms": []},
        "streamer": {"password_hash": "sh", "role": "streamer", "allowed_rooms": ["123"]},
    }
    users_file.write_text(json.dumps(good, ensure_ascii=False), encoding="utf-8")
    ra.reset_admin(username="ayabot", password="newpass", must_reset=False)
    after = json.loads(users_file.read_text(encoding="utf-8"))
    ok("其他账号还在（streamer 没被冲掉）", "streamer" in after, list(after))
    ok("streamer 的内容没变", after.get("streamer") == good["streamer"])
    ok("目标账号换成了新哈希",
       after.get("ayabot", {}).get("password_hash") == ra._hash_password("newpass"))
    ok("留下了 .bak", (users_file.parent / "users.json.bak").exists())
    bak = json.loads((users_file.parent / "users.json.bak").read_text(encoding="utf-8"))
    ok(".bak 里是旧内容（含两个账号）", "streamer" in bak and bak["ayabot"]["password_hash"] == "oldhash")

    print("[4] 文件不存在时正常创建")
    fresh = tmp / "fresh" / "users.json"
    fresh.parent.mkdir(parents=True, exist_ok=True)
    ra._find_users_file = lambda: fresh  # type: ignore[assignment]
    ra.reset_admin(username="boss", password="p", must_reset=True)
    created = json.loads(fresh.read_text(encoding="utf-8"))
    ok("创建出了只有这一个账号的文件", list(created) == ["boss"], list(created))
    ok("must_reset 标记写进去了", created["boss"].get("must_reset_password") is True)

    print("[5b] 注入原子写失败：bot.pid / bot_error.json 必须退回就地写")
    from app import process_manager as pm

    # **必须先把 rooms 根指到临时目录**：`_pidfile()` 走 `_get_rooms_dir()`，
    # 不改的话会往用户真实的 `rooms/<id>/bot.pid` 里写测试数据
    # （这一版第一跑就干了，已经把那个文件清掉了）。
    _real_base = pm._rooms_base_dir
    pm.set_rooms_base_dir(str(tmp))

    room_dir = tmp / "rooms" / "1946287911"
    (room_dir / "data").mkdir(parents=True, exist_ok=True)
    records: list[logging.LogRecord] = []

    class _H(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    h = _H()
    logging.getLogger("bili-live-robot.process_manager").addHandler(h)
    logging.getLogger("bili-live-robot.process_manager").setLevel(logging.DEBUG)

    import app.config as cfgmod
    real = cfgmod.atomic_write_text

    def boom(*a, **kw):
        raise OSError("[WinError 32] 另一个程序正在使用此文件。")

    # **读断言要容忍文件不存在**：拿掉兜底后这些文件压根不会被创建，
    # 直接 read_text() 会抛 FileNotFoundError，脚本当场崩掉 ——
    # 汇总只看到 exit=1，后面几组的红/绿全丢（踩过一次）。
    def read_json_or_empty(path: Path) -> dict:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return {}

    cfgmod.atomic_write_text = boom  # type: ignore[assignment]
    try:
        pm._write_bot_error_reason(room_dir / "data", "配置里 anchor_uid 写成了字母")
        written = read_json_or_empty(room_dir / "data" / "bot_error.json")
        ok("原子写失败时 bot_error.json 仍然被写出来",
           "anchor_uid" in str(written.get("reason")), written.get("reason", "")[:60] or "（文件不存在）")

        pm._atomic_write_state(pm._pidfile("1946287911"), "12345")
        got_pid = pm._read_pid("1946287911")
        ok("原子写失败时 bot.pid 仍然被写出来", got_pid == 12345, got_pid)
        ok("退回就地写时有 debug 记录（排查得到）",
           any("退回就地写" in r.getMessage() for r in records),
           [r.getMessage()[:50] for r in records][:2] or "（一条都没有）")
    finally:
        cfgmod.atomic_write_text = real  # type: ignore[assignment]
        logging.getLogger("bili-live-robot.process_manager").removeHandler(h)

    print("[5c] 正常路径：两个文件都是原子写（临时文件不残留）")
    pm._write_bot_error(room_dir / "data", ValueError("boom"))
    err = json.loads((room_dir / "data" / "bot_error.json").read_text(encoding="utf-8"))
    ok("bot_error.json 写成功且含异常类型", "ValueError" in str(err.get("reason")),
       str(err.get("reason"))[:60])
    leftovers = [p.name for p in (room_dir / "data").glob(".*.tmp*")]
    ok("没有残留临时文件", not leftovers, leftovers)

    print("[7] 读侧对空文件 / 半截 JSON 不许抛")
    (room_dir / "data" / "bot_error.json").write_text("", encoding="utf-8")
    try:
        got = pm._read_bot_error_reason(room_dir / "data")
        ok("空 bot_error.json 读出空串不抛", got == "", repr(got))
    except Exception as exc:  # noqa: BLE001
        ok("空 bot_error.json 读出空串不抛", False, f"{type(exc).__name__}: {exc}")
    (room_dir / "data" / "bot_error.json").write_text('{"ts": 1, "rea', encoding="utf-8")
    try:
        got = pm._read_bot_error_reason(room_dir / "data")
        ok("半截 bot_error.json 读出空串不抛", got == "", repr(got))
    except Exception as exc:  # noqa: BLE001
        ok("半截 bot_error.json 读出空串不抛", False, f"{type(exc).__name__}: {exc}")
    (room_dir / "bot.pid").write_text("", encoding="utf-8")
    ok("空 bot.pid 读出 None 不抛", pm._read_pid("1946287911") is None)
    (room_dir / "bot.pid").write_text("not-a-pid", encoding="utf-8")
    ok("乱码 bot.pid 读出 None 不抛", pm._read_pid("1946287911") is None)

    ra._find_users_file = _real_find  # type: ignore[assignment]
    pm._rooms_base_dir = _real_base  # type: ignore[assignment]
    now_pids = (sorted(p.as_posix() for p in _real_rooms.glob("*/bot.pid"))
                if _real_rooms.exists() else [])
    new_pids = [x for x in now_pids if x not in _baseline_pids]
    ok("没有往真实房间目录写 bot.pid", not new_pids,
       new_pids[:2] or f"（基线 {len(_baseline_pids)} 个，无新增）")
    shutil.rmtree(tmp, ignore_errors=True)

    print()
    if fails:
        print(f"FAILED {len(fails)} 项: {fails[:6]}")
        return 1
    print("STATE FILE WRITES OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
