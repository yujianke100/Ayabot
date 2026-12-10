"""遗留查询接口的 sqlite 连接有没有关（Windows 上会锁住库文件）。

**实测的最小复现**（本机 Windows）：

    def leak():
        conn = sqlite3.connect(db)
        conn.execute("SELECT * FROM t").fetchall()
        # 不 close
    leak()
    os.replace(db, db2)     # → PermissionError: [WinError 32] 另一个程序正在使用此文件
    gc.collect()
    os.replace(db, db2)     # → OK

也就是说：sqlite3 连接参与引用循环，**引用计数救不了它**，只能靠循环 GC。
在那之前库文件一直不可改名/删除。

而这三个遗留接口（`/api/ranking`、`/api/user_gifts`、`/api/user_dates`）
以前打开了连接就再也没关过。再叠加 `_get_db()` 的退化逻辑：

    多房间部署（根 `data/bot.db` 不存在）→ 退回到**第一个房间**的 bot.db

于是「第三方 overlay 调一次 /api/user_dates」就能让那个房间**删不掉**
（删房间 rmtree 撞 WinError 32，接口 500、目录删一半、界面上房间还在但点进去报错），
直到某次循环 GC 才恢复 —— 而且下一次调用又会锁上。

本脚本断言：
  [1] 正常返回后：库文件可以改名（= 删除房间不会撞 WinError 32）
  [2] 查询抛异常后：库文件仍然可以改名
  [3] 连续 50 次调用后：库文件仍然可以改名
  [4] 结构：三个函数都有 `finally` + `conn.close()`，且 conn 先初始化为 None
  [5] 不该误报：`_connect` / `_get_db` 这类「工厂函数」本身不关连接是正常的

    ./.venv/Scripts/python.exe scripts/check_db_conn_leak.py
"""
from __future__ import annotations

import ast
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import app.process_manager as _pm_iso

ROOM = "1888888"
ROOM2 = "1999999"


def can_rename(p: Path) -> tuple[bool, str]:
    """Windows 上有打开的句柄就改名失败 —— 用它当「文件被锁」的判据。"""
    dst = p.with_suffix(p.suffix + ".probe")
    try:
        os.replace(p, dst)
    except OSError as exc:
        return False, f"{type(exc).__name__}: {exc}"
    try:
        os.replace(dst, p)
    except OSError as exc:      # 理论上不该发生
        return False, f"改回失败：{exc}"
    return True, "OK"


