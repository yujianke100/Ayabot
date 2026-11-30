"""明细与聚合必须同生共死 —— 半落库会留下永久漂移（真实库里就是这个形状）。

**这一条是从真实数据反推出来的，然后用探针确认的**：4 个真实库里有 3 个
「明细比聚合多」（`1946287911` 明细 86 / 聚合 49，`1992696442` 明细 20 / 聚合 7）。

成因链：
  1. `record_gift_event` 原来是**裸的三条语句 + 末尾 commit**：
         INSERT gift_events            ← 明细
         UPSERT monthly_blindbox_stats ← 聚合（盲盒）
         UPSERT monthly_gift_stats     ← 聚合
       中间任何一步失败，前面的插入就留在**未提交事务**里；
  2. 调用方 `LiveRobot._record_stat` 捕获异常后**不回滚**就返回/重试；
  3. 下一次任何成功的写入（下一条礼物、上一条弹幕）都会顺带把那个半截事务提交掉。

实测（探针）：
    record_gift_event(...)   # 聚合那步抛 IntegrityError
    record_gift_event(...)   # 下一条正常写入
    → 明细 = 3，聚合 = 2，差 1，且永久偏

同一个根因还有第二种危害：`_record_stat` 失败后会重试，若上一条 INSERT 还挂在
同一事务里，重试会**再插一行**（实时链路 dedupe_key 为空，撞不到唯一索引）
→ 统计比实际多一件。

修法：
  - `record_gift_event` 用 SAVEPOINT 包住「明细 + 两个聚合」，失败只回滚这一条
    （`ROLLBACK TO` + `RELEASE`），不影响外层导入批次已写入的行；
  - `_record_stat` 在**重试之前**先 `_rollback_if_in_tx()`（第二道防线，
    覆盖不走 record_gift_event 的写入路径）。

用法: ./.venv/Scripts/python.exe scripts/check_stat_write_atomicity.py
"""
from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

FAILS: list[str] = []
SCRATCH = Path(os.environ.get("TMPDIR") or ROOT) / "check_tx_atomic"


def ok(label: str, cond: bool, extra: str = "") -> None:
    if cond:
        print(f"  ok   {label}")
    else:
        FAILS.append(label)
        print(f"  FAIL {label}" + (f"  [{extra}]" if extra else ""))


def fresh(tag: str):
    from app.storage import StatsStore
    SCRATCH.mkdir(parents=True, exist_ok=True)
    db = SCRATCH / f"{tag}.db"
    if db.exists():
        db.unlink()
    return StatsStore(str(db))


def gift(i=0, blind=False, uid=1000):
    from app.storage import GiftEvent
    return GiftEvent(
        ts=int(time.time()) - i, month=time.strftime("%Y-%m"), uid=uid, uname="u",
        event_type="SEND_GIFT", gift_name="心动盲盒" if blind else "辣条",
        gift_num=1, is_blind_box=1 if blind else 0,
        blind_box_cost=150 if blind else 0, actual_value=100, profit_value=0,
        raw_json='{"total_coin":100}')


def counts(st) -> tuple[int, int]:
    d = st._conn.execute("select count(*) from gift_events").fetchone()[0]
    a = st._conn.execute(
        "select coalesce(sum(gift_count), 0) from monthly_gift_stats").fetchone()[0]
    return int(d), int(a)


# ── [1] 聚合那一步失败 → 明细也必须回滚 ────────────────────────
def s1_aggregate_failure_rolls_back_detail() -> None:
    print("[1] 聚合写入失败：明细必须一起回滚（不许留半截）")
    st = fresh("agg_fail")
    ok("基线写入成功", st.record_gift_event(gift(0), dedupe_key="base"))
    d0, a0 = counts(st)
    ok("基线明细=聚合", d0 == a0 == 1, f"{d0}/{a0}")

    st._conn.execute(
        "CREATE TRIGGER boom BEFORE INSERT ON monthly_gift_stats "
        "BEGIN SELECT RAISE(ABORT, '模拟聚合写入失败'); END;")
    st._conn.commit()
    raised = False
    try:
        st.record_gift_event(gift(1), dedupe_key="boom")
    except Exception:  # noqa: BLE001
        raised = True
    ok("异常照常向上抛（调用方要能记账）", raised)
    ok("**事务已经不在进行中**（回滚干净）", not st._conn.in_transaction)
    d1, a1 = counts(st)
    ok("**明细没有多出那一行**", d1 == d0, f"{d1} vs {d0}")
    ok("聚合也没变", a1 == a0, f"{a1} vs {a0}")
    ok("全文没有留下 boom 那条", not st._conn.execute(
        "select 1 from gift_events where dedupe_key='boom'").fetchone())

    # 下一条正常写入不许把「幽灵行」带进来
    st._conn.execute("DROP TRIGGER IF EXISTS boom")
    st._conn.commit()
    ok("后续写入正常", st.record_gift_event(gift(2), dedupe_key="after"))
    d2, a2 = counts(st)
    ok("**后续写入之后明细仍等于聚合**", d2 == a2, f"{d2}/{a2}")
    st._conn.close()


