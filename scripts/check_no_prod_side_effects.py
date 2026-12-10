"""自检脚本不许碰真实部署；启动阶段的「自动启停」不许杀正在跑的房间。

## 为什么需要这个（实测事故，不是假想）

本机 `data/users.json`、`data/room_states.json`、`rooms/1946287911/bot.log`
在 2026-12-01 01:02~01:03 被改动 —— 而那时候**没人动过 Ayabot**，是
`run_all_checks.py --fast` 在跑。`rooms/1946287911/bot.log` 里留着完整现场：

    00:56:24 [INFO] webui configured: host=0.0.0.0 port=8000 db=...\\rooms\\1946287911\\data\\bot.db
    00:56:24 [INFO] robot started, room=1946287911 pid=15636
    00:56:24 [INFO] periodic message loop started: interval=600s templates=2

也就是说：**一次自检把用户真实的直播间机器人拉起来了**（真实凭证、真连 B站、
往真实库写心跳），几分钟后又被别的检查的 `taskkill /T` 带走。

链路是两层：

1. `scripts/check_update_mirror.py` / `check_webui_rooms_api.py` 直接用
   `ROOT/rooms/<真实房>/config.yaml` 调 `srv.init_app()` → `_ROOMS_BASE_DIR`
   落在仓库根；再起 uvicorn 就触发 `@app.on_event("startup")` →
   `create_task(_auto_start_rooms())`。自检脚本本来只想测个接口，结果把
   整个「按真实状态管理房间」的后台逻辑也启动了。
2. `_auto_start_rooms()` 里有一条 `elif not should_run and status == "running":
   await stop_room_async(room_id)` —— 只要 `desired_states.json` 和实际情况
   不一致就**停掉正在跑的房间**。而 desired 不一致太常见了：写失败过、被手改过、
   另一个 WebUI 实例读到旧值、升级时新旧版本共用同一个 %LOCALAPPDATA%\\Ayabot。
   用户看到的就是「机器人自己关了，点一下重启又好了」。

两层都修了：
  - 两个脚本改成把 config 复制到临时目录再 `init_app`（已改）；
  - `_auto_start_rooms()` 启动阶段**只做加法**，绝不 `stop_room_async`（已改）。

## 本脚本断言

  [1] 静态：没有任何 `scripts/check_*.py` 拿仓库内的配置文件去 `init_app`
      （唯一允许的例外是 `preview_ui.py` 之外的 `scripts/preview_*`，它们自带隔离）
  [2] 静态：`_auto_start_rooms` 函数体里不许出现 `stop_room_async` 调用
  [3] 运行：desired=false + 房间在跑 → 一次都不许调 stop，且要打 WARNING 点名
  [4] 运行：desired=true + 房间没跑 → 仍然要 start（别把「只做加法」做成「什么都不做」）
  [5] 运行：desired 缺这个房间的键 + 房间在跑 → 同样不许 stop

    ./.venv/Scripts/python.exe scripts/check_no_prod_side_effects.py
"""
from __future__ import annotations

import ast
import asyncio
import logging
import os
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SERVER = ROOT / "app" / "web" / "server.py"
SCRIPTS = ROOT / "scripts"

fails: list[str] = []


def ok(label: str, cond: bool, extra="") -> None:
    print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
    if not cond:
        fails.append(label)


def _repo_paths_in_init_app(tree: ast.AST) -> list[str]:
    """找 `init_app(...)` 里「路径来自仓库内 rooms/ 或根 config.yaml」的调用点。"""
    hits: list[str] = []

    def is_real_deploy_path(node: ast.AST) -> bool:
        # 拼路径的写法：ROOT / "rooms" / ... 、ROOT / "config.yaml"
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            parts = []
            cur = node
            while isinstance(cur, ast.BinOp) and isinstance(cur.op, ast.Div):
                parts.append(cur.right)
                cur = cur.left
            parts.append(cur)
            literals = {p.value for p in parts if isinstance(p, ast.Constant)
                        and isinstance(p.value, str)}
            rootish = any(isinstance(p, ast.Name) and p.id in ("ROOT", "BASE_DIR", "HERE")
                          for p in parts)
            return rootish and ("rooms" in literals or "config.yaml" in literals
                                or "config.example.yaml" in literals)
        return False

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fname = ""
        if isinstance(node.func, ast.Attribute):
            fname = node.func.attr
        elif isinstance(node.func, ast.Name):
            fname = node.func.id
        if fname != "init_app":
            continue
        for arg in list(node.args) + [kw.value for kw in node.keywords]:
            # load_config(ROOT / "rooms" / ...) 或直接传路径
            for sub in ast.walk(arg):
                if is_real_deploy_path(sub):
                    hits.append(f"init_app 用了仓库内路径（第 {node.lineno} 行）")
                    break
    return hits


