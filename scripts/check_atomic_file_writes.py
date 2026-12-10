"""状态文件「原子写」在**同一进程多线程**下是否还原子。

这一轮扫的是 `atomic_write_text` 本身。原来表现是好的 —— 单线程、跨进程都没问题 ——
但在**同一进程内两个线程**写同一个文件时，临时文件名只带 PID：

    临时名 = f".{name}.tmp{os.getpid()}"

于是两个线程撞同一个临时文件：
    A 写 tmp（内容 A）→ B 写 tmp（覆盖成 B）→ A os.replace 把 **B 的内容**搬成正式文件
    → A 的那次保存静默丢弃；B 再 replace 时 tmp 已被 A 移走 → `FileNotFoundError`

实测（本脚本断言的就是这个）：8 线程并发写 `users.json`，直接抛
    `FileNotFoundError: [WinError 2] ... '.users.json.tmp28676' -> 'users.json'`

这不是假想场景：冻结 exe 里托盘看门狗线程和 uvicorn 事件循环线程是两个线程，
都会写 `users.json` / `room_states.json` / `desired_states.json`。

第二个问题是「读 → 改 → 写」本身。所有调用方都是
`users = _load_users(); 改一两个键; _save_users(users)`。两次这样的操作并发时，
后写的那次把先写的那次**整份覆盖** —— 用户看到「刚建的账号没了」/「改密码没生效」。
实测 8 线程各加一个用户，最后只剩 1 个。修法：`_load_users()` 返回带快照的 dict，
`_save_users()` 拿「快照 / 我想写 / 磁盘最新」做三方合并。

本脚本断言：
  [1] atomic_write_text：40 次并发写同一路径 → 0 异常、落地是合法 JSON、无残留 tmp
  [2] atomic_write_text：临时名必须「每进程 + 每线程 + 每次调用」三段唯一（源码级，有牙齿）
  [3] users.json：8 线程各加一个用户 → 8 个都在（丢更新则 < 8）
  [4] users.json：并发删 4 个 + 改 4 个 → 只剩改的那 4 个且都是 admin
  [5] users.json：不带快照的整份写入仍然能覆盖（合并逻辑不许把「清空」变成空操作）
  [6] users.json：磁盘读不出来时**不合并**（不能把调用方手里的账号当成「已删除」）
  [7] 结构：`_save_users` 必须持锁、必须有 `_merge_users`

    ./.venv/Scripts/python.exe scripts/check_atomic_file_writes.py
"""
from __future__ import annotations

import concurrent.futures
import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import app.process_manager as _pm_iso  # noqa: E402


