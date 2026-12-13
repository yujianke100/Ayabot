"""房间级 bot.log 的轮转：字节上限 + 只读尾部 + 父进程不泄漏句柄。

和托盘日志（第 26 轮修过）是同一个教训，但房间日志这条路径一直没修：
- 只按行数截断 → 一行很长（整段 traceback / 单行 JSON）时行数很少却几十 MB，
  文件永远不缩；
- 每次启动 `start_room()` 都 `read_text()` 整份读进内存 → 大日志让 WebUI 卡住；
- `log_fp = log_path.open("a")` 传给了子进程，**父进程从不关闭** →
  每重启一次泄漏一个句柄，Windows 上还会让「删除房间」的 rmtree 撞 WinError 32。

    ./.venv/Scripts/python.exe scripts/check_room_log_rotation.py
"""
from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def main() -> int:
    from app import process_manager as pm

    fails: list[str] = []

    def ok(label: str, cond: bool, extra="") -> None:
        print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
        if not cond:
            fails.append(label)

    tmp = Path(tempfile.mkdtemp(prefix="logrot_"))
    try:
        print("[1] 行数超限：保留最后 N 行")
        p = tmp / "many_lines.log"
        p.write_text("\n".join(f"line {i}" for i in range(2000)) + "\n", encoding="utf-8")
        ok("函数返回 True", pm.truncate_log_file(p, max_lines=100, max_bytes=10 ** 7))
        lines = p.read_text(encoding="utf-8").splitlines()
        ok("截到最后 100 行", len(lines) == 100, f"{len(lines)} 行")
        ok("保留的是最新的", lines[-1] == "line 1999", lines[-1])

        print("[2] 行数没超但字节超限：必须按字节裁")
        p2 = tmp / "huge_line.log"
        big = "X" * (2 * 1024 * 1024)     # 单行 2MB，只有 3 行
        p2.write_text("\n".join([big, big, big]) + "\n", encoding="utf-8")
        before = p2.stat().st_size
        ok("函数返回 True", pm.truncate_log_file(p2, max_lines=5000, max_bytes=1024 * 1024))
        after = p2.stat().st_size
        ok("**字节数被压到上限内**（只按行数永远做不到）", after <= 1024 * 1024,
           f"{before:,} B -> {after:,} B")

        print("[3] 大文件只读尾部（不整份读进内存）")
        p3 = tmp / "big_tail.log"
        with p3.open("w", encoding="utf-8") as fh:
            for i in range(30000):
                fh.write(f"padding line {i} " + "Y" * 200 + "\n")
            fh.write("THE_LAST_LINE\n")
        src = (ROOT / "app/process_manager.py").read_text(encoding="utf-8")
        body = src[src.index("def truncate_log_file"):]
        body = body[:body.index("\ndef ")]
        ok("大文件分支用 seek 读尾部", "fh.seek(size - budget)" in body)
        ok("没有无条件 read_text 整个文件",
           "if size <= max_bytes:" in body and "path.read_text" in body)
        before3 = p3.stat().st_size
        pm.truncate_log_file(p3, max_lines=50, max_bytes=512 * 1024)
        after3 = p3.stat().st_size
        ok("大文件被压小", after3 < before3, f"{before3:,} -> {after3:,}")
        tail = p3.read_text(encoding="utf-8").splitlines()
        ok("最后一行还在", tail and tail[-1] == "THE_LAST_LINE", tail[-1] if tail else "(空)")

        print("[4] 空文件 / 不存在的文件不报错")
        empty = tmp / "empty.log"
        empty.write_bytes(b"")
        ok("空文件返回 True", pm.truncate_log_file(empty) is True)
        ok("不存在的文件返回 True", pm.truncate_log_file(tmp / "nope.log") is True)

        print("[4b] 并发 truncate 必须串行（否则后写的那份留下一段尾巴）")
        # 「读尾部 → 重写」不是原子的：两个 truncate 交错时，后写的那份不会把文件
        # 截到自己的长度，先写那份的尾巴就成了「行首被吃掉」的碎片。
        # 这里**不测会不会出碎片**（概率型，跑几次才复现一次），而是直接测串行化本身：
        # 把 read_text 换成会停 50ms 的版本，数「同时有几个在读」。
        ok("有 _TRUNCATE_LOCK", hasattr(pm, "_TRUNCATE_LOCK"))
        conc = {"cur": 0, "max": 0}
        _orig_read = Path.read_text

        def _slow_read(self, *a, **k):  # noqa: ANN001
            conc["cur"] += 1
            conc["max"] = max(conc["max"], conc["cur"])
            try:
                import time as _t
                _t.sleep(0.05)
                return _orig_read(self, *a, **k)
            finally:
                conc["cur"] -= 1

        cc = tmp / "concurrent.log"
        cc.write_text("\n".join(f"line {i}" for i in range(500)) + "\n", encoding="utf-8")
        Path.read_text = _slow_read  # type: ignore[method-assign]
        try:
            import threading as _thr
            workers = [_thr.Thread(target=lambda: pm.truncate_log_file(
                cc, max_lines=20, max_bytes=2000)) for _ in range(4)]
            for w in workers:
                w.start()
            for w in workers:
                w.join()
        finally:
            Path.read_text = _orig_read  # type: ignore[method-assign]
        ok("同时最多只有 1 个 truncate 在跑", conc["max"] == 1, conc["max"])
        ok("4 个并发调用后文件没被写坏",
           cc.read_text(encoding="utf-8").count("\n") == 20,
           cc.read_text(encoding="utf-8").count("\n"))

        print("[5] 父子进程的句柄顺序：Popen → 关句柄 → 记 PID")
        # **按 AST 取行号，不做字面量匹配**：这一行后来从
        # `_pidfile(room_id).write_text(str(proc.pid))` 换成了
        # `_atomic_write_state(_pidfile(room_id), str(proc.pid))`（原子写），
        # 旧的 `src.find(...)` 直接返回 -1，`i_close < -1` 恒假 → 假红。
        # 同类（字面量断言随重构假红）在本仓库已经踩过四次。
        import ast as _ast
        _tree = _ast.parse(src)
        line_of: dict[str, int] = {}
        for node in _ast.walk(_tree):
            if isinstance(node, _ast.Call):
                whole = _ast.get_source_segment(src, node) or ""
                first = (_ast.get_source_segment(src, node.args[0])
                         if node.args else "")
                # `log_fp.close()` 没有参数，所以不能写成 `and node.args`
                if whole.startswith("log_fp.close("):
                    line_of.setdefault("close", node.lineno)
                if "_pidfile(room_id)" in first and "proc.pid" in whole:
                    line_of.setdefault("pid", node.lineno)
            if isinstance(node, _ast.keyword) and node.arg == "stdout":
                seg = _ast.get_source_segment(src, node) or ""
                if "log_fp" in seg:
                    line_of.setdefault("popen", node.lineno)
        ok("找得到 log_fp.close()", "close" in line_of, line_of)
        ok("找得到记录 PID 那一步", "pid" in line_of, line_of)
        ok("找得到 stdout=log_fp", "popen" in line_of, line_of)
        if {"close", "pid", "popen"} <= set(line_of):
            ok("在 Popen 之后关闭",
               line_of["close"] > line_of["popen"], line_of)
            ok("在记录 PID 之前关闭（否则删房间撞 WinError 32）",
               line_of["close"] < line_of["pid"], line_of)

        print("[6] 常量")
        ok("字节上限存在且合理（1MB – 64MB）",
           1024 * 1024 <= pm._MAX_LOG_BYTES <= 64 * 1024 * 1024,
           f"{pm._MAX_LOG_BYTES // 1024 // 1024} MB")
        ok("行数上限仍是 5000", pm._MAX_LOG_LINES == 5000)

        print("[7] 同进程模式：截断之前必须先摘掉上一轮的 handler")
        # `truncate_log_file` 是 write_text（mode 'w'，从偏移 0 覆盖）。
        # 顺序反了（先截断、后 drop）时，上一轮 handler 里没 flush 的日志会在
        # close 时按**旧偏移**写回去 → 日志里出现「行首被吃掉」的碎片，
        # 时间还会倒退。真实 bot.log 里发生过。
        pm_src = (ROOT / "app" / "process_manager.py").read_text(encoding="utf-8")
        i_drop = pm_src.find("drop_tracked(room_id)")
        i_trunc = pm_src.find("truncate_log_file(room_log_path)")
        ok("找得到 drop_tracked(room_id)", i_drop > 0, i_drop)
        ok("找得到 truncate_log_file(room_log_path)", i_trunc > 0, i_trunc)
        ok("drop_tracked 早于 truncate_log_file", 0 < i_drop < i_trunc,
           f"drop@{i_drop} trunc@{i_trunc}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if fails:
        print(f"FAILED {len(fails)} 项: {fails}")
        return 1
    print("ROOM LOG ROTATION OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
