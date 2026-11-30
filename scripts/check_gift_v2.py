"""礼物统计链路自测：真实 SEND_GIFT_V2 报文 → 解码 → 盲盒盈亏 → 入库聚合。

样本来自 2026-10 实测抓包（scripts/sniff 抓的线上直播间事件）：
  - SAMPLE_LOGGED：登录态「心动盲盒 → 星光铃铛」事件，盲盒 50 电池 / 爆出 52 电池
  - SAMPLE_ANON  ：匿名连接下的事件，B 站抹掉 uid（uname 形如「让***」）

用法: ./.venv/Scripts/python.exe scripts/check_gift_v2.py
"""
from __future__ import annotations

import base64
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.bot import _extract_blindbox_profit  # noqa: E402
from app.gift_v2 import decode_send_gift_v2  # noqa: E402
from app.storage import GiftEvent, StatsStore  # noqa: E402

SAMPLE_LOGGED = (
    "CNfCjj0SDOatoumxvOS4jumypBpKaHR0cHM6Ly9pMS5oZHNsYi5jb20vYmZzL2ZhY2UvNzJjNmEwNDFhOTVjZDczODNkMmEwYzQyNTZmZGIwNG"
    "E2NDAyMmE5OC5qcGdCKgjmn7gMKB8yCeeMq+eMq+azpTjVkLQBQNWQtAFI/7f2BFD/0Z8DWAFgA0ogCJABEIaTAhoM5bm46L+Q55uy55uSKgbn"
    "iIblh7owiCdS9wQIiJMCEgzmmJ/lhYnpk4Ppk5sYASACKNAoMNAoOIgnQgRnb2xkShM0ODI4Nzk3OTIxMjU0MjA1NDQwULKzzNYGWAFiJDZhOG"
    "IwMDlmLTcxYWQtNGM2Yi04NzdkLTc3NWFhMDQ2MmNmY2gKcNAoeAWFAQAAgD+IAQGSAQbmipXlloLAAaifpwrqARUKDeWNl+eUuk5pZ2h0aW4Q"
    "yfvg+QSKAuEBCMn74PkEEtgBCg3ljZfnlLpOaWdodGluEkpodHRwczovL2kxLmhkc2xiLmNvbS9iZnMvZmFjZS9kNTJiMmUzNTNiMDg2OThhYz"
    "Y2YmM2ZTQ1YmU0NGQwYWIwMGVhOGNlLmpwZzJbCg3ljZfnlLpOaWdodGluEkpodHRwczovL2kxLmhkc2xiLmNvbS9iZnMvZmFjZS9kNTJiMmUz"
    "NTNiMDg2OThhYzY2YmM2ZTQ1YmU0NGQwYWIwMGVhOGNlLmpwZzoeCAcSGmJpbGliaWxp55u05pKt6auY6IO95Li75pKtkgIAmgLlAQpKaHR0cH"
    "M6Ly9zMS5oZHNsYi5jb20vYmZzL2xpdmUvYTJlODI1NGY1YzUzM2E5YjNmMDAyMDFhODg3OGMzN2ZmZmQ0MDY1MS5wbmcSS2h0dHBzOi8vaTAu"
    "aGRzbGIuY29tL2Jmcy9saXZlL2ZjNWVlOWNiYjAzNWVmOTRlNjQyZDNjNjc2Zjc0MWZjMzFlNThkMjcud2VicCpKaHR0cHM6Ly9pMC5oZHNsYi"
    "5jb20vYmZzL2xpdmUvYWU2YTkxMDZmZDY3MzdiNjg4YmI5M2EyOTM0NmUyNDA1ZjA1ZDcxOC5naWagAtAoqgIAWAFqAgggerECCNfCjj0SwwEK"
    "DOatoumxvOS4jumypBJKaHR0cHM6Ly9pMS5oZHNsYi5jb20vYmZzL2ZhY2UvNzJjNmEwNDFhOTVjZDczODNkMmEwYzQyNTZmZGIwNGE2NDAyMm"
    "E5OC5qcGcyWgoM5q2i6bG85LiO6bKkEkpodHRwczovL2kxLmhkc2xiLmNvbS9iZnMvZmFjZS83MmM2YTA0MWE5NWNkNzM4M2QyYTBjNDI1NmZk"
    "YjA0YTY0MDIyYTk4LmpwZzoLIP///////////wEaZAoJ5Y2h5ZW15oGwEAMYjq3yAiCOrfICKI6t8gIwjq3yAkgBUMn74PkEYA16CSM1NzYyQT"
    "c5OYIBCSM1NzYyQTc5OYoBCSM1NzYyQTc5OZIBByNGRkZGRkaaAQkjNTc2MkE3RTY="
)

