"""没开播 ≠ 故障：/api/rooms 不许对「没在直播」的房间报弹幕连接异常。

第 46 轮加 `conn_issue` 时漏了判 `live`：`danmaku_task_alive` 在「主播没开播」时
**必然是 False**（压根不该连弹幕），于是每一个没在直播的房间都挂着
「收弹幕的后台任务已经停了 —— 现在不会收到任何弹幕和礼物」的红条。
那是一天里大部分时间的状态，用户会因此学会无视所有横幅 —— 包括真正要紧的
「凭证失效」和「写不进库」。这是**误报**，比漏报更伤：它把告警变成噪音。

同时补上真问题：`_is_room_live()` 里 `except: return False` 让「查不到直播间状态」
和「没开播」无法区分。查不到就不知道该不该连弹幕 → 可能整场都不统计。

用法: ./.venv/Scripts/python.exe scripts/check_offline_no_alarm.py
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import app.process_manager as _pm_iso

SCRATCH = Path("C:/Users/shinshi/AppData/Local/hermes/cache/scratch/offline_alarm")
PORT = 18103
ROOM = "1946287911"
FAILS: list[str] = []
N = {"ok": 0}


def ok(name: str, cond: bool, extra=None) -> None:
    if cond:
        N["ok"] += 1
        print(f"  OK   {name}")
    else:
        FAILS.append(name)
        print(f"  FAIL {name}" + ("" if extra is None else f" -> {extra!r}"))


def heartbeat(**over) -> dict:
    base = {
        "ts": int(time.time()), "status": "running", "live": False,
        "danmaku_connected": False, "danmaku_task_alive": False,
        "event_silent_seconds": -1,
        "gift_seen": 0, "gift_recorded": 0, "gift_dropped_dup": 0,
        "gift_dropped_decode": 0, "gift_decode_fail_age_seconds": -1,
        "dropped_no_uid": 0, "no_uid_age_seconds": -1,
    }
    base.update(over)
    return base


def main() -> int:
    # ── [1] bot 侧：查不到直播间状态必须留痕 ─────────────────
    print("[1] _is_room_live 失败要计数（否则和「没开播」无法区分）")
    from app.bot import LiveRobot
    from app.config import load_config

    if SCRATCH.exists():
        shutil.rmtree(SCRATCH)
    (SCRATCH / "rooms" / ROOM / "data").mkdir(parents=True, exist_ok=True)
    raw = yaml.safe_load((ROOT / "rooms" / ROOM / "config.yaml").read_text(encoding="utf-8"))
    raw["storage"] = {"sqlite_path": "data/bot.db"}
    raw["auth"] = dict(raw.get("auth") or {}, credential_store_path="data/credential.json")
    cfg_path = SCRATCH / "rooms" / ROOM / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    cfg = load_config(str(cfg_path))

    bot = LiveRobot(config=cfg, credential=None, auth=None)

    class _Boom:
        async def get_room_play_info(self):
            raise RuntimeError("bili api -352 风控")

    class _Live:
        async def get_room_play_info(self):
            return {"room_info": {"live_status": 1}}

    class _Offline:
        async def get_room_play_info(self):
            return {"room_info": {"live_status": 0}}

    async def _drive():
        bot.live_room = _Boom()
        r1 = await bot._is_room_live()
        c1 = getattr(bot, "_live_check_fail_count", 0)
        r2 = await bot._is_room_live()
        c2 = getattr(bot, "_live_check_fail_count", 0)
        bot.live_room = _Live()
        r3 = await bot._is_room_live()
        c3 = getattr(bot, "_live_check_fail_count", 0)
        bot.live_room = _Offline()
        r4 = await bot._is_room_live()
        c4 = getattr(bot, "_live_check_fail_count", 0)
        bot.write_heartbeat()
        hb = json.loads((SCRATCH / "rooms" / ROOM / "data" / "bot_status.json")
                        .read_text(encoding="utf-8"))
        return (r1, r2, r3, r4), (c1, c2, c3, c4), hb

    (r1, r2, r3, r4), (c1, c2, c3, c4), hb = asyncio.run(_drive())
    # **三态**：接口失败时返回 None（不知道），不是 False。
    # 返回 False 会让 `_poll_once` 把正在收礼物的连接掐掉 —— 那是「直播开着但
    # 机器人什么都不统计」最隐蔽的一条路径。
    ok("接口失败 -> 返回 None（不知道，不能当成没开播）",
       r1 is None and r2 is None, (r1, r2))
    ok("失败次数累加（1 -> 2）", (c1, c2) == (1, 2), (c1, c2))
    ok("查成功后计数清零", c3 == 0, c3)
    ok("查成功且没开播 -> False 但计数仍是 0（这是正常状态，不是故障）", r4 is False and c4 == 0,
       (r4, c4))
    ok("心跳里有 live_check_fail_count", "live_check_fail_count" in hb, list(hb)[:6])
    ok("心跳里有 live_check_fail_age_seconds", "live_check_fail_age_seconds" in hb)
    # **这条必须用一个「从没失败过」的新实例**。第一版写的是
    # `... >= 0 or True` —— 恒真，就是我自己反复记录的「占位断言」。
    bot2 = LiveRobot(config=cfg, credential=None, auth=None)
    bot2.live_room = _Offline()
    asyncio.run(bot2._is_room_live())
    bot2.write_heartbeat()
    hb2 = json.loads((SCRATCH / "rooms" / ROOM / "data" / "bot_status.json")
                     .read_text(encoding="utf-8"))
    ok("从没失败过时 live_check_fail_age_seconds = -1",
       int(hb2.get("live_check_fail_age_seconds", -2)) == -1,
       hb2.get("live_check_fail_age_seconds"))
    ok("从没失败过时 live_check_fail_count = 0",
       int(hb2.get("live_check_fail_count", -1)) == 0, hb2.get("live_check_fail_count"))
    # 失败过一次之后 age >= 0，且能被 /api/rooms 读成 live_issue
    ok("失败过之后 age >= 0", int(hb.get("live_check_fail_age_seconds", -2)) >= 0,
       hb.get("live_check_fail_age_seconds"))

    # ── [1c] 查不到状态时**绝不能掐断正在收数据的连接** ─────────
    print("[1c] 开播状态未知时必须保持现状（三态的核心）")
    calls: list[str] = []

    async def _fake_start():
        calls.append("start")

    async def _fake_stop():
        calls.append("stop")

    async def _drive_poll():
        b = LiveRobot(config=cfg, credential=None, auth=None)
        b._start_danmaku = _fake_start   # type: ignore[assignment]
        b._stop_danmaku = _fake_stop     # type: ignore[assignment]

        # 场景 A：未知 + 已经连着 -> 不许断开
        b.live_room = _Boom()
        b._danmaku = object()            # 占位：表示「连接存在」
        b._is_live = True
        calls.clear()
        await b._poll_once()
        a_calls = list(calls)
        a_live = b._is_live
        a_ticks = b._live_unknown_ticks

        # 场景 B：未知 + 没连接 -> 也不许去连（不知道该不该连）
        b._danmaku = None
        b._is_live = False
        calls.clear()
        await b._poll_once()
        b_calls = list(calls)

        # 场景 C：明确在播 -> 起连接
        b.live_room = _Live()
        calls.clear()
        await b._poll_once()
        c_calls = list(calls)

        # 场景 D：明确没开播 + 已连接 -> 断开
        b.live_room = _Offline()
        b._danmaku = object()
        calls.clear()
        await b._poll_once()
        d_calls = list(calls)
        return (a_calls, a_live, a_ticks), b_calls, c_calls, d_calls

    (a_calls, a_live, a_ticks), b_calls, c_calls, d_calls = asyncio.run(_drive_poll())
    ok("未知 + 已连接 -> **不断开**（以前会 stop，把正常收礼物的连接掐掉）",
       a_calls == [], a_calls)
    ok("未知时不把 _is_live 改成 False（心跳别乱跳）", a_live is True, a_live)
    ok("未知次数累计", a_ticks == 1, a_ticks)
    ok("未知 + 未连接 -> 也不去连", b_calls == [], b_calls)
    ok("明确在播 -> 起连接", c_calls == ["start"], c_calls)
    ok("明确没开播 + 已连接 -> 断开", d_calls == ["stop"], d_calls)

    # ── [1b] live_status 三种值：轮播也要算「在播」 ────────────
    print("[1b] _extract_live_status：0 未开播 / 1 直播中 / 2 轮播")
    from app.bot import _extract_live_status

    def _shape(n: int) -> dict:
        """**真实的** get_room_play_info 返回形状（2026-11 实测）：

        它是**平铺**的，`live_status` 在顶层，没有 `room_info` 包一层。
        实测三个房间：`1946287911` / `21452505` -> live_status=0，
        `6`（正在直播）-> live_status=1，live_time 是秒级时间戳。
        照「文档里以为的形状」写夹具会测不到真东西。
        """
        return {
            "room_id": 1946287911, "short_id": 0, "uid": 3546775331801924,
            "need_p2p": False, "is_hidden": False, "is_locked": False,
            "is_portrait": False, "live_status": n,
            "hidden_till": 0, "lock_till": 0, "encrypted": False,
            "pwd_verified": False, "live_time": 1794623151 if n else -1,
            "room_shield": 1, "is_sp": 0, "special_type": 0,
            "play_url": "" if not n else "https://example/x.m3u8",
            "all_special_types": [],
        }

    ok("live_status=1（直播中）-> 在播", _extract_live_status(_shape(1)) is True)
    ok("live_status=2（**轮播**）-> 在播（这里以前是 False，整场不统计）",
       _extract_live_status(_shape(2)) is True)
    ok("live_status=0（未开播）-> 不在播", _extract_live_status(_shape(0)) is False)
    # 真实的 get_room_play_info 还带一堆无关字段，不能误判
    ok("无关字段里有 status=1 但没有 live_status -> 仍有判定（保持旧行为）",
       _extract_live_status({"x": {"status": 1}}) is True)
    ok("无关字段里有 status=2 -> 不当成在播（宽松会误判）",
       _extract_live_status({"x": {"status": 2}}) is False)
    ok("同一份数据被包一层 room_info 也认得出（历史包装形状）",
       _extract_live_status({"room_info": _shape(2)}) is True)
    ok("空 / None / 字符串 -> 不在播",
       _extract_live_status({}) is False and _extract_live_status(None) is False
       and _extract_live_status("live_status=1") is False)

    # ── [2] 服务端：没开播不许报弹幕连接异常 ──────────────────
    print("[2] /api/rooms：live=false 时不许报 conn_issue")
    from app.web import server as srv

    srv._ROOMS_BASE_DIR = str(SCRATCH)

    _pm_iso.set_rooms_base_dir(str(SCRATCH))
    srv._ROOM_DB_PATH_CACHE.clear()
    srv._CONFIG_YAML_PATH = str(cfg_path)
    srv._DB_PATH = str(SCRATCH / "rooms" / ROOM / "data" / "bot.db")
    srv._grant_session("tok-adm", "ayabot", "admin", [])
    srv._rate_limited = lambda ip: False  # type: ignore[assignment]
    srv._init_users()
    # 这个检查要真的让房间跑起来（验「没开播别误报红条」必须有心跳），
    # 所以要关掉总闸。前提同样是 base_dir 已隔离，上面那行赋值就是凭据。
    assert str(srv._ROOMS_BASE_DIR).startswith(str(SCRATCH)), \
        f"base_dir 没隔离，不许关总闸：{srv._ROOMS_BASE_DIR}"
    os.environ.pop("AYABOT_NO_AUTOSTART", None)

    import uvicorn

    cfg_server = uvicorn.Config(srv.app, host="127.0.0.1", port=PORT, log_level="critical")
    server = uvicorn.Server(cfg_server)
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(150):
        if getattr(server, "started", False):
            break
        time.sleep(0.1)
    if not server.started:
        print("FAILED: uvicorn 没起来")
        return 1

    data_dir = SCRATCH / "rooms" / ROOM / "data"
    # 等过「延迟 3 秒的 auto_start + cleanup_all_stale_pidfiles」，否则写的
    # bot.pid 会被它删掉（前几轮踩过两次）
    time.sleep(6)
    (SCRATCH / "rooms" / ROOM / "bot.pid").write_text(str(os.getpid()), encoding="utf-8")
    for f in ("auth_status.json", "crash_info.json"):
        q = data_dir / f
        if q.exists():
            q.unlink()

    def room_state(hb: dict) -> dict:
        (data_dir / "bot_status.json").write_text(json.dumps(hb), encoding="utf-8")
        req = urllib.request.Request(f"http://127.0.0.1:{PORT}/api/rooms",
                                     headers={"Cookie": "session=tok-adm"})
        data = json.loads(urllib.request.urlopen(req, timeout=8).read())
        return [x for x in data["rooms"] if x["room_id"] == ROOM][0]

    r = room_state(heartbeat(live=False, danmaku_task_alive=False))
    ok("status 是 running（前提成立，否则断言会平凡通过）", r.get("status") == "running",
       r.get("status"))
    ok("没开播 + 没有弹幕任务 -> **不报** conn_issue", r.get("conn_issue") is None,
       r.get("conn_issue"))
    ok("没开播时不写「弹幕连接不正常」的状态副标题", r.get("status_note") in (None, ""),
       r.get("status_note"))

    r = room_state(heartbeat(live=True, danmaku_task_alive=False))
    ok("在播 + 弹幕任务死了 -> 报 task_dead", (r.get("conn_issue") or {}).get("kind") == "task_dead",
       r.get("conn_issue"))

    r = room_state(heartbeat(live=True, danmaku_task_alive=True, danmaku_connected=True,
                             event_silent_seconds=400))
    ok("在播 + 400 秒没事件 -> 报半开连接（silent）",
       (r.get("conn_issue") or {}).get("kind") == "silent", r.get("conn_issue"))

    r = room_state(heartbeat(live=True, danmaku_task_alive=True, danmaku_connected=True,
                             event_silent_seconds=10))
    ok("在播且连接正常 -> 什么都不报", r.get("conn_issue") is None, r.get("conn_issue"))

    # 老版本机器人写的心跳里没有 live 字段：宁可多报，不要漏报
    old_hb = heartbeat(live=None, danmaku_task_alive=False)
    old_hb.pop("live")
    r = room_state(old_hb)
    ok("心跳缺 live 字段（老版本）-> 仍按旧行为报（不漏报）",
       (r.get("conn_issue") or {}).get("kind") == "task_dead", r.get("conn_issue"))

    # ── [3] 查不到直播间状态要单独提示 ────────────────────────
    print("[3] 查不到直播间状态 -> live_issue")
    r = room_state(heartbeat(live=False, live_check_fail_count=3,
                             live_check_fail_age_seconds=20))
    ok("连续失败 3 次 -> live_issue", (r.get("live_issue") or {}).get("count") == 3,
       r.get("live_issue"))
    ok("副标题说「查不到直播间状态」", r.get("status_note") == "运行中（查不到直播间状态）",
       r.get("status_note"))

    r = room_state(heartbeat(live=False, live_check_fail_count=0,
                             live_check_fail_age_seconds=-1))
    ok("从没失败过 -> 没有 live_issue", r.get("live_issue") is None, r.get("live_issue"))

    r = room_state(heartbeat(live=False, live_check_fail_count=2,
                             live_check_fail_age_seconds=3600))
    ok("一小时前失败过、现在没有 -> 不报（看「最近还在失败吗」）",
       r.get("live_issue") is None, r.get("live_issue"))

    # ── [3c] gift_issue 里的解码失败也按「最近」判定 ──────────
    print("[3c] gift_issue：五天前解码失败过一次不该挂一周红条")
    r = room_state(heartbeat(live=False, gift_seen=9, gift_recorded=9,
                             gift_dropped_decode=1, gift_decode_fail_age_seconds=30))
    ok("刚刚解码失败过 -> 报 gift_issue", r.get("gift_issue") is not None,
       r.get("gift_issue"))
    r = room_state(heartbeat(live=False, gift_seen=9, gift_recorded=9,
                             gift_dropped_decode=1, gift_decode_fail_age_seconds=86400))
    ok("一天前解码失败过、之后一切正常 -> 不报", r.get("gift_issue") is None,
       r.get("gift_issue"))
    r = room_state(heartbeat(live=False, gift_seen=9, gift_recorded=9,
                             gift_dropped_decode=1))
    ok("老版本心跳没有 age 字段 -> 保持旧行为（报，不漏）",
       r.get("gift_issue") is not None, r.get("gift_issue"))

    # ── [3b] 累计型告警也要看「现在还在发生吗」 ────────────────
    print("[3b] bg_restarts 只在最近重建过时才报")
    r = room_state(heartbeat(live=False, bg_restarts=2, bg_restart_age_seconds=30))
    ok("刚刚重建过 -> 报 bg_restarts", r.get("bg_restarts") == 2, r.get("bg_restarts"))
    r = room_state(heartbeat(live=False, bg_restarts=2, bg_restart_age_seconds=-1))
    ok("老版本心跳没有 age 字段 -> 保持旧行为（报）", r.get("bg_restarts") == 2,
       r.get("bg_restarts"))
    r = room_state(heartbeat(live=False, bg_restarts=2, bg_restart_age_seconds=86400))
    ok("一天前崩过一次、现在好好的 -> **不再挂黄条**", r.get("bg_restarts") is None,
       r.get("bg_restarts"))
    r = room_state(heartbeat(live=False, bg_restarts=0, bg_restart_age_seconds=-1))
    ok("从没重建过 -> 没有 bg_restarts", r.get("bg_restarts") is None, r.get("bg_restarts"))

    # ── [4] 前端真的会渲染这两条 ──────────────────────────────
    print("[4] 模板里有对应横幅")
    SRC = (ROOT / "app" / "web" / "server.py").read_text(encoding="utf-8")
    ok("live_issue 有横幅", "selectedRoom.live_issue" in SRC)
    ok("横幅解释「可能整场都不去连弹幕」", "整场都不去连弹幕" in SRC)
    ok("conn_issue 横幅仍在（不是把真告警一起删了）", "selectedRoom.conn_issue" in SRC)
    ok("status_note 优先级：心跳停 > 查不到状态 > 连接异常",
       SRC.index('r.get("stale_heartbeat")')
       < SRC.index('r.get("live_issue")') < SRC.index('r.get("conn_issue")'))

    server.should_exit = True
    print()
    if FAILS:
        print(f"FAILED: {len(FAILS)}")
        for f in FAILS:
            print(" -", f)
        return 1
    print(f"OFFLINE NO-ALARM OK ({N['ok']} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
