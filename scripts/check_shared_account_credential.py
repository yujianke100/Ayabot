"""共用同一个 B站 账号的多个房间，不许互相把凭证刷坏。

**真实部署里就有这种情况**：`rooms/1732021585` 和 `rooms/1946287911` 的
`account_uid` 都是 `3706957229722452`。

B站 的 cookie 刷新是**轮换**语义（`refresh()` 换掉 sessdata，旧的立刻作废）。
每个房间有自己独立的 `AuthManager` + `_refresh_loop`，所以：

  - 两个房间在同一轮都判 `need_refresh=True` → 都拿**同一个**旧 sessdata 去刷，
    后刷的那个是拿已作废的票在刷；
  - 更常见的是「延迟一拍」：A 房间刷成功后磁盘上是新的，B 房间内存里还是旧的，
    下一轮 `check_valid()` 拿旧 sessdata 问 B站 → `isLogin=false` →
    `mark_needs_login()`。**磁盘上的凭证明明是好的，界面却说「已失效，请重新扫码」**，
    用户扫完能用一阵，下次轮换再坏。

本轮加的防御（`app/auth.py`）：
  `[1]` 每一轮先看磁盘：变了就先采用（`_adopt_disk_credential`）
  `[2]` **判定失效之前**强制回查磁盘并校验：磁盘上那份有效就不报警
  `[3]` 文件 mtime 在 `_REFRESH_GRACE_SECONDS` 内被改过 → 本轮让出去不刷
  `[4]` 刷新成功后 `mark_validated()` 同步签名，下一轮不重复读
  `[5]` 采用的凭证交给机器人去 `_swap_credential()`，但**值没变时不登记**

用法: ./.venv/Scripts/python.exe scripts/check_shared_account_credential.py
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

SCRATCH = Path(os.environ.get("TMPDIR") or ROOT) / "check_shared_account"
ROOM_A, ROOM_B = "1900000001", "1900000002"
ACCOUNT = "777777777"

FAILS: list[str] = []


def ok(label: str, cond: bool, extra: str = "") -> None:
    if cond:
        print(f"  ok   {label}")
    else:
        FAILS.append(label)
        print(f"  FAIL {label}" + (f"  [{extra}]" if extra else ""))


# ── 夹具 ────────────────────────────────────────────────────────

def fresh(tag: str) -> tuple[Path, str]:
    if SCRATCH.exists():
        shutil.rmtree(SCRATCH, ignore_errors=True)
    root = SCRATCH / tag
    room_data = root / "rooms" / ROOM_A / "data"
    room_data.mkdir(parents=True, exist_ok=True)
    (root / "accounts" / ACCOUNT).mkdir(parents=True, exist_ok=True)
    return root, str(room_data / "bot.db")


def write_disk(root: Path, sessdata: str, ac: str, *, age: float | None = None) -> Path:
    """写一份凭证到磁盘。`age` 给定秒数时把 mtime 往前拨（模拟「很久以前写的」）。

    必须能拨 mtime：`_refreshed_by_other_process()` 会把「刚被改过的文件」当成
    「另一个房间刚刷过」而让路 —— 夹具刚写完文件时 mtime 就是现在，
    不拨的话任何「应该刷新」的场景都会被让路逻辑挡掉。
    """
    p = root / "accounts" / ACCOUNT / "credential.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        "SESSDATA": sessdata, "bili_jct": "j", "buvid3": "",
        "DedeUserID": ACCOUNT, "ac_time_value": ac,
    }, ensure_ascii=False), encoding="utf-8")
    if age is not None:
        t = time.time() - age
        os.utime(p, (t, t))
    return p


class FakeCred:
    """模拟轮换：refresh() 换新 sessdata，并**当场作废旧的**（B站 行为）。"""
    gen = 0
    valid: set = set()
    refresh_log: list = []

    def __init__(self, sessdata="s0", ac="", owner="", register=True):
        self.sessdata, self.ac, self.owner = sessdata, ac, owner
        self.dedeuserid = ACCOUNT
        if register:
            FakeCred.valid.add(sessdata)

    def get_cookies(self):
        return {"SESSDATA": self.sessdata, "bili_jct": "j", "buvid3": "",
                "DedeUserID": self.dedeuserid, "ac_time_value": self.ac}

    def has_ac_time_value(self) -> bool:
        return bool(self.ac)

    async def check_valid(self) -> bool:
        return self.sessdata in FakeCred.valid

    async def check_refresh(self) -> bool:
        return self.ac != f"ac{FakeCred.gen}"

    async def refresh(self) -> None:
        FakeCred.refresh_log.append(self.owner)
        FakeCred.gen += 1
        old = self.sessdata
        self.sessdata = f"s{FakeCred.gen}"
        self.ac = f"ac{FakeCred.gen}"
        FakeCred.valid.add(self.sessdata)
        FakeCred.valid.discard(old)          # 轮换：旧的立刻作废


def make_mgr(db_path: str, cred: FakeCred):
    """造一个 AuthManager：只把「从磁盘读凭证」换成 FakeCred，其余全用真代码。"""
    from app.auth import AuthManager
    cfg = SimpleNamespace(
        account_uid=ACCOUNT,
        auth=SimpleNamespace(
            credential_store_path=str(Path(db_path).parent / "credential.json"),
            refresh_interval_seconds=300, wait_for_login=True),
        storage=SimpleNamespace(sqlite_path=db_path),
        room_display_id=ROOM_A,
    )

    class _StubAuth(AuthManager):
        def load_credential_sync(self):
            # <root>/rooms/<id>/data/bot.db → 上溯四级到 <root>
            p = (Path(db_path).resolve().parent.parent.parent.parent
                 / "accounts" / ACCOUNT / "credential.json")
            if not p.exists():
                return None
            data = json.loads(p.read_text(encoding="utf-8"))
            return FakeCred(data.get("SESSDATA", ""),
                            data.get("ac_time_value", ""),
                            owner="disk", register=False)

    m = _StubAuth(cfg)
    m._current_credential = cred
    m._last_signature = m._signature()
    m._last_validated = 0.0
    return m


async def run_loops(mgrs, ticks: int = 3) -> None:
    """把刷新循环跑 ticks 轮（假 sleep，不真的等 5 分钟）。"""
    import app.auth as A
    real_sleep = A.asyncio.sleep
    counter = {"n": 0}

    async def fake_sleep(_t):
        counter["n"] += 1
        if counter["n"] > ticks:
            raise asyncio.CancelledError
        await real_sleep(0)

    A.asyncio.sleep = fake_sleep
    try:
        await asyncio.gather(*[m._refresh_loop(m._current_credential) for m in mgrs],
                             return_exceptions=True)
    finally:
        A.asyncio.sleep = real_sleep


# ── 场景 ────────────────────────────────────────────────────────

async def s1_same_tick() -> None:
    print("[1] 同一轮：两个房间都判需要刷新 → 只有一个真的去刷")
    import app.auth as A
    root, db = fresh("same_tick")
    # 磁盘上是一份「很久以前写的、有待刷新的」凭证（mtime 拨老，否则会被让路逻辑挡掉）
    write_disk(root, "s0", "ac0", age=A._REFRESH_GRACE_SECONDS * 4)
    FakeCred.gen, FakeCred.valid, FakeCred.refresh_log = 1, {"s0"}, []
    A.Credential = FakeCred

    a = make_mgr(db, FakeCred(sessdata="s0", ac="ac0", owner="A"))
    b = make_mgr(db, FakeCred(sessdata="s0", ac="ac0", owner="B"))
    await run_loops([a, b], ticks=3)
    ok("refresh() 只被调用一次", len(FakeCred.refresh_log) == 1,
       str(FakeCred.refresh_log))
    ok("两个房间最终都是 ok（没人误报登录失效）",
       a.status == "ok" and b.status == "ok", f"{a.status}/{b.status}")
    on_disk = json.loads((root / "accounts" / ACCOUNT / "credential.json").read_text())
    ok("磁盘上是最新一代 sessdata", on_disk["SESSDATA"] == f"s{FakeCred.gen}",
       on_disk["SESSDATA"])


async def s2_stale_memory() -> None:
    print("[2] 延迟一拍：B 房间内存里是旧 sessdata，磁盘上已经是新的")
    import app.auth as A
    root, db = fresh("stale_memory")
    FakeCred.gen, FakeCred.valid, FakeCred.refresh_log = 2, {"s2"}, []
    A.Credential = FakeCred
    write_disk(root, "s2", "ac2", age=A._REFRESH_GRACE_SECONDS * 4)

    b = make_mgr(db, FakeCred(sessdata="s1", ac="ac1", owner="B", register=False))
    ok("B 房间手里那份确实已失效", "s1" not in FakeCred.valid)
    await run_loops([b], ticks=2)
    ok("**B 房间不许报警「凭证已失效」**", b.status == "ok", b.status)
    ok("B 房间采用了磁盘上的新凭证",
       getattr(b._current_credential, "sessdata", "") == "s2",
       getattr(b._current_credential, "sessdata", "?"))
    ok("B 房间没有去刷新（不该拿作废的票再刷）", FakeCred.refresh_log == [],
       str(FakeCred.refresh_log))


async def s3_really_invalid() -> None:
    print("[3] 磁盘上那份也真的失效 → 仍然必须报警")
    import app.auth as A
    root, db = fresh("really_invalid")
    FakeCred.gen, FakeCred.valid, FakeCred.refresh_log = 3, {"s3"}, []
    A.Credential = FakeCred
    write_disk(root, "dead", "ac0", age=A._REFRESH_GRACE_SECONDS * 4)

    a = make_mgr(db, FakeCred(sessdata="s1", ac="ac1", owner="A", register=False))
    await run_loops([a], ticks=2)
    ok("仍然报 needs_login（不能因为「磁盘有文件」就放行）",
       a.status == "needs_login", a.status)
    ok("报警原因点名了凭证失效", "失效" in (a._reason or ""), a._reason)


async def s4_grace() -> None:
    print("[4] 跨进程让路：文件刚被改过 → 本轮不刷")
    import app.auth as A
    root, db = fresh("grace")
    FakeCred.gen, FakeCred.valid, FakeCred.refresh_log = 1, {"s1"}, []
    A.Credential = FakeCred
    write_disk(root, "s1", "ac1")            # mtime = 现在

    a = make_mgr(db, FakeCred(owner="A"))
    ok("文件刚写过 → 判定为「别人刚刷过」",
       a._refreshed_by_other_process() is True)
    ok("grace 是正数常量", A._REFRESH_GRACE_SECONDS > 0)
    old = time.time() - (A._REFRESH_GRACE_SECONDS * 4)
    for p in a._credential_candidate_paths():
        if p.exists():
            os.utime(p, (old, old))
    ok("文件很久没动 → 不再让路", a._refreshed_by_other_process() is False)


async def s5_swap_handoff() -> None:
    print("[5] 采用的凭证要交给机器人，但值没变时不许惊动它")
    import app.auth as A
    root, db = fresh("swap")
    FakeCred.gen, FakeCred.valid, FakeCred.refresh_log = 4, {"s4"}, []
    A.Credential = FakeCred
    write_disk(root, "s4", "ac4")

    m = make_mgr(db, FakeCred(sessdata="s4", ac="ac4", owner="A"))
    # 模拟**第一轮**：`_last_signature` 初始是 None，所以第一轮必然走进 adopt。
    # 这一轮的意义是「值其实没变，只是签名从 None 变成真值」。
    m._last_signature = None
    got = await m._adopt_disk_credential(validate=False)
    ok("adoption 返回了凭证", got is not None)
    ok("**值没变 → 不登记 _adopted_for_swap**（否则启动后白重连一次）",
       m._adopted_for_swap is None)

    write_disk(root, "s5", "ac5", age=A._REFRESH_GRACE_SECONDS * 4)
    got2 = await m._adopt_disk_credential(validate=False)
    ok("值变了 → 返回新凭证", got2 is not None)
    ok("登记了待交换的凭证", m._adopted_for_swap is not None)
    first = await m.try_pick_up_new_credential()
    ok("机器人能拿到它", first is not None)
    second = await m.try_pick_up_new_credential()
    ok("只交出去一次", second is None)


async def s7_stale_but_valid() -> None:
    print("[7] 内存里那份**还有效**但磁盘上更新 → 循环开头就要采用（不该傻刷一次）")
    import app.auth as A
    root, db = fresh("stale_but_valid")
    # 内存里 s1/ac1 仍然有效，磁盘上是更新的 s2/ac2
    FakeCred.gen, FakeCred.valid, FakeCred.refresh_log = 2, {"s1", "s2"}, []
    A.Credential = FakeCred
    write_disk(root, "s2", "ac2", age=A._REFRESH_GRACE_SECONDS * 4)

    m = make_mgr(db, FakeCred(sessdata="s1", ac="ac1", owner="A"))
    # 模拟「我们上次看到的文件还是旧的」：真实场景里另一个房间写完文件后
    # 本进程的 `_last_signature` 就与磁盘不一致了。
    m._last_signature = None
    ok("内存里那份确实还有效", "s1" in FakeCred.valid)
    await run_loops([m], ticks=2)
    ok("采用了磁盘上更新的那份",
       getattr(m._current_credential, "sessdata", "") == "s2",
       getattr(m._current_credential, "sessdata", "?"))
    ok("**没有白刷一次**（磁盘已经是新的了）", FakeCred.refresh_log == [],
       str(FakeCred.refresh_log))


async def s8_grace_blocks_refresh() -> None:
    print("[8] 文件刚被别的进程改过 → 本轮不刷（这条只能靠 mtime 让路挡住）")
    import app.auth as A
    root, db = fresh("grace_blocks")
    # 内存和磁盘是**同一代**（所以 adopt 拿不到变化），但 ac 落后一代 → 该刷新了。
    # 差别在于文件的 mtime 是「刚刚」→ 说明另一个进程刚写过 → 必须让路。
    FakeCred.gen, FakeCred.valid, FakeCred.refresh_log = 2, {"s1"}, []
    A.Credential = FakeCred
    write_disk(root, "s1", "ac1", age=0)          # mtime = 现在

    m = make_mgr(db, FakeCred(sessdata="s1", ac="ac1", owner="A"))
    ok("文件刚写过 → 让路判定成立", m._refreshed_by_other_process() is True)
    await run_loops([m], ticks=2)
    ok("**这一轮没有调用 refresh()**", FakeCred.refresh_log == [],
       str(FakeCred.refresh_log))
    ok("也没有误报登录失效", m.status == "ok", m.status)

    # 把 mtime 拨老 → 同一份状态就该真的刷了（证明上一条不是因为别的原因通过）
    for p in m._credential_candidate_paths():
        if p.exists():
            t = time.time() - (A._REFRESH_GRACE_SECONDS * 4)
            os.utime(p, (t, t))
    ok("拨老之后不再让路", m._refreshed_by_other_process() is False)
    m2 = make_mgr(db, FakeCred(sessdata="s1", ac="ac1", owner="A2", register=True))
    await run_loops([m2], ticks=2)
    ok("同一份状态、文件很旧 → 真的刷新了（反向对照）",
       FakeCred.refresh_log == ["A2"], str(FakeCred.refresh_log))


async def s6_structural() -> None:
    import app.auth as A
    src = (ROOT / "app/auth.py").read_text(encoding="utf-8")

    print("[6] 结构：四处防御都在，旧的「一判失效就报警」不许回来")
    ok("_adopt_disk_credential 存在", "def _adopt_disk_credential" in src)
    ok("_refreshed_by_other_process 存在", "def _refreshed_by_other_process" in src)
    ok("_credential_fingerprint 存在", "def _credential_fingerprint" in src)
    loop = src.split("async def _refresh_loop")[1].split("\n    def ")[0]
    ok("循环里先看磁盘（adopt 在 check_valid 之前）",
       loop.index("_adopt_disk_credential") < loop.index("check_valid"))
    ok("判定失效前有 force 回查", "force=True, validate=True" in loop)
    ok("刷新前有让路检查", "_refreshed_by_other_process()" in loop)
    ok("刷新成功后 mark_validated()",
       "mark_validated()" in loop.split("await cred.refresh")[1][:400])
    ok("_adopted_for_swap 在 __init__ 里初始化",
       "self._adopted_for_swap: Optional[Credential] = None" in src)
    ok("try_pick_up_new_credential 优先交出待交换凭证",
       "_adopted_for_swap is not None"
       in src.split("async def try_pick_up_new_credential")[1].split("\n    def ")[0])
    ok("重新校验通过但值没变时不许返回（每 2 分钟断线的根因）",
       "_credential_fingerprint(credential) == _credential_fingerprint"
       in src.split("async def try_pick_up_new_credential")[1].split("\n    def ")[0])
    ok("grace 是模块级 float", isinstance(A._REFRESH_GRACE_SECONDS, float))
    fp = src.split("def _credential_fingerprint")[1][:600]
    ok("指纹只看 sessdata + ac_time_value",
       "SESSDATA" in fp and "ac_time_value" in fp)


def main() -> int:
    for fn in (s1_same_tick, s2_stale_memory, s3_really_invalid, s4_grace,
               s5_swap_handoff, s7_stale_but_valid, s8_grace_blocks_refresh,
               s6_structural):
        asyncio.run(fn())
    print()
    if FAILS:
        print(f"FAIL {len(FAILS)} 项：")
        for f in FAILS:
            print("  -", f)
        return 1
    print("SHARED ACCOUNT OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