SAMPLE_ANON = (
    "EgborqkqKioaSmh0dHBzOi8vaTEuaGRzbGIuY29tL2Jmcy9mYWNlL2VmODBmNmVhOWRlNGE4MjkxNmViZjczODUzZGFiMGUyMzhiNzk5ZDMuan"
    "BnQigI95ibRSgaMgnmlaPkv67lrpc4zKoYQMyqGEjxkaIDUP/RnwNYAWADUr4FCLzzARIP57KJ5Lid5Zui54Gv54mMGAEgAShkMGQ4ZEIEZ29s"
    "ZEoTNDgyODc5NjQ2NTQ2NjAyNjQ5NlDXsMzWBlgBYlViYXRjaDpnaWZ0OmNvbWJvX2lkOmVlMjIzOGQ5MjBjNmE2YzkwNjIzYmE2MWVkOTRlMW"
    "U5OjEzMjkwODU4OTc6MzExNjQ6MTc5MjIxOTIyMy4xMTA0aApwZHgFhQEAAIA/iAEBkgEG5oqV5ZaCwAHynqcK6gEVCg3ljZfnlLpOaWdodGlu"
    "EMn74PkEigLhAQjJ++D5BBLYAQoN5Y2X55S6TmlnaHRpbhJKaHR0cHM6Ly9pMS5oZHNsYi5jb20vYmZzL2ZhY2UvZDUyYjJlMzUzYjA4Njk4YW"
    "M2NmJjNmU0NWJlNDRkMGFiMDBlYThjZS5qcGcyWwoN5Y2X55S6TmlnaHRpbhJKaHR0cHM6Ly9pMS5oZHNsYi5jb20vYmZzL2ZhY2UvZDUyYjJl"
    "MzUzYjA4Njk4YWM2NmJjNmU0NWJlNDRkMGFiMDBlYThjZS5qcGc6HggHEhpiaWxpYmlsaeebtOaSremrmOiDveS4u+aSrZICBwiM4NcCEAGaAu"
    "UBCkpodHRwczovL3MxLmhkc2xiLmNvbS9iZnMvbGl2ZS9lMDUxZGZkNDU1NzY3OGY4ZWRjYWM0OTkzZWQwMGEwOTM1Y2JkOWNjLnBuZxJLaHR0"
    "cHM6Ly9pMC5oZHNsYi5jb20vYmZzL2xpdmUvMzJiNzk5MTIwZTE2MTRmYTYyNzViNmQxNWRhN2E1MmIyMWRkMDE5ZC53ZWJwKkpodHRwczovL2"
    "kwLmhkc2xiLmNvbS9iZnMvbGl2ZS84MTZmOGI3YWEyMTMyODg4ZmNlOTI4Y2RmYjE3YjljZjIxY2MwODIzLmdpZqoCFAgBEgcI9bfwAhACEgcI"
    "jODXAhABWAFqAggdeqECErcBCgborqkqKioSSmh0dHBzOi8vaTEuaGRzbGIuY29tL2Jmcy9mYWNlL2VmODBmNmVhOWRlNGE4MjkxNmViZjczOD"
    "UzZGFiMGUyMzhiNzk5ZDMuanBnMlQKBuiuqSoqKhJKaHR0cHM6Ly9pMS5oZHNsYi5jb20vYmZzL2ZhY2UvZWY4MGY2ZWE5ZGU0YTgyOTE2ZWJm"
    "NzM4NTNkYWIwZTIzOGI3OTlkMy5qcGc6CyD///////////8BGmUKCeWNoeWVteaBsBATGKS6ngYgpLqeBiikup4GMKS6ngZIAVDJ++D5BGDeCn"
    "oJI0M3NzBBNDk5ggEJI0M3NzBBNDk5igEJI0M3NzBBNDk5kgEHI0ZGRkZGRpoBCSNDNzcwQTRFNg=="
)


