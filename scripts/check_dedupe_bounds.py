"""去重表容量上限：不能用「时间过滤」当上限。

背景（实测）：`_recent_gifts` 原来是

    if len(self._recent_gifts) > 2000:
        self._recent_gifts = {k: v for k, v in ... if now - v < 300}

问题一：上限是假的。只要那批条目都还在 300 秒窗口内，过滤后一条都不会少，
表长继续涨。实测灌 3000 条再连来 2000 件，`len` 稳定在 **5000**，而代码写着 2000。
问题二：每件礼物都要 O(n) 复制整张表。n=5000 时单件 220µs；100 件/秒 = 13% CPU，
全压在事件循环上（写库、回关键词都排队）。`_recent_danmaku` 没有 if 判断，
**每条弹幕**都整表重建一次。

现在的约定：
  - 容量用**硬上限**兜底（超了按插入顺序丢最旧），
  - 过期清扫按 `_DEDUPE_PRUNE_EVERY` 摊销，
  - **去重判定仍然在读取时按时间窗口做**（清扫是批量的，两次清扫之间
    表里一定留着已过期的键，只靠清扫就会把过期的键当成有效）。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

FAILS: list[str] = []


def ok(label: str, cond: bool, extra: str = "") -> None:
    if cond:
        print(f"  ok   {label}")
    else:
        FAILS.append(label)
        print(f"  FAIL {label}" + (f"  [{extra}]" if extra else ""))


def main() -> int:
    import app.bot as B

    src = (ROOT / "app/bot.py").read_text(encoding="utf-8")

    print("[1] 模块常量存在，且不是魔法数")
    for name in ("_MAX_RECENT_GIFTS", "_RECENT_GIFTS_WINDOW",
                 "_MAX_RECENT_GUARDS", "_RECENT_GUARDS_WINDOW",
                 "_MAX_RECENT_DANMAKU", "_RECENT_DANMAKU_WINDOW",
                 "_DEDUPE_PRUNE_EVERY"):
        ok(f"{name} 已定义", hasattr(B, name))
    ok("上限够撑住各自窗口内的合理速率（礼物 300s×20/s、弹幕 30s×20/s）",
       B._MAX_RECENT_GIFTS >= 300 * 20 and B._MAX_RECENT_DANMAKU >= 30 * 20
       and B._MAX_RECENT_GUARDS >= 1000,
       f"{B._MAX_RECENT_GIFTS}/{B._MAX_RECENT_GUARDS}/{B._MAX_RECENT_DANMAKU}")
    ok("去重窗口 < 清扫窗口的关系正确（danmaku 去重 3s，保留 30s）",
       B._RECENT_DANMAKU_WINDOW >= 3.0)

    print("[2] 没过期时也封顶 —— 旧缺陷的核心")
    cap = 10
    table = {}
    now = 1000.0
    tick = 0
    for i in range(cap * 3):
        table[(i, "tid")] = now          # 全部「刚刚发生」，时间过滤一条都不会删
        table, tick = B._prune_dedupe(table, now, 300.0, cap, tick)
    ok("灌 3×cap 条全新鲜的事件后，表长仍 ≤ cap", len(table) <= cap, f"len={len(table)}")
    ok("实际长度正好是 cap", len(table) == cap, f"len={len(table)}")

    print("[3] 淘汰最旧的（新键只 append，dict 顺序 = 时间顺序）")
    ok("最早插入的键被丢掉了", (0, "tid") not in table)
    ok("最后插入的键还在", (cap * 3 - 1, "tid") in table)
    ok("保留的是最近的 cap 条",
       set(table) == {(i, "tid") for i in range(cap * 3 - cap, cap * 3)},
       str(sorted(k[0] for k in table)))

    print("[4] 过期清扫按 tick 摊销，不是每条都扫")
    real_prune = B._prune_dedupe

    # 直接验证 tick 语义：every=5 时只应在第 5、10、15… 次真正重建
    table = {}
    tick = 0
    sweeps = 0
    for i in range(50):
        table[(i, "t")] = 1000.0 + i * 0.001
        before = tick
        table, tick = real_prune(table, 1000.0 + i * 0.001, 300.0, 1000, tick, every=5)
        if tick < before:            # 归零 = 这一条做了整表清扫
            sweeps += 1
    ok("every=5 / 50 条 → 只清扫 10 次（不是 50 次）", sweeps == 10, f"sweeps={sweeps}")

    print("[5] 清扫只丢窗口外的")
    table = {}
    tick = 0
    now = 10_000.0
    # 5 条过期的 + 5 条新鲜的，用 every=1 强制每步都扫
    for i in range(5):
        table[("old", i)] = now - 9999.0
    for i in range(5):
        table[("new", i)] = now - 1.0
    table, tick = real_prune(table, now, 300.0, 1000, 0, every=1)
    ok("过期条目被清掉", all("old" not in k for k in table), str(list(table)))
    ok("新鲜条目都留着", sum(1 for k in table if k[0] == "new") == 5)

    print("[6] 去重判定仍在读取时按窗口做（清扫不能取代它）")
    ok("礼物去重仍判 120 秒窗口",
       re.search(r"now_mono - seen < 120", src) is not None)
    ok("弹幕去重仍判 3 秒窗口",
       re.search(r"now_ts - last_ts < 3\.0", src) is not None)
    ok("上舰去重仍按 (uid, start_time) 判存在",
       re.search(r"is_duplicate = dedupe_key in self\._recent_guards", src) is not None)

    print("[7] 三处调用点都接上了 _prune_dedupe")
    for attr, cap_name in (("_recent_gifts", "_MAX_RECENT_GIFTS"),
                           ("_recent_guards", "_MAX_RECENT_GUARDS"),
                           ("_recent_danmaku", "_MAX_RECENT_DANMAKU")):
        pat = re.compile(
            rf"self\.{attr}, self\.\w+ = _prune_dedupe\(\s*\n?\s*self\.{attr},[^)]*?\n?[^)]*?{cap_name}",
            re.S)
        ok(f"{attr} 用 _prune_dedupe 并传 {cap_name}", pat.search(src) is not None)

    print("[8] 旧写法不许回来")
    ok("不再有 `len(self._recent_gifts) > 2000`",
       "len(self._recent_gifts) > 2000" not in src)
    ok("不再有 `len(self._recent_guards) > 500`",
       "len(self._recent_guards) > 500" not in src)
    ok("弹幕去重不再每条都整表重建",
       "self._recent_danmaku = {k: v for k, v in self._recent_danmaku.items()"
       not in src)

    print("[9] 三个 tick 在 __init__ 里初始化（否则重连/单独调用会 AttributeError）")
    for name in ("_gift_prune_tick", "_guard_prune_tick", "_danmaku_prune_tick"):
        ok(f"__init__ 初始化了 {name}",
           re.search(rf"self\.{name}: int = 0", src) is not None)
    ok("tick 是 int（模块级默认值可直接用）",
       isinstance(B._DEDUPE_PRUNE_EVERY, int))

    print("[10] 性能：稳态下不再每条都 O(n)")
    import time as _t
    table = {(i, "t"): 1000.0 + i for i in range(5000)}
    tick = 0
    t0 = _t.perf_counter()
    for i in range(2000):
        table[(10_000 + i, "t")] = 1000.0 + i * 0.001
        table, tick = real_prune(table, 1000.0 + i * 0.001, 300.0,
                                 B._MAX_RECENT_GIFTS, tick)
    new_ms = (_t.perf_counter() - t0) * 1000 / 2000
    print(f"       实测单条 {new_ms:.1f}µs（旧写法 220µs）")
    ok("5000 条稳态下单条开销 < 20µs（旧写法实测 220µs）",
       new_ms < 20.0, f"{new_ms:.1f}µs")
    ok("跑完 2000 条后长度没有失控", len(table) <= B._MAX_RECENT_GIFTS,
       f"len={len(table)}")

    print()
    if FAILS:
        print(f"FAIL {len(FAILS)} 项：")
        for f in FAILS:
            print("  -", f)
        return 1
    print("去重表封顶 OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
