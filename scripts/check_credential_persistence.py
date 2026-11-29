"""凭证持久化与刷新循环的路径一致性。

用户反馈原话：「打开的时候如果遇到登录凭证失效，会有报错，而不是引导用户
重新登录恢复凭证」。这一轮查到的是**自伤**型失效：

  `_load_stored_credential()` 优先读 `accounts/<uid>/credential.json`，
  其次才 `auth.credential_store_path`（`rooms/<id>/data/credential.json`）。
  而 `AuthManager._save_credential()` 只写了**后者**。

B站 的 cookie 刷新是轮换的（`Credential.refresh()` 会改写 sessdata /
bili_jct / ac_time_value，旧 refresh_token 立即作废）。于是刷新一次之后：

  rooms/<id>/data/credential.json  = 新凭证（有效）
  accounts/<uid>/credential.json   = 旧凭证（已作废）

下一次启动读到的是**优先的那个旧文件** → `check_valid` = False →
「B站登录凭证已失效，请重新扫码」。磁盘上明明有一份刚刷新好的。

第二个问题在刷新循环：`_refresh_loop(credential)` 闭包捕获启动时的对象。
运行中用户重新扫码后 `LiveRobot._swap_credential()` 只换了 robot 的引用，
刷新循环还在校验那个已经失效的旧对象 → 每隔 interval 把 needs_login
重新写回磁盘（红条修好又冒出来），新凭证的 ac_time_value 永远不被刷新。

用法: ./.venv/Scripts/python.exe scripts/check_credential_persistence.py
"""
from __future__ import annotations

import asyncio
import json
import shutil
import sys
import types
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SCRATCH = Path("C:/Users/shinshi/AppData/Local/hermes/cache/scratch/cred_persist")

FAILS: list[str] = []
N = {"ok": 0}


def ok(name: str, cond: bool, extra=None) -> None:
    if cond:
        N["ok"] += 1
        print(f"  OK   {name}")
    else:
        FAILS.append(name)
        print(f"  FAIL {name}" + ("" if extra is None else f" -> {extra!r}"))


class StubCred:
    """只带 AuthManager 用到的几个属性的凭证替身。"""

    def __init__(self, sessdata: str, uid: str = "1001", ac: str = "ac-1",
                 valid: bool = True) -> None:
        self.sessdata = sessdata
        self.bili_jct = "jct-" + sessdata
        self.buvid3 = "buv-" + sessdata
        self.dedeuserid = uid
        self.ac_time_value = ac
        self._valid = valid
        self.valid_calls = 0
        self.refresh_calls = 0
        self.need_refresh = False

    def get_cookies(self) -> dict:
        return {"SESSDATA": self.sessdata, "bili_jct": self.bili_jct,
                "buvid3": self.buvid3, "DedeUserID": self.dedeuserid,
                "ac_time_value": self.ac_time_value}

    def has_ac_time_value(self) -> bool:
        return bool(self.ac_time_value)

    async def check_valid(self) -> bool:
        self.valid_calls += 1
        return self._valid

    async def check_refresh(self) -> bool:
        return self.need_refresh

    async def refresh(self) -> None:
        self.refresh_calls += 1
        self.sessdata = self.sessdata + "-refreshed"
        self.ac_time_value = self.ac_time_value + "-refreshed"
        # 真实行为：刷新完 ac_time_value 已经是最新的，check_refresh 不会再要求刷新
        self.need_refresh = False


def make_auth(store_path: Path, account_uid: str = "1001", interval: int = 300):
    from app.auth import AuthManager
    cfg = SimpleNamespace(
        account_uid=account_uid,
        auth=SimpleNamespace(credential_store_path=str(store_path),
                             refresh_interval_seconds=interval,
                             wait_for_login=True),
        storage=SimpleNamespace(sqlite_path=str(store_path.parent / "bot.db")),
        room_display_id="1946287911",
    )
    return AuthManager(cfg)


def fresh_tree(tag: str) -> tuple[Path, Path, Path]:
    """造一个 <root>/rooms/<id>/data + <root>/accounts/<uid> 的隔离部署。"""
    root = SCRATCH / tag
    if root.exists():
        shutil.rmtree(root)
    room_data = root / "rooms" / "1946287911" / "data"
    acc = root / "accounts" / "1001"
    room_data.mkdir(parents=True, exist_ok=True)
    acc.mkdir(parents=True, exist_ok=True)
    return root, room_data / "credential.json", acc / "credential.json"