def main() -> int:
    fails: list[str] = []

    def ok(label: str, cond: bool, extra="") -> None:
        print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
        if not cond:
            fails.append(label)

    src = (ROOT / "app" / "web" / "server.py").read_text(encoding="utf-8")
    tree = ast.parse(src)

    print("[4] 结构：三个遗留查询都要在 finally 里关连接")
    for fname in ("_api_ranking_blocking", "_api_user_gifts_blocking",
                  "_api_user_dates_blocking"):
        node = None
        for n in ast.walk(tree):
            if isinstance(n, ast.FunctionDef) and n.name == fname:
                node = n
                break
        ok(f"{fname} 存在", node is not None)
        if node is None:
            continue
        seg = ast.get_source_segment(src, node) or ""
        # conn 必须先赋 None（否则 _get_db() 抛 FileNotFoundError 时
        # finally 里的 conn.close() 会变成 UnboundLocalError / NameError）
        init_none = False
        for n in ast.walk(node):
            if (isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name)
                    and n.target.id == "conn" and isinstance(n.value, ast.Constant)
                    and n.value.value is None):
                init_none = True
            if (isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant)
                    and n.value.value is None
                    and any(isinstance(t, ast.Name) and t.id == "conn" for t in n.targets)):
                init_none = True
        ok(f"{fname} 先 `conn = None`（否则读不到库时 finally 会抛 NameError）",
           init_none)
        finallys = [t for t in ast.walk(node) if isinstance(t, ast.Try) and t.finalbody]
        ok(f"{fname} 有 finally 分支", bool(finallys), len(finallys))
        closes_in_finally = False
        for t in finallys:
            for stmt in ast.walk(t):
                if (isinstance(stmt, ast.Call) and isinstance(stmt.func, ast.Attribute)
                        and stmt.func.attr == "close"):
                    closes_in_finally = True
        ok(f"{fname} 在 finally 里 close", closes_in_finally)
        ok(f"{fname} 没有裸 `conn = _get_db()` 之外的隐患",
           "conn = _get_db()" in seg or "_get_db(" in seg, "")

    # ── 起夹具：房间库（多房间部署里 `_get_db()` 会退回到它）─────────
    tmp = Path(tempfile.mkdtemp(prefix="leakchk_"))
    room = tmp / "rooms" / ROOM
    (room / "data").mkdir(parents=True, exist_ok=True)
    raw = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    raw["room_display_id"] = int(ROOM)
    raw["anchor_uid"] = 1
    raw["storage"]["sqlite_path"] = "data/bot.db"
    raw["auth"]["credential_store_path"] = "data/credential.json"
    (room / "config.yaml").write_text(yaml.safe_dump(raw, allow_unicode=True),
                                      encoding="utf-8")
    # 第二个房间：确认退化目标是「排序后的第一个」
    room2 = tmp / "rooms" / ROOM2
    (room2 / "data").mkdir(parents=True, exist_ok=True)
    raw2 = dict(raw, room_display_id=int(ROOM2))
    (room2 / "config.yaml").write_text(yaml.safe_dump(raw2, allow_unicode=True),
                                       encoding="utf-8")

    from app import tzutil
    from app.storage import GiftEvent, StatsStore
    from app.web import server as srv

    tzutil.set_config_timezone("Asia/Shanghai")
    srv._ROOMS_BASE_DIR = str(tmp)
    _pm_iso.set_rooms_base_dir(str(tmp))
    srv._ROOM_DB_PATH_CACHE.clear()
    db = room / "data" / "bot.db"
    # 根库**故意不存在** —— 强制走退化路径，正好是真实多房间部署的形状
    srv._DB_PATH = str(tmp / "data" / "bot.db")
    (tmp / "data").mkdir(parents=True, exist_ok=True)

    st = StatsStore(str(db))
    ts = tzutil.day_range("2026-06-10")[0] + 3600
    st.record_gift_event(GiftEvent(
        ts=ts, month="2026-06", uid=777001, uname="u", event_type="SEND_GIFT",
        gift_name="辣条", gift_num=1, is_blind_box=0, blind_box_cost=0,
        actual_value=0, profit_value=0,
        raw_json=json.dumps({"total_coin": 100, "face": "https://x/f.png"},
                            ensure_ascii=False)))
    st.close()

    base_ok, base_why = can_rename(db)
    ok("基线：没有任何连接时文件可改名", base_ok, base_why)

    print("[1] 正常返回后不锁文件")
    calls = [
        ("_api_ranking_blocking",
         lambda: srv._api_ranking_blocking("2026-06-01", "2026-06-30", "all")),
        ("_api_user_gifts_blocking",
         lambda: srv._api_user_gifts_blocking(777001, "2026-06-10", "all")),
        ("_api_user_dates_blocking",
         lambda: srv._api_user_dates_blocking(777001)),
    ]
    for name, fn in calls:
        fn()
        good, why = can_rename(db)
        ok(f"{name} 调用后文件仍可改名（= 能删房间）", good, why)

    print("[2] 查询抛异常后也不锁文件")
    conn = sqlite3.connect(db)
    conn.execute("ALTER TABLE gift_events RENAME TO gift_events_bak")
    conn.commit()
    conn.close()
    try:
        for name, fn in calls:
            try:
                fn()
            except Exception:  # noqa: BLE001
                pass
            good, why = can_rename(db)
            ok(f"{name} 抛异常后文件仍可改名", good, why)
    finally:
        conn = sqlite3.connect(db)
        conn.execute("ALTER TABLE gift_events_bak RENAME TO gift_events")
        conn.commit()
        conn.close()

    print("[3] 连续 50 次调用后不锁文件")
    for _ in range(50):
        srv._api_user_dates_blocking(777001)
    good, why = can_rename(db)
    ok("50 次之后文件仍可改名", good, why)

    print("[5] 不该误报：`_get_db()` 本身不关连接是正常的（工厂函数）")
    c = srv._get_db()
    good_while_open, _ = can_rename(db)
    ok("`_get_db()` 返回的连接在打开期间确实锁着文件（说明判据有效）",
       not good_while_open, good_while_open)
    c.close()
    good_after, why_after = can_rename(db)
    ok("显式 close 之后立刻解锁", good_after, why_after)

    print("[6] 读不到库时必须回 404，不能被 finally 弄成 NameError")
    # 没有根库、也没有任何房间库可退化 → `_get_db()` 抛 FileNotFoundError。
    # 如果 finally 里的 conn 没有先初始化为 None，这一步会变成
    # `UnboundLocalError` 直接冒到 500 —— 也就是「多房间部署里调遗留接口报错」。
    saved_base = srv._ROOMS_BASE_DIR
    empty = tmp / "empty"
    (empty / "data").mkdir(parents=True, exist_ok=True)
    srv._ROOMS_BASE_DIR = str(empty)
    _pm_iso.set_rooms_base_dir(str(empty))
    srv._ROOM_DB_PATH_CACHE.clear()
    try:
        for name, fn in calls:
            try:
                res = fn()
            except Exception as exc:  # noqa: BLE001
                ok(f"{name} 读不到库时不抛异常", False,
                   f"{type(exc).__name__}: {exc}")
                continue
            code = getattr(res, "status_code", None)
            ok(f"{name} 读不到库时回 404", code == 404, f"status={code}")
    finally:
        srv._ROOMS_BASE_DIR = saved_base
        _pm_iso.set_rooms_base_dir(saved_base)
        srv._ROOM_DB_PATH_CACHE.clear()

    shutil.rmtree(tmp, ignore_errors=True)

    print()
    if fails:
        print(f"FAILED {len(fails)} 项: {fails[:6]}")
        return 1
    print("DB CONN LEAK OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