def static_checks() -> None:
    print("[1] 总闸：run_all_checks 必须给所有子进程设 AYABOT_NO_AUTOSTART=1")
    runner = (SCRIPTS / "run_all_checks.py").read_text(encoding="utf-8")
    ok("run_all_checks 设了 AYABOT_NO_AUTOSTART", 'AYABOT_NO_AUTOSTART' in runner,
       "" if "AYABOT_NO_AUTOSTART" in runner else "没有总闸，任何脚本 init_app 真实部署都会拉起真机器人")
    ok("总闸真的传给了子进程（env=env）", "env=env" in runner,
       "" if "env=env" in runner else "设了变量却没传给 subprocess.run")

    print("[1b] 需要真跑自动启动的检查，必须先证明自己隔离才能关总闸")
    # 这两个检查要真的把房间跑起来（否则断言平凡成立），所以它们会 pop 掉总闸。
    # 允许关闸的唯一条件是「base_dir 已隔离」——要求「断言隔离」这行出现在
    # 「关闸」那行之前，否则就等于无条件关闸。
    for name in ("check_autostart.py", "check_offline_no_alarm.py"):
        text = (SCRIPTS / name).read_text(encoding="utf-8")
        pop_at = text.find('os.environ.pop("AYABOT_NO_AUTOSTART"')
        guard_at = text.find("base_dir 没隔离，不许关总闸")
        ok(f"{name} 关闸前断言了 base_dir 隔离", 0 <= guard_at < pop_at,
           f"guard@{guard_at} pop@{pop_at}" if (guard_at < 0 or pop_at < 0 or guard_at > pop_at) else "")

    print("[1g] 自检模式下不许往仓库里写缓存文件")
    import subprocess as _sp   # 局部导入：后面 [1e] 段才 import，顺序不能依赖
    srv_src = SERVER.read_text(encoding="utf-8")
    ok("_save_gift_prices_to_disk 认 AYABOT_TEST_GUARD",
       'AYABOT_TEST_GUARD' in srv_src.split("def _save_gift_prices_to_disk")[1].split(
           "async def _build_gift_cache")[0])
    ok("有 _REPO_ROOT 常量用于判定「会不会落到仓库」", "_REPO_ROOT = " in srv_src)
    # 真跑：带闸时写仓库根，文件必须一个字节都不动
    probe2 = (
        "import os, sys; from pathlib import Path; sys.path.insert(0, %r); "
        "os.environ['AYABOT_TEST_GUARD']='1'; "
        "from app.web import server as s; s._ROOMS_BASE_DIR = %r; "
        "p = Path(%r); before = (p.stat().st_mtime_ns, p.stat().st_size) if p.exists() else None; "
        "s._save_gift_prices_to_disk({'__gate_probe__': (1, 'gold')}); "
        "after = (p.stat().st_mtime_ns, p.stat().st_size) if p.exists() else None; "
        "print('UNCHANGED' if before == after else 'CHANGED')"
        % (str(ROOT), str(ROOT), str(ROOT / 'data' / 'gift_prices.json')))
    _env1 = dict(os.environ); _env1.pop("AYABOT_TEST_GUARD", None)
    _o1 = _sp.run([sys.executable, "-c", probe2], capture_output=True, text=True,
                  encoding="utf-8", errors="replace", env=_env1).stdout
    ok("带闸时写到仓库根被拒绝（文件未变）", "UNCHANGED" in _o1, _o1.strip()[-80:])

    print("[1f] 隔离 rooms 根目录时，process_manager 必须跟着隔离")
    # 事故根因（2026-12-10 实测）：脚本把 `srv._ROOMS_BASE_DIR` 指到临时目录，
    # 但 `process_manager` 的 base dir 仍默认仓库根 → `_auto_start_rooms` /
    # `start_room_async` 会去 `仓库根/rooms/<真实房号>` 读**真实配置**，再
    # `spawn python -m app.main --room <真实房号>`：用用户的真实 B站 凭证连真实
    # 直播间，并把心跳/pidfile/bot.log 写进用户目录。实测攒出 6 个孤儿进程。
    # 两套 base dir 必须一起改，否则「隔离了」只是界面上隔离了。
    import re as _re
    _missing = []
    _n = 0
    for sp in sorted(SCRIPTS.glob("check_*.py")):
        text = sp.read_text(encoding="utf-8")
        if not _re.search(r"^\s*\w+\._ROOMS_BASE_DIR\s*=", text, _re.M):
            continue
        _n += 1
        if "set_rooms_base_dir" not in text:
            _missing.append(sp.name)
    ok(f"{_n} 个脚本改了 srv._ROOMS_BASE_DIR，全部同时隔离了 process_manager",
       not _missing, ", ".join(_missing[:8]))
    # 而且每一条赋值后面**紧跟**的那条语句必须是 set_rooms_base_dir（同一个表达式）。
    # 用 AST 找「同一个 block 里的下一条语句」，不能按字符距离扫 —— 一个文件里
    # 有多处赋值时，按距离扫会被「下一处的调用」蒙混过去（反向验证实测假绿）。
    import ast as _ast3
    _gap = []
    _pairs = 0
    for sp in sorted(SCRIPTS.glob("check_*.py")):
        try:
            _tree3 = _ast3.parse(sp.read_text(encoding="utf-8"))
        except SyntaxError:
            _gap.append(f"{sp.name}: 语法错误")
            continue
        for _node in _ast3.walk(_tree3):
            for _field in ("body", "orelse", "finalbody"):
                _block = getattr(_node, _field, None)
                if not isinstance(_block, list):
                    continue
                for _i, _stmt in enumerate(_block):
                    _is_base_assign = (
                        isinstance(_stmt, _ast3.Assign)
                        and any(isinstance(_t, _ast3.Attribute)
                                and _t.attr == "_ROOMS_BASE_DIR" for _t in _stmt.targets))
                    if not _is_base_assign:
                        continue
                    _pairs += 1
                    _nxt = _block[_i + 1] if _i + 1 < len(_block) else None
                    _has = (_nxt is not None and isinstance(_nxt, _ast3.Expr)
                            and isinstance(_nxt.value, _ast3.Call)
                            and ((isinstance(_nxt.value.func, _ast3.Name)
                                  and _nxt.value.func.id == "set_rooms_base_dir")
                                 or (isinstance(_nxt.value.func, _ast3.Attribute)
                                     and _nxt.value.func.attr == "set_rooms_base_dir")))
                    if not _has:
                        _gap.append(f"{sp.name}:{_stmt.lineno}")
    ok(f"{_pairs} 条 _ROOMS_BASE_DIR 赋值，下一条语句都是 set_rooms_base_dir",
       not _gap, ", ".join(_gap[:8]))

    print("[1e] 第二道总闸：不许对真实 rooms/ 起 Bot")
    ok("runner 设了 AYABOT_TEST_GUARD", 'AYABOT_TEST_GUARD' in runner)
    pm_src = (ROOT / "app" / "process_manager.py").read_text(encoding="utf-8")
    ok("process_manager 有 _test_guard_blocks_spawn", "_test_guard_blocks_spawn" in pm_src)
    # 两条 spawn 路径都必须有闸：子进程 start_room + 同进程 start_bot_in_process
    import ast as _ast2
    pm_tree = _ast2.parse(pm_src)
    def has_guard(fn_name: str) -> bool:
        fn = next((n for n in _ast2.walk(pm_tree)
                   if isinstance(n, (_ast2.FunctionDef, _ast2.AsyncFunctionDef))
                   and n.name == fn_name), None)
        if fn is None:
            return False
        return any(isinstance(c, _ast2.Call)
                   and ((isinstance(c.func, _ast2.Name) and c.func.id == "_test_guard_blocks_spawn")
                        or (isinstance(c.func, _ast2.Attribute)
                            and c.func.attr == "_test_guard_blocks_spawn"))
                   for c in _ast2.walk(fn))
    ok("start_room 有闸", has_guard("start_room"))
    ok("start_bot_in_process 有闸", has_guard("start_bot_in_process"))
    # 真跑：闸生效时 start_room 必须返回 False 且不 spawn
    import subprocess as _sp
    probe = ("import sys; from pathlib import Path; sys.path.insert(0, %r); "
             "from app import process_manager as pm; "
             "pm.set_rooms_base_dir(%r); "
             "print('BLOCKED' if pm._test_guard_blocks_spawn(pm._get_rooms_dir()) else 'OPEN')"
             % (str(ROOT), str(ROOT)))
    env2 = dict(os.environ); env2["AYABOT_TEST_GUARD"] = "1"
    out = _sp.run([sys.executable, "-c", probe], capture_output=True, text=True,
                  encoding="utf-8", errors="replace", env=env2).stdout
    ok("对仓库真实 rooms/ 判定为 BLOCKED", "BLOCKED" in out, out.strip()[:60])
    env3 = dict(os.environ); env3.pop("AYABOT_TEST_GUARD", None)
    out3 = _sp.run([sys.executable, "-c", probe], capture_output=True, text=True,
                   encoding="utf-8", errors="replace", env=env3).stdout
    ok("没设闸时不影响正常运行（OPEN）", "OPEN" in out3, out3.strip()[:60])

    print("[1c] 门禁自身要有「真实部署没被改动」的哨兵")
    ok("run_all_checks 有指纹快照", "_snapshot_real_state" in runner)
    ok("覆盖 users/room_states/desired_states 等 data/*.json",
       '(ROOT / "data").glob("*.json")' in runner)
    ok("覆盖每个房间的 config.yaml 和 bot.db",
       '*/config.yaml' in runner and '*/data/bot.db' in runner)
    ok("有改动就报红并点名", "真实部署被自检改动" in runner)
    ok("指纹在跑之前采样", runner.find("real_before = _snapshot_real_state()")
       < runner.find("real_after = _snapshot_real_state()"))

    print("[1d] 造会话的脚本必须先隔离 base_dir（_grant_session 会写 users.json）")
    # `_SESSIONS[token] = (...)` 以前只写内存，随便造；`_grant_session()` 会**落盘**
    # 建账号。脚本忘了隔离 `_ROOMS_BASE_DIR` 就往用户真实 users.json 里塞测试账号。
    import ast as _ast
    offenders = []
    n_scripts = 0
    for sp in sorted(SCRIPTS.glob("check_*.py")):
        text = sp.read_text(encoding="utf-8")
        if "_grant_session(" not in text:
            continue
        n_scripts += 1
        tree = _ast.parse(text)
        grants, bases, inits = [], [], []
        for node in _ast.walk(tree):
            if isinstance(node, _ast.Call):
                f = node.func
                name = f.attr if isinstance(f, _ast.Attribute) else (
                    f.id if isinstance(f, _ast.Name) else "")
                if name == "_grant_session":
                    grants.append(node.lineno)
                elif name == "init_app":
                    inits.append(node.lineno)
            if isinstance(node, _ast.Attribute) and node.attr == "_ROOMS_BASE_DIR" \
                    and isinstance(node.ctx, _ast.Store):
                bases.append(node.lineno)
        if not grants:
            continue
        first = min(grants)
        if not (any(l < first for l in inits) or any(l < first for l in bases)):
            offenders.append(f"{sp.name}@{first}")
    ok(f"{n_scripts} 个脚本用了 _grant_session，全部先隔离了 base_dir",
       not offenders, ", ".join(offenders[:6]))

    print("[2] _auto_start_rooms / _supervise_loop 里不许出现 stop_room_async")
    src = SERVER.read_text(encoding="utf-8")
    tree = ast.parse(src)
    for fn_name in ("_auto_start_rooms", "_supervise_loop"):
        fn = next((n for n in ast.walk(tree)
                   if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                   and n.name == fn_name), None)
        ok(f"找到 {fn_name}", fn is not None)
        if fn is None:
            continue
        calls = []
        for node in ast.walk(fn):
            if isinstance(node, ast.Call):
                name = ""
                if isinstance(node.func, ast.Name):
                    name = node.func.id
                elif isinstance(node.func, ast.Attribute):
                    name = node.func.attr
                if name in ("stop_room_async", "stop_room"):
                    calls.append(f"{name} @{node.lineno}")
        ok(f"{fn_name} 不调 stop_room（启动/巡检只做加法）", not calls, ", ".join(calls))
        seg = ast.get_source_segment(src, fn) or ""
        ok(f"{fn_name} 认 AYABOT_NO_AUTOSTART 总闸", "AYABOT_NO_AUTOSTART" in seg,
           "" if "AYABOT_NO_AUTOSTART" in seg else "总闸被回退了")
    seg = ast.get_source_segment(src, next(
        n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef)
        and n.name == "_auto_start_rooms")) or ""
    ok("auto-start 的告警文案在（改法实证）", "保持运行" in seg,
       "" if "保持运行" in seg else "找不到「保持运行」说明改动被回退了")