def _make_multi_payload() -> str:
    """构造「一个事件打包两件盲盒礼物」的报文（盲盒批量场景）。"""

    def varint(n: int) -> bytes:
        out = bytearray()
        while True:
            b = n & 0x7F
            n >>= 7
            if n:
                out.append(b | 0x80)
            else:
                out.append(b)
                return bytes(out)

    def tag(field: int, wire: int) -> bytes:
        return varint((field << 3) | wire)

    def s(field: int, text: str) -> bytes:
        raw = text.encode()
        return tag(field, 2) + varint(len(raw)) + raw

    def i(field: int, value: int) -> bytes:
        return tag(field, 0) + varint(value)

    def item(name: str, num: int, price: int, total: int) -> bytes:
        return s(2, name) + i(3, num) + i(5, price) + i(7, total)

    blind = s(3, "心动盲盒") + i(6, 15000)
    msg = i(1, 123456) + s(2, "测试用户")
    msg += tag(9, 2) + varint(len(blind)) + blind
    for name, num, price, total in (("爱心抱枕", 1, 16000, 15000), ("棉花糖", 3, 9000, 45000)):
        body = item(name, num, price, total)
        msg += tag(10, 2) + varint(len(body)) + body
    return base64.b64encode(msg).decode()


def _full_path_with_real_samples() -> list[str]:
    """拿真实抓包字节走 `LiveRobot._on_gift` → 入库 → 关键词回复。

    为什么必须有这一段：用户报的是「关键词能触发、但所有统计都是 0」。
    只测解码器无法排除 `_on_gift` 的去重 / 事件外壳形状 / 入库口径 / 回复读错表。
    这里用**同一份真实字节**（不是自己编的 protobuf）覆盖：

      [5a] 登录态盲盒样本 → gift_events 有 1 行、字段对得上
      [5b] 主播敲 #盲盒统计 → 回复里是 50 / 52，不是一排 0
      [5c] 同一份报文再推一次（灰度双推）→ 不重复计账
      [6a] 匿名样本（真抓的，uid 被抹掉）3 条 → 全部丢弃进不了库
      [6b] 同时把凭证判成 needs_login，并给出「请重新扫码」的文案
           —— 这正是用户说的「只报错、不引导重新登录」另一面：
           没有这条链，用户只会看到统计全是 0 而收不到任何提示。
    """
    import asyncio
    import tempfile

    import yaml

    from app.bot import LiveRobot
    from app.config import load_config

    root = Path(__file__).resolve().parent.parent
    fails: list[str] = []
    uid = 128164183   # SAMPLE_LOGGED 里的真实 uid
    anon_uid = 0

    def build_cfg(tmp: Path) -> Path:
        src = yaml.safe_load((root / "config.example.yaml").read_text(encoding="utf-8"))
        src["room_display_id"] = 1946287911
        src["anchor_uid"] = uid
        src["storage"] = {"sqlite_path": str(tmp / "data" / "bot.db")}
        src["runtime"] = dict(src.get("runtime") or {}, timezone="Asia/Shanghai",
                              log_level="ERROR")
        feats = src.setdefault("features", {})
        feats["use_chinese_numbers"] = False
        feats["use_chinese_numbers_global"] = False
        feats["blindbox_result_monthly"] = "本月盲盒共{count}个，花费{cost}，收益{profit}"
        feats["blindbox_no_blindbox"] = "无盲盒记录"
        feats["blindbox_no_gift"] = "无送礼记录"
        feats["blindbox_glassheart_enabled"] = False
        feats["thanks_enabled"] = False
        feats["welcome_enabled"] = False
        feats["keyword_reply"] = {"enabled": False, "cooldown_seconds": 0, "rules": []}
        cfg = tmp / "config.yaml"
        cfg.write_text(yaml.safe_dump(src, allow_unicode=True, sort_keys=False),
                       encoding="utf-8")
        return cfg

    class _FakeAuth:
        def __init__(self) -> None:
            self.status = "ok"
            self.needs_login_calls: list[str] = []

        def write_status(self, *a, **k) -> None:
            pass

        def mark_needs_login(self, reason: str = "", *a, **k) -> None:
            self.status = "needs_login"
            self.needs_login_calls.append(reason)

    def gift_event(pb: str) -> dict:
        # bilibili_api 只对 DANMU_MSG 做归一化，礼物事件保留 cmd 原文
        return {"type": "SEND_GIFT_V2",
                "data": {"cmd": "SEND_GIFT_V2", "data": {"pb": pb}}}

    async def ask(robot, text: str, from_uid: int, replies: list[str]) -> str:
        replies.clear()
        await robot._on_danmaku({"type": "DANMU_MSG", "data": {
            "cmd": "DANMU_MSG",
            "info": [[0, 1, 25, 16777215, 1790000002, 0, 0, "", 0, 0, 0, "", 0,
                      "{}", "{}", "{}", 0],
                     text, [from_uid, "主播"], [], [], 0, 0, 0, 0, 0, 999],
        }})
        return replies[-1] if replies else ""

    with tempfile.TemporaryDirectory(prefix="gv2_e2e_") as tmp:
        tmp_path = Path(tmp)
        (tmp_path / "data").mkdir(parents=True, exist_ok=True)
        cfg = load_config(str(build_cfg(tmp_path)))
        auth = _FakeAuth()
        robot = LiveRobot(config=cfg, credential=object(), auth=auth)
        replies: list[str] = []

        async def fake_enqueue(text: str, reply_uid=None, **kw) -> None:
            replies.append(text)

        robot._enqueue_reply = fake_enqueue  # type: ignore[assignment]

        asyncio.run(robot._on_gift(gift_event(SAMPLE_LOGGED)))

        print("[5] 真实登录态样本走完整链路")
        rows = robot.store._conn.execute(
            "SELECT uid, uname, gift_name, gift_num, is_blind_box, blind_box_cost, "
            "actual_value, profit_value, month FROM gift_events").fetchall()
        if len(rows) != 1:
            fails.append(f"[5a] 真实样本应该入库 1 行，实际 {len(rows)} 行")
        else:
            r = rows[0]
            if (int(r[0]), str(r[1]), str(r[2])) != (uid, "止鱼与鲤", "星光铃铛"):
                fails.append(f"[5a] 归属/礼物名不对: {r[:3]}")
            if (int(r[3]), int(r[4]), int(r[5]), int(r[6]), int(r[7])) != (1, 1, 50, 52, 2):
                fails.append(f"[5a] 件数/盲盒/花费/开出/盈亏不对: {r[3:8]}")

        reply = asyncio.run(ask(robot, "#盲盒统计", uid, replies))
        print("   主播 #盲盒统计 ->", reply)
        if not reply:
            fails.append("[5b] 主播敲 #盲盒统计 没有回复")
        else:
            # 模板只有 {count}/{cost}/{profit} 三个占位符，所以只能断言这两个
            if "花费50" not in reply or "收益2" not in reply:
                fails.append(f"[5b] 回复里没有真实花费 50 / 收益 2: {reply!r}")
            if "花费0" in reply or "收益0" in reply:
                fails.append(f"[5b] 回复里出现了 0（用户报的就是这个）: {reply!r}")

        # 灰度双推：同一份报文再来一次，不该多记一行
        before = robot.store._conn.execute("SELECT COUNT(1) FROM gift_events").fetchone()[0]
        asyncio.run(robot._on_gift(gift_event(SAMPLE_LOGGED)))
        after = robot.store._conn.execute("SELECT COUNT(1) FROM gift_events").fetchone()[0]
        if after != before:
            fails.append(f"[5c] 同一份报文推两次被重复计账: {before} -> {after}")
        robot.store.close()

    print("[6] 真实匿名样本 → 丢弃 + 引导重新登录（统计全是 0 的另一面）")
    with tempfile.TemporaryDirectory(prefix="gv2_anon_") as tmp:
        tmp_path = Path(tmp)
        (tmp_path / "data").mkdir(parents=True, exist_ok=True)
        cfg = load_config(str(build_cfg(tmp_path)))
        auth = _FakeAuth()
        robot = LiveRobot(config=cfg, credential=object(), auth=auth)
        for _ in range(3):
            asyncio.run(robot._on_gift(gift_event(SAMPLE_ANON)))
        anon_rows = robot.store._conn.execute(
            "SELECT COUNT(1) FROM gift_events").fetchone()[0]
        if anon_rows != 0:
            fails.append(f"[6a] 匿名礼物（uid=0）被记进库了: {anon_rows} 行")
        dropped = getattr(robot, "_dropped_no_uid", 0)
        if dropped != 3:
            fails.append(f"[6a] 匿名礼物应计 3 条丢弃，实际 {dropped}")
        if not auth.needs_login_calls:
            fails.append("[6b] 连续 3 条匿名礼物没有把凭证判成 needs_login"
                         "（用户收不到重新扫码提示）")
        elif "扫码" not in auth.needs_login_calls[0]:
            fails.append(f"[6b] needs_login 文案没引导扫码: {auth.needs_login_calls[0]!r}")
        else:
            print("   needs_login 文案:", auth.needs_login_calls[0][:52], "…")
        robot.store.close()

    # [7] 「有礼物、但零盲盒」与「一件礼物都没有」必须回不同的话。
    #     用户报「统计全是 0」时看到的就是模板里的 0 —— 两条路径回一样的
    #     「共0个，花费0，收益0」，看起来就像功能坏了。
    def _anchor_reply_with(gifts: list[dict] | None, cmd: str = "#盲盒统计") -> str:
        with tempfile.TemporaryDirectory(prefix="gv2_zero_") as tmp:
            tmp_path = Path(tmp)
            (tmp_path / "data").mkdir(parents=True, exist_ok=True)
            cfg = load_config(str(build_cfg(tmp_path)))
            robot = LiveRobot(config=cfg, credential=object(), auth=_FakeAuth())
            got: list[str] = []

            async def fake_enqueue(text: str, reply_uid=None, **kw) -> None:
                got.append(text)

            robot._enqueue_reply = fake_enqueue  # type: ignore[assignment]

            async def feed_and_ask() -> None:
                for g in (gifts or []):
                    # 走 JSON 路径（旧协议），和真实登录态事件同形
                    await robot._on_gift({"type": "SEND_GIFT",
                                          "data": {"cmd": "SEND_GIFT", "data": g}})
                got.clear()
                await robot._on_danmaku({"type": "DANMU_MSG", "data": {
                    "cmd": "DANMU_MSG",
                    "info": [[0, 1, 25, 16777215, 1790000002, 0, 0, "", 0, 0, 0, "",
                              0, "{}", "{}", "{}", 0],
                             cmd, [uid, "主播"], [], [], 0, 0, 0, 0, 0, 999],
                }})

            asyncio.run(feed_and_ask())
            robot.store.close()
            return got[-1] if got else ""

    normal_gift = {"uid": 3537123688843636, "uname": "普通观众", "giftName": "辣条",
                   "num": 3, "tid": "zero-tid-1", "timestamp": 1790000001,
                   "total_coin": 300, "coin_type": "gold"}
    r_has_gift = _anchor_reply_with([normal_gift])
    r_no_gift = _anchor_reply_with([])
    print("[7] 零盲盒的两种情形 ->", repr(r_has_gift), "/", repr(r_no_gift))
    # 断言用配置里那两句话本身：有礼物 → 无盲盒记录；没礼物 → 无送礼记录。
    # 只断言「不含 0」不够 —— 两条分支都回「无送礼记录」也能过。
    if r_has_gift != "无盲盒记录":
        fails.append(f"[7a] 有礼物但零盲盒应回「无盲盒记录」，实际 {r_has_gift!r}")
    if r_no_gift != "无送礼记录":
        fails.append(f"[7b] 一件礼物都没有应回「无送礼记录」，实际 {r_no_gift!r}")
    if r_has_gift == r_no_gift:
        fails.append(f"[7c] 两种情形回了同一句话（用户无法区分）: {r_has_gift!r}")
    # 今日盲盒是另一条独立分支（另一套查询 + 另一套模板），必须单独验
    t_has_gift = _anchor_reply_with([normal_gift], "#今日盲盒")
    t_no_gift = _anchor_reply_with([], "#今日盲盒")
    print("   #今日盲盒 ->", repr(t_has_gift), "/", repr(t_no_gift))
    if t_has_gift != "无盲盒记录":
        fails.append(f"[7d] 今日：有礼物但零盲盒应回「无盲盒记录」，实际 {t_has_gift!r}")
    if t_no_gift != "无送礼记录":
        fails.append(f"[7e] 今日：一件礼物都没有应回「无送礼记录」，实际 {t_no_gift!r}")
    if t_has_gift == t_no_gift:
        fails.append(f"[7f] 今日：两种情形回了同一句话: {t_has_gift!r}")

    return fails


