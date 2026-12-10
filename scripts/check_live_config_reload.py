"""「改了设置没用」「点了停止还在发弹幕」的两条根因回归。

用户反馈原文：
    我用了机器人之后为什么我点了停止或者更改设置都没用啊，
    还会一直发弹幕欢迎之类的

两条独立的根因，都是「配置有两份事实来源」：

## 1. `self.config` 是构造时的快照，永不重读

`LiveRobot.__init__` 里 `self.config = config` 之后全仓再没有赋值（`grep`
能证）。所以 WebUI 保存（`api_save_room_config` 只写盘、不碰运行中的对象）
之后，机器人**照旧按加载时的配置跑**：关掉欢迎还在欢迎、改关键词不生效、
关致谢还在致谢；而界面上写着「✅ 已保存」。用户唯一的出路是点「重启」，
但界面上没有任何地方说要重启。

实测（修复前）：磁盘 `welcome_enabled=False`，运行中 `config.features.
welcome_enabled` 仍是 `True`，喂一个进场事件照样发「欢迎新观众来到直播间」。

修法：`LiveRobot(..., config_path=...)` + `reload_config()` +
心跳里 `_maybe_reload_config()`（15 秒一次），保存配置后同进程模式当场重载。

## 2. `#欢迎:开/关`、`#欢迎 词` 只改内存，不落盘

用户（或主播）在直播间里关掉欢迎 → 内存 false、config.yaml 仍是 true →
重启后**欢迎又回来了**。反过来，任何一次热重载都会把命令改的值覆盖回去。
两份事实来源必然打架。

修法：走 `update_config_from_dict` 写回 config.yaml（和 WebUI 同一个函数，
只 merge 一个键、带 `.bak`），成功后才更新内存；写失败明确回「没保存成功」。

## 3. `/stop` 的期望状态写在停进程之后，且返回值没人看

`api_stop_room` 原来是：

    await stop_room_async(room_id)     # ← 这里抛异常，下面就都不执行了
    _mark_desired(room_id, False)      # ← 返回值被丢掉
    return {"ok": True, "status": "stopped"}

于是 `desired_states.json` 停在 true（或写失败）时，20 秒后 `_supervise_loop`
看到「期望运行但没跑」→ 当崩溃自动重启 → 用户看到「点了停止，过一会儿又
开始发弹幕」。修法：先落盘、再停进程、把 `persist_warning` 交给前端。

本脚本断言（全部在临时目录里跑，不碰真实 rooms/）：
  [1] 保存配置后运行中的 Bot 自动重读（mtime 那条真实路径）
  [2] 关掉欢迎后真的不再发弹幕
  [3] mtime 没变时不重复重载
  [4] 配置文件写坏 → 保留旧配置、不抛异常、不刷屏
  [5] `#欢迎:关` / `#欢迎 词` 真的落盘，重启后仍然生效
  [6] 落盘失败时明确回「没保存成功」，不假装成功
  [7] `/stop`：先 `_mark_desired` 再停进程，返回 `persist_warning`
  [8] 保存配置接口会触发立即热应用，并把结果告诉前端
  [9] 不能热更新的字段（端口/库路径/房间号）只告警，不拆连接

    ./.venv/Scripts/python.exe scripts/check_live_config_reload.py
"""
from __future__ import annotations

import ast
import asyncio
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import yaml  # noqa: E402

SERVER = ROOT / "app" / "web" / "server.py"
BOT = ROOT / "app" / "bot.py"
ANCHOR = 8888
_seq = [900000]
fails: list[str] = []


def ok(label: str, cond: bool, extra="") -> None:
    print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
    if not cond:
        fails.append(label)


def new_uid() -> int:
    _seq[0] += 1
    return _seq[0]


