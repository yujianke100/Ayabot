# -*- coding: utf-8 -*-
"""每个起 uvicorn 的自检脚本必须占**唯一**端口。

为什么不是洁癖：`run_all_checks` 是顺序跑的，但**端口不会立刻释放**。
一个脚本退出后，它绑定过的端口会进 TIME_WAIT（Windows 上还有 `SO_REUSEADDR`
行为差异），下一个用同一端口的脚本 `bind()` 失败 → `uvicorn 没起来` → 报红。
`run_all_checks` 因此把「失败重试一次」当兜底，于是真实回归和端口冲突混在一起，
全量日志里出现莫名其妙的 FLAKY（实测 `check_all_routes` / `check_config_errors`
都这么抖过）。

而且上游脚本一旦没清理干净（漏停 Bot 子进程、uvicorn 线程没 join），
端口冲突就会**级联**：一个脚本失败，同端口的后面几个全红。

所以：一个脚本一个端口，且这里静态对账。

    ./.venv/Scripts/python.exe scripts/check_unique_ports.py
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"

#: 允许被多处引用、但**不 bind** 的端口（文档/示例里的字符串）。
_NOT_A_BIND = {"check_no_prod_side_effects", "check_unique_ports"}

#: 服务端绑定端口的写法：`PORT = 18907`、`port = 18907`、
#: `PORT = int(os.environ.get("X") or 18907)`。
_PORT_RE = re.compile(
    r"\b(?:PORT|port|_PORT)\s*=\s*(?:int\(os\.environ\.get\([^)]*\)\s*or\s*)?(\d{4,5})\b")


def main() -> int:
    fails: list[str] = []
    by_port: dict[int, list[str]] = {}
    scanned = 0

    for p in sorted(SCRIPTS.glob("check_*.py")):
        if p.stem in _NOT_A_BIND:
            continue
        text = p.read_text(encoding="utf-8")
        if "uvicorn" not in text:
            continue        # 不起服务的脚本不 bind 任何端口
        scanned += 1
        for i, ln in enumerate(text.splitlines(), 1):
            # 注释里的示例数字不算（`# 端口 = 18907` 这类说明很常见）
            code = ln.split("#", 1)[0]
            for m in _PORT_RE.finditer(code):
                port = int(m.group(1))
                if 1024 < port < 65536:
                    by_port.setdefault(port, []).append(f"{p.name}:{i}")

    print(f"起 uvicorn 的脚本 {scanned} 个，共 {len(by_port)} 个端口")
    dups = {k: v for k, v in sorted(by_port.items()) if len(v) > 1}
    for port, users in dups.items():
        print(f"  DUPLICATE {port}: {users}")

    # `check_*` 里还可能用 `PORT + N` 派生端口（比如真 HTTP 那一段另起一个服务）。
    # 派生端口也必须落在别人没占的号上，否则同样撞。
    derived: dict[int, list[str]] = {}
    for p in sorted(SCRIPTS.glob("check_*.py")):
        text = p.read_text(encoding="utf-8")
        base = None
        for ln in text.splitlines():
            m = _PORT_RE.search(ln)
            if m:
                base = int(m.group(1))
                break
        if base is None:
            continue
        for i, ln in enumerate(text.splitlines(), 1):
            m = re.search(r"\b(?:PORT|port)\s*\+\s*(\d+)\b", ln.split("#", 1)[0])
            if m:
                derived.setdefault(base + int(m.group(1)), []).append(f"{p.name}:{i}")
    for port, users in derived.items():
        owners = by_port.get(port)
        if owners:
            print(f"  DERIVED {port}: {users} 撞上 {owners}")
            dups.setdefault(port, []).extend(users)

    if dups:
        fails.append(f"{len(dups)} 个端口被多个脚本共用")
    print()
    if fails:
        print(f"FAILED {len(fails)} 项: {fails}")
        return 1
    print(f"UNIQUE PORTS OK（{len(by_port)} 个端口互不冲突）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