def main() -> int:
    from app.config import atomic_write_text
    from app.web import server as srv

    fails: list[str] = []

    def ok(label: str, cond: bool, extra="") -> None:
        print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
        if not cond:
            fails.append(label)

    tmp = Path(tempfile.mkdtemp(prefix="afw_"))
    srv._ROOMS_BASE_DIR = str(tmp)
    _pm_iso.set_rooms_base_dir(str(tmp))
    (tmp / "data").mkdir(parents=True, exist_ok=True)
    (tmp / "config.yaml").write_text(
        (ROOT / "config.example.yaml").read_text(encoding="utf-8"), encoding="utf-8")

    # ── [1] atomic_write_text 并发写同一路径 ──────────────────────────
    print("[1] atomic_write_text：40 次并发写同一个文件")
    target = tmp / "data" / "probe.json"
    errs: list[str] = []

    def _w(i: int) -> None:
        try:
            atomic_write_text(target, json.dumps({"i": i, "pad": "x" * 200}))
        except Exception as exc:  # noqa: BLE001
            errs.append(f"{type(exc).__name__}: {exc}")

    with concurrent.futures.ThreadPoolExecutor(16) as ex:
        list(ex.map(_w, range(40)))
    ok("40 次并发写：一次都不抛", not errs, errs[:2] or "0 个异常")
    landed = {}
    try:
        landed = json.loads(target.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        ok("落地内容是合法 JSON", False, f"{type(exc).__name__}: {exc}")
    else:
        ok("落地内容是合法 JSON", isinstance(landed, dict) and "i" in landed, landed.get("i"))
    leftover = sorted(p.name for p in target.parent.glob(".*tmp*"))
    ok("没有残留临时文件", not leftover, leftover[:3])

    # ── [2] 临时名三段唯一（源码级，不许退回只带 pid） ────────────────
    print("[2] 临时文件名必须 pid + 线程 + 序号 三段唯一")
    cfg_src = (ROOT / "app" / "config.py").read_text(encoding="utf-8")
    ok("临时名里有 getpid", "getpid()" in cfg_src)
    ok("临时名里有 get_ident（线程）", "get_ident()" in cfg_src)
    ok("临时名里有自增序号 _TMP_SEQ", "next(_TMP_SEQ)" in cfg_src)
    ok("按目标路径加了写锁", "_atomic_write_lock" in cfg_src)
    ok("锁用固定池（字典 + clear() 会让两个线程各拿一把新锁）",
       "_ATOMIC_WRITE_LOCK_POOL" in cfg_src
       and "_ATOMIC_WRITE_LOCKS.clear()" not in cfg_src)

    # 同一个文件的两种写法（相对/绝对、大小写、分隔符）必须拿到同一把锁，
    # 否则「串行化」只是对同一种写法生效。
    from app.config import _atomic_write_lock  # noqa: PLC0415

    ok("路径大小写不同也共用一把锁",
       _atomic_write_lock(tmp / "data" / "users.json")
       is _atomic_write_lock(tmp / "data" / "USERS.JSON"))

    # ── [3] 并发读-改-写：8 个用户一个都不能丢 ────────────────────────
    print("[3] users.json：8 线程各加一个用户")
    srv._save_users({})

    def _add(name: str) -> None:
        try:
            users = srv._load_users()
            users[name] = {"password_hash": srv._hash_password("pw"),
                           "role": "user", "allowed_rooms": []}
            srv._save_users(users)
        except Exception as exc:  # noqa: BLE001
            errs.append(f"{name}: {type(exc).__name__}: {exc}")

    errs.clear()
    names = [f"u{i}" for i in range(8)]
    with concurrent.futures.ThreadPoolExecutor(8) as ex:
        list(ex.map(_add, names))
    after = srv._load_users()
    ok("8 个用户全部落地（丢更新则 < 8）", len(after) == 8,
       f"{len(after)} 个: {sorted(after)}")
    ok("并发期间没有异常", not errs, errs[:2] or "0 个")

    # ── [4] 并发删 + 改 ──────────────────────────────────────────────
    print("[4] users.json：并发删 u0..u3、把 u4..u7 改成 admin")
    srv._save_users({n: {"password_hash": srv._hash_password("pw"),
                         "role": "user", "allowed_rooms": []} for n in names})
    errs.clear()

    def _mut(i: int, op: str) -> None:
        try:
            users = srv._load_users()
            if op == "del":
                users.pop(f"u{i}", None)
            else:
                users[f"u{i}"]["role"] = "admin"
            srv._save_users(users)
        except Exception as exc:  # noqa: BLE001
            errs.append(f"{op}{i}: {type(exc).__name__}: {exc}")

    jobs = [(i, "del") for i in range(4)] + [(i, "upd") for i in range(4, 8)]
    with concurrent.futures.ThreadPoolExecutor(8) as ex:
        list(ex.map(lambda a: _mut(*a), jobs))
    final = srv._load_users()
    ok("删掉的 4 个真的没了", sorted(final) == ["u4", "u5", "u6", "u7"], sorted(final))
    ok("改的 4 个都成了 admin", all(v.get("role") == "admin" for v in final.values()),
       {k: v.get("role") for k, v in final.items()})

    # ── [5] 不带快照的整份写入仍然覆盖 ───────────────────────────────
    print("[5] 不带快照的整份写入：合并逻辑不许把「清空」变成空操作")
    srv._save_users({})
    ok("清空之后真的一无所有", len(srv._load_users()) == 0, len(srv._load_users()))
    srv._save_users({"only": {"password_hash": srv._hash_password("pw"),
                              "role": "admin", "allowed_rooms": []}})
    one = srv._load_users()
    ok("整份覆盖只剩指定的一个", sorted(one) == ["only"], sorted(one))

    # ── [6] 磁盘读不出来时不合并 ─────────────────────────────────────
    print("[6] 磁盘上的 users.json 读不出来时不许把调用方手里的账号当「已删除」")
    # 模拟「读到快照之后，磁盘被清空/写坏」：先拿到快照，再把文件弄坏，最后保存。
    users_file = tmp / "data" / "users.json"
    keep = {n: {"password_hash": srv._hash_password("pw"), "role": "user",
                "allowed_rooms": []} for n in ("a", "b", "c")}
    srv._save_users(keep)
    snap = srv._load_users()          # 拿到带快照的那份
    snap.pop("a", None)               # 用户 A 想删掉 a
    users_file.write_text("{ 这不是 JSON", encoding="utf-8")
    srv._save_users(snap)
    after_bad = srv._load_users()
    ok("坏文件之后 a 被删、b 和 c 还在", sorted(after_bad) == ["b", "c"],
       sorted(after_bad))

    # ── [7] 结构断言 ────────────────────────────────────────────────
    print("[7] 结构：_save_users 必须持锁、必须有 _merge_users")
    srv_src = (ROOT / "app" / "web" / "server.py").read_text(encoding="utf-8")
    ok("有 _USERS_LOCK", "_USERS_LOCK = threading.RLock()" in srv_src)
    ok("有 _merge_users", "def _merge_users(" in srv_src)
    ok("_save_users 里真的有 with _USERS_LOCK", "with _USERS_LOCK:" in srv_src)
    ok("_load_users 返回带快照的对象", "_with_snapshot(" in srv_src)

    # ── 收尾：临时目录清掉，且不许碰真实房间目录 ──────────────────────
    ok("临时目录隔离生效",
       Path(str(srv._base())).resolve() == tmp.resolve(), srv._base())
    shutil.rmtree(tmp, ignore_errors=True)

    print()
    if fails:
        print(f"FAILED {len(fails)} 项: {fails[:6]}")
        return 1
    print("ATOMIC FILE WRITES OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
