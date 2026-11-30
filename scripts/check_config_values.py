"""配置里那些「能加载、但运行起来是错的」取值。

`check_config_errors.py` 管的是「写错就报错，报错要能看懂」。
这个脚本管另一半：**能加载、但跑起来静默失效**的取值 —— 这一类在用户那里
表现成「机器人运行中，但什么都不干 / 统计全是 0」，而不是任何一条报错。

三个真实形状（都实测过旧代码的行为）：

  [1] `features.welcome_templates_for_uids: {张三: 欢迎}` ——
      旧 `_ensure_int_keys` 在 except 分支里**又** `int(k)` 一次 → ValueError；
      整段写成列表/数字 → `.items()` → AttributeError；
      值是 None → `str(None)` = `"None"` → **弹幕里真的会发出 "None"**。
      三种都只得到一句没有字段名的 `配置项类型/取值不对：...`。

  [2] `runtime.poll_interval_seconds: 0` —— `asyncio.sleep(0)` 立刻返回，
      变成死循环狂打 `get_room_play_info()`。撞上 B站 风控（-352）之后
      开播状态永远是「不知道」→ 永远不连弹幕 → 不收礼物、关键词也不回，
      而界面上机器人显示「运行中」。

  [3] `storage.sqlite_path: ""` / `"data"` —— 空串解析成**配置目录本身**，
      指到目录时 sqlite 直接 `unable to open database file`；
      `auth.credential_store_path` 指到目录则是「未找到 B站 登录凭证」，
      把用户引向重新扫码 —— 而凭证其实好好的。

    ./.venv/Scripts/python.exe scripts/check_config_values.py
"""
from __future__ import annotations

