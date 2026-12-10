"""「改了设置到底有没有用」—— 把这一类 bug 固化成门禁。

用户反馈：*我点了停止或者更改设置都没用啊，还会一直发弹幕欢迎之类的*

上一轮查出来的根因是「配置有两份事实来源」。修完那一层之后**继续挖**，
又找出 5 处同类的「看起来改了、实际没生效」，全部在这里做成断言：

  [1] 「设置」页保存的全局配置只写根 config.yaml —— 机器人读的是
      `rooms/<id>/config.yaml`，所以**一个房间都不会生效**（连重启也不会）。
  [2] `_periodic_message_loop` 把 interval/模板抓进局部变量就再也不重读：
      界面上关掉「定时消息」，它继续按老模板、老间隔发弹幕 —— 又一种「还在发」。
      附带：启动时没配模板的话整个任务直接 return，后来配上也不会发。
  [3] `_message_worker` 的发送间隔同理（改大不生效 = 白填，还容易撞 B站 限流）。
  [4] 日志级别是挂 handler 那一刻定死的，热重载改了配置但 handler 不变，
      界面上从 INFO 改 DEBUG 之后日志里一条 DEBUG 都不多。
  [5] 「修改管理员密码」写的是字面量 `users["admin"]`：凭空造一个 admin 管理员，
      原账号密码根本没变（旧密码照样能登），用户设的新密码对自己无效。
      附带：删账号没有任何守卫（能删掉最后一个管理员 / 删自己）。

    ./.venv/Scripts/python.exe scripts/check_settings_take_effect.py
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("AYABOT_NO_AUTOSTART", "1")

import yaml  # noqa: E402

SERVER = ROOT / "app" / "web" / "server.py"
BOT = ROOT / "app" / "bot.py"
PORT = int(os.environ.get("AYABOT_SETTINGS_PORT") or 19894)
fails: list[str] = []


def ok(label: str, cond: bool, extra="") -> None:
    print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
    if not cond:
        fails.append(label)


def build_deploy(tmp: Path, rooms: tuple[str, ...] = ("111111", "222222")) -> Path:
    """搭一个「根 config.yaml + 两个房间各一份 config.yaml」的真实布局。"""
    src = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    src["web_ui"] = dict(src.get("web_ui") or {}, username="ayabot", password="oldpass",
                         api_token="", host="127.0.0.1", port=PORT)
    feats = src.setdefault("features", {})
    feats["welcome_enabled"] = True
    feats["welcome_template"] = "欢迎{uname}"
    feats["welcome_templates_list"] = []
    feats["welcome_templates_for_uids"] = {}
    feats["periodic_message_enabled"] = True
    feats["periodic_message_interval_seconds"] = 600
    feats["periodic_message_template"] = "定时提醒"
    feats["keyword_reply"] = {"enabled": False, "cooldown_seconds": 0, "rules": []}
    root_cfg = tmp / "config.yaml"
    root_cfg.write_text(yaml.safe_dump(src, allow_unicode=True, sort_keys=False),
                        encoding="utf-8")
    for rid in rooms:
        d = tmp / "rooms" / rid
        (d / "data").mkdir(parents=True, exist_ok=True)
        room = yaml.safe_load(yaml.safe_dump(src, allow_unicode=True))
        room.pop("web_ui", None)          # 房间 bot 不读 web_ui，真实部署里也没有
        room["room_display_id"] = int(rid)
        room["anchor_uid"] = 8888
        room["storage"] = {"sqlite_path": "data/bot.db"}
        room["features"]["welcome_enabled"] = True
        (d / "config.yaml").write_text(
            yaml.safe_dump(room, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return root_cfg


def http(path: str, method: str = "GET", body: dict | None = None,
         cookie: str = "", port: int | None = None) -> tuple[int, str, str]:
    p = port or PORT
    data = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json"}
    if cookie:
        h["Cookie"] = cookie
    req = urllib.request.Request(f"http://127.0.0.1:{p}{path}", method=method,
                                 data=data, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            ck = r.headers.get("Set-Cookie") or ""
            return r.status, r.read().decode("utf-8", "replace"), ck.split(";")[0]
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace"), ""


# ─────────────────────────── [1] 全局配置要落到每个房间 ───────────────────────
def check_general_config(tmp: Path) -> None:
    import uvicorn

    from app.config import load_config
    from app.web import server as srv

    print("[1] 「设置」页的全局配置必须落到每个房间的 config.yaml")
    root_cfg = build_deploy(tmp)
    srv.init_app(load_config(str(root_cfg)), config_path=str(root_cfg))
    if not str(srv._ROOMS_BASE_DIR).startswith(str(tmp)):
        ok("base_dir 隔离", False, srv._ROOMS_BASE_DIR)
        return
    srv._rate_limited = lambda ip: False

    server = uvicorn.Server(uvicorn.Config(srv.app, host="127.0.0.1", port=PORT,
                                          log_level="error"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    for _ in range(120):
        if server.started:
            break
        time.sleep(0.25)
    # 服务没起来时必须**明确报红**，不能靠后续 urllib 抛栈：
    # 批量跑的门禁里端口偶尔被前一个检查的 TIME_WAIT 占着，那种情况下
    # 整个脚本崩掉会让人以为是产品坏了。
    if not server.started:
        ok("测试服务能在 19894 起来（端口被占会红在这里）", False, "uvicorn 未启动")
        return
    try:
        code, _b, ck = http("/api/login", "POST",
                            {"username": "ayabot", "password": "oldpass"})
        ok("登录成功", code == 200, code)
        body = {"features": {"welcome_enabled": False,
                             "welcome_template": "全局改过的{uname}"}}
        code, resp, _ = http("/api/general_config", "POST", body, cookie=ck)
        ok("保存全局配置 200", code == 200, f"{code} {resp[:100]}")
        data = {}
        try:
            data = json.loads(resp)
        except Exception:  # noqa: BLE001
            pass
        ok("返回里点名应用到了几个房间", int(data.get("applied_rooms") or 0) == 2,
           data.get("applied_rooms"))

        for rid in ("111111", "222222"):
            room = yaml.safe_load(
                (tmp / "rooms" / rid / "config.yaml").read_text(encoding="utf-8"))
            ok(f"房间 {rid} 的 welcome_enabled 真的变成 false",
               room["features"]["welcome_enabled"] is False,
               room["features"]["welcome_enabled"])
            ok(f"房间 {rid} 的欢迎词也更新了",
               room["features"]["welcome_template"] == "全局改过的{uname}",
               room["features"]["welcome_template"])

        # 房间 bot 真的读到新值（不是只改了盘）
        from app.bot import LiveRobot
        room_cfg = str(tmp / "rooms" / "111111" / "config.yaml")

        class _A:
            status = "ok"
            def write_status(self, *a, **k): pass
            def mark_needs_login(self, *a, **k): pass
            async def stop(self, *a, **k): return None

        robot = LiveRobot(config=load_config(room_cfg), credential=object(),
                          auth=_A(), config_path=room_cfg)
        ok("房间 bot 读到的是关掉后的配置",
           robot.config.features.welcome_enabled is False,
           robot.config.features.welcome_enabled)
        robot.store.close()

        # web_ui 段不该被写进房间配置（房间 bot 不读它）
        room = yaml.safe_load((tmp / "rooms" / "111111" / "config.yaml").read_text(
            encoding="utf-8"))
        ok("没有把 web_ui 段塞进房间配置", "web_ui" not in room,
           room.get("web_ui"))

        # ── 反向保护：房间自己定制过的字段不许被全局保存覆盖 ──
        # 真实场景：用户两个房间，房间 222222 单独改过欢迎词（女友的直播间），
        # 在「设置」页改个致谢开关不该把它的欢迎词冲掉。
        print("[1b] 房间单独定制过的字段不许被全局保存覆盖")
        raw222 = yaml.safe_load(
            (tmp / "rooms" / "222222" / "config.yaml").read_text(encoding="utf-8"))
        raw222["features"]["welcome_template"] = "222 专属欢迎词{uname}"
        raw222["features"]["welcome_enabled"] = True   # 也和全局不同
        (tmp / "rooms" / "222222" / "config.yaml").write_text(
            yaml.safe_dump(raw222, allow_unicode=True, sort_keys=False), encoding="utf-8")

        body2 = {"features": {"welcome_enabled": False,
                              "welcome_template": "全局第二次{uname}",
                              "thanks_enabled": True}}
        code, resp, _ = http("/api/general_config", "POST", body2, cookie=ck)
        ok("第二次保存 200", code == 200, f"{code} {resp[:100]}")
        d2 = {}
        try:
            d2 = json.loads(resp)
        except Exception:  # noqa: BLE001
            pass
        skipped = d2.get("skipped_rooms") or []
        ok("定制过的房间被报告为「跳过」",
           any(s.get("room_id") == "222222" for s in skipped), skipped)

        r222 = yaml.safe_load(
            (tmp / "rooms" / "222222" / "config.yaml").read_text(encoding="utf-8"))
        ok("222 的专属欢迎词没被覆盖",
           r222["features"]["welcome_template"] == "222 专属欢迎词{uname}",
           r222["features"]["welcome_template"])
        ok("222 的 welcome_enabled 也没被覆盖",
           r222["features"]["welcome_enabled"] is True,
           r222["features"]["welcome_enabled"])
        ok("但没定制过的 thanks_enabled 跟随了全局",
           r222["features"]["thanks_enabled"] is True,
           r222["features"]["thanks_enabled"])

        r111 = yaml.safe_load(
            (tmp / "rooms" / "111111" / "config.yaml").read_text(encoding="utf-8"))
        ok("111（全部跟随全局）拿到了第二次的值",
           r111["features"]["welcome_template"] == "全局第二次{uname}"
           and r111["features"]["welcome_enabled"] is False,
           (r111["features"]["welcome_template"], r111["features"]["welcome_enabled"]))

        # 配置写坏的房间要被点名，而不是静默跳过
        (tmp / "rooms" / "222222" / "config.yaml").write_text("features: [\n", encoding="utf-8")
        code, resp, _ = http("/api/general_config", "POST", body, cookie=ck)
        data = {}
        try:
            data = json.loads(resp)
        except Exception:  # noqa: BLE001
            pass
        bad = data.get("failed_rooms") or []
        ok("坏配置的房间出现在 failed_rooms 里",
           any(r.get("room_id") == "222222" for r in bad), bad)
    finally:
        server.should_exit = True
        th.join(timeout=10)


# ─────────────────────────── [2] 定时消息必须重读配置 ─────────────────────────
class _StopLoop(Exception):
    pass


async def _drive_periodic(robot, steps: int, on_sleep=None) -> list[str]:
    """跑 `_periodic_message_loop` 若干轮：sleep 变成「推进假时钟」，不真等。"""
    import app.bot as botmod

    clock = {"t": robot._now_ts()}
    robot._now_ts = lambda: clock["t"]          # type: ignore[assignment]
    n = {"i": 0}

    async def fake_sleep(_secs: float) -> None:
        n["i"] += 1
        if on_sleep is not None:
            on_sleep(n["i"])
        clock["t"] += 60.0
        await asyncio.sleep(0)
        if n["i"] >= steps:
            raise _StopLoop

    real_asyncio = botmod.asyncio
    botmod.asyncio = type("A", (), {"sleep": staticmethod(fake_sleep),
                                    "QueueEmpty": real_asyncio.QueueEmpty})  # type: ignore[assignment]
    try:
        try:
            await robot._periodic_message_loop()
        except _StopLoop:
            pass
    finally:
        botmod.asyncio = real_asyncio  # type: ignore[assignment]
        del robot._now_ts
    return _drain(robot)


def _drain(robot) -> list[str]:
    out = []
    while True:
        try:
            out.append(robot._msg_queue.get_nowait().text)
        except asyncio.QueueEmpty:
            break
    return out


def check_periodic(tmp: Path) -> None:
    from app.bot import LiveRobot
    from app.config import load_config

    print("[2] 定时消息：关掉之后不许再发（不用重启）")
    room_cfg = tmp / "rooms" / "111111" / "config.yaml"
    raw = yaml.safe_load(room_cfg.read_text(encoding="utf-8"))
    raw["features"]["periodic_message_enabled"] = True
    raw["features"]["periodic_message_interval_seconds"] = 30
    raw["features"]["periodic_message_template"] = "提醒A"
    room_cfg.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False),
                        encoding="utf-8")

    class _A:
        status = "ok"
        def write_status(self, *a, **k): pass
        def mark_needs_login(self, *a, **k): pass
        async def stop(self, *a, **k): return None

    def make():
        return LiveRobot(config=load_config(str(room_cfg)), credential=object(),
                         auth=_A(), config_path=str(room_cfg))

    robot = make()
    robot._danmaku = object()          # 假装在直播
    got = asyncio.run(_drive_periodic(robot, steps=3))
    ok("开着的时候会发定时消息", bool(got), got)
    ok("发的是配置里那条", all(t == "提醒A" for t in got), got)

    # 跑到第 2 轮时把配置关掉（模拟用户在界面保存）
    raw["features"]["periodic_message_enabled"] = False
    room_cfg.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False),
                        encoding="utf-8")
    robot2 = make()
    robot2._danmaku = object()
    robot2._maybe_reload_config()

    def turn_off_after_first_sleep(i: int) -> None:
        if i == 1:
            pass  # 配置在进入循环前就已经关了

    got2 = asyncio.run(_drive_periodic(robot2, steps=4, on_sleep=turn_off_after_first_sleep))
    ok("关掉之后一条都不发", got2 == [], got2)

    # 运行中把配置改成关闭：同一次运行内也不该继续发
    raw["features"]["periodic_message_enabled"] = True
    room_cfg.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False),
                        encoding="utf-8")
    robot3 = make()
    robot3._danmaku = object()

    def flip_off(i: int) -> None:
        if i == 2:
            robot3.config.features.periodic_message_enabled = False

    got3 = asyncio.run(_drive_periodic(robot3, steps=6, on_sleep=flip_off))
    ok("运行中关掉：只发关掉之前的那几条", len(got3) <= 2, got3)
    ok("关掉之后确实停了（后 4 轮没消息）", len(got3) < 6, len(got3))

    for r in (robot, robot2, robot3):
        try:
            r.store.close()
        except Exception:  # noqa: BLE001
            pass


# ─────────────────────────── [3][4] 结构 + 日志级别 ───────────────────────────
def check_intervals_and_loglevel() -> None:
    from app.logutil import install_tracked, set_room_log_level

    print("[3] 发送间隔必须每轮现读配置")
    src = BOT.read_text(encoding="utf-8")
    worker = src[src.index("async def _message_worker"):]
    worker = worker[:worker.index("async def _is_fatal_send_error")] \
        if "async def _is_fatal_send_error" in worker else worker[:6000]
    _has = "_cfg_min = max(getattr(self.config.rate_limit, \"send_interval_seconds\"" in worker
    ok("_message_worker 里有「每轮读 send_interval_seconds」的赋值", _has,
       "" if _has else "找不到每轮读取 —— 改发送间隔又要重启才生效")
    ok("退避期间不会被配置值降回去",
       "current_interval = max(current_interval, _cfg_min)" in worker)

    print("[4] 日志级别改了要立刻生效")
    tmp = Path(tempfile.mkdtemp(prefix="loglvl_"))
    try:
        lp = tmp / "bot.log"
        install_tracked("333333", lp, level=logging.INFO)
        ok("改成 DEBUG 返回 True", set_room_log_level("333333", logging.DEBUG) is True)
        from app.logutil import _INSTALLED
        levels = [h.level for h in _INSTALLED.get("333333", [])]
        ok("handler 的级别确实变成了 DEBUG", bool(levels) and all(l == logging.DEBUG for l in levels),
           levels)
        ok("降到 DEBUG 后根 logger 也被放开",
           logging.getLogger().level <= logging.DEBUG,
           logging.getLogger().level)
        from app.logutil import drop_tracked
        drop_tracked("333333")
        ok("没挂 handler 的房间返回 False", set_room_log_level("999999", logging.INFO) is False)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # 热重载里必须**真的调用**它。只查字符串不够：`from app.logutil import
    # set_room_log_level` 这一行本身就包含这个名字，把调用改成 `if False:` 之后
    # 字符串断言仍然通过（反向验证时实测到的假绿）。
    import ast as _ast
    tree = _ast.parse(BOT.read_text(encoding="utf-8"))
    reload_fn = next((n for n in _ast.walk(tree)
                      if isinstance(n, _ast.FunctionDef) and n.name == "reload_config"),
                     None)
    ok("找到 reload_config", reload_fn is not None)
    called = False
    if reload_fn is not None:
        for node in _ast.walk(reload_fn):
            if isinstance(node, _ast.Call):
                fn = node.func
                name = fn.attr if isinstance(fn, _ast.Attribute) else getattr(fn, "id", "")
                if name == "set_room_log_level":
                    called = True
    ok("reload_config 里真的调了 set_room_log_level", called,
       "" if called else "日志级别改了不会生效")


# ─────────────────────────── [5][6][7] 账号/密码 ─────────────────────────────
def check_accounts(tmp: Path) -> None:
    import uvicorn

    from app.config import load_config
    from app.web import server as srv

    print("[5] 「修改管理员密码」改的是当前用户，不是凭空造一个 admin")
    tmp.mkdir(parents=True, exist_ok=True)
    root_cfg = build_deploy(tmp, rooms=("444444",))
    srv._SESSIONS.clear()
    srv.init_app(load_config(str(root_cfg)), config_path=str(root_cfg))
    srv._rate_limited = lambda ip: False
    users_path = Path(srv._ROOMS_BASE_DIR) / "data" / "users.json"

    p = PORT + 1
    server = uvicorn.Server(uvicorn.Config(srv.app, host="127.0.0.1", port=p,
                                          log_level="error"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    up = False
    for _ in range(160):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{p}/api/me", timeout=1):
                up = True
                break
        except urllib.error.HTTPError:
            up = True
            break
        except Exception:  # noqa: BLE001
            time.sleep(0.25)
    ok("测试服务起来了", up, p)
    try:
        code, _b, ck = http("/api/login", "POST",
                            {"username": "ayabot", "password": "oldpass"}, port=p)
        ok("旧密码能登录", code == 200, code)
        code2, _b2, ck2 = http("/api/login", "POST",
                               {"username": "ayabot", "password": "oldpass"}, port=p)
        ok("第二台设备也登录成功", code2 == 200, code2)

        code, resp, _ = http("/api/users/admin_password", "POST",
                             {"password": "newpass999"}, cookie=ck, port=p)
        ok("改密码 200", code == 200, f"{code} {resp[:100]}")
        users = json.loads(users_path.read_text(encoding="utf-8"))
        ok("没有凭空多出 admin 账号", "admin" not in users, list(users))

        code, _b, _ = http("/api/login", "POST",
                           {"username": "ayabot", "password": "newpass999"}, port=p)
        ok("新密码能登录", code == 200, code)
        code, _b, _ = http("/api/login", "POST",
                           {"username": "ayabot", "password": "oldpass"}, port=p)
        ok("旧密码不能再登录", code == 403, code)

        code, _b, _ = http("/api/me", "GET", cookie=ck2, port=p)
        ok("另一台设备的会话被踢了", code == 401, code)
        code, _b, _ = http("/api/me", "GET", cookie=ck, port=p)
        ok("当前会话仍然有效", code == 200, code)

        print("[6] 删掉的默认账号不许在重启时复活")
        users = json.loads(users_path.read_text(encoding="utf-8"))
        users["keeptwo"] = {"password_hash": users["ayabot"]["password_hash"],
                            "role": "admin", "allowed_rooms": []}
        users.pop("ayabot", None)
        users_path.write_text(json.dumps(users, ensure_ascii=False), encoding="utf-8")
        srv._init_users()
        after = json.loads(users_path.read_text(encoding="utf-8"))
        ok("被删的 ayabot 没有复活", "ayabot" not in after, list(after))
        ok("其它账号原样保留", "keeptwo" in after, list(after))

        print("[6b] 全新安装：只有默认弱口令才要求改密码")
        # 以前 `_init_users` 对任何账号都置 must_reset_password=True，用户自己在
        # config.yaml 里设的密码也会被要求改 —— 前端卡在改密码页，房间列表永不出现。
        for pw, expect in (("oldpass", False), ("123456", True)):
            srv.AUTH_USER, srv.AUTH_PASS = "ayabot", pw
            if users_path.exists():
                users_path.unlink()
            srv._init_users()
            got = json.loads(users_path.read_text(encoding="utf-8"))
            flag = got.get("ayabot", {}).get("must_reset_password", False)
            ok(f"密码 {pw} → must_reset_password={expect}", flag is expect, flag)
        srv.AUTH_USER, srv.AUTH_PASS = "ayabot", "newpass999"

        print("[7] 删账号守卫")
        # **不能删掉当前登录的账号**：实时权限校验上线后，删掉自己的账号会让当前
        # 会话立刻失效（那是正确行为），后面的断言会全部 401。所以保留当前会话账号，
        # 另造几个目标账号来测。
        users_path.write_text(json.dumps({}, ensure_ascii=False), encoding="utf-8")
        srv._init_users()
        users = json.loads(users_path.read_text(encoding="utf-8"))
        users["admin2"] = {"password_hash": users["ayabot"]["password_hash"],
                           "role": "admin", "allowed_rooms": []}
        users["plain1"] = {"password_hash": users["ayabot"]["password_hash"],
                           "role": "user", "allowed_rooms": []}
        users_path.write_text(json.dumps(users, ensure_ascii=False, indent=2),
                              encoding="utf-8")
        srv._USERS_LIVE_CACHE.update({"mtime": -1.0, "size": -1})

        code, resp, _ = http("/api/users/plain1", "DELETE", cookie=ck, port=p)
        ok("users 接口：能删普通账号", code == 200, f"{code} {resp[:80]}")
        code, resp, _ = http("/api/users/nobody-here", "DELETE", cookie=ck, port=p)
        ok("删不存在的账号回 404", code == 404, f"{code} {resp[:80]}")
        code, resp, _ = http("/api/admin/users/admin2", "DELETE", cookie=ck, port=p)
        ok("admin 接口：有别的管理员时可以删", code == 200, f"{code} {resp[:80]}")

        # 「不能删自己」必须走 HTTP（守卫要靠 request 里的 session 才知道「我是谁」）
        code, resp, _ = http("/api/users/ayabot", "DELETE", cookie=ck, port=p)
        ok("HTTP 拦住删自己", code == 400, f"{code} {resp[:90]}")
        ok("拦住的原因是「当前登录」", "当前登录" in resp, resp[:90])

        # 目标不是自己、且管理员总数只有 1 → 也必须拦
        users = json.loads(users_path.read_text(encoding="utf-8"))
        users["solo"] = {"password_hash": users["ayabot"]["password_hash"],
                         "role": "admin", "allowed_rooms": []}
        users["ayabot"]["role"] = "user"
        users_path.write_text(json.dumps(users, ensure_ascii=False, indent=2),
                              encoding="utf-8")
        srv._USERS_LIVE_CACHE.update({"mtime": -1.0, "size": -1})
        g2 = srv._guard_user_deletion("solo")
        b2 = json.loads(getattr(g2, "body", b"{}") or b"{}")
        ok("最后一个管理员（不是自己）也拦住", g2 is not None and g2.status_code == 400,
           getattr(g2, "status_code", None))
        ok("拦住的原因是「最后一个管理员」", "最后一个管理员" in str(b2.get("error", "")),
           b2.get("error"))
    finally:
        server.should_exit = True
        th.join(timeout=10)


# ─────────────────────────── [8] 前端引用的路由都存在 ─────────────────────────
def check_frontend_routes() -> None:
    from fastapi.routing import APIRoute

    from app.web import server as srv

    print("[8] 前端 fetch 的每个 /api 路径都有后端路由")
    src = SERVER.read_text(encoding="utf-8")
    raw = re.findall(r"fetch\(\s*[`'\"](/api/[^`'\"]*)[`'\"]", src)

    def norm(u: str) -> str:
        """把两种占位写法都归一成 X：后端 `/api/x/{room_id}`、前端 `/api/x/${rid}`。"""
        # 先处理 ${...}（前端），再处理 {param}（后端）；顺序反了会留下 `$X`
        u = re.sub(r"(?<=/)\$\{[^}]*\}", "X", u)
        u = re.sub(r"\$\{[^}]*\}", "", u)
        u = re.sub(r"\{[^}]+\}", "X", u)
        u = u.split("?")[0].rstrip("/")
        return u

    front = set()
    for u in raw:
        n = norm(u)
        if n and not n.endswith("/api"):
            front.add(n)
    routes = {norm(r.path) for r in srv.app.routes if isinstance(r, APIRoute)}
    missing = sorted(f for f in front if f not in routes)
    ok("没有「前端调用但后端不存在」的接口", not missing, missing)


def check_no_blocking_config_write() -> None:
    """保存配置这类接口不许在事件循环里直接做同步配置写。

    实测（探针 `probe_lag.py`，6 个房间，10ms ticker 测事件循环最大停顿）：

        POST /api/general_config（1 根 + 6 房间）
            修之前：请求 192 ms，**事件循环停顿 195 ms**
            修之后：请求 147 ms，事件循环停顿 28 ms（≈ 基线噪音）
        POST /api/rooms/<id>/config（单房间）
            修之前停顿 27 ms → 修之后 23 ms

    exe 模式下 WebUI 和所有房间机器人共用**一条**事件循环：那 195 ms 里所有房间的
    弹幕处理、心跳写入、消息发送全部停摆；心跳超时还会让守护进程把房间判成假死并重启。
    所以「一次写多份配置」的接口必须 `asyncio.to_thread`。
    """
    import ast as _ast

    src = SERVER.read_text(encoding="utf-8")
    tree = _ast.parse(src)

    #: 这些函数会做「读全文 YAML → dump → 写」，一次调用 5~30 ms，乘以房间数就爆表
    BLOCKING = {"_save_cfg_or_error", "_apply_general_to_rooms",
                "_apply_config_to_running_bot", "update_config_from_dict"}

    def call_name(node: _ast.AST) -> str:
        if isinstance(node, _ast.Call):
            fn = node.func
            return fn.attr if isinstance(fn, _ast.Attribute) else getattr(fn, "id", "")
        return ""

    checked = 0
    for fn_name in ("api_save_general_config", "api_save_room_config",
                    "api_room_config_import"):
        fn = next((n for n in _ast.walk(tree)
                   if isinstance(n, _ast.AsyncFunctionDef) and n.name == fn_name), None)
        if fn is None:
            ok(f"找到 {fn_name}", False, "找不到这个接口")
            continue
        checked += 1
        # 判断「阻塞调用到底在不在线程里」不能只比对名字：
        # `api_save_general_config` 的阻塞调用写在内部函数 `_do_save()` 里，
        # 而 `_do_save` 本身是 `to_thread(_do_save)` 的参数 —— 那是安全的。
        # 所以按 **AST 行号区间** 算：把 to_thread 直接引用的函数体区间收集起来，
        # 落在区间内的阻塞调用算「已隔离」。
        safe_spans: list[tuple[int, int]] = []
        for node in _ast.walk(fn):
            if not (isinstance(node, _ast.Call) and call_name(node) == "to_thread"):
                continue
            for arg in node.args:
                name = call_name(arg) or (arg.id if isinstance(arg, _ast.Name) else "")
                # to_thread(_do_save) → 找到同名的内部函数，取它的行号区间
                inner = next((n for n in _ast.walk(fn)
                              if isinstance(n, (_ast.FunctionDef, _ast.AsyncFunctionDef))
                              and n.name == name), None) if name else None
                if inner is not None and getattr(inner, "end_lineno", None):
                    safe_spans.append((inner.lineno, inner.end_lineno))
                elif getattr(arg, "end_lineno", None):
                    safe_spans.append((arg.lineno, arg.end_lineno))

        def in_thread(node: _ast.AST) -> bool:
            ln = getattr(node, "lineno", -1)
            return any(a <= ln <= b for a, b in safe_spans)

        direct: set[str] = set()
        for node in _ast.walk(fn):
            if isinstance(node, _ast.Call) and call_name(node) in BLOCKING \
                    and not in_thread(node):
                direct.add(call_name(node))
        ok(f"{fn_name} 把阻塞的配置写丢进 to_thread", not direct,
           f"直接调用了 {sorted(direct)}（会让所有房间卡住）")
    ok("至少检查到 3 个写配置的接口", checked == 3, checked)

    # 反向兜底：全局配置保存必须声明「一次会写几个房间」这条注释在
    gen = next((n for n in _ast.walk(tree)
                if isinstance(n, _ast.AsyncFunctionDef)
                and n.name == "api_save_general_config"), None)
    seg = (_ast.get_source_segment(src, gen) or "") if gen is not None else ""
    ok("全局配置保存有 to_thread 包裹", "to_thread" in seg,
       "" if "to_thread" in seg else "又回到事件循环里写了")


def check_permission_revocation(tmp: Path) -> None:
    """管理员改了别人的权限/删了账号，对方**当前会话**必须立刻失效。

    session 里存的是登录那一刻的 `(expiry, username, role, allowed_rooms)`，
    而 `_touch_session` 每次活跃请求都续期 —— 只要用户一直在用，会话永不自然过期。
    实测（修之前，真 uvicorn）：

        撤销主播的房间授权 → 旧会话仍能读该房间的排行（200，期望 403）
        把管理员降级成 user → 旧会话仍能读 /api/general_config 明文密钥（200）
        直接删掉账号         → 旧会话 /api/me 仍然 200

    修法：session 只负责「你是谁」，「你能做什么」每次实时查 users.json
    （`_live_users()` 按 mtime+size 缓存，文件变了才真读盘）。
    """
    import uvicorn

    from app.config import load_config
    from app.web import server as srv

    print("[14] 权限撤销 / 降级 / 删账号，旧会话必须立刻失效")
    tmp.mkdir(parents=True, exist_ok=True)
    root_cfg = build_deploy(tmp, rooms=("800001", "800002"))
    srv._SESSIONS.clear()
    srv.init_app(load_config(str(root_cfg)), config_path=str(root_cfg))
    srv._rate_limited = lambda ip: False
    users_path = Path(srv._ROOMS_BASE_DIR) / "data" / "users.json"
    users = json.loads(users_path.read_text(encoding="utf-8"))
    users["anchorX"] = {"password_hash": srv._hash_password("anchor123"),
                        "role": "streamer", "allowed_rooms": ["800001"]}
    users_path.write_text(json.dumps(users, ensure_ascii=False, indent=2), encoding="utf-8")

    p = PORT + 2
    server = uvicorn.Server(uvicorn.Config(srv.app, host="127.0.0.1", port=p,
                                          log_level="error"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    for _ in range(160):
        if server.started:
            break
        time.sleep(0.25)
    if not server.started:
        ok("测试服务能在 %d 起来" % p, False, "uvicorn 未启动")
        return
    try:
        def call(path: str, method: str = "GET", cookie: str = "",
                 body: dict | None = None) -> tuple[int, str]:
            data = json.dumps(body).encode() if body is not None else None
            h = {"Content-Type": "application/json"}
            if cookie:
                h["Cookie"] = cookie
            req = urllib.request.Request(f"http://127.0.0.1:{p}{path}", method=method,
                                         data=data, headers=h)
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    ck = r.headers.get("Set-Cookie") or ""
                    return r.status, (ck.split(";")[0] if ck else "")
            except urllib.error.HTTPError as e:
                return e.code, ""

        def relogin(user: str, pw: str) -> str:
            return call("/api/login", "POST", body={"username": user, "password": pw})[1]

        anchor_ck = relogin("anchorX", "anchor123")
        ok("主播能登录", bool(anchor_ck))
        ok("授权房间可访问", call("/api/rooms/800001/ranking", cookie=anchor_ck)[0] == 200)
        ok("未授权房间被拦", call("/api/rooms/800002/ranking", cookie=anchor_ck)[0] == 403)

        users = json.loads(users_path.read_text(encoding="utf-8"))
        users["anchorX"]["allowed_rooms"] = []
        users_path.write_text(json.dumps(users, ensure_ascii=False, indent=2),
                              encoding="utf-8")
        ok("撤销授权后旧会话立刻拿不到该房间",
           call("/api/rooms/800001/ranking", cookie=anchor_ck)[0] == 403)

        admin_ck = relogin("ayabot", "oldpass")
        ok("管理员能读全局配置（含密钥）",
           call("/api/general_config", cookie=admin_ck)[0] == 200)
        users = json.loads(users_path.read_text(encoding="utf-8"))
        users["ayabot"]["role"] = "user"
        users_path.write_text(json.dumps(users, ensure_ascii=False, indent=2),
                              encoding="utf-8")
        ok("降级成 user 后旧会话立刻读不到密钥接口",
           call("/api/general_config", cookie=admin_ck)[0] == 403)

        # ── 删账号：必须**每一个**接口都 401，不是只有 /api/me ──
        # 注意顺序：`_user_role` 一旦判定账号被删就会 pop 掉会话，之后所有探测都
        # 只是「token 不存在」→ 全是 401，**断言变成平凡真**（反向验证实测假绿）。
        # 所以这里另造一个账号，先跑探测，最后才验 /api/me。
        #
        # 这几条是**端到端**断言（中间件 + 每个端点各自的鉴权都可能兜住），
        # 不绑定某一个函数 —— 实测把 `_check_auth` 里的账号校验拿掉，它们仍然是
        # 401（端点自己会查）。留着是因为「删账号后任何接口都不能 200」是用户
        # 能看见的结论，任何一层被改坏都该在这里报出来。
        users = json.loads(users_path.read_text(encoding="utf-8"))
        users["anchorY"] = {"password_hash": srv._hash_password("anchorY123"),
                            "role": "streamer", "allowed_rooms": ["800001"]}
        users_path.write_text(json.dumps(users, ensure_ascii=False, indent=2),
                              encoding="utf-8")
        anchorY_ck = relogin("anchorY", "anchorY123")
        ok("anchorY 能登录且能访问授权房间",
           bool(anchorY_ck) and call("/api/rooms/800001/ranking", cookie=anchorY_ck)[0] == 200)

        users = json.loads(users_path.read_text(encoding="utf-8"))
        users.pop("anchorY", None)
        users.pop("anchorX", None)
        users_path.write_text(json.dumps(users, ensure_ascii=False, indent=2),
                              encoding="utf-8")
        for probe_path in ("/api/me",
                           "/api/danmaku_log?room_id=800001",
                           "/api/rooms/800001/danmaku/dates",
                           "/api/templates"):
            code = call(probe_path, cookie=anchorY_ck)[0]
            ok(f"删账号后 {probe_path.split('?')[0]} 必须是 401", code == 401, code)
        ok("anchorX（更早被撤权的）旧会话同样失效",
           call("/api/me", cookie=anchor_ck)[0] == 401)

        # users.json 一时读不到（正在 os.replace / 被杀毒软件锁住）≠ 账号被删。
        # 这时必须沿用会话快照，否则一次瞬时读失败会把所有已登录设备踢下线，
        # 而重新登录同样要读这个文件 —— 可恢复的抖动放大成全员锁死。
        admin_ck2 = relogin("ayabot", "oldpass")
        ok("改名前管理员可访问", call("/api/me", cookie=admin_ck2)[0] == 200)
        hidden = users_path.with_name("users.json.hidden")
        users_path.rename(hidden)
        try:
            ok("users.json 读不到时不把人踢下线（沿用会话快照）",
               call("/api/me", cookie=admin_ck2)[0] == 200,
               call("/api/me", cookie=admin_ck2)[0])
            # 这里不能拿 `/api/general_config` 验：上面已经把这个账号降级成 user 了，
            # 快照里的 role 就是 user，403 才是对的。要验的是「身份没被清空」。
            _name, _role, _rooms = srv._user_role(admin_ck2.split("=")[-1])
            ok("读不到时身份也沿用快照（不是降级成匿名）",
               _name == "ayabot", f"{_name}/{_role}")
        finally:
            hidden.rename(users_path)
        ok("文件回来后仍然正常", call("/api/me", cookie=admin_ck2)[0] == 200)
        ok("有「读不到」的告警节流时间戳",
           hasattr(srv, "_USERS_BLIND_WARNED_AT"))

        # 缓存不能「为了实时」变成每个请求都读盘：命中时只 stat 一次
        from app.web import server as _s
        ok("有实时权限缓存", isinstance(getattr(_s, "_USERS_LIVE_CACHE", None), dict))
        ok("_user_role 走实时查表（不是 session 快照）",
           "_live_users()" in (_s.__dict__.get("_user_role").__doc__ or "")
           or "_live_users" in __import__("inspect").getsource(_s._user_role))
    finally:
        server.should_exit = True
        th.join(timeout=10)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="settings_eff_"))
    try:
        check_general_config(tmp)
        print()
        check_periodic(tmp)
        print()
        check_intervals_and_loglevel()
        print()
        check_accounts(tmp / "acct")
        print()
        check_frontend_routes()
        print()
        check_no_blocking_config_write()
        print()
        check_permission_revocation(tmp / "revoke")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print()
    if fails:
        print(f"FAILED {len(fails)} 项: {fails[:8]}")
        return 1
    print("SETTINGS TAKE EFFECT OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