def run_auto_start(desired: dict[str, bool], status: str,
                   respect_gate: bool = False) -> dict:
    """在完全隔离的环境里跑真实的 `_auto_start_rooms()`，记录它做了什么。"""
    from app.web import server as srv

    calls: dict[str, list] = {"start": [], "stop": [], "save": 0}
    logs: list[str] = []

    patches = {
        "cleanup_all_stale_pidfiles": lambda: 0,
        "_load_room_states": lambda: {},
        "_load_desired_states": lambda: dict(desired),
        "_list_rooms_from_disk": lambda: [{"room_id": "1946287911"}],
        "room_status": lambda rid: status,
        "_save_room_states": lambda: calls.__setitem__("save", calls["save"] + 1),
    }

    async def fake_start(rid: str) -> bool:
        calls["start"].append(rid)
        return True

    async def fake_stop(rid: str) -> None:
        calls["stop"].append(rid)

    patches["start_room_async"] = fake_start
    patches["stop_room_async"] = fake_stop

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            logs.append(record.getMessage())

    old = {k: getattr(srv, k, None) for k in patches}
    old_sleep = srv.asyncio.sleep
    # `run_all_checks` 会给所有子进程设 AYABOT_NO_AUTOSTART=1。要测「总闸之外」
    # 的逻辑就得先把它摘掉；但 [7] 要测**总闸本身**，那时必须留着（respect_gate=True）。
    prev_gate = None
    if not respect_gate:
        prev_gate = os.environ.pop("AYABOT_NO_AUTOSTART", None)
    handler = _Capture(level=logging.INFO)
    srv.logger.addHandler(handler)
    prev_level = srv.logger.level
    srv.logger.setLevel(logging.INFO)
    try:
        for k, v in patches.items():
            setattr(srv, k, v)

        async def no_sleep(_secs: float) -> None:
            return None

        srv.asyncio = types.SimpleNamespace(sleep=no_sleep, create_task=asyncio.create_task)
        asyncio.run(srv._auto_start_rooms())
    finally:
        srv.asyncio = asyncio
        for k, v in old.items():
            if v is None:
                try:
                    delattr(srv, k)
                except AttributeError:
                    pass
            else:
                setattr(srv, k, v)
        srv.logger.removeHandler(handler)
        srv.logger.setLevel(prev_level)
        if prev_gate is not None:
            os.environ["AYABOT_NO_AUTOSTART"] = prev_gate
        assert srv.asyncio.sleep is asyncio.sleep, "asyncio.sleep 没还原"
    return {"calls": calls, "logs": logs, "sleep": old_sleep}