import copy
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def main() -> int:
    import logging

    from app.config import ConfigError, _ensure_int_keys, load_config

    fails: list[str] = []

    def ok(label: str, cond: bool, extra="") -> None:
        print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
        if not cond:
            fails.append(label)

    base = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    tmp = Path(tempfile.mkdtemp(prefix="cfgval_"))
    (tmp / "data").mkdir(parents=True, exist_ok=True)

    # 加载时的 warning 不该刷屏到终端；但要能被断言到（用 list handler）
    records: list[str] = []

    class _H(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record.getMessage())

    handler = _H(level=logging.WARNING)
    logging.getLogger("config").addHandler(handler)
    logging.getLogger("config").setLevel(logging.WARNING)

    def write_cfg(raw) -> Path:
        p = tmp / f"c{len(records)}_{abs(hash(str(raw.get('storage')))) % 99999}.yaml"
        p.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
        return p

    def config_error(raw, needle: str) -> tuple[bool, str]:
        """返回 (是否抛 ConfigError 且消息含 needle, 消息)"""
        p = write_cfg(raw)
        try:
            load_config(str(p))
            return False, "没有报错（静默接受了）"
        except ConfigError as exc:
            msg = str(exc)
            return needle in msg, msg.splitlines()[-1][:150]
        except Exception as exc:  # noqa: BLE001
            return False, f"{type(exc).__name__}: {exc}"

    # ── [1] welcome_templates_for_uids 的各种坏形状 ──────────────
    print("[1] welcome_templates_for_uids 形状不对时不能崩、也不能发出 \"None\"")
    shapes = [
        ({"张三": "欢迎张三"}, "非数字键"),
        (["a", "b"], "整段是列表"),
        (123, "整段是数字"),
        ({"12345": "hi", "abc": "yo"}, "好坏混合"),
        ({"12345": None}, "值留空（None）"),
        ({"12345": ""}, "值是空串"),
        ({"12345": {"a": 1}}, "值是字典"),
    ]

    def safe(value):
        """调 _ensure_int_keys 的同时把异常也变成数据（断言脚本不能自己被吓死）。"""
        try:
            return None, _ensure_int_keys(value)
        except BaseException as exc:  # noqa: BLE001
            return f"{type(exc).__name__}: {exc}", None

    for value, label in shapes:
        err, got = safe(value)
        ok(f"{label}不抛异常", err is None, err or f"-> {got}")

    err, got = safe({"12345": "hi", "abc": "yo"})
    ok("坏键被丢掉、好键保留", err is None and got == {12345: "hi"}, err or got)
    err, got = safe({"12345": None})
    ok("值留空不会被变成字面量 \"None\"", err is None and got is None, err or got)
    err, got = safe({"12345": ""})
    ok("值是空串会被丢掉（否则会发一条空弹幕）", err is None and got is None, err or got)
    err, got = safe({"12345": {"a": 1}})
    ok("值是容器会被丢掉（否则会发出 Python 字典的 repr）",
       err is None and got is None, err or got)
    err, got = safe({"12345": "hi"})
    ok("正常映射原样生效", err is None and got == {12345: "hi"}, err or got)
    err_l, got_l = safe(["a"])
    err_n, got_n = safe(123)
    ok("整段坏形状返回 None（回落默认模板）",
       err_l is None and err_n is None and got_l is None and got_n is None,
       f"{err_l or got_l} / {err_n or got_n}")

    # 端到端：整份配置能加载，且那一栏是 None（不是 "None" 字符串）
    raw = copy.deepcopy(base)
    raw.setdefault("features", {})["welcome_templates_for_uids"] = {"12345": None, "abc": "x"}
    try:
        cfg = load_config(str(write_cfg(raw)))
        ok("坏形状的 welcome_templates_for_uids 不会让整份配置加载失败", True)
        ok("生效值里没有 \"None\" 字符串",
           cfg.features.welcome_templates_for_uids in (None, {}),
           repr(cfg.features.welcome_templates_for_uids))
    except Exception as exc:  # noqa: BLE001
        ok("坏形状的 welcome_templates_for_uids 不会让整份配置加载失败", False,
           f"{type(exc).__name__}: {exc}")
        ok("生效值里没有 \"None\" 字符串", False, "（上一条已失败）")

    # ── [2] poll_interval_seconds 范围 ─────────────────────────
    print("[2] runtime.poll_interval_seconds 必须是 1–86400 秒")
    for bad in (0, -3, 99999, 86401):
        raw = copy.deepcopy(base)
        raw["runtime"]["poll_interval_seconds"] = bad
        good, msg = config_error(raw, "runtime.poll_interval_seconds")
        ok(f"{bad} 会被拒绝并点名字段", good, msg)
    for good_val in (1, 20, 3600, 7797, 86400):
        raw = copy.deepcopy(base)
        raw["runtime"]["poll_interval_seconds"] = good_val
        try:
            cfg = load_config(str(write_cfg(raw)))
            ok(f"{good_val} 正常接受", cfg.runtime.poll_interval_seconds == good_val,
               cfg.runtime.poll_interval_seconds)
        except Exception as exc:  # noqa: BLE001
            ok(f"{good_val} 正常接受", False, f"{type(exc).__name__}: {exc}")

    # ── [3] 路径不能是空串 / 目录 ───────────────────────────────
    print("[3] 数据库/凭证路径指向空值或目录时要点名")
    for key, label in (("storage.sqlite_path", "数据库"), ("auth.credential_store_path", "凭证")):
        section = "storage" if key.startswith("storage") else "auth"
        raw = copy.deepcopy(base)
        raw.setdefault(section, {})[key.split(".")[-1]] = ""
        good, msg = config_error(raw, key)
        ok(f"{label}路径为空会被拒绝", good, msg)

        raw = copy.deepcopy(base)
        # "data" 在 tmp 下是**已经存在的目录** —— 正是用户把文件名写成目录名的形状
        raw.setdefault(section, {})[key.split(".")[-1]] = "data"
        good, msg = config_error(raw, key)
        ok(f"{label}路径指向目录会被拒绝", good, msg)

        raw = copy.deepcopy(base)
        raw.setdefault(section, {})[key.split(".")[-1]] = "data/ok.json"
        try:
            load_config(str(write_cfg(raw)))
            ok(f"{label}正常文件路径照旧可用", True)
        except Exception as exc:  # noqa: BLE001
            ok(f"{label}正常文件路径照旧可用", False, f"{type(exc).__name__}: {exc}")

    # ── [4] 不误报 ─────────────────────────────────────────────
    print("[4] 正常配置不许误报")
    try:
        cfg = load_config(str(ROOT / "config.example.yaml"))
        ok("config.example.yaml 能加载", True, cfg.runtime.poll_interval_seconds)
    except Exception as exc:  # noqa: BLE001
        ok("config.example.yaml 能加载", False, f"{type(exc).__name__}: {exc}")

    minimal = {
        "room_display_id": 6,
        "anchor_uid": 6,
    }
    try:
        cfg = load_config(str(write_cfg(minimal)))
        ok("最小配置（根本不写这些字段）能加载", True, cfg.storage.sqlite_path)
        ok("缺省轮询间隔仍是正数", cfg.runtime.poll_interval_seconds >= 1,
           cfg.runtime.poll_interval_seconds)
    except Exception as exc:  # noqa: BLE001
        ok("最小配置（根本不写这些字段）能加载", False, f"{type(exc).__name__}: {exc}")

    # 相对路径按**配置文件所在目录**解析（不是 cwd）
    raw = copy.deepcopy(base)
    raw["storage"]["sqlite_path"] = "data/bot.db"
    cfg = load_config(str(write_cfg(raw)))
    ok("相对路径按配置文件目录解析",
       Path(cfg.storage.sqlite_path).parent.resolve() == (tmp / "data").resolve(),
       cfg.storage.sqlite_path)

    logging.getLogger("config").removeHandler(handler)

    print()
    if fails:
        print(f"FAILED {len(fails)} 项: {fails[:6]}")
        return 1
    print("CONFIG VALUES OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