def write_cfg(tmp: Path, **feat_over) -> Path:
    src = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    src["room_display_id"] = 1946287911
    src["anchor_uid"] = ANCHOR
    src["storage"] = {"sqlite_path": str(tmp / "data" / "bot.db")}
    src["runtime"] = dict(src.get("runtime") or {}, timezone="Asia/Shanghai",
                          log_level="ERROR")
    feats = src.setdefault("features", {})
    feats.update({
        "welcome_enabled": True,
        "welcome_template": "欢迎{uname}来到直播间",
        "welcome_templates_list": [],
        "welcome_templates_for_uids": {},
        "thanks_enabled": False,
        "keyword_reply": {"enabled": False, "cooldown_seconds": 0, "rules": []},
    })
    feats.update(feat_over)
    room = tmp / "rooms" / "1946287911"
    (room / "data").mkdir(parents=True, exist_ok=True)
    cfg = room / "config.yaml"
    cfg.write_text(yaml.safe_dump(src, allow_unicode=True, sort_keys=False),
                   encoding="utf-8")
    return cfg


def make_robot(cfg_path: Path):
    from app.bot import LiveRobot
    from app.config import load_config

    class _FakeAuth:
        status = "ok"
        def write_status(self, *a, **k): pass
        def mark_needs_login(self, *a, **k): pass
        async def stop(self, *a, **k): return None

    return LiveRobot(config=load_config(str(cfg_path)), credential=object(),
                     auth=_FakeAuth(), config_path=str(cfg_path))


def enter_event(uid: int) -> dict:
    return {"type": "INTERACT_WORD_V2", "data": {
        "cmd": "INTERACT_WORD_V2",
        "data": {"uid": uid, "uname": f"观众{uid}", "msg_type": 1}}}


def danmaku(text: str) -> dict:
    return {"type": "DANMU_MSG", "data": {
        "cmd": "DANMU_MSG",
        "info": [[0, 1, 25, 16777215, 1790000002, 0, 0, "", 0, 0, 0, "", 0,
                  "{}", "{}", "{}", 0],
                 text, [ANCHOR, "主播"], [], [], 0, 0, 0, 0, 0, 999]}}


def drain(robot) -> list[str]:
    out = []
    while True:
        try:
            out.append(robot._msg_queue.get_nowait().text)
        except asyncio.QueueEmpty:
            break
    return out