# ── [2] 明细已插入之后才炸（模拟 UPSERT 内部错误）─────────────
def s2_half_insert_rolled_back() -> None:
    print("[2] 明细先插进去、随后才炸 → 那条明细必须被撤销")
    st = fresh("half")
    real = st._record_gift_event_stmt

    def half_then_boom(ev_, key, src):
        # 复刻「明细已写入、聚合更新抛异常」的真实形状
        st._conn.execute(
            "INSERT INTO gift_events (ts,month,uid,uname,event_type,gift_name,gift_num,"
            "is_blind_box,blind_box_cost,actual_value,profit_value,raw_json,"
            "dedupe_key,source) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (ev_.ts, ev_.month, ev_.uid, ev_.uname, ev_.event_type, ev_.gift_name,
             ev_.gift_num, 0, 0, 100, 0, "{}", key, src))
        raise RuntimeError("模拟聚合更新失败")

    st._record_gift_event_stmt = half_then_boom
    try:
        st.record_gift_event(gift(0))
        ok("抛出了异常", False, "没抛")
    except RuntimeError:
        ok("抛出了异常", True)
    n = st._conn.execute("select count(*) from gift_events").fetchone()[0]
    ok("**半截明细被回滚（0 行）**", n == 0, f"{n} 行")
    ok("事务已结束", not st._conn.in_transaction)
    st._record_gift_event_stmt = real
    st._conn.close()


# ── [3] commit=False 的批量语义 ───────────────────────────────
def s3_batch_still_works() -> None:
    print("[3] 导入用的 commit=False 批量语义必须保留（而且不许退化成逐条提交）")
    st = fresh("batch")
    for i in range(5):
        ok(f"第 {i + 1} 条（不提交）返回 True",
           st.record_gift_event(gift(i), dedupe_key=f"b{i}", commit=False) is True)
    ok("此时还在事务里（没有逐条自动提交）", st._conn.in_transaction)
    mid = st._conn.execute("select count(*) from gift_events").fetchone()[0]
    ok("未提交时本连接能看到 5 行", mid == 5, f"{mid}")
    st._conn.commit()
    ok("commit 之后不再是事务中", not st._conn.in_transaction)
    d, a = counts(st)
    ok("**批量提交后明细=聚合=5**", d == a == 5, f"{d}/{a}")
    ok("重复导入同一个 key 返回 False（去重没坏）",
       st.record_gift_event(gift(9), dedupe_key="b0") is False)
    d2, a2 = counts(st)
    ok("去重命中时聚合不动", (d2, a2) == (5, 5), f"{d2}/{a2}")
    st._conn.close()


# ── [4] 批量中某一条失败：整批要么全成、要么全退（不留半套）────
def s4_batch_failure_is_atomic() -> None:
    print("[4] 批量中一条失败：抛出去，调用方回滚整批 —— 绝不留半套明细")
    st = fresh("batch_fail")
    for i in range(3):
        st.record_gift_event(gift(i), dedupe_key=f"ok{i}", commit=False)
    ok("前 3 条在未提交事务里", st._conn.in_transaction)

    real = st._record_gift_event_stmt
    st._record_gift_event_stmt = lambda *a, **k: (_ for _ in ()).throw(
        RuntimeError("第 4 条炸了"))
    raised = False
    try:
        st.record_gift_event(gift(4), dedupe_key="bad", commit=False)
    except RuntimeError:
        raised = True
    finally:
        st._record_gift_event_stmt = real
    ok("**异常照常抛出**（导入侧靠它整批失败）", raised)
    # commit=False 的原子性单位是**批次**：调用方（_import_xml_blocking）出错就回滚整批
    st._conn.rollback()
    d, a = counts(st)
    ok("整批回滚后明细=聚合=0（没有半套）", (d, a) == (0, 0), f"{d}/{a}")
    ok("事务已结束", not st._conn.in_transaction)
    st._conn.close()


