"""「重新校验」不等于「换了凭证」—— 每个房间每 2 分钟掉一次弹幕连接。

**这条是用户在真实日志里抓到的**（`rooms/1946287911/bot.log`）：

    $ grep -c "credential hot-swapped" rooms/1946287911/bot.log
    222
    # 间隔统计：min=0s  中位=120s  max=6671s
    #   ≈120s 的有 171 个

`_MAX_VALIDATE_AGE = 120.0` 的本意是「即使凭证文件没变，也每 2 分钟确认一次
还在线」。但 `try_pick_up_new_credential()` 在重新校验通过后**照原样把同一份
凭证 return 出去**，而调用方 `_credential_watch_loop` 把「拿到了凭证」理解成
「用户重新登录了」：

    credential = await auth.try_pick_up_new_credential()
    if credential is None: continue
    await self._swap_credential(credential)      # → _restart_danmaku()

`_swap_credential()` 必须重建弹幕连接才有意义（WebSocket 的鉴权在 connect()
里一次性完成），所以**每一次误判都是一次真的断线重连**。断开那几秒里到达的
礼物和弹幕直接丢，日志上还写着「检测到重新登录」——「统计比实际少」最难查的一种。

修法双层：
  `[1]` `try_pick_up_new_credential()` 只在 `_credential_fingerprint` **真的变了**
        时才返回凭证（重新校验仍然更新 `_last_validated`，不打重复接口）。
  `[2]` `_swap_credential()` 自己再判一次：值没变就只更新引用、不重连
        （防御任何别的调用路径）。

用法: ./.venv/Scripts/python.exe scripts/check_credential_swap_spurious.py
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

SCRATCH = Path(os.environ.get("TMPDIR") or ROOT) / "check_swap_spurious"
ACCOUNT = "888888888"

FAILS: list[str] = []


def ok(label: str, cond: bool, extra: str = "") -> None:
    if cond:
        print(f"  ok   {label}")
    else:
        FAILS.append(label)
        print(f"  FAIL {label}" + (f"  [{extra}]" if extra else ""))


class FakeCred:
    """带 get_cookies 的凭证替身（指纹只看 SESSDATA + ac_time_value）。"""
    valid: set = set()

    def __init__(self, sessdata="s0", ac="ac0", register=True):
        self.sessdata = sessdata
        self.ac = ac
        self.bili_jct = "j"
        self.buvid3 = ""
        self.dedeuserid = ACCOUNT
        self.valid_calls = 0
        if register:
            FakeCred.valid.add(sessdata)

    def get_cookies(self):
        return {"SESSDATA": self.sessdata, "bili_jct": self.bili_jct, "buvid3": "",
                "DedeUserID": self.dedeuserid, "ac_time_value": self.ac}

    def has_ac_time_value(self) -> bool:
        return bool(self.ac)

    async def check_valid(self) -> bool:
        self.valid_calls += 1
        return self.sessdata in FakeCred.valid

    async def check_refresh(self) -> bool:
        return False

    async def refresh(self) -> None:
        pass


def fresh(tag: str) -> tuple[Path, str]:
    if SCRATCH.exists():
        shutil.rmtree(SCRATCH, ignore_errors=True)
    root = SCRATCH / tag
    data = root / "rooms" / "1900000009" / "data"
    data.mkdir(parents=True, exist_ok=True)
    (root / "accounts" / ACCOUNT).mkdir(parents=True, exist_ok=True)
    return root, str(data / "bot.db")


def write_cred(root: Path, sessdata: str, ac: str, *, age: float = 9999) -> None:
    p = root / "accounts" / ACCOUNT / "credential.json"
    p.write_text(json.dumps({
        "SESSDATA": sessdata, "bili_jct": "j", "buvid3": "",
        "DedeUserID": ACCOUNT, "ac_time_value": ac,
    }, ensure_ascii=False), encoding="utf-8")
    t = time.time() - age
    os.utime(p, (t, t))


def make_mgr(db_path: str, cred: FakeCred):
    from app.auth import AuthManager
    cfg = SimpleNamespace(
        account_uid=ACCOUNT,
        auth=SimpleNamespace(
            credential_store_path=str(Path(db_path).parent / "credential.json"),
            refresh_interval_seconds=300, wait_for_login=True),
        storage=SimpleNamespace(sqlite_path=db_path),
        room_display_id="1900000009",
    )

    class _Stub(AuthManager):
        def load_credential_sync(self):
            p = (Path(db_path).resolve().parent.parent.parent.parent
                 / "accounts" / ACCOUNT / "credential.json")
            if not p.exists():
                return None
            d = json.loads(p.read_text(encoding="utf-8"))
            return FakeCred(d.get("SESSDATA", ""), d.get("ac_time_value", ""),
                            register=False)

    m = _Stub(cfg)
    m._current_credential = cred
    m._last_signature = m._signature()
    m._last_validated = 0.0
    return m


async def s1_revalidate_no_swap() -> None:
    print("[1] 文件没变，只是过了 120 秒到了重新校验时间 → 不许当成「换了凭证」")
    import app.auth as A
    root, db = fresh("revalidate")
    FakeCred.valid = {"s0"}
    write_cred(root, "s0", "ac0")
    A.Credential = FakeCred

    m = make_mgr(db, FakeCred("s0", "ac0"))
    await asyncio.sleep(0)
    # 伪造「上次校验是 3 分钟前」
    m._last_validated = time.time() - (A._MAX_VALIDATE_AGE + 60)
    ok("签名确实相同（文件没动过）", m._signature() == m._last_signature)
    got = await m.try_pick_up_new_credential()
    ok("**返回 None**（内容没变 → 不该触发重连）", got is None, repr(got))
    ok("但仍然记下了校验时间（不会每轮都打接口）",
       time.time() - m._last_validated < 5, m._last_validated)

    # 再等一次仍然 None（不是「只挡第一次」）
    m._last_validated = time.time() - (A._MAX_VALIDATE_AGE + 60)
    ok("第二次重新校验也是 None", await m.try_pick_up_new_credential() is None)


async def s2_real_change_swaps() -> None:
    print("[2] 凭证真的变了 → 必须交出（否则扫码后不生效）")
    import app.auth as A
    root, db = fresh("real_change")
    FakeCred.valid = {"s0", "s1"}
    write_cred(root, "s0", "ac0")
    A.Credential = FakeCred

    m = make_mgr(db, FakeCred("s0", "ac0"))
    write_cred(root, "s1", "ac1")          # 用户扫码 / 别的房间刷了
    got = await m.try_pick_up_new_credential()
    ok("交出了新凭证", got is not None)
    ok("是新的那一份", getattr(got, "sessdata", "") == "s1",
       getattr(got, "sessdata", "?"))
    ok("只交一次", await m.try_pick_up_new_credential() is None)


async def s3_expired_still_detected() -> None:
    print("[3] 磁盘上的凭证真失效了 → 不许交出去（让刷新循环去报警）")
    import app.auth as A
    root, db = fresh("expired")
    FakeCred.valid = {"good"}          # 只有 good 有效
    write_cred(root, "dead", "ac0")
    A.Credential = FakeCred

    m = make_mgr(db, FakeCred("good", "ac9"))
    m._last_signature = None
    got = await m.try_pick_up_new_credential()
    ok("返回 None（磁盘那份无效）", got is None, repr(got))


async def s4_swap_credential_guard() -> None:
    print("[4] _swap_credential 自己的第二层防御：值没变就不重连")
    import app.bot as B
    import app.auth as A

    root, db = fresh("swap_guard")
    FakeCred.valid = {"s0"}
    A.Credential = FakeCred

    robot = B.LiveRobot.__new__(B.LiveRobot)
    restarts = {"n": 0}

    async def fake_restart():
        restarts["n"] += 1

    robot._restart_danmaku = fake_restart
    robot._danmaku = object()          # 假装已连接
    robot._danmaku_task = object()
    robot.live_room = SimpleNamespace()
    robot.logger = __import__("logging").getLogger("t")
    robot.auth = None
    robot.credential = FakeCred("s0", "ac0")

    ok("起始指纹相同",
       A._credential_fingerprint(robot.credential)
       == A._credential_fingerprint(FakeCred("s0", "ac0")))

    await robot._swap_credential(FakeCred("s0", "ac0"))
    ok("**同一份凭证 → 不重连**", restarts["n"] == 0, str(restarts))

    await robot._swap_credential(FakeCred("s7", "ac7"))
    ok("真换了 → 重连一次", restarts["n"] == 1, str(restarts))

    # 只有 bili_jct 变了（sessdata/ac_time 相同）→ 不该重连
    c = FakeCred("s7", "ac7")
    c.bili_jct = "different"
    await robot._swap_credential(c)
    ok("只有 bili_jct 不同 → 不重连（指纹只看会话主体）",
       restarts["n"] == 1, str(restarts))


async def s5_structural() -> None:
    import app.auth as A
    src_auth = (ROOT / "app/auth.py").read_text(encoding="utf-8")
    src_bot = (ROOT / "app/bot.py").read_text(encoding="utf-8")

    print("[5] 结构：两处防御都在，真·重新登录的路径不许被堵")
    fn = src_auth.split("async def try_pick_up_new_credential")[1].split("\n    def ")[0]
    ok("try_pick_up 里比较了指纹",
       "_credential_fingerprint(credential) == _credential_fingerprint" in fn)
    ok("返回 None 在「记下校验时间」之后（不是提前 return，白打接口）",
       fn.index("self._last_validated = time.time()") < fn.index("return None", fn.index("_credential_fingerprint")))
    ok("_swap_credential 有 same 判定", "same = (" in src_bot)
    ok("same 时提前 return（不走到 _restart_danmaku）",
       re.search(r"if same:.*?return", src_bot, re.S) is not None)
    ok("bot.py 导入了 _credential_fingerprint 且 auth 不反向依赖 bot",
       "from .auth import _credential_fingerprint" in src_bot
       and "from .bot" not in src_auth and "import bot" not in src_auth)
    ok("_MAX_VALIDATE_AGE 仍存在（重新校验本身还要保留）",
       isinstance(A._MAX_VALIDATE_AGE, float))


async def s6_log_evidence() -> None:
    """把真实日志里的统计做成交付证据（有日志就量化，没有就说明跳过了）。"""
    print("[6] 真实日志：hot-swapped 的间隔是不是 120 秒")
    log = ROOT / "rooms" / "1946287911" / "bot.log"
    if not log.exists():
        print("  .. 没有真实日志（跳过）")
        ok("（跳过时不算失败）", True)
        return
    txt = log.read_text(encoding="utf-8", errors="replace")
    stamps = []
    for m in re.finditer(
            r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ \[INFO\] bili-live-robot: credential hot-swapped",
            txt):
        stamps.append(time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")))
    stamps.sort()
    if len(stamps) < 3:
        print(f"  .. hot-swapped 只有 {len(stamps)} 次（样本太少，跳过）")
        return
    deltas = sorted(b - a for a, b in zip(stamps, stamps[1:]))
    median = deltas[len(deltas) // 2]
    print(f"     实测：{len(stamps)} 次 hot-swapped，间隔中位数 {median:.0f}s")
    # 修复前的特征就是这个：中位间隔压着 _MAX_VALIDATE_AGE
    ok("日志里的 120 秒周期确实存在（这条 bug 有现场证据）",
       100 <= median <= 140, f"median={median:.0f}s")
    ok("样本量足够说明是系统性问题（≥10 次）", len(stamps) >= 10, str(len(stamps)))


def main() -> int:
    for fn in (s1_revalidate_no_swap, s2_real_change_swaps, s3_expired_still_detected,
               s4_swap_credential_guard, s5_structural, s6_log_evidence):
        asyncio.run(fn())
    print()
    if FAILS:
        print(f"FAIL {len(FAILS)} 项：")
        for f in FAILS:
            print("  -", f)
        return 1
    print("NO SPURIOUS CREDENTIAL SWAP OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