def _http_checks(tmp: Path) -> list[str]:
    """真 uvicorn：保存配置要返回 hot_applied，停止要返回 persist_warning。

    这一段是「用户走的那条路」：前面几节都是直接调对象，绕过了接口层
    （第 69 轮就吃过这个亏 —— 断言全绿但界面上根本没人读那个字段）。
    """
    import json
    import threading
    import time
    import urllib.error
    import urllib.request

    import uvicorn

    from app import process_manager as pm
    from app.config import load_config
    from app.web import server as srv

    port = 18913
    token = "cfg-reload-token"
    room = "1946287911"
    out: list[str] = []

    def ok2(label: str, cond: bool, extra="") -> None:
        print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
        if not cond:
            out.append(label)

    def call(path: str, method: str = "GET", body: dict | None = None) -> tuple[int, str]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}", method=method, data=data,
            headers={"Cookie": f"session={token}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")

    cfg_path = tmp / "rooms" / room / "config.yaml"
    srv.init_app(load_config(str(cfg_path)), config_path=str(cfg_path))
    if not str(srv._ROOMS_BASE_DIR).startswith(str(tmp)):
        out.append("base_dir 没被隔离")
        return out
    srv._grant_session(token, "cfg", "admin", [])
    srv._rate_limited = lambda ip: False

    reloaded: list[bool] = []

    class _FakeRobot:
        def reload_config(self) -> bool:
            reloaded.append(True)
            return True

    class _FakeAuth:
        async def stop(self, *a, **k) -> None:
            return None

    async def _noop() -> None:
        return None

    server = uvicorn.Server(uvicorn.Config(srv.app, host="127.0.0.1", port=port,
                                          log_level="error"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    for _ in range(120):
        if server.started:
            break
        time.sleep(0.25)
    if not server.started:
        out.append("uvicorn 没起来")
        return out

    try:
        import asyncio as _aio

        # 造一个「同进程 Bot 正在跑」的假现场：_inproc_bots 的登记形状是
        # (holder, auth, task)。task 只要能 get_loop()/cancel() 就够了。
        holder = {"robot": _FakeRobot()}
        pm._inproc_bots.clear()

        async def _mk() -> "object":
            t = _aio.ensure_future(_noop())
            await t
            return t

        _loop = _aio.new_event_loop()
        try:
            task = _loop.run_until_complete(_mk())
        finally:
            _loop.close()
        pm._inproc_bots[room] = (holder, _FakeAuth(), task)

        code, cfg_body = call(f"/api/rooms/{room}/config")
        ok2("读配置 200", code == 200, f"{code} {cfg_body[:80]}")
        data = json.loads(cfg_body) if code == 200 else {}
        data.setdefault("features", {})["welcome_enabled"] = False
        code, save_body = call(f"/api/rooms/{room}/config", "POST", data)
        ok2("保存配置 200", code == 200, f"{code} {save_body[:120]}")
        payload = {}
        try:
            payload = json.loads(save_body)
        except Exception:  # noqa: BLE001
            pass
        ok2("返回 hot_applied = instant（同进程当场重载）",
            payload.get("hot_applied") == "instant", payload.get("hot_applied"))
        ok2("确实调用了 robot.reload_config", bool(reloaded), len(reloaded))

        # ── 房间列表不能读到旧配置（`_list_rooms_from_disk` 现在按 mtime+size 缓存）──
        # 缓存是我为了让 `/api/rooms` 不卡事件循环加的。它一旦判错失效条件，
        # 用户改完 `bot_name` / `port` / `anchor_uid`，列表里永远是旧值 ——
        # 而且「保存成功」的提示还在，用户会以为保存没生效。
        code, list_before = call("/api/rooms")
        before_name = ""
        try:
            for r in json.loads(list_before).get("rooms") or []:
                if r.get("room_id") == room:
                    before_name = r.get("bot_name") or ""
        except Exception:  # noqa: BLE001
            pass
        data2 = json.loads(cfg_body) if code == 200 else {}
        data2.setdefault("web_ui", {})["bot_name"] = "改名后的机器人"
        code, _sb = call(f"/api/rooms/{room}/config", "POST", data2)
        ok2("改 bot_name 保存 200", code == 200, code)
        code, list_after = call("/api/rooms")
        after_name = ""
        try:
            for r in json.loads(list_after).get("rooms") or []:
                if r.get("room_id") == room:
                    after_name = r.get("bot_name") or ""
        except Exception:  # noqa: BLE001
            pass
        ok2("房间列表立刻反映新的 bot_name（缓存不能用旧值）",
            after_name == "改名后的机器人", f"{before_name!r} -> {after_name!r}")

        # 期望状态写失败 → persist_warning 必须非空
        orig_save = srv._save_desired_states
        srv._save_desired_states = lambda states: False
        try:
            code, stop_body = call(f"/api/rooms/{room}/stop", "POST")
        finally:
            srv._save_desired_states = orig_save
        ok2("停止 200", code == 200, f"{code} {stop_body[:120]}")
        sp = {}
        try:
            sp = json.loads(stop_body)
        except Exception:  # noqa: BLE001
            pass
        ok2("停止后返回 persist_warning（写盘失败要说出来）",
            bool(sp.get("persist_warning")), sp.get("persist_warning"))
        ok2("停止的告警文案说的是「还会自己跑起来」",
            "又自己跑起来" in str(sp.get("persist_warning")), sp.get("persist_warning"))
    finally:
        pm._inproc_bots.clear()
        server.should_exit = True
        th.join(timeout=10)
    return out


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="livecfg_"))
    robot = robot2 = None
    try:
        cfg_path = write_cfg(tmp)
        robot = make_robot(cfg_path)

        print("[1] 保存配置后运行中的 Bot 必须自己重读")
        drain(robot)
        asyncio.run(robot._on_enter_room(enter_event(new_uid())))
        ok("基线：没改之前会发欢迎", bool(drain(robot)))

        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        raw["features"]["welcome_enabled"] = False
        raw["features"]["welcome_template"] = "改过的欢迎词{uname}"
        cfg_path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False),
                            encoding="utf-8")
        # 走用户真实路径：心跳里那个 mtime 检查，而不是手动调 reload_config
        robot._maybe_reload_config()
        ok("mtime 变化后内存已跟着变",
           robot.config.features.welcome_enabled is False,
           robot.config.features.welcome_enabled)
        ok("欢迎词也热更新了",
           robot.config.features.welcome_template == "改过的欢迎词{uname}",
           robot.config.features.welcome_template)

        print("[2] 关掉欢迎后真的不再发弹幕")
        drain(robot)
        asyncio.run(robot._on_enter_room(enter_event(new_uid())))
        ok("不再发欢迎", drain(robot) == [])

        print("[3] mtime 没变时不重复重载")
        before = robot._config_reloads
        robot._maybe_reload_config()
        robot._maybe_reload_config()
        ok("没有重复重载", robot._config_reloads == before, robot._config_reloads)

        print("[4] 配置文件写坏 → 保留旧配置、不抛、不刷屏")
        good = robot.config.features.welcome_enabled
        cfg_path.write_text("features: [\n  bad yaml", encoding="utf-8")
        raised = False
        try:
            robot._maybe_reload_config()
        except Exception:  # noqa: BLE001
            raised = True
        ok("没有抛异常", not raised)
        ok("仍用旧配置", robot.config.features.welcome_enabled == good,
           robot.config.features.welcome_enabled)
        reloads_after_bad = robot._config_reloads
        robot._maybe_reload_config()
        robot._maybe_reload_config()
        ok("坏文件不会被反复重试（mtime 已记下）",
           robot._config_reloads == reloads_after_bad)

        print("[5] `#欢迎:关` / `#欢迎 词` 必须落盘，重启后仍生效")
        cfg_path = write_cfg(tmp)
        robot2 = make_robot(cfg_path)

        async def cmd(text: str) -> list[str]:
            drain(robot2)
            await robot2._on_danmaku(danmaku(text))
            return drain(robot2)

        asyncio.run(cmd("#欢迎:关"))
        disk = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))["features"]
        ok("磁盘 welcome_enabled 已变 false", disk["welcome_enabled"] is False,
           disk["welcome_enabled"])
        ok("内存 welcome_enabled 也是 false",
           robot2.config.features.welcome_enabled is False)

        asyncio.run(cmd("#欢迎 词 新欢迎词{uname}"))
        disk = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))["features"]
        ok("磁盘 welcome_template 已更新",
           disk["welcome_template"] == "新欢迎词{uname}", disk["welcome_template"])

        robot2.store.close()
        robot2 = make_robot(cfg_path)
        ok("重启后欢迎仍是关的", robot2.config.features.welcome_enabled is False)
        ok("重启后欢迎词仍是新的",
           robot2.config.features.welcome_template == "新欢迎词{uname}",
           robot2.config.features.welcome_template)

        print("[6] 落盘失败时必须明说，不假装成功")
        os.chmod(cfg_path, stat.S_IREAD)
        try:
            if os.access(cfg_path, os.W_OK):
                print("  SKIP 当前用户仍可写（管理员/root），只读断言跳过")
            else:
                got = asyncio.run(cmd("#欢迎:开"))
                ok("回复里明确说没保存", any("没保存成功" in t for t in got), got)
                ok("磁盘没被改",
                   yaml.safe_load(cfg_path.read_text(encoding="utf-8"))[
                       "features"]["welcome_enabled"] is False)
        finally:
            os.chmod(cfg_path, stat.S_IWRITE | stat.S_IREAD)

        print("[7] /stop：先落盘、再停进程、失败要报")
        src = SERVER.read_text(encoding="utf-8")
        tree = ast.parse(src)
        fn = next(n for n in ast.walk(tree)
                  if isinstance(n, ast.AsyncFunctionDef) and n.name == "api_stop_room")
        mark_line = stop_line = None
        has_key = False
        for node in ast.walk(fn):
            if isinstance(node, ast.Call):
                fname = ""
                if isinstance(node.func, ast.Name):
                    fname = node.func.id
                elif isinstance(node.func, ast.Attribute):
                    fname = node.func.attr
                if fname == "_mark_desired" and mark_line is None:
                    mark_line = node.lineno
                if fname in ("stop_room_async", "stop_room") and stop_line is None:
                    stop_line = node.lineno
            if isinstance(node, ast.Dict):
                for k in node.keys:
                    if isinstance(k, ast.Constant) and k.value == "persist_warning":
                        has_key = True
        # **必须按 AST 行号比**：注释里也写了 `stop_room_async`，按字符串先后会比错
        ok("先 _mark_desired 再停进程", mark_line is not None and stop_line is not None
           and mark_line < stop_line, f"mark@{mark_line} stop@{stop_line}")
        ok("返回体带 persist_warning", has_key)
        ok("停止用独立文案（不能和启动共用一句话）",
           "stopping=True" in (ast.get_source_segment(src, fn) or ""))

        print("[8] 保存配置接口要触发立即热应用并告诉前端")
        save_fn = next(n for n in ast.walk(tree)
                       if isinstance(n, ast.AsyncFunctionDef)
                       and n.name == "api_save_room_config")
        save_src = ast.get_source_segment(src, save_fn) or ""
        ok("保存后调用 _apply_config_to_running_bot",
           "_apply_config_to_running_bot" in save_src)
        ok("返回体带 hot_applied", "hot_applied" in save_src)
        helper = next((n for n in ast.walk(tree)
                       if isinstance(n, ast.FunctionDef)
                       and n.name == "_apply_config_to_running_bot"), None)
        ok("_apply_config_to_running_bot 存在", helper is not None)
        if helper is not None:
            hsrc = ast.get_source_segment(src, helper) or ""
            ok("同进程模式调 robot.reload_config", "reload_config" in hsrc)
            ok("子进程模式返回 pending（心跳会重载）", '"pending"' in hsrc)
        html_has = "hot_applied" in src and "立即生效" in src
        ok("前端把生效状态显示出来", html_has)

        print("[9] 不能热更新的字段只告警，不拆连接")
        bot_src = BOT.read_text(encoding="utf-8")
        ok("有 _RESTART_ONLY_FIELDS 白名单", "_RESTART_ONLY_FIELDS" in bot_src)
        for field in ("room_display_id", "storage.sqlite_path", "account_uid"):
            ok(f"{field} 在需重启名单里", field in bot_src)
        ok("改了需重启字段时日志点名", "需要重启房间" in bot_src)
        ok("热重载后同步时区", "set_bot_timezone" in bot_src)
        ok("热重载后同步唤醒词", "_set_wake_word" in bot_src)
        ok("心跳里会调 _maybe_reload_config", "_maybe_reload_config()" in bot_src)

        print("[10] 两个构造点都要传 config_path")
        for rel in ("app/main.py", "app/process_manager.py"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            ok(f"{rel} 传了 config_path", "config_path=" in text)

        print("[11] 界面：停止按钮 / 生效提示 / 停完核对结果")
        stop_btn = [ln for ln in src.splitlines() if "停止此机器人" in ln]
        ok("详情页有「停止此机器人」按钮",
           bool(stop_btn) and 'v-if="false"' not in stop_btn[0]
           and 'stopRoom(' in stop_btn[0], stop_btn[0][:90] if stop_btn else "找不到")
        ok("前端停完会核对房间状态并在仍在运行时告警",
           "仍在运行" in src and "status === 'running'" in src)
        ok("不再提示「需重启才能生效」（热重载后这话已不成立）",
           "更改配置后需重启机器人才能生效" not in src)

        print("[12] 真 HTTP：保存配置返回 hot_applied，停止返回 persist_warning")
        fails.extend(_http_checks(tmp))
        return 0
    finally:
        for r in (robot, robot2):
            if r is not None:
                try:
                    r.store.close()
                except Exception:  # noqa: BLE001
                    pass
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    rc = main()
    print()
    if fails:
        print(f"FAILED {len(fails)} 项: {fails[:8]}")
        sys.exit(1)
    print("LIVE CONFIG RELOAD OK")
    sys.exit(0)