# ── [5] _record_stat 重试前必须回滚 ──────────────────────────
def s5_record_stat_rollback() -> None:
    print("[5] _record_stat 重试前回滚（第二道防线）")
    import logging
    from types import SimpleNamespace

    import app.bot as B

    st = fresh("record_stat")
    robot = B.LiveRobot.__new__(B.LiveRobot)
    robot.store = st
    robot._dropped_stats = 0
    robot._last_stat_fail_ts = 0.0
    robot.logger = logging.getLogger("check-tx")

    calls = {"n": 0}

    def flaky_write():
        calls["n"] += 1
        if calls["n"] == 1:
            # 先插一行明细，再抛「数据库忙」——正是真实形状
            st._conn.execute(
                "INSERT INTO gift_events (ts,month,uid,uname,event_type,gift_name,"
                "gift_num,is_blind_box,blind_box_cost,actual_value,profit_value,"
                "raw_json,dedupe_key,source) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (int(time.time()), time.strftime("%Y-%m"), 1, "u", "SEND_GIFT",
                 "辣条", 1, 0, 0, 100, 0, "{}", "", ""))
            import sqlite3
            raise sqlite3.OperationalError("database is locked")
        # 重试：正常写一条（含聚合）
        st.record_gift_event(gift(0))

    ok("重试后返回成功", robot._record_stat("gift", label="t", write=flaky_write) is True)
    d, a = counts(st)
    ok("**没有因为重试而多插一行**", d == 1, f"明细 {d} 行（应为 1）")
    ok("明细=聚合", d == a, f"{d}/{a}")
    ok("没记成 dropped", robot._dropped_stats == 0, str(robot._dropped_stats))

    # 三次都失败 → 计数 + 回滚干净
    st2 = fresh("record_stat_fail")
    robot.store = st2

    def always_busy():
        import sqlite3
        st2._conn.execute(
            "INSERT INTO gift_events (ts,month,uid,uname,event_type,gift_name,"
            "gift_num,is_blind_box,blind_box_cost,actual_value,profit_value,"
            "raw_json,dedupe_key,source) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (int(time.time()), time.strftime("%Y-%m"), 1, "u", "SEND_GIFT",
             "辣条", 1, 0, 0, 100, 0, "{}", "", ""))
        raise sqlite3.OperationalError("database is locked")

    ok("三次都失败 → 返回 False",
       robot._record_stat("gift", label="t", write=always_busy) is False)
    ok("记了一次 dropped", robot._dropped_stats == 1, str(robot._dropped_stats))
    n = st2._conn.execute("select count(*) from gift_events").fetchone()[0]
    ok("**失败后没有残留半截明细**", n == 0, f"{n} 行")
    ok("事务已回滚干净", not st2._conn.in_transaction)
    st._conn.close()
    st2._conn.close()


# ── [6] 结构 ─────────────────────────────────────────────────
def s6_structural() -> None:
    print("[6] 结构：SAVEPOINT 在、本体不提交、第二道防线在")
    src = (ROOT / "app/storage.py").read_text(encoding="utf-8")
    bot = (ROOT / "app/bot.py").read_text(encoding="utf-8")

    fn = src.split("    def record_gift_event(")[1].split("    def _record_gift_event_stmt")[0]
    ok("实时路径用 SAVEPOINT", "SAVEPOINT rec_gift" in fn)
    ok("失败时 ROLLBACK TO + RELEASE 都做了",
       "ROLLBACK TO rec_gift" in fn and "RELEASE rec_gift" in fn)
    ok("异常会重新抛出（不静默吞）", "raise" in fn)
    ok("捕获的是 BaseException（CancelledError 也要回滚）",
       "except BaseException" in fn)
    ok("**批量路径（commit=False）不套 savepoint**（6 万条导入实测慢 2.3 倍）",
       "if not commit:" in fn
       and "return self._record_gift_event_stmt" in fn.split("if not commit:")[1][:120])
    ok("实时路径自己开事务（不然 RELEASE 最外层会直接提交）",
       'self._conn.execute("BEGIN")' in fn)

    inner = src.split("    def _record_gift_event_stmt(")[1].split("    # 「本月盲盒」")[0]
    ok("**本体里没有任何 commit**", "self._conn.commit()" not in inner)
    ok("本体里没有 rollback（由外层负责）", "rollback" not in inner.lower())
    ok("本体仍按 STATS_EVENT_TYPE 过滤连击副本",
       "counts_in_stats = event.event_type == self.STATS_EVENT_TYPE" in inner)

    ok("bot 有 _rollback_store_tx（模块级，stub 也能用）",
       "def _rollback_store_tx(owner" in bot)
    ok("OperationalError 分支重试前回滚",
       re.search(r"except sqlite3\.OperationalError.*?_rollback_store_tx\(self, kind\)",
                 bot, re.S) is not None)
    ok("通用异常分支也回滚",
       re.search(r"except Exception as exc:.*?_rollback_store_tx\(self, kind\)",
                 bot, re.S) is not None)


def main() -> int:
    s1_aggregate_failure_rolls_back_detail()
    s2_half_insert_rolled_back()
    s3_batch_still_works()
    s4_batch_failure_is_atomic()
    s5_record_stat_rollback()
    s6_structural()
    print()
    if FAILS:
        print(f"FAIL {len(FAILS)} 项：")
        for f in FAILS:
            print("  -", f)
        return 1
    print("STAT WRITE ATOMICITY OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