def main() -> int:
    from app.auth import AuthManager

    # ── [1] 读 / 写 / 签名三处必须共用同一个路径构造器 ──────────
    print("[1] 读写路径一致（结构）")
    SRC = (ROOT / "app" / "auth.py").read_text(encoding="utf-8")
    ok("_save_credential 不再单路径写",
       "for path in self._credential_write_paths(credential):" in SRC)
    ok("_load_stored_credential 走共用构造器",
       "accounts_path = self._accounts_credential_path(" in SRC)
    ok("_credential_candidate_paths 走共用构造器",
       "_accounts_credential_path(str(self.config.account_uid" in SRC)
    ok("配置里的 uid 会先过白名单正则",
       "_ACCOUNT_UID_RE.match(str(uid or \"\"))" in SRC)
    # 旧写法：把路径拼在写函数里（单点写死）
    ok("写函数里没有硬编码的 credential_store_path 单写",
       "path = Path(self.config.auth.credential_store_path)\n        path.parent.mkdir" not in SRC)

    # ── [2] 刷新后两个文件都必须是最新的 ───────────────────────
    print("[2] _save_credential 把每一级读路径都写上")
    root, legacy, acc_file = fresh_tree("rw")
    legacy.write_text(json.dumps({"SESSDATA": "OLD-ROOM", "bili_jct": "x"}),
                      encoding="utf-8")
    acc_file.write_text(json.dumps({"SESSDATA": "OLD-ACCOUNTS", "bili_jct": "x"}),
                        encoding="utf-8")
    auth = make_auth(legacy)
    paths = auth._credential_write_paths(StubCred("NEW"))
    ok("写路径包含 accounts/ 与 legacy 两处", len(paths) == 2, [str(p) for p in paths])

    auth._save_credential(StubCred("NEW"))
    a = json.loads(acc_file.read_text(encoding="utf-8"))
    b = json.loads(legacy.read_text(encoding="utf-8"))
    ok("accounts/<uid>/credential.json 被更新（否则下次启动读旧值）",
       a.get("SESSDATA") == "NEW", a.get("SESSDATA"))
    ok("legacy credential.json 也被更新（老部署仍读它）",
       b.get("SESSDATA") == "NEW", b.get("SESSDATA"))
    ok("ac_time_value 一起落盘", a.get("ac_time_value") == "ac-1", a.get("ac_time_value"))

    # ── [3] 凭证的账号与房间配置不一致时不能覆盖别人的凭证 ─────
    print("[3] 只写凭证自己的账号目录（不能顶掉房间配置指向的另一个号）")
    root2, legacy2, acc2 = fresh_tree("mismatch")
    acc_b = root2 / "accounts" / "2002"
    acc_b.mkdir(parents=True, exist_ok=True)
    acc2.write_text(json.dumps({"SESSDATA": "A-ACCOUNT"}), encoding="utf-8")
    auth2 = make_auth(legacy2)
    auth2._save_credential(StubCred("NEW", uid="2002"))

    def _sess(path: Path):
        """读一个凭证文件里的 SESSDATA；不存在/坏 JSON 返回 None。

        反向验证时这里是会「文件根本不存在」的 —— 直接 read_text 会让整个脚本
        在第一组就崩掉，于是后面几组的红/绿都看不见了（假通过的老套路）。
        """
        try:
            return json.loads(path.read_text(encoding="utf-8")).get("SESSDATA")
        except (OSError, ValueError):
            return None

    ok("accounts/2002（凭证自称的 DedeUserID）被更新",
       _sess(acc_b / "credential.json") == "NEW", _sess(acc_b / "credential.json"))
    ok("accounts/1001（房间配置指向的另一个号）一个字节都没动",
       _sess(acc2) == "A-ACCOUNT", _sess(acc2))
    ok("legacy 也写了（老部署/子进程模式仍读它）", _sess(legacy2) == "NEW", _sess(legacy2))
    # 凭证没有 DedeUserID 时才退回配置值
    ok("凭证缺 DedeUserID 时退回 config.account_uid",
       [str(p) for p in auth2._credential_write_paths(StubCred("N", uid=""))]
       == [str(acc2), str(legacy2)],
       [str(p) for p in auth2._credential_write_paths(StubCred("N", uid=""))])
    # 两个 uid 相同不能写两遍
    auth3 = make_auth(legacy2, account_uid="2002")
    ok("uid 相同时写路径去重", len(auth3._credential_write_paths(StubCred("N", uid="2002"))) == 2,
       [str(p) for p in auth3._credential_write_paths(StubCred("N", uid="2002"))])

    # ── [4] 读取仍然优先 accounts/（WebUI 扫码写在那里） ───────
    print("[4] 读取优先级没被反过来")
    root3, legacy3, acc3 = fresh_tree("read")
    legacy3.write_text(json.dumps({"SESSDATA": "FROM-ROOM", "bili_jct": "j"}),
                       encoding="utf-8")
    acc3.write_text(json.dumps({"SESSDATA": "FROM-ACCOUNTS", "bili_jct": "j"}),
                    encoding="utf-8")
    got = make_auth(legacy3).load_credential_sync()
    ok("两个文件都在时读 accounts/", got is not None and got.sessdata == "FROM-ACCOUNTS",
       None if got is None else got.sessdata)
    # accounts 不存在时降级到 legacy
    root4, legacy4, acc4 = fresh_tree("read2")
    legacy4.write_text(json.dumps({"SESSDATA": "FROM-ROOM", "bili_jct": "j"}),
                       encoding="utf-8")
    got2 = make_auth(legacy4).load_credential_sync()
    ok("accounts 缺失时降级到 rooms/", got2 is not None and got2.sessdata == "FROM-ROOM",
       None if got2 is None else got2.sessdata)

    # ── [5] 刷新循环必须盯住热更新后的新对象 ───────────────────
    print("[5] 重新扫码后刷新循环不能继续校验旧对象")
    root5, legacy5, acc5 = fresh_tree("loop")
    legacy5.write_text(json.dumps({"SESSDATA": "OLD", "bili_jct": "j"}), encoding="utf-8")
    auth5 = make_auth(legacy5)
    old = StubCred("OLD", valid=False)      # 旧凭证：明确失效
    new = StubCred("NEW", valid=True)       # 重新扫码拿到的新凭证
    auth5.start_refresh_loop = None         # 只直接驱动 _refresh_loop，不建 Task

    import app.auth as auth_mod

    class _Stop(Exception):
        pass

    ticks = {"n": 0}

    real_sleep = asyncio.sleep

    async def fake_sleep(_seconds):
        ticks["n"] += 1
        if ticks["n"] > 3:
            raise _Stop
        # 必须真让出控制权：否则整个循环在一轮调度里跑完，
        # 外面的 update_credential() 永远来不及插进去（测的就不是热更新了）
        await real_sleep(0)

    real_asyncio = auth_mod.asyncio
    auth_mod.asyncio = types.SimpleNamespace(sleep=fake_sleep)

    async def run_loop() -> None:
        task = asyncio.ensure_future(auth5._refresh_loop(old))
        await asyncio.sleep(0)                     # 让 loop 进入第一次 sleep
        auth5.update_credential(new)               # ← 模拟 _swap_credential
        try:
            await task
        except _Stop:
            pass

    try:
        asyncio.run(run_loop())
    finally:
        auth_mod.asyncio = real_asyncio

    # 修复前：循环每转一圈都校验 old（3 次）、new 一次都不校验 → 本节三条全红。
    # 修复后：最多校验 old 一次（换对象之前那一轮），之后都校验 new。
    ok("换对象后不再继续校验旧凭证", old.valid_calls <= 1, old.valid_calls)
    ok("新对象接着被校验（刷新循环换了目标）", new.valid_calls >= 1, new.valid_calls)
    ok("循环确实转了多轮（不是只跑了一圈就停）",
       old.valid_calls + new.valid_calls >= 2, old.valid_calls + new.valid_calls)
    st = auth5.load_status().get("status")
    ok("热更新后状态回到 ok（红条不会自己再冒出来）", st == "ok", st)

    # ── [6] 新凭证的 ac_time_value 确实会被刷新并落盘 ─────────
    print("[6] 刷新落盘：轮换后的凭证写进每一级")
    root6, legacy6, acc6 = fresh_tree("refresh")
    auth6 = make_auth(legacy6)
    cred6 = StubCred("BASE", ac="ac-old")
    cred6.need_refresh = True
    auth6._current_credential = cred6

    ticks2 = {"n": 0}

    async def fake_sleep2(_seconds):
        ticks2["n"] += 1
        if ticks2["n"] > 2:
            raise _Stop
        await real_sleep(0)

    auth_mod.asyncio = types.SimpleNamespace(sleep=fake_sleep2)
    try:
        asyncio.run(auth6._refresh_loop(cred6))
    except _Stop:
        pass
    finally:
        auth_mod.asyncio = real_asyncio

    ok("确实调用了 Credential.refresh()", cred6.refresh_calls >= 1, cred6.refresh_calls)

    def _field(path: Path, key: str):
        try:
            return json.loads(path.read_text(encoding="utf-8")).get(key)
        except (OSError, ValueError):
            return None

    ok("轮换后的 SESSDATA 写进 accounts/",
       _field(acc6, "SESSDATA") == "BASE-refreshed", _field(acc6, "SESSDATA"))
    ok("轮换后的 ac_time_value 写进 accounts/（否则下次又要重扫）",
       _field(acc6, "ac_time_value") == "ac-old-refreshed", _field(acc6, "ac_time_value"))

    # ── [7] 非标准路径形状不得在外面凭空造 accounts/ ─────────
    print("[7] 非标准 credential_store_path 只写 legacy（测试/自定义部署隔离）")
    weird = SCRATCH / "weird" / "cred.json"
    weird.parent.mkdir(parents=True, exist_ok=True)
    auth7 = make_auth(weird)
    paths7 = [str(p) for p in auth7._credential_write_paths(StubCred("X"))]
    ok("只有 legacy 一个写路径", paths7 == [str(weird)], paths7)
    auth7._save_credential(StubCred("X"))
    ok("没有凭空造出 accounts/ 目录", not (SCRATCH / "weird" / "accounts").exists())
    ok("legacy 仍然写了", _field(weird, "SESSDATA") == "X", _field(weird, "SESSDATA"))

    # ── 汇总 ───────────────────────────────────────────────
    print()
    if FAILS:
        print(f"FAILED: {len(FAILS)}")
        for f in FAILS:
            print(" -", f)
        return 1
    print(f"CREDENTIAL PERSISTENCE OK ({N['ok']} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
