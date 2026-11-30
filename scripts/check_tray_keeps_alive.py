"""托盘消息循环结束时，整个进程会不会跟着退出。

`_create_tray_icon()` 的最后是：

    icon = pystray.Icon("ayabot", icon_img, label, menu)
    icon.run()          # ← 阻塞
    return True

`main()` 里只有 `if not tray_ok:` 分支有 `_stop_event.wait()`。
也就是说 **`icon.run()` 一旦「正常返回」**（不是用户点退出 —— 那条路径是
`on_exit` → `os._exit(0)`，根本走不到这里），`main()` 就直接结束 → 进程退出
→ 后台 uvicorn（daemon 线程）和**所有房间的机器人**一起消失，
日志里一个字都没有。pystray 的消息循环在部分后端 / 会话事件 /
资源管理器重启下是会返回的。

用户看到的就是「软件用着用着没了（托盘图标也没了）」，重新双击 exe 又一切正常。

本脚本用一个「`Icon.run()` 立刻返回」的假 pystray 走真实 `main()`：
  [1] main() 不许返回（进程要活着）
  [2] WebUI 必须仍在监听
  [3] 必须留下一条 WARNING（否则真机上完全查不出原因）
  [4] 置位退出标记后 main() 要能正常返回（不能变成杀不掉的僵尸）
  [5] 结构：`main()` 末尾必须有 `_stop_event.wait()`，且不在 `if not tray_ok` 里面

    ./.venv/Scripts/python.exe scripts/check_tray_keeps_alive.py
"""
from __future__ import annotations

import ast
import importlib.util
import logging
import shutil
import socket
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _serving(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def _fake_pystray(run_returns: bool = True) -> types.ModuleType:
    """最小的 pystray 替身：`Icon.run()` 立刻返回（模拟消息循环结束）。"""
    mod = types.ModuleType("pystray")

    class _Menu:
        SEPARATOR = object()

        def __init__(self, *items):
            self.items = items

    class _MenuItem:
        def __init__(self, text, action=None, default=False):
            self.text = text
            self.action = action
            self.default = default

    class _Icon:
        def __init__(self, name, image, title, menu):
            self.name = name
            self.image = image
            self.title = title
            self.menu = menu
            self.stopped = False

        def run(self):
            # 什么也不做，直接返回 —— 这就是真机上「消息循环结束」的形状
            if not run_returns:
                raise RuntimeError("icon.run 抛异常")
            return None

        def stop(self):
            self.stopped = True

    mod.Menu = _Menu            # type: ignore[attr-defined]
    mod.MenuItem = _MenuItem    # type: ignore[attr-defined]
    mod.Icon = _Icon            # type: ignore[attr-defined]
    return mod


def main() -> int:
    fails: list[str] = []

    def ok(label: str, cond: bool, extra="") -> None:
        print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
        if not cond:
            fails.append(label)

    src = (ROOT / "scripts" / "tray_win.py").read_text(encoding="utf-8")

    # ── [5] 结构 ───────────────────────────────────────────────
    print("[5] 结构：main() 末尾必须有 _stop_event.wait()，且不在 if not tray_ok 里")
    tree = ast.parse(src)
    main_fn = None
    for n in ast.walk(tree):
        if isinstance(n, ast.FunctionDef) and n.name == "main":
            main_fn = n
            break
    ok("找得到 main()", main_fn is not None)
    if main_fn is not None:
        # 顶层语句里（不在任何 if 里面）必须有一个 Expr 调用 _stop_event.wait()
        top_calls = []
        for stmt in main_fn.body:
            if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
                seg = ast.get_source_segment(src, stmt) or ""
                if "_stop_event.wait()" in seg:
                    top_calls.append(stmt.lineno)
        ok("main() 顶层有 _stop_event.wait()", bool(top_calls), top_calls)
        # 并且它是 main 的最后一条可执行语句（后面只允许 Return/Pass）
        if top_calls:
            tail = [s for s in main_fn.body if not isinstance(s, (ast.Return, ast.Pass))]
            ok("它就是最后一条可执行语句",
               isinstance(tail[-1], ast.Expr)
               and "_stop_event.wait()" in (ast.get_source_segment(src, tail[-1]) or ""),
               ast.get_source_segment(src, tail[-1])[:40] if tail else "")

    # ── 跑真 main()：假 pystray，run() 立刻返回 ────────────────
    tmp = Path(tempfile.mkdtemp(prefix="ayabot_keepalive_"))
    proj = tmp / "proj"
    (proj / "scripts").mkdir(parents=True)
    (proj / "data").mkdir(parents=True)
    shutil.copy2(ROOT / "scripts" / "tray_win.py", proj / "scripts" / "tray_win.py")

    port = _free_port()
    (proj / "data" / "config.yaml").write_text(
        (ROOT / "config.example.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    (proj / "data" / "port.txt").write_text(str(port), encoding="utf-8")

    spec = importlib.util.spec_from_file_location(
        "tray_keepalive_under_test", proj / "scripts" / "tray_win.py")
    tray = importlib.util.module_from_spec(spec)

    sys.modules["pystray"] = _fake_pystray(run_returns=True)  # type: ignore[assignment]
    records: list[str] = []

    class _H(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record.getMessage())

    try:
        spec.loader.exec_module(tray)
        tray._show_message = lambda *a, **k: None  # type: ignore[assignment]
        tray._open_webui = lambda: None            # type: ignore[assignment]
        tray._prompt_port = lambda: None           # type: ignore[assignment]
        tray._acquire_lock = lambda: True          # type: ignore[assignment]
        tray._restore_running_rooms = lambda: None  # type: ignore[assignment]

        h = _H(level=logging.DEBUG)
        tlog = logging.getLogger("tray")
        tlog.addHandler(h)
        tlog.setLevel(logging.DEBUG)

        print("[1] icon.run() 正常返回后，main() 不许返回")
        returned = {"v": False}

        def run_main() -> None:
            try:
                tray.main()
            finally:
                returned["v"] = True

        th = threading.Thread(target=run_main, daemon=True)
        th.start()
        th.join(timeout=15)

        ok("main() 还在（进程没退出）", not returned["v"],
           "main 已返回 = 真机上进程此时就结束了")
        print("[2] WebUI 仍在监听")
        ok("WebUI 还在监听", _serving(port), f"port={port}")
        print("[3] 必须留下可查的 WARNING")
        hit = [m for m in records if "托盘消息循环" in m]
        ok("日志里说明了「托盘循环结束、后台继续运行」", bool(hit), records[-3:])
        ok("日志里带上了端口（用户能自己打开后台）",
           any(str(port) in m for m in hit), hit[:1])

        print("[4] 置位退出标记后 main() 要能返回")
        tray._stop_event.set()
        th.join(timeout=15)
        ok("main() 返回了", returned["v"])

        tlog.removeHandler(h)
    finally:
        sys.modules.pop("pystray", None)
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if fails:
        print(f"FAILED {len(fails)} 项: {fails[:6]}")
        return 1
    print("TRAY KEEPS ALIVE OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
