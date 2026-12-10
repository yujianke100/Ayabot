# -*- coding: utf-8 -*-
"""工作流里的每一段 `run:` 都必须是**语法正确**的 shell。

为什么需要这一条：`docker.yml` 里有一个步骤被误粘贴了另一段的尾巴 ——

    gh api ".../repository-connections" ... || echo "仓库关联跳过"
        curl -s -X DELETE \\
          -H "Authorization: Bearer *** secrets.GITHUB_TOKEN }}" \\
          ".../versions/$vid" 2>/dev/null || true
      done                                  ← 孤立的 done
    echo "=== 初始化完成 ==="

`done` 没有对应的 `do` → 整段是 `bash: syntax error`，于是这个步骤里
**所有**命令都不执行（包括「把 ghcr 包设为 public」「关联仓库」）。
而它挂着 `continue-on-error: true`，CI 日志一片绿，没人会发现。

判据：把每个 `run:` 的内容写到临时文件，`bash -n` 过一遍。
`bash -n` 只做语法检查、不执行任何命令，所以可以安全地对任意工作流跑。

    ./.venv/Scripts/python.exe scripts/check_workflow_shell.py
"""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"


def bash_exe() -> str:
    """找 bash。Windows 上 git-bash 在 PATH 里叫 bash，找不到就跳过。"""
    for cand in ("bash", r"C:\Program Files\Git\bin\bash.exe",
                 r"C:\Program Files\Git\usr\bin\bash.exe"):
        p = shutil.which(cand) if not cand.endswith(".exe") else (
            cand if Path(cand).exists() else None)
        if p:
            return p
    return ""


def _runner_is_windows(lines: list[str], run_idx: int) -> bool:
    """这个 `run:` 所属的 job 是不是跑在 Windows runner 上。

    Windows runner 的 `run:` **默认就是 PowerShell**（不是 bash），
    没写 `shell:` 的步骤用 bash -n 检查会假红（实测 `$exe = (...)` 一行就报错）。
    """
    for k in range(run_idx, -1, -1):
        m = re.match(r"^\s*runs-on:\s*(.+)$", lines[k])
        if m:
            return "windows" in m.group(1).lower()
    return False


def _step_shell(lines: list[str], run_idx: int) -> str:
    """找出 `run:` 所在步骤声明的 shell（没有声明就返回空 = 用默认 bash）。"""
    # 往回找步骤起点（`- name:` / `- uses:` 这种）
    start = 0
    step_indent = None
    for k in range(run_idx, -1, -1):
        m = re.match(r"^(\s*)-\s", lines[k])
        if m:
            start = k
            step_indent = len(m.group(1))
            break
    # 往前找这个步骤的结束
    end = len(lines)
    if step_indent is not None:
        for k in range(run_idx + 1, len(lines)):
            m = re.match(r"^(\s*)-\s", lines[k])
            if m and len(m.group(1)) <= step_indent:
                end = k
                break
    for k in range(start, end):
        m = re.match(r"^\s*shell:\s*(\S+)", lines[k])
        if m:
            return m.group(1).strip("'\"")
    return ""


def run_blocks(text: str) -> list[tuple[int, str, str, str]]:
    """抽出所有 `run:` 块，返回 [(起始行号, 步骤名, 脚本文本)]。

    只处理块标量（`run: |` / `run: >`）和单行 `run: xxx` 两种写法。
    足够覆盖本项目的工作流；写成别的花样时宁可漏检也不误报。
    """
    lines = text.splitlines()
    out: list[tuple[int, str, str, str]] = []
    step_name = ""
    i = 0
    while i < len(lines):
        ln = lines[i]
        m_name = re.match(r"\s*-?\s*name:\s*(.+)$", ln)
        if m_name:
            step_name = m_name.group(1).strip().strip("'\"")
        m = re.match(r"^(\s*)run:\s*(\||>)([-+]?\d*)\s*$", ln)
        if m:
            indent = len(m.group(1))
            start = i + 1
            body: list[str] = []
            j = i + 1
            while j < len(lines):
                cur = lines[j]
                if cur.strip() == "":
                    body.append("")
                    j += 1
                    continue
                cur_indent = len(cur) - len(cur.lstrip())
                if cur_indent <= indent:
                    break
                body.append(cur)
                j += 1
            # 去掉块标量的公共缩进
            non_empty = [b for b in body if b.strip()]
            strip = min(len(b) - len(b.lstrip()) for b in non_empty) if non_empty else 0
            script = "\n".join(b[strip:] if b.strip() else "" for b in body)
            out.append((start + 1, step_name, script,
                        _step_shell(lines, i)
                        or ("powershell" if _runner_is_windows(lines, i) else "")))
            i = j
            continue
        m2 = re.match(r"^(\s*)run:\s*(\S.*)$", ln)
        if m2:
            out.append((i + 1, step_name, m2.group(2).strip(),
                        _step_shell(lines, i)
                        or ("powershell" if _runner_is_windows(lines, i) else "")))
        i += 1
    return out


def main() -> int:
    fails: list[str] = []
    shell = bash_exe()
    if not shell:
        print("SKIP：找不到 bash，无法做语法检查")
        return 0
    print(f"bash: {shell}")

    files = sorted(WORKFLOWS.glob("*.yml"))
    if not files:
        print("没有工作流文件")
        return 1

    total = 0
    skipped: list[str] = []
    for f in files:
        text = f.read_text(encoding="utf-8")
        blocks = run_blocks(text)
        print(f"\n{f.name}：{len(blocks)} 段 run:")
        for line_no, name, script, shell_kind in blocks:
            if shell_kind and "bash" not in shell_kind.lower():
                # PowerShell / cmd 步骤不归 bash 管（Windows runner 上的
                # `shell: powershell` 里出现 `if (-not ...)` 是正常的）
                print(f"  SKIP L{line_no:<4d} {name[:52]}  (shell={shell_kind})")
                skipped.append(f"{f.name}:L{line_no}")
                continue
            total += 1
            if not script.strip():
                continue
            with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False,
                                             encoding="utf-8", newline="\n") as fh:
                fh.write(script + "\n")
                tmp_path = fh.name
            try:
                cp = subprocess.run([shell, "-n", tmp_path], capture_output=True,
                                    text=True, encoding="utf-8", errors="replace",
                                    timeout=60)
            finally:
                Path(tmp_path).unlink(missing_ok=True)
            if cp.returncode == 0:
                print(f"  OK   L{line_no:<4d} {name[:52]}")
            else:
                msg = (cp.stderr or "").replace(tmp_path, "<run>").strip().splitlines()
                print(f"  FAIL L{line_no:<4d} {name[:52]}")
                for m in msg[:4]:
                    print(f"         {m}")
                fails.append(f"{f.name}:L{line_no} {name}")

    print()
    if fails:
        print(f"FAILED {len(fails)} 段 shell 有语法错误：")
        for x in fails:
            print(" -", x)
        return 1
    print(f"WORKFLOW SHELL OK（{total} 段 bash run: 全部通过 bash -n"
          + (f"，跳过 {len(skipped)} 段非 bash" if skipped else "") + "）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
