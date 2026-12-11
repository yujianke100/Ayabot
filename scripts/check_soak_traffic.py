"""浸泡测试：模拟一场真实直播的事件流量，验证「没有一条礼物被静默丢掉」。

为什么需要这个：以前的测试都是**单点**（一条礼物进不进库、一个字段坏不坏）。
用户真正抱怨的形态是「直播开了一晚上，统计少了一截」——
那种问题只有**成批事件 + 跨协议去重 + 连击过滤 + 上舰双事件 + 弹幕裁剪**
同时发生时才会暴露，单点测试一个都覆盖不到。

喂进去的事件按真实 B站 形状构造：
  - SEND_GIFT（普通 1800 条 / 盲盒 900 条）
  - 同样的 300 条再以 SEND_GIFT_V2 推一遍（跨协议重复，必须去重）
  - COMBO_SEND 400 条（连击汇总，**不该**入账）
  - GUARD_BUY + USER_TOAST_MSG 各 50 条（同一次上舰两个事件，只记一条）
  - DANMU_MSG 700 条（弹幕日志上限 500，裁剪只留最新 500）

**不桩 `_record_stat`**：它就是真实写入路径（去重键 + SAVEPOINT + 重试）。
踩过的坑：第一版把它桩成 `lambda: True`，结果 `seen=3000/recorded=2700`
全对、库里 0 行 —— 探针自欺。

    ./.venv/Scripts/python.exe scripts/check_soak_traffic.py
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import shutil
import sys
import tempfile
import time
import tracemalloc
from collections import OrderedDict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import app.process_manager as _pm_iso  # noqa: E402

ROOM = "1946287911"

#: 事件规模。这是一场 4 小时中等人气直播的量级（礼物 2700 / 弹幕 700）。
N_NORMAL = 1800
N_BOX = 900
N_DUP = 300
N_COMBO = 400
N_GUARD = 50
N_DANMAKU_EVERY = 5          # 每 5 个事件插一条弹幕
DANMAKU_CAP = 500

NORMAL_GIFTS = [("辣条", 100), ("小花花", 100), ("小心心", 0), ("情书", 5200)]
BOX_GIFT = ("心动盲盒", 15000)

fails: list[str] = []


def ok(label: str, cond: bool, extra="") -> None:
    print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
    if not cond:
        fails.append(label)


def _make_robot(cfg, store):
    """造一个只有统计链路需要的那部分状态的 LiveRobot（不跑 __init__）。"""
    from app.bot import LiveRobot

    r = LiveRobot.__new__(LiveRobot)
    r.config = cfg
    r.store = store
    r.logger = logging.getLogger("soak")
    r._msg_queue = asyncio.Queue(maxsize=10000)
    r._pending_texts = set()
    r._recent_gifts = {}
    r._recent_guards = {}
    r._recent_danmaku = {}
    r._gift_prune_tick = 0
    r._guard_prune_tick = 0
    r._danmaku_prune_tick = 0
    r._event_counts = {}
    r._unknown_gift_like = set()
    r._dropped_gift_dup = 0
    r._dropped_gift_no_uname = 0
    r._dropped_no_uid = 0
    r._dropped_gift_decode = 0
    r._dropped_stats = 0
    r._last_stat_fail_ts = 0
    r._gift_seen = 0
    r._gift_recorded = 0
    r._last_gift_ts = 0
    r._last_danmaku_ts = 0
    r._chat_contexts = OrderedDict()
    r._last_thanks_ts = {}
    r._last_welcome_ts = {}
    r._keyword_reply_cooldown_ts = {}
    r._last_share_ts = {}
    r._like_counts = {}
    r._blindbox_zero_warned = set()
    r._bot_uid = 0
    r.auth = None
    r._has_control_permission = lambda *a, **k: False
    return r


def _gift_event(uid: int, name: str, num: int, coin: int,
                blind: dict | None = None, tid: str = "") -> dict:
    payload = {
        "uid": uid, "uname": f"用户{uid}", "giftName": name, "num": num,
        "timestamp": int(time.time()), "total_coin": coin * num, "tid": tid,
        "giftId": 1,
    }
    if blind:
        payload["blind_gift"] = blind
    return {"type": "SEND_GIFT", "data": {"cmd": "SEND_GIFT", "data": payload}}


def _build_events(rng: random.Random, uids: list[int]):
    events: list[tuple[str, dict]] = []
    for i in range(N_NORMAL):
        uid = rng.choice(uids)
        name, coin = rng.choice(NORMAL_GIFTS)
        events.append(("normal", _gift_event(
            uid, name, rng.randint(1, 5), coin, tid=f"tid-n-{i}")))
    for i in range(N_BOX):
        uid = rng.choice(uids)
        name, coin = BOX_GIFT
        tip = rng.choice([100, 500, 1000, 5000])
        events.append(("box", _gift_event(
            uid, name, 1, coin, tid=f"tid-b-{i}",
            blind={"original_gift_name": name, "original_gift_price": coin,
                   "gift_tip_price": tip})))
    # 跨协议重复：前 N_DUP 条以 V2 形状再推一遍（tid 相同 → 必须去重）
    for i in range(N_DUP):
        ev = json.loads(json.dumps(events[i][1]))
        ev["data"]["data"]["src_protocol"] = "SEND_GIFT_V2"
        events.append(("dup", ev))
    # COMBO_SEND：连击汇总行，不能入账（真实库里它是 SEND_GIFT 的重复副本）
    for _ in range(N_COMBO):
        uid = rng.choice(uids)
        events.append(("combo", {
            "type": "COMBO_SEND",
            "data": {"cmd": "COMBO_SEND", "data": {
                "uid": uid, "uname": f"用户{uid}", "gift_name": "辣条",
                "gift_num": 10, "total_coin": 1000, "combo_total_coin": 1000,
            }}}))
    # 上舰：同一次上舰 B站 会推两种事件，只能记一条
    for i in range(N_GUARD):
        uid = rng.choice(uids)
        start = 1792218000 + i * 60
        events.append(("guard_buy", {
            "type": "GUARD_BUY",
            "data": {"cmd": "GUARD_BUY", "data": {
                "uid": uid, "username": f"用户{uid}", "guard_level": 3,
                "num": 1, "price": 198000, "gift_name": "舰长",
                "start_time": start}}}))
        events.append(("guard_toast", {
            "type": "USER_TOAST_MSG",
            "data": {"cmd": "USER_TOAST_MSG", "data": {
                "uid": uid, "username": f"用户{uid}", "guard_level": 3,
                "num": 1, "price": 198000, "role_name": "舰长",
                "start_time": start}}}))
    rng.shuffle(events)
    return events


def _danmaku_event(uid: int, idx: int) -> dict:
    return {"type": "DANMU_MSG", "data": {"cmd": "DANMU_MSG", "info": [
        [0, 1, 25, 0, 1700000000000, 0, 0, "", 0, 0],
        f"弹幕内容 {idx} 测试用的一条普通观众发言",
        [uid, f"用户{uid}", 0, 0, 0, 10000, 1, ""],
    ]}}


async def _run(rng: random.Random) -> int:
    from app.config import load_config
    from app.storage import StatsStore

    tmp = Path(tempfile.mkdtemp(prefix="soak_"))
    try:
        (tmp / "data").mkdir(parents=True)
        room = tmp / "rooms" / ROOM
        (room / "data").mkdir(parents=True)
        example = (ROOT / "config.example.yaml").read_text(encoding="utf-8")
        (tmp / "config.yaml").write_text(example, encoding="utf-8")
        (room / "config.yaml").write_text(example, encoding="utf-8")
        (tmp / "data" / "users.json").write_text("{}", encoding="utf-8")
        _pm_iso.set_rooms_base_dir(str(tmp))

        cfg = load_config(str(room / "config.yaml"))
        cfg.storage.sqlite_path = str(room / "data" / "bot.db")
        # 弹幕日志默认关闭（opt-in）。不打开时「0 条入库」是正确的，
        # 所以这里显式打开并给一个小上限来验证裁剪。
        cfg.features.danmaku_log_enabled = True
        cfg.features.danmaku_log_max_entries = DANMAKU_CAP

        store = StatsStore(cfg.storage.sqlite_path)
        robot = _make_robot(cfg, store)

        uids = [10000 + i for i in range(300)]
        events = _build_events(rng, uids)

        # 期望值：**只有盲盒**写 actual_value；普通礼物的金额在读取时按
        # raw_json.total_coin 现算。盲盒的 gift_tip_price 是金瓜子，÷100 = 电池。
        expect_rows = N_NORMAL + N_BOX
        expect_value = 0
        for kind, ev in events:
            if kind == "box":
                expect_value += ev["data"]["data"]["blind_gift"]["gift_tip_price"] // 100

        n_danmaku = 0
        tracemalloc.start()
        t0 = time.time()
        for idx, (kind, ev) in enumerate(events):
            if kind.startswith("guard"):
                await robot._on_guard_buy(ev)
            else:
                await robot._on_gift(ev)
            if idx % N_DANMAKU_EVERY == 0:
                n_danmaku += 1
                await robot._on_danmaku(_danmaku_event(rng.choice(uids), idx))
        elapsed = time.time() - t0
        _cur, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        rows = store._conn.execute(
            "SELECT COUNT(*) FROM gift_events WHERE event_type='SEND_GIFT'"
        ).fetchone()[0]
        value = store._conn.execute(
            "SELECT COALESCE(SUM(actual_value),0) FROM gift_events"
            " WHERE event_type='SEND_GIFT'").fetchone()[0]
        guards = store._conn.execute("SELECT COUNT(*) FROM guard_events").fetchone()[0]
        dm_rows = store._conn.execute("SELECT COUNT(*) FROM danmaku_log").fetchone()[0]

        from app.bot import (_MAX_RECENT_DANMAKU, _MAX_RECENT_GIFTS,
                             _MAX_RECENT_GUARDS)

        print(f"[1] 礼物：{len(events)} 个事件 -> 入库 {rows} 条（{elapsed:.1f}s）")
        ok("条数不多不少（V2 重复被去重、COMBO 不入账）", rows == expect_rows,
           f"{rows} vs {expect_rows}")
        ok("盲盒价值合计一致（电池）", value == expect_value,
           f"{value} vs {expect_value}")
        ok("跨协议重复确实被丢掉", robot._dropped_gift_dup >= N_DUP,
           robot._dropped_gift_dup)
        ok("没有写库失败", robot._dropped_stats == 0, robot._dropped_stats)

        print("[2] 大航海：同一次上舰只记一条")
        ok("50 次上舰 = 50 条", guards == N_GUARD, f"{guards} vs {N_GUARD}")

        print(f"[3] 弹幕：发了 {n_danmaku} 条，上限 {DANMAKU_CAP}")
        ok("按上限裁剪，只留最新的", dm_rows == min(n_danmaku, DANMAKU_CAP),
           f"{dm_rows} vs {min(n_danmaku, DANMAKU_CAP)}")
        ok("确实触发了裁剪（发的比上限多）", n_danmaku > DANMAKU_CAP, n_danmaku)

        print("[4] 内存表都没超上限")
        ok("_recent_gifts", len(robot._recent_gifts) <= _MAX_RECENT_GIFTS,
           len(robot._recent_gifts))
        ok("_recent_guards", len(robot._recent_guards) <= _MAX_RECENT_GUARDS,
           len(robot._recent_guards))
        ok("_recent_danmaku", len(robot._recent_danmaku) <= _MAX_RECENT_DANMAKU,
           len(robot._recent_danmaku))
        ok("_event_counts 不会按 uid 增长（键是事件类型）",
           len(robot._event_counts) <= 32, len(robot._event_counts))

        print("[5] 内存增量合理")
        ok(f"峰值 {peak / 1048576:.1f} MB < 120 MB", peak < 120 * 1048576,
           f"{peak / 1048576:.1f} MB")

        print("[6] 明细与聚合一致（统计自检必须能自证）")
        rep = None
        if hasattr(store, "consistency_report"):
            rep = store.consistency_report()
            bad = [r for r in (rep.get("checks") or []) if not r.get("ok")]
            ok("consistency_report 全部 ok", not bad, bad[:2])

        store.close()
        return 1 if fails else 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    rng = random.Random(20261211)         # 固定种子：失败可复现
    return asyncio.run(_run(rng))


if __name__ == "__main__":
    rc = main()
    print()
    if rc:
        print(f"FAILED {len(fails)} 项: {fails[:6]}")
        raise SystemExit(1)
    print("SOAK TRAFFIC OK")