def main() -> int:
    failures: list[str] = []

    # 1) 登录态盲盒样本
    gifts = decode_send_gift_v2(SAMPLE_LOGGED)
    if len(gifts) != 1:
        failures.append(f"logged sample decoded {len(gifts)} gifts, expected 1")
    else:
        g = gifts[0]
        profit = _extract_blindbox_profit(g)
        print("logged sample:", g["uid"], g["uname"], g["giftName"], "num=", g["num"], profit)
        if g["uid"] != 128164183:
            failures.append(f"uid wrong: {g['uid']}")
        if (g["giftName"], g["num"], g["price"], g["total_coin"]) != ("星光铃铛", 1, 5200, 5000):
            failures.append("logged sample fields wrong")
        # 盲盒：cost = 爆出前盲盒单价 5000/100 = 50，actual = 爆出礼物 5200/100 = 52
        if (profit["blind_box_cost"], profit["actual_value"], profit["profit_value"]) != (50, 52, 2):
            failures.append(f"blindbox math wrong: {profit}")

    # 2) 匿名事件：uid 必须解码为 0（上层据此丢弃并告警）
    anon = decode_send_gift_v2(SAMPLE_ANON)
    print("anon sample:", [(g["uid"], g["uname"], g["giftName"]) for g in anon])
    if not anon:
        failures.append("anon sample failed to decode")
    elif anon[0]["uid"] != 0:
        failures.append(f"anonymous uid should be 0, got {anon[0]['uid']}")

    # 3) 一个事件多件礼物（盲盒批量）
    multi = decode_send_gift_v2(_make_multi_payload())
    print("multi sample:", [(g["uid"], g["uname"], g["giftName"], g["num"]) for g in multi])
    if len(multi) != 2:
        failures.append(f"multi decoded {len(multi)}, expected 2")
    else:
        b1 = _extract_blindbox_profit(multi[0])
        b2 = _extract_blindbox_profit(multi[1])
        print("  blind1:", b1, "blind2:", b2)
        if (b1["blind_box_cost"], b1["actual_value"]) != (150, 160):
            failures.append(f"blind1 math wrong: {b1}")
        if (b2["blind_box_cost"], b2["actual_value"]) != (450, 270):
            failures.append(f"blind2 math wrong: {b2}")

    # 4) 入库 + 月聚合（get_user_monthly_blindbox 读的是 upsert 聚合表）
    with tempfile.TemporaryDirectory() as tmp:
        store = StatsStore(str(Path(tmp) / "bot.db"))
        month = "2026-10"
        for idx in range(2):
            profit = _extract_blindbox_profit(multi[idx])
            store.record_gift_event(
                GiftEvent(
                    ts=1792219000 + idx, month=month, uid=123456, uname="测试用户",
                    event_type="SEND_GIFT", gift_name=multi[idx]["giftName"],
                    gift_num=multi[idx]["num"], is_blind_box=1,
                    blind_box_cost=profit["blind_box_cost"],
                    actual_value=profit["actual_value"],
                    profit_value=profit["profit_value"], raw_json="{}",
                )
            )
        row = store.get_user_monthly_blindbox(month, 123456)
        print("aggregate:", row)
        # blind_box_count 累加的是「盲盒个数」(gift_num)：1 + 3 = 4
        if tuple(row) != (4, 600, 430, -170):
            failures.append(f"aggregate wrong: {row}")
        store.close()

    # 5) 真实报文走完整链路：事件 → _on_gift → 入库 → 关键词回复
    #    前 4 段只测了「解码器」，用户看到的那条路是 _on_gift + 关键词回复。
    #    这一段拿同一份**真实抓包字节**，从事件外壳（bilibili_api 的
    #    {"type","data":{"cmd","data":{"pb"}}} 形状）一路走到回复文本。
    try:
        failures.extend(_full_path_with_real_samples())
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        failures.append(f"真实报文全链路跑挂了: {type(exc).__name__}: {exc}")

    if failures:
        print("\nFAILED:")
        for f in failures:
            print(" -", f)
        return 1
    print("\nALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
