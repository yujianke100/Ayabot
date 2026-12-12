"""自检/探针脚本的硬闸：不许写用户的真实数据目录。

## 为什么（这是真实事故，不是理论）

自检脚本把用户的 `data/gift_prices.json`（831 条礼物价格）覆盖成了探针里的 2 条。
没有 git、没有备份，只能从 B 站重新拉完整目录重建。

当时的闸只有 `os.environ.get("AYABOT_TEST_GUARD") == "1"` 一个判据 —— 而**它默认是
关的**：
  - 通过 `run_all_checks.py` 跑：环境变量被设上，闸生效；
  - **直接跑 `python scripts/check_xxx.py`**（排查单个脚本时最常干的事）：闸形同虚设。

所以判据要加一条：**看进程是被谁启动的**。脚本名以 `check_` / `probe_` / `rev_`
开头时就认定是自检进程，同样拒绝写真实数据目录。

不靠「每个脚本记得设环境变量」—— 100 多个脚本，漏一个就复发一次。

## 用法

```python
from app.testguard import is_sandboxed, refuse_real_write

if refuse_real_write(path):
    return          # 已经打了 warning，调用方直接放弃写
```
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

#: 仓库根（`app/` 的上一级）
REPO_ROOT = Path(__file__).resolve().parent.parent

#: 这些前缀的脚本一律视为自检进程
_SELF_TEST_PREFIXES = ("check_", "probe_", "rev_")


def _argv0_stem() -> str:
    try:
        return Path(sys.argv[0]).stem
    except (TypeError, ValueError, IndexError, AttributeError):
        return ""


def is_self_test_process() -> bool:
    """当前进程是不是自检/探针脚本。"""
    if os.environ.get("AYABOT_TEST_GUARD") == "1":
        return True
    stem = _argv0_stem()
    return any(stem.startswith(p) for p in _SELF_TEST_PREFIXES)


def is_sandboxed() -> bool:
    """`AYABOT_TEST_GUARD` 的别名（老代码里用这个名字表达同一件事）。"""
    return os.environ.get("AYABOT_TEST_GUARD") == "1"


def is_repo_data_path(path: "str | Path") -> bool:
    """这个路径是不是落在**仓库里的真实数据目录**下。

    只看仓库根下的 `data/`、`rooms/`、`accounts/` —— 指向临时目录的一律放行，
    所以正确隔离的脚本完全不受影响。
    """
    try:
        p = Path(path).resolve()
    except OSError:
        return False
    for name in ("data", "rooms", "accounts"):
        try:
            base = (REPO_ROOT / name).resolve()
        except OSError:
            continue
        if p == base or base in p.parents:
            return True
    return False


def refuse_real_write(path: "str | Path", what: str = "写盘") -> bool:
    """自检进程要写仓库里的真实数据 → 返回 True（调用方必须放弃这次写）。

    返回 True 时已经打了 WARNING，调用方直接 `return` 即可。
    """
    if not (is_self_test_process() and is_repo_data_path(path)):
        return False
    try:
        import logging  # noqa: PLC0415
        logging.getLogger("bili-live-robot").warning(
            "自检进程拒绝%s：%s（请把 _ROOMS_BASE_DIR 或数据路径指到临时目录）",
            what, path)
    except Exception:  # noqa: BLE001
        pass
    return True