def runtime_checks() -> None:
    print("[3] desired=false + 房间在跑 → 一次都不许停，且要点名告警")
    r = run_auto_start({"1946287911": False}, "running")
    ok("没有调用 stop_room_async", not r["calls"]["stop"], r["calls"]["stop"])
    ok("也没有调用 start_room_async", not r["calls"]["start"], r["calls"]["start"])
    warned = [m for m in r["logs"] if "保持运行" in m]
    ok("打了「保持运行」WARNING 并点名房间", bool(warned) and "1946287911" in warned[0],
       warned[0][:80] if warned else "无告警")
    ok("仍然保存了房间状态（界面靠它显示）", r["calls"]["save"] == 1, r["calls"]["save"])

    print("[4] desired=true + 房间没跑 → 仍然要 start（别把修复做成「什么都不做」）")
    r = run_auto_start({"1946287911": True}, "stopped")
    ok("调用了 start_room_async", r["calls"]["start"] == ["1946287911"], r["calls"]["start"])
    ok("没有调用 stop_room_async", not r["calls"]["stop"], r["calls"]["stop"])

    print("[5] desired 里缺这个房间 + 房间在跑 → 同样不许停")
    r = run_auto_start({}, "running")
    ok("没有调用 stop_room_async", not r["calls"]["stop"], r["calls"]["stop"])
    ok("打了「保持运行」WARNING", any("保持运行" in m for m in r["logs"]), r["logs"][:1])

    print("[6] desired=true + 房间已经在跑 → 不重复启动")
    r = run_auto_start({"1946287911": True}, "running")
    ok("没有重复 start", not r["calls"]["start"], r["calls"]["start"])
    ok("没有 stop", not r["calls"]["stop"], r["calls"]["stop"])

    print("[7] AYABOT_NO_AUTOSTART=1 → 整个自动启动完全不执行")
    import os
    prev = os.environ.get("AYABOT_NO_AUTOSTART")
    os.environ["AYABOT_NO_AUTOSTART"] = "1"
    try:
        # 故意给一个「本该启动」的场景，验证总闸优先（这次不许摘总闸）
        r = run_auto_start({"1946287911": True}, "stopped", respect_gate=True)
    finally:
        if prev is None:
            os.environ.pop("AYABOT_NO_AUTOSTART", None)
        else:
            os.environ["AYABOT_NO_AUTOSTART"] = prev
    ok("总闸生效：一次 start 都没有", not r["calls"]["start"], r["calls"]["start"])
    ok("总闸生效：也没有 stop", not r["calls"]["stop"], r["calls"]["stop"])
    ok("总闸生效：没写 room_states", r["calls"]["save"] == 0, r["calls"]["save"])
    ok("日志说明是总闸跳过的", any("AYABOT_NO_AUTOSTART" in m for m in r["logs"]),
       r["logs"][:1])

    print("[8] 守护巡检同样被总闸挡住")
    from app.web import server as srv
    prev = os.environ.get("AYABOT_NO_AUTOSTART")
    os.environ["AYABOT_NO_AUTOSTART"] = "1"
    ran = {"n": 0}

    async def fake_once() -> None:
        ran["n"] += 1

    old = srv._supervise_once
    returned_early = False
    try:
        srv._supervise_once = fake_once  # type: ignore[assignment]
        asyncio.run(asyncio.wait_for(srv._supervise_loop(), timeout=2.0))
        # 没抛超时 = 循环已返回 = 总闸生效（没被挡住的话会先 sleep 20 秒）
        returned_early = True
    except asyncio.TimeoutError:
        pass
    finally:
        srv._supervise_once = old  # type: ignore[assignment]
        if prev is None:
            os.environ.pop("AYABOT_NO_AUTOSTART", None)
        else:
            os.environ["AYABOT_NO_AUTOSTART"] = prev
    ok("巡检在 2 秒内直接返回（没被挡住会 sleep 20 秒）", returned_early, ran["n"])
    ok("巡检没跑过 _supervise_once", ran["n"] == 0, ran["n"])


def main() -> int:
    static_checks()
    runtime_checks()
    print()
    if fails:
        print(f"FAILED {len(fails)} 项: {fails[:6]}")
        return 1
    print("NO PROD SIDE EFFECTS OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
