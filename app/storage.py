from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from pathlib import Path
from typing import Optional

import logging

from app import tzutil

logger = logging.getLogger(__name__)


def guard_db_path(db_path: str | Path) -> None:
    """拒绝「看起来是房间号/uid，其实是当路径传进来的」数据库路径。

    `sqlite3.connect("1946287911")` 会**在进程当前目录里造出一个名叫
    `1946287911` 的数据库文件**，然后建好全部空表 —— 一切看起来都正常，
    只是数据永远读不到。实测就是这样在仓库根留下了一个 94208 字节的
    `1946287911`（空表），排查了半天才发现是某个调用把 room_id 当 db_path 传了。

    判据要精确，不能误伤正常用法：
      - 带目录（`data/bot.db`、`C:/x/y.db`）→ 放行；
      - 带扩展名（`bot.db`、`x.sqlite3`）→ 放行；
      - 纯数字/纯字母数字下划线且**没有点**（`1946287911`、`3706957229722452`）
        → 几乎必然是把 id 当路径传了，直接报错。
    """
    s = str(db_path).strip()
    if not s:
        raise ValueError("数据库路径是空的：调用方把 id 当路径传了？")
    p = Path(s)
    if p.parent != Path(".") or p.suffix:
        return
    raise ValueError(
        f"数据库路径 {s!r} 看起来是房间号/uid，不是文件路径。"
        f"直接 connect 会在当前目录造出一个同名空库（数据永远读不到）。"
        f"请传完整路径，例如 rooms/{s}/data/bot.db。")


@dataclass(slots=True)
class GiftEvent:
    ts: int
    month: str
    uid: int
    uname: str
    event_type: str
    gift_name: str
    gift_num: int
    is_blind_box: int
    blind_box_cost: int
    actual_value: int
    profit_value: int
    raw_json: str


def _date_bounds(date_from: str = "", date_to: str = "",
                 tz=None) -> tuple[int | None, int | None]:
    """把 `YYYY-MM-DD` 的日期区间换成配置时区的 [起, 止] 时间戳（闭区间）。

    空串表示该侧不限。日期格式不对时抛 ValueError，让调用方按 400 处理。

    `tz` 是**这个库所属房间**的时区：同一个进程里可能挂着多个不同时区的房间，
    只读进程全局变量会让查询窗口整体偏移（见 `tzutil.tz_for_db_path`）。
    """
    lo = tzutil.day_range(date_from, tz)[0] if date_from else None
    hi = tzutil.day_range(date_to, tz)[1] if date_to else None
    return lo, hi


def _ranges_where(ranges: list[tuple[int, int]] | None) -> tuple[str, list]:
    """由**多个不连续**的 ts 闭区间生成 SQL 片段（`(ts>=? AND ts<=?) OR (...)`）。

    为什么需要它：日期多选允许只勾 1 号和 5 号。以前前端把选中日期取
    min/max 当单一区间发给后端，于是「只选两天」会连带处理中间所有天 ——
    对导出是给了多余数据，对**清空弹幕**是删掉用户没选的日子。
    用 ts 区间而不是 `ayabot_date(ts) IN (...)`：后者是逐行 Python 回调，
    20 万行要 0.6s，区间比较能走索引。
    """
    if not ranges:
        return "", []
    ors, params = [], []
    for lo, hi in ranges:
        ors.append("(ts >= ? AND ts <= ?)")
        params.extend([lo, hi])
    return " WHERE (" + " OR ".join(ors) + ")", params


def _date_range_where(date_from: str = "", date_to: str = "",
                      tz=None) -> tuple[str, list]:
    """生成 ` WHERE ts >= ? AND ts <= ?` 片段 + 参数。

    之所以不写成 `ayabot_date(ts) >= ?`：SQLite 里调 Python 回调是逐行开销，
    20 万行要 0.6s（日期区间只走索引是 6ms）。日期口径照样是配置时区。
    """
    lo, hi = _date_bounds(date_from, date_to, tz)
    clauses, params = [], []
    if lo is not None:
        clauses.append("ts >= ?")
        params.append(lo)
    if hi is not None:
        clauses.append("ts <= ?")
        params.append(hi)
    if not clauses:
        return "", []
    return " WHERE " + " AND ".join(clauses), params


#: 已经跑过「上舰 start_time 单位迁移」的库（绝对路径）。
#: `StatsStore` 是**每个请求**都可能新建一个的（`api_room_guards` 就是这样），
#: 而迁移里的 `WHERE start_time >= ?` 走不了索引 → 每次构造都全表扫一遍
#: guard_events。用这张表保证同一个库在一个进程里只扫一次。
_GUARD_UNIT_MIGRATED: set[str] = set()


class StatsStore:
    """统计存储。

    `STATS_EVENT_TYPE` 是「算进统计的事件类型」的唯一口径。
    历史上 `gift_events.event_type` 存的是原始协议名（SEND_GIFT / COMBO_SEND / …），
    后来又统一成 SEND_GIFT。为了让老库里的连击汇总行（COMBO_SEND）不再污染统计，
    所有聚合/排行/导出一律只看 SEND_GIFT —— 那些行本来就是前面若干条 SEND_GIFT 的
    合计副本（连击汇总金额与逐条之和完全相等，已用真实数据核对）。
    """

    STATS_EVENT_TYPE = "SEND_GIFT"

    def __init__(self, db_path: str) -> None:
        guard_db_path(db_path)
        p = Path(db_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        self._db_path = str(p)
        # **这个库所属房间的时区**。room 库路径是 rooms/<id>/data/bot.db，
        # 时区从同级 config.yaml 读（带 mtime 缓存）。读不到返回 None = 用全局。
        #
        # 为什么必须按库取：exe 模式下所有房间共用一个进程，全局时区被最后
        # 启动的房间覆盖，于是 A 房间的 12 月数据在 B 房间（UTC）跑起来之后
        # 按 ayabot_month(ts) 分组会变成 11 月 —— 用户看到「统计全是 0」。
        self._tz = tzutil.tz_for_db_path(p)
        self._conn = sqlite3.connect(p)
        # **打开成功之后、建表之前，任何一步都可能抛**（库文件坏了 → PRAGMA 就炸；
        # 磁盘满 → 建索引失败）。以前这里没有兜底：`self._conn` 已经打开，
        # 异常一抛对象就没人管了，连接**永远不会 close** ——
        # 而 Windows 上被 sqlite 打开的文件不允许改名/删除，于是：
        #   - 库坏掉时用户每刷新一次页面就泄漏一个连接 + 一直锁着 bot.db；
        #   - 错误提示里让他「把 bot.db 改名备份」，他照着做会看到
        #     `WinError 32 另一个程序正在使用此文件`（实测就是这样复现的）。
        try:
            # busy_timeout 放最前面：后面每一条 PRAGMA 都可能撞到别的连接（房间机器人、
            # 并发的导入、WebUI 的只读查询）持有的锁。
            self._conn.execute("PRAGMA busy_timeout=8000;")
            self._enable_wal()
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            # SQL 里按天/按月分组要用配置时区，不能用 SQLite 的 localtime（那是系统时区）
            tzutil.install_sqlite_functions(self._conn, self._tz)
            self._create_tables()
        except BaseException:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass
            raise

    def _enable_wal(self) -> None:
        """切到 WAL，并**容忍别人先切好了**。

        `PRAGMA journal_mode=WAL` 有一个坑：**它不遵守 busy_timeout**。
        SQLite 在切换日志模式时不会调用 busy handler，另一个连接持有数据库时
        会立刻返回 `database is locked`（不是等 8 秒）。
        实测：两个线程/进程同时首次打开一个**新建**的库，其中一个必然在
        这一行炸掉 —— 而「新建房间后立刻导入/查看统计」时前端会并发开好几个连接，
        于是用户看到「写入失败：database is locked」。

        正确做法是把它当成**幂等的乐观切换**：先读当前模式，已经是 wal 就跳过；
        切换失败就重新读一次，只要现在确实是 wal 就当成功。
        """
        try:
            if str(self._conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal":
                return  # 绝大多数情况走这里：库早就是 WAL 了，一次读，不加写锁
        except Exception:  # noqa: BLE001
            pass
        for attempt in range(6):
            try:
                got = self._conn.execute("PRAGMA journal_mode=WAL").fetchone()
                if got and str(got[0]).lower() == "wal":
                    return
            except sqlite3.OperationalError:
                pass
            # 可能被别的连接切好了：重读一次，是 wal 就算成功
            try:
                if str(self._conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal":
                    return
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.05 * (attempt + 1))
        # 实在切不过去也不至于让整个房间起不来：回滚日志模式照样能读能写，
        # 只是读写并发差一些。这里不抛，交给上层日志。
        logger.warning("切换 WAL 失败（%s），继续以其他日志模式运行", self._db_path)

    def _create_tables(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS gift_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts INTEGER NOT NULL,
                month TEXT NOT NULL,
                uid INTEGER NOT NULL,
                uname TEXT NOT NULL,
                event_type TEXT NOT NULL,
                gift_name TEXT NOT NULL,
                gift_num INTEGER NOT NULL,
                is_blind_box INTEGER NOT NULL,
                blind_box_cost INTEGER NOT NULL,
                actual_value INTEGER NOT NULL,
                profit_value INTEGER NOT NULL,
                raw_json TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_gift_events_month_uid
            ON gift_events(month, uid);

            CREATE INDEX IF NOT EXISTS idx_gift_events_month_blind
            ON gift_events(month, is_blind_box);

            CREATE INDEX IF NOT EXISTS idx_gift_events_ts
            ON gift_events(ts);

            -- 按用户查时间区间：外部统计接口（overlay/插件）和 WebUI 的
            -- 「某人的礼物明细」都是 `WHERE uid = ? AND ts >= ? AND ts <= ?`。
            -- 只有 (month, uid) 和 (ts) 两个索引时 SQLite 只能扫全表，
            -- 20 万行实测 single user_stats 要 6.7 秒；有了这个索引是毫秒级。
            CREATE INDEX IF NOT EXISTS idx_gift_events_uid_ts
            ON gift_events(uid, ts);

            CREATE TABLE IF NOT EXISTS monthly_blindbox_stats (
                month TEXT NOT NULL,
                uid INTEGER NOT NULL,
                uname TEXT NOT NULL,
                blind_box_count INTEGER NOT NULL,
                cost_total INTEGER NOT NULL,
                actual_total INTEGER NOT NULL,
                profit_total INTEGER NOT NULL,
                last_ts INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(month, uid)
            );

            CREATE TABLE IF NOT EXISTS monthly_gift_stats (
                month TEXT NOT NULL,
                uid INTEGER NOT NULL,
                uname TEXT NOT NULL,
                gift_count INTEGER NOT NULL DEFAULT 0,
                gift_num_total INTEGER NOT NULL DEFAULT 0,
                value_total INTEGER NOT NULL DEFAULT 0,
                last_ts INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(month, uid)
            );

            CREATE TABLE IF NOT EXISTS user_checkin (
                uid INTEGER PRIMARY KEY,
                uname TEXT NOT NULL,
                last_checkin_date TEXT NOT NULL,
                continuous_days INTEGER NOT NULL DEFAULT 1,
                total_days INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS anchor_stream_dates (
                date TEXT PRIMARY KEY
            );

            CREATE TABLE IF NOT EXISTS danmaku_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts INTEGER NOT NULL,
                uid INTEGER NOT NULL,
                uname TEXT NOT NULL,
                content TEXT NOT NULL
            );

            -- 弹幕日志的日期过滤 / 保留期清理 / 计数全走 ts 区间。
            -- 没有这个索引时每一次都是整表扫（10 万行实测单日过滤 13.7ms），
            -- 而保留期清理是 DELETE ... WHERE ts < ?，同样会扫全表。
            CREATE INDEX IF NOT EXISTS idx_danmaku_log_ts ON danmaku_log(ts);

            -- 大航海（上舰）记录：B站 同一次开通会推送 GUARD_BUY / USER_TOAST_MSG /
            -- USER_TOAST_MSG_V2 三种事件，靠 (uid, start_time) 唯一索引去重
            CREATE TABLE IF NOT EXISTS guard_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts INTEGER NOT NULL,
                month TEXT NOT NULL,
                uid INTEGER NOT NULL,
                uname TEXT NOT NULL,
                guard_level INTEGER NOT NULL,
                guard_name TEXT NOT NULL DEFAULT '',
                months INTEGER NOT NULL DEFAULT 1,
                price_coin INTEGER NOT NULL DEFAULT 0,
                value INTEGER NOT NULL DEFAULT 0,
                start_time INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT '',
                raw_json TEXT NOT NULL DEFAULT ''
            );

            CREATE UNIQUE INDEX IF NOT EXISTS idx_guard_events_dedupe
            ON guard_events(uid, start_time) WHERE start_time > 0;

            CREATE INDEX IF NOT EXISTS idx_guard_events_ts
            ON guard_events(ts);
            """
        )
        self._conn.commit()
        self._migrate_schema()

    def _migrate_schema(self) -> None:
        """老库补列：dedupe_key（导入去重）+ source（数据来源，便于撤销导入）。"""
        cols = {row[1] for row in self._conn.execute("PRAGMA table_info(gift_events)")}
        added = False
        if "dedupe_key" not in cols:
            self._conn.execute(
                "ALTER TABLE gift_events ADD COLUMN dedupe_key TEXT NOT NULL DEFAULT ''")
            added = True
        if "source" not in cols:
            self._conn.execute(
                "ALTER TABLE gift_events ADD COLUMN source TEXT NOT NULL DEFAULT ''")
            added = True
        # 部分唯一索引：只对「带 key 的导入行」生效，实时行（key 为空）行为完全不变
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_gift_events_dedupe "
            "ON gift_events(dedupe_key) WHERE dedupe_key <> ''")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_gift_events_source ON gift_events(source)")
        # 索引是「老库里没有、新库里有」的典型：只在 _create_tables 里加，
        # 已经存在的库不会补建（CREATE TABLE IF NOT EXISTS 不会重跑整段）。
        # 实测 20 万行：没有它时按用户查要 6.7s，有它是毫秒级。
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_gift_events_uid_ts ON gift_events(uid, ts)")
        # 弹幕日志的 ts 索引同理：`CREATE TABLE IF NOT EXISTS` 不会重跑建表段，
        # 老库永远补不上，而日期过滤 / 保留期清理 / 计数全按 ts 区间查。
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_danmaku_log_ts ON danmaku_log(ts)")
        if added:
            self._conn.commit()
        self._maybe_fix_guard_start_time_unit()

    def _maybe_fix_guard_start_time_unit(self) -> None:
        """同一个库在一个进程里只跑一次单位迁移（见 `_GUARD_UNIT_MIGRATED`）。"""
        try:
            key = str(Path(self._db_path).resolve())
        except Exception:  # noqa: BLE001
            key = str(self._db_path)
        if key in _GUARD_UNIT_MIGRATED:
            return
        # **只有真的完成才登记**：迁移碰到写锁（机器人正在写）会失败，
        # 登记了就不再重试，坏数据永远留着。失败时留空，下次构造再试一次。
        if self._fix_guard_start_time_unit():
            _GUARD_UNIT_MIGRATED.add(key)

    def _fix_guard_start_time_unit(self) -> bool:
        """把历史上写成**毫秒**的上舰 `start_time` 迁移成秒。

        以前录播 XML 导入用的是 `rec.ts * 1000`，而实时链路用 B站 的秒值。
        两次记录同一场直播时：(uid, 毫秒) 和 (uid, 秒) 是两行 → 大航海页面
        的数量、价值、舰长/提督/总督计数全部翻倍，而且**没有任何报错**。

        迁移规则（幂等，每轮启动跑一次也没副作用）：
          1. 找出 `start_time >= 10**11` 的行；
          2. 折算成秒后如果**没有**同 (uid, 秒) 的行，直接就地改写成秒；
          3. 如果有（= 实时那条），保留价值更高的那条（实付价修正过的更准），
             删掉另一条。
        整个过程在写事务里，失败就整段回滚，不会留下半截状态。
        返回 True = 已完成（含「本来就没有要改的」）；False = 这次没做成，可以重试。
        """
        result = {"updated": 0, "merged": 0}
        try:
            rows = self._conn.execute(
                "SELECT id, uid, start_time, value, price_coin FROM guard_events "
                "WHERE start_time >= ?", (10 ** 11,)).fetchall()
        except Exception:  # noqa: BLE001
            # 老库可能还没有这张表 → 视为「无事可做」，不必重试
            return True
        if not rows:
            return True
        try:
            if self._conn.in_transaction:
                self._conn.commit()
            self._conn.execute("BEGIN IMMEDIATE")
            for row_id, uid, start_ms, value, price_coin in rows:
                sec = int(start_ms) // 1000
                exist = self._conn.execute(
                    "SELECT id, value, price_coin FROM guard_events "
                    "WHERE uid = ? AND start_time = ? AND id <> ?",
                    (uid, sec, row_id)).fetchone()
                if exist is None:
                    self._conn.execute(
                        "UPDATE guard_events SET start_time = ? WHERE id = ?", (sec, row_id))
                    result["updated"] += 1
                    continue
                other_id, other_value, other_price = exist
                # 保留价值更高的那条（USER_TOAST 的实付价会修正 GUARD_BUY 的原价）
                keep_other = (int(other_value or 0), int(other_price or 0)) >= (
                    int(value or 0), int(price_coin or 0))
                drop_id = row_id if keep_other else other_id
                self._conn.execute("DELETE FROM guard_events WHERE id = ?", (drop_id,))
                if not keep_other:
                    self._conn.execute(
                        "UPDATE guard_events SET start_time = ? WHERE id = ?", (sec, row_id))
                result["merged"] += 1
            self._conn.commit()
            logger.info("上舰 start_time 单位迁移完成：改写 %d 条、合并重复 %d 条",
                        result["updated"], result["merged"])
        except Exception as exc:  # noqa: BLE001
            try:
                self._conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            logger.warning("上舰 start_time 迁移失败（保留原数据，下次再试）：%s", exc)
            return False
        return True

    @staticmethod
    def month_of_ts(ts: int) -> str:
        """时间戳 → YYYY-MM，按配置时区（与实时链路写入的 month 同口径）。"""
        return tzutil.month_str(ts)

    def record_gift_event(self, event: GiftEvent, dedupe_key: str = "", source: str = "",
                          commit: bool = True) -> bool:
        """写入一条礼物事件。返回是否真的新增（重复导入会返回 False 且不动统计）。

        dedupe_key 为空 = 实时事件，不做去重（保持原有行为）。
        导入历史数据时传稳定的 dedupe_key，同一份 XML 重复导入不会重复计数。

        只有 `STATS_EVENT_TYPE`（SEND_GIFT）才更新月度聚合：老库里可能残留
        连击汇总行（COMBO_SEND），它们是重复副本，不能让它们再进聚合。

        **明细与聚合必须同生共死**（SAVEPOINT 包住）。
        这里曾经是裸的三条语句 + 末尾 commit，中间任何一步失败都会留下
        「明细已插入、聚合没更新」的**未提交事务**，而调用方
        `LiveRobot._record_stat` 捕获异常后并不 rollback —— 下一次任何成功的写入
        都会把它一起提交掉。实测复现：

            record_gift_event(...)  # 聚合那一步抛 IntegrityError
            # → 明细 1 行留在事务里
            record_gift_event(...)  # 下一条正常写入
            # → 明细 = 3，聚合 = 2，差 1，且**永久偏**

        真实库里就是这个形状（`1946287911` 明细 86 条 / 聚合 49 条、
        `1992696442` 明细 20 / 聚合 7），所以这不是理论问题。
        另一半危害是重试：`_record_stat` 失败后会重试，若上一条 INSERT 还挂在
        同一个事务里，重试会**再插一行**（实时链路 dedupe_key 为空，撞不到唯一索引）
        → 统计比实际多一件。
        """
        # **只有实时链路（commit=True）才用 SAVEPOINT**。
        #
        # 批量导入走 `commit=False`（每 2000 条由调用方提交一次），它的原子性
        # 单位是**批次**而不是单条：`_import_xml_blocking` 里没有任何 try/except，
        # 出错就整段抛出、外层回滚整批，不会留下「明细有、聚合没有」。
        #
        # 为什么不给批量也套 SAVEPOINT：实测 6 万条的导入，每条多两条
        # `SAVEPOINT`/`RELEASE` 语句，总耗时 1.8s → 4.1s，而且实时链路
        # 抢写锁的最长等待从 94~162ms 涨到 1190~2503ms ——
        # `check_xml_import` 的「单次写锁等待 < 1.5s」当场变红。
        # 为了一个批次级别的性质付这个代价不值得。
        if not commit:
            return self._record_gift_event_stmt(event, dedupe_key, source)

        if not self._conn.in_transaction:
            self._conn.execute("BEGIN")
            started_here = True
        else:
            started_here = False
        self._conn.execute("SAVEPOINT rec_gift")
        try:
            inserted = self._record_gift_event_stmt(event, dedupe_key, source)
        except BaseException:
            # 只回滚这一条礼物，不影响外层已写入的行
            try:
                self._conn.execute("ROLLBACK TO rec_gift")
                self._conn.execute("RELEASE rec_gift")
                # 事务是我们自己开的，就必须自己结掉 —— 否则这条空事务会一直挂着
                # 占写锁，直到下一次别的写入顺手把它提交（那正是半落库的入口）。
                if started_here:
                    self._conn.rollback()
            except Exception as exc2:  # noqa: BLE001
                logger.warning("回滚单条礼物失败（连接可能已坏）：%s", exc2)
            raise
        self._conn.execute("RELEASE rec_gift")
        self._conn.commit()
        return inserted

    def _record_gift_event_stmt(self, event: GiftEvent, dedupe_key: str,
                                source: str) -> bool:
        """`record_gift_event` 的本体：**不提交、不回滚**，由外层 SAVEPOINT 兜住。"""
        counts_in_stats = event.event_type == self.STATS_EVENT_TYPE
        cur = self._conn.execute(
            """
            INSERT INTO gift_events (
                ts, month, uid, uname, event_type, gift_name, gift_num,
                is_blind_box, blind_box_cost, actual_value, profit_value, raw_json,
                dedupe_key, source
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            -- 只忽略「同一个导入去重键」这一种冲突；不要用 INSERT OR IGNORE，
            -- 那会把 NOT NULL 之类的真错误一起静默吞掉（实时链路就查不出问题了）
            ON CONFLICT(dedupe_key) WHERE dedupe_key <> '' DO NOTHING
            """,
            (
                event.ts,
                event.month,
                event.uid,
                event.uname,
                event.event_type,
                event.gift_name,
                event.gift_num,
                event.is_blind_box,
                event.blind_box_cost,
                event.actual_value,
                event.profit_value,
                event.raw_json,
                dedupe_key,
                source,
            ),
        )
        if cur.rowcount == 0:
            # 命中 dedupe_key 唯一索引：重复导入，统计不动
            return False

        if event.is_blind_box and counts_in_stats:
            self._conn.execute(
                """
                INSERT INTO monthly_blindbox_stats (
                    month, uid, uname, blind_box_count,
                    cost_total, actual_total, profit_total, last_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(month, uid) DO UPDATE SET
                    uname=excluded.uname,
                    blind_box_count=monthly_blindbox_stats.blind_box_count + excluded.blind_box_count,
                    cost_total=monthly_blindbox_stats.cost_total + excluded.cost_total,
                    actual_total=monthly_blindbox_stats.actual_total + excluded.actual_total,
                    profit_total=monthly_blindbox_stats.profit_total + excluded.profit_total,
                    last_ts=MAX(monthly_blindbox_stats.last_ts, excluded.last_ts)
                """,
                (
                    event.month,
                    event.uid,
                    event.uname,
                    event.gift_num,
                    event.blind_box_cost,
                    event.actual_value,
                    event.profit_value,
                    event.ts,
                ),
            )

        # Also update monthly gift stats (both regular and blindbox gifts)
        if counts_in_stats:
            self._conn.execute(
                """
                INSERT INTO monthly_gift_stats (
                    month, uid, uname, gift_count, gift_num_total, value_total, last_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(month, uid) DO UPDATE SET
                    uname=excluded.uname,
                    gift_count=monthly_gift_stats.gift_count + 1,
                    gift_num_total=monthly_gift_stats.gift_num_total + excluded.gift_num_total,
                    value_total=monthly_gift_stats.value_total + excluded.value_total,
                    last_ts=MAX(monthly_gift_stats.last_ts, excluded.last_ts)
                """,
                (
                    event.month,
                    event.uid,
                    event.uname,
                    1,
                    event.gift_num,
                    event.actual_value,
                    event.ts,
                ),
            )

        return True

    # 「本月盲盒」这几个读接口**一律按明细现算**，不读 monthly_blindbox_stats。
    # 聚合表是增量累加的：只要历史上任何一次「写了明细没写聚合」（旧版本、
    # 修数据的脚本、中断、手工改库），聚合就永久偏小，而用户在弹幕里问
    # 「#盲盒统计」看到的就是那个偏小的数。实测真实库确实这样：
    #   rooms/1946287911 uid 27950910 → 明细 33 盒/成本 4530/开出 4020/盈亏 -510，
    #   聚合表却写着 2880 / -1650（差 1140 电池）。
    # 明细是唯一事实来源，而且 (month, uid) / (month, is_blind_box) 两个索引都在，
    # 单月单人就是一次索引扫描，没必要为了这点性能把准确性赌在聚合上。
    # 聚合表继续照常维护（自检和「重算统计」还用它），只是不再供这些接口读取。

    def get_user_monthly_blindbox(self, month: str, uid: int) -> Optional[tuple[int, int, int, int]]:
        row = self._conn.execute(
            """
            SELECT COALESCE(SUM(gift_num), 0), COALESCE(SUM(blind_box_cost), 0),
                   COALESCE(SUM(actual_value), 0), COALESCE(SUM(profit_value), 0)
            FROM gift_events
            WHERE month = ? AND uid = ? AND is_blind_box = 1 AND event_type = 'SEND_GIFT'
            """,
            (month, uid),
        ).fetchone()
        if row is None or int(row[0]) <= 0:
            return None
        return int(row[0]), int(row[1]), int(row[2]), int(row[3])

    def get_user_monthly_blindbox_by_uname(self, month: str, uname: str) -> Optional[tuple[int, int, int, int, int]]:
        row = self._conn.execute(
            """
            SELECT uid, COALESCE(SUM(gift_num), 0), COALESCE(SUM(blind_box_cost), 0),
                   COALESCE(SUM(actual_value), 0), COALESCE(SUM(profit_value), 0)
            FROM gift_events
            WHERE month = ? AND uname = ? AND is_blind_box = 1 AND event_type = 'SEND_GIFT'
            GROUP BY uid
            ORDER BY SUM(blind_box_cost) DESC
            LIMIT 1
            """,
            (month, uname),
        ).fetchone()
        if row is None or int(row[1]) <= 0:
            return None
        return int(row[0]), int(row[1]), int(row[2]), int(row[3]), int(row[4])

    def get_user_monthly_gift_activity(self, month: str, uid: int) -> tuple[int, int]:
        row = self._conn.execute(
            """
            SELECT COUNT(1), COALESCE(SUM(gift_num), 0)
            FROM gift_events
            WHERE month = ? AND uid = ? AND event_type = 'SEND_GIFT'
            """,
            (month, uid),
        ).fetchone()
        if row is None:
            return 0, 0
        return int(row[0]), int(row[1])

    def get_monthly_gift_activity(self, month: str) -> tuple[int, int]:
        """整月「有多少条 / 多少件」礼物（不分人）。

        只用来在盲盒统计为 0 时**区分**「这个月没收到礼物」和「收到了但不是盲盒」。
        以前主播敲 `#盲盒统计` 两种情况都回「共0个，花费0，收益0」——
        用户看到一排 0 只会以为统计坏了（真实反馈原话：「关键词能触发、
        但所有统计都是 0」）。
        """
        row = self._conn.execute(
            """
            SELECT COUNT(1), COALESCE(SUM(gift_num), 0)
            FROM gift_events
            WHERE month = ? AND event_type = 'SEND_GIFT'
            """,
            (month,),
        ).fetchone()
        if row is None:
            return 0, 0
        return int(row[0]), int(row[1])

    def get_monthly_gift_name_counts(self, month: str, limit: int = 8) -> list[tuple[str, int]]:
        """整月礼物名 + 件数（降序，最多 limit 条）。

        给「收到了礼物但一件都没识别成盲盒」的告警用：日志里点名是哪几种礼物，
        才能判断是 B站 换了事件/字段，还是这个月确实没人开盲盒。
        """
        return self._gift_name_counts("month = ? AND event_type = 'SEND_GIFT'", (month,), limit)

    def get_today_gift_name_counts(
        self, start_ts: int, end_ts: int, limit: int = 8,
    ) -> list[tuple[str, int]]:
        """当天礼物名 + 件数（用途同 get_monthly_gift_name_counts）。"""
        return self._gift_name_counts(
            "ts >= ? AND ts < ? AND event_type = 'SEND_GIFT'",
            (start_ts, end_ts), limit)

    def _gift_name_counts(self, where: str, params: tuple, limit: int) -> list[tuple[str, int]]:
        if limit <= 0:
            return []
        rows = self._conn.execute(
            f"""
            SELECT gift_name, COALESCE(SUM(gift_num), 0) AS n
            FROM gift_events
            WHERE {where}
            GROUP BY gift_name
            ORDER BY n DESC
            LIMIT ?
            """,
            (*params, int(limit)),
        ).fetchall()
        return [(str(r[0]), int(r[1])) for r in rows]

    def get_monthly_blindbox_rank(self, month: str, limit: int = 10) -> list[tuple[str, int, int, int, int]]:
        rows = self._conn.execute(
            """
            SELECT uname, COALESCE(SUM(gift_num), 0), COALESCE(SUM(blind_box_cost), 0),
                   COALESCE(SUM(actual_value), 0), COALESCE(SUM(profit_value), 0)
            FROM gift_events
            WHERE month = ? AND is_blind_box = 1 AND event_type = 'SEND_GIFT'
            GROUP BY uid
            ORDER BY SUM(profit_value) DESC
            LIMIT ?
            """,
            (month, limit),
        ).fetchall()
        return [(str(r[0]), int(r[1]), int(r[2]), int(r[3]), int(r[4])) for r in rows]

    def get_monthly_total_blindbox(self, month: str) -> tuple[int, int, int, int]:
        row = self._conn.execute(
            """
            SELECT COALESCE(SUM(gift_num), 0), COALESCE(SUM(blind_box_cost), 0),
                   COALESCE(SUM(actual_value), 0), COALESCE(SUM(profit_value), 0)
            FROM gift_events
            WHERE month = ? AND is_blind_box = 1 AND event_type = 'SEND_GIFT'
            """,
            (month,),
        ).fetchone()
        if not row:
            return 0, 0, 0, 0
        return int(row[0]), int(row[1]), int(row[2]), int(row[3])

    def record_stream_date(self, date: str) -> None:
        self._conn.execute(
            "INSERT OR IGNORE INTO anchor_stream_dates (date) VALUES (?)",
            (date,),
        )
        self._conn.commit()

    def _get_previous_stream_date(self, today: str) -> Optional[str]:
        row = self._conn.execute(
            "SELECT date FROM anchor_stream_dates WHERE date < ? ORDER BY date DESC LIMIT 1",
            (today,),
        ).fetchone()
        return row[0] if row else None

    def user_checkin(self, uid: int, uname: str) -> tuple[int, int, bool]:
        """ 返回 (连续签到天数, 连续天数排名, 今日是否已签到) """
        # 必须与 app/bot.py 里 record_stream_date(_now()) 同口径，否则跨天/时区不一致会误判断签
        today = tzutil.today_str()
        prev_stream_date = self._get_previous_stream_date(today)
        already_checked = False

        # 获取当前签到状态
        row = self._conn.execute(
            "SELECT last_checkin_date, continuous_days FROM user_checkin WHERE uid = ?", (uid,)
        ).fetchone()

        if row:
            last_date, continuous = row[0], row[1]
            if last_date == today:
                # 今天已经签到过了，直接返回当前数据
                already_checked = True
            elif prev_stream_date and last_date == prev_stream_date:
                # 上次签到是上一次开播日期，直播场场不落，续签
                continuous += 1
                self._conn.execute(
                    "UPDATE user_checkin SET last_checkin_date = ?, continuous_days = ?, total_days = total_days + 1, uname = ? WHERE uid = ?",
                    (today, continuous, uname, uid),
                )
            else:
                # 漏了某场直播（或不存在上一次开播记录）-> 断签
                continuous = 1
                self._conn.execute(
                    "UPDATE user_checkin SET last_checkin_date = ?, continuous_days = ?, total_days = total_days + 1, uname = ? WHERE uid = ?",
                    (today, continuous, uname, uid),
                )
        else:
            # 第一次签到
            continuous = 1
            self._conn.execute(
                "INSERT INTO user_checkin (uid, uname, last_checkin_date, continuous_days, total_days) VALUES (?, ?, ?, 1, 1)",
                (uid, uname, today),
            )
        
        self._conn.commit()

        # 计算排名
        rank_row = self._conn.execute(
            "SELECT COUNT(1) FROM user_checkin WHERE continuous_days > ?", (continuous,)
        ).fetchone()
        rank = (rank_row[0] if rank_row else 0) + 1

        return continuous, rank, already_checked

    def get_today_total_blindbox(
        self, start_ts: int, end_ts: int,
    ) -> tuple[int, int, int, int]:
        row = self._conn.execute(
            """
            SELECT COALESCE(SUM(gift_num), 0), COALESCE(SUM(blind_box_cost), 0),
                   COALESCE(SUM(actual_value), 0), COALESCE(SUM(profit_value), 0)
            FROM gift_events
            WHERE ts >= ? AND ts < ? AND is_blind_box = 1 AND event_type = 'SEND_GIFT'
            """,
            (start_ts, end_ts),
        ).fetchone()
        return int(row[0]), int(row[1]), int(row[2]), int(row[3])

    def get_today_user_blindbox(
        self, start_ts: int, end_ts: int, uid: int,
    ) -> Optional[tuple[int, int, int, int]]:
        row = self._conn.execute(
            """
            SELECT COALESCE(SUM(gift_num), 0), COALESCE(SUM(blind_box_cost), 0),
                   COALESCE(SUM(actual_value), 0), COALESCE(SUM(profit_value), 0)
            FROM gift_events
            WHERE ts >= ? AND ts < ? AND uid = ? AND is_blind_box = 1
              AND event_type = 'SEND_GIFT'
            """,
            (start_ts, end_ts, uid),
        ).fetchone()
        if row and int(row[0]) > 0:
            return int(row[0]), int(row[1]), int(row[2]), int(row[3])
        return None

    def get_today_user_blindbox_by_uname(
        self, start_ts: int, end_ts: int, uname: str,
    ) -> Optional[tuple[int, int, int, int, int]]:
        rows = self._conn.execute(
            """
            SELECT uid, COALESCE(SUM(gift_num), 0), COALESCE(SUM(blind_box_cost), 0),
                   COALESCE(SUM(actual_value), 0), COALESCE(SUM(profit_value), 0)
            FROM gift_events
            WHERE ts >= ? AND ts < ? AND uname = ? AND is_blind_box = 1
              AND event_type = 'SEND_GIFT'
            GROUP BY uid
            ORDER BY SUM(blind_box_cost) DESC
            LIMIT 1
            """,
            (start_ts, end_ts, uname),
        ).fetchone()
        if rows and int(rows[1]) > 0:
            return int(rows[0]), int(rows[1]), int(rows[2]), int(rows[3]), int(rows[4])
        return None

    def get_today_user_gift_activity(
        self, start_ts: int, end_ts: int, uid: int,
    ) -> tuple[int, int]:
        row = self._conn.execute(
            """
            SELECT COUNT(1), COALESCE(SUM(gift_num), 0)
            FROM gift_events
            WHERE ts >= ? AND ts < ? AND uid = ? AND event_type = 'SEND_GIFT'
            """,
            (start_ts, end_ts, uid),
        ).fetchone()
        return int(row[0]), int(row[1])

    def get_today_gift_activity(self, start_ts: int, end_ts: int) -> tuple[int, int]:
        """当天「有多少条 / 多少件」礼物（不分人）。用途同 get_monthly_gift_activity。"""
        row = self._conn.execute(
            """
            SELECT COUNT(1), COALESCE(SUM(gift_num), 0)
            FROM gift_events
            WHERE ts >= ? AND ts < ? AND event_type = 'SEND_GIFT'
            """,
            (start_ts, end_ts),
        ).fetchone()
        if row is None:
            return 0, 0
        return int(row[0]), int(row[1])

    def record_danmaku(self, ts: int, uid: int, uname: str, content: str, max_entries: int = 1000) -> None:
        self._conn.execute(
            "INSERT INTO danmaku_log (ts, uid, uname, content) VALUES (?, ?, ?, ?)",
            (ts, uid, uname, content),
        )
        if max_entries > 0:
            self._conn.execute(
                "DELETE FROM danmaku_log WHERE id <= (SELECT id FROM danmaku_log ORDER BY id DESC LIMIT 1 OFFSET ?)",
                (max_entries,),
            )
        self._conn.commit()

    def get_danmaku_dates(self) -> list[str]:
        rows = self._conn.execute(
            "SELECT DISTINCT ayabot_date(ts) AS d FROM danmaku_log ORDER BY d"
        ).fetchall()
        return [r[0] for r in rows if r[0]]

    def get_danmaku_log(self, limit: int = 50, offset: int = 0, date_from: str = "", date_to: str = "",
                        asc: bool = True, cap: int = 1000,
                        ranges: list[tuple[int, int]] | None = None) -> list[dict[str, int | str]]:
        # 日期过滤一律换算成 ts 区间：既按配置时区算，又能用上 ts 索引。
        # 不要在 SQL 里写 ayabot_date(ts) —— 那是逐行回调 Python，20 万行要 0.6s，而区间比较是 6ms。
        # `ranges`（多选日期的非连续区间）优先于 date_from/date_to。
        where, params = (_ranges_where(ranges) if ranges
                         else _date_range_where(date_from, date_to, self._tz))
        order_dir = "ASC" if asc else "DESC"
        # SQLite 里负数 LIMIT = 不限（实测 LIMIT -1 返回全表），所以必须夹取。
        # `0` 不是「不限」也不是「0 条」，统一按「没指定」处理 → 默认 50。
        try:
            _lim = int(limit)
        except (TypeError, ValueError):
            _lim = 50
        if _lim <= 0:
            _lim = 50
        # 上限由调用方决定：分页接口用默认 1000 防止一次拖全表；
        # CSV 导出必须传大 cap —— 否则「导出全部弹幕」被静默截断成前 1000 条。
        try:
            _cap = max(1, int(cap))
        except (TypeError, ValueError):
            _cap = 1000
        limit = min(_lim, _cap)
        try:
            offset = max(0, int(offset))
        except (TypeError, ValueError):
            offset = 0
        sql = f"SELECT id, ts, uid, uname, content FROM danmaku_log{where} ORDER BY id {order_dir} LIMIT ? OFFSET ?"
        rows = self._conn.execute(sql, [*params, limit, offset]).fetchall()
        return [
            {"id": int(r[0]), "ts": int(r[1]), "uid": int(r[2]), "uname": str(r[3]), "content": str(r[4])}
            for r in rows
        ]

    def get_danmaku_log_count(self, date_from: str = "", date_to: str = "",
                              ranges: list[tuple[int, int]] | None = None) -> int:
        where, params = (_ranges_where(ranges) if ranges
                         else _date_range_where(date_from, date_to, self._tz))
        row = self._conn.execute(f"SELECT COUNT(*) FROM danmaku_log{where}", params).fetchone()
        return int(row[0]) if row else 0

    def clear_danmaku_log(self, date_from: str = "", date_to: str = "",
                          ranges: list[tuple[int, int]] | None = None) -> int:
        if ranges:
            where, params = _ranges_where(ranges)
            count = self._conn.execute(f"DELETE FROM danmaku_log{where}", params).rowcount
        elif date_from or date_to:
            where, params = _date_range_where(date_from, date_to, self._tz)
            count = self._conn.execute(f"DELETE FROM danmaku_log{where}", params).rowcount
        else:
            count = self._conn.execute("DELETE FROM danmaku_log").rowcount
        self._conn.commit()
        return count

    #: 破坏性操作前备份数据库的上限。超过就不复制（避免一次删数据要等好几分钟），
    #: 但仍然照常执行操作 —— 只是不会给用户"可以反悔"的错觉。
    BACKUP_MAX_BYTES = 300 * 1024 * 1024
    #: 保留最近几份备份
    BACKUP_KEEP = 5

    def backup_before_destructive(self, tag: str = "manual") -> Optional[Path]:
        """在「删数据」这类不可逆操作前，把库整份复制一份。

        为什么要有：`删除旧数据` / `重算统计` / `撤销导入` 都是不可恢复的。
        用户选错日期一次，几年的礼物记录就没了 —— 界面上没有任何后悔药。

        用 SQLite 自己的 `Connection.backup()`：它在读事务里做一致性快照，
        即使机器人正在写也不会拷到半截数据（`copy2` 会有这个风险）。

        返回备份文件路径；跳过（库太大/出错）时返回 None，调用方据此提示用户。
        """
        try:
            db_path = Path(self._db_path)
            if not db_path.exists():
                return None
            if db_path.stat().st_size > self.BACKUP_MAX_BYTES:
                logger.warning("数据库 %.0f MB 超过备份上限，跳过备份：%s",
                               db_path.stat().st_size / 1048576, db_path)
                return None
            backup_dir = db_path.parent / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            safe_tag = "".join(ch for ch in str(tag) if ch.isalnum() or ch in "-_")[:32]
            dest = backup_dir / f"bot_{stamp}_{safe_tag}.db"

            import sqlite3 as _sqlite3  # noqa: PLC0415
            target = _sqlite3.connect(str(dest))
            try:
                with target:
                    self._conn.backup(target)
            finally:
                target.close()

            # 只留最近 N 份：备份文件很占地方，不清会慢慢把磁盘吃满
            files = sorted(backup_dir.glob("bot_*.db"), key=lambda f: f.stat().st_mtime)
            for old in files[: max(0, len(files) - self.BACKUP_KEEP)]:
                old.unlink(missing_ok=True)
            logger.info("已在删除前备份数据库：%s（%.1f MB）",
                        dest, dest.stat().st_size / 1048576)
            return dest
        except Exception as exc:  # noqa: BLE001
            logger.warning("备份数据库失败（操作照常进行）：%s", exc)
            return None

    def cleanup_old_data(self, gift_days: int = 733, danmaku_days: int = 0) -> dict[str, int]:
        """删除超过指定天数的旧数据. 天数=0 表示不清理."""
        now_ts = int(time.time())
        result: dict[str, int] = {}
        if gift_days > 0:
            cutoff = now_ts - gift_days * 86400
            # 先记下会被删到哪些月份，删完才能只重算它们
            affected_months = {r[0] for r in self._conn.execute(
                "SELECT DISTINCT month FROM gift_events WHERE ts < ?", (cutoff,))}
            deleted = self._conn.execute(
                "DELETE FROM gift_events WHERE ts < ?", (cutoff,)
            ).rowcount
            result["deleted_gifts"] = deleted
            deleted_guards = self._conn.execute(
                "DELETE FROM guard_events WHERE ts < ?", (cutoff,)
            ).rowcount
            result["deleted_guards"] = deleted_guards
            if deleted:
                # 边界月份只删了一部分明细，聚合是增量累加的，不重算就会一直比明细大。
                # 受影响月份必须在删除前就查好（删完就查不到了），见上面的 affected_months。
                self.rebuild_monthly_stats(sorted(affected_months))
                self._conn.execute(
                    "DELETE FROM monthly_blindbox_stats WHERE month NOT IN (SELECT DISTINCT month FROM gift_events WHERE event_type = 'SEND_GIFT')"
                )
                self._conn.execute(
                    "DELETE FROM monthly_gift_stats WHERE month NOT IN (SELECT DISTINCT month FROM gift_events WHERE event_type = 'SEND_GIFT')"
                )
        if danmaku_days > 0:
            cutoff = now_ts - danmaku_days * 86400
            deleted = self._conn.execute(
                "DELETE FROM danmaku_log WHERE ts < ?", (cutoff,)
            ).rowcount
            result["deleted_danmaku"] = deleted
        self._conn.commit()
        return result

    # ── 大航海（上舰） ──────────────────────────────────────

    @staticmethod
    def normalize_guard_start_time(start_time: int) -> int:
        """把上舰 `start_time` 统一成**秒**。

        `guard_events` 的唯一键是 `(uid, start_time)`，而 B站 给的是秒
        （实测 `guard_info.start_time = 1792218866`）。历史上录播 XML 导入
        写过错成毫秒的值（`rec.ts * 1000`），于是「实时记过 + 再导入录播」
        会让同一次上舰变成两行，大航海的数量/价值都翻倍。

        在存储这一层做归一：任何调用方传毫秒都会被纠正，旧数据由
        `_fix_guard_start_time_unit()` 迁移。
        """
        try:
            st = int(start_time or 0)
        except (TypeError, ValueError, OverflowError):
            # OverflowError：`start_time` 来自 B站 payload 的 JSON，
            # `1e400` / `Infinity` 会被 json.loads 读成 float('inf')，
            # 而 `int(float('inf'))` 抛 OverflowError。漏掉它的后果是整条
            # 大航海记录写不进去（统计少一条 + 显式报错），而不是「时间归一化失败」。
            return 0
        # 秒级时间戳在 2001–2286 年之间是 10**9 ~ 10**10；
        # 乘以 1000 之后必然 >= 10**11。用这个界线判断不会误伤。
        if st >= 10 ** 11:
            return st // 1000
        return st

    def record_guard_event(
        self,
        *,
        ts: int,
        month: str,
        uid: int,
        uname: str,
        guard_level: int,
        guard_name: str = "",
        months: int = 1,
        price_coin: int = 0,
        value: int = 0,
        start_time: int = 0,
        source: str = "",
        raw_json: str = "",
        commit: bool = True,
    ) -> bool:
        """写入一条上舰记录（已存在则仅在价格不同时更新金额）。返回是否新增行。

        B站 同一次开通会推 GUARD_BUY（原价）与 USER_TOAST_MSG*（实付价），
        先到先存，后到的实付价会把金额纠正过来。
        """
        start_time = self.normalize_guard_start_time(start_time)
        cur = self._conn.execute(
            """
            INSERT INTO guard_events (
                ts, month, uid, uname, guard_level, guard_name,
                months, price_coin, value, start_time, source, raw_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(uid, start_time) WHERE start_time > 0 DO UPDATE SET
                price_coin = CASE
                    WHEN excluded.price_coin > 0 AND excluded.price_coin <> guard_events.price_coin
                    THEN excluded.price_coin ELSE guard_events.price_coin END,
                value = CASE
                    WHEN excluded.price_coin > 0 AND excluded.price_coin <> guard_events.price_coin
                    THEN excluded.value ELSE guard_events.value END
            """,
            (ts, month, uid, uname, guard_level, guard_name, months,
             price_coin, value, start_time, source, raw_json),
        )
        if commit:
            self._conn.commit()
        return cur.rowcount > 0

    def list_guard_events(
        self,
        date_from: str = "",
        date_to: str = "",
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """按时间倒序列出上舰记录。"""
        where = ["1=1"]
        params: list[Any] = []
        lo, hi = _date_bounds(date_from, date_to, self._tz)
        if lo is not None:
            where.append("ts >= ?")
            params.append(lo)
        if hi is not None:
            where.append("ts <= ?")
            params.append(hi)
        params.append(limit)
        rows = self._conn.execute(
            f"""
            SELECT ts, uid, uname, guard_level, guard_name, months, price_coin, value, start_time
            FROM guard_events WHERE {' AND '.join(where)}
            ORDER BY ts DESC LIMIT ?
            """,
            params,
        ).fetchall()
        keys = ("ts", "uid", "uname", "guard_level", "guard_name", "months",
                "price_coin", "value", "start_time")
        return [dict(zip(keys, row)) for row in rows]

    # ── 历史数据导入（录播弹幕 XML）────────────────────────────────

    def live_gift_index(self, start_ts: int, end_ts: int) -> dict[tuple[int, str, int], list[int]]:
        """区间内【实时记录】的礼物，按 (uid, 礼物名, 数量) 建索引，用于识别导入重叠。"""
        rows = self._conn.execute(
            """
            SELECT uid, gift_name, gift_num, ts FROM gift_events
            WHERE dedupe_key = '' AND ts BETWEEN ? AND ?
              AND event_type = 'SEND_GIFT'
            """,
            (start_ts, end_ts),
        ).fetchall()
        idx: dict[tuple[int, str, int], list[int]] = {}
        for uid, name, num, ts in rows:
            idx.setdefault((int(uid), str(name), int(num)), []).append(int(ts))
        return idx

    def guard_times(self, start_ts: int, end_ts: int) -> list[tuple[int, int, int]]:
        """区间内已有的上舰记录 (uid, guard_level, ts)。"""
        rows = self._conn.execute(
            "SELECT uid, guard_level, ts FROM guard_events WHERE ts BETWEEN ? AND ?",
            (start_ts, end_ts),
        ).fetchall()
        return [(int(a), int(b), int(c)) for a, b, c in rows]

    def rebuild_monthly_stats(self, months: list[str] | None = None) -> int:
        """按 gift_events 明细重算月度聚合。

        用于「按日期删除」这种会部分删掉某些月份的场合：聚合是增量累加的，
        删了几行之后不重算就会比明细偏大，越删越离谱。
        months=None 表示全量重算（月份很多时慢，只用于修复）。
        返回重算的月份数。
        """
        if months is None:
            months = [r[0] for r in self._conn.execute(
                "SELECT DISTINCT month FROM monthly_gift_stats "
                "UNION SELECT DISTINCT month FROM monthly_blindbox_stats "
                "UNION SELECT DISTINCT month FROM gift_events")]
        months = [m for m in months if m]
        if not months:
            return 0
        # 只重算「明细还在」的月份。保留期清理是整月删聚合、但可能只删掉某月的部分明细；
        # 如果某个日期区间的明细已经被清空而聚合还在，按明细重算会把它抹成 0 —— 那是数据丢失。
        # 所以这里主动把「没有任何明细」的月份排除掉（它们原样保留，交给清理逻辑决定）。
        placeholders0 = ",".join("?" for _ in months)
        has_detail = {r[0] for r in self._conn.execute(
            f"SELECT DISTINCT month FROM gift_events "
            f"WHERE month IN ({placeholders0}) AND event_type = 'SEND_GIFT'", months)}
        months = [m for m in months if m in has_detail]
        if not months:
            return 0
        placeholders = ",".join("?" for _ in months)
        self._conn.execute(
            f"DELETE FROM monthly_gift_stats WHERE month IN ({placeholders})", months)
        self._conn.execute(
            f"DELETE FROM monthly_blindbox_stats WHERE month IN ({placeholders})", months)
        # 与 record_gift_event 的累加口径保持一致：
        #   gift_count = 行数、gift_num_total = SUM(gift_num)、value_total = SUM(actual_value)
        self._conn.execute(
            f"""
            INSERT INTO monthly_gift_stats
                (month, uid, uname, gift_count, gift_num_total, value_total, last_ts)
            SELECT month, uid,
                   (SELECT uname FROM gift_events g2 WHERE g2.month = g.month AND g2.uid = g.uid
                    ORDER BY id DESC LIMIT 1),
                   COUNT(1), COALESCE(SUM(gift_num), 0), COALESCE(SUM(actual_value), 0),
                   COALESCE(MAX(ts), 0)
            FROM gift_events g
            WHERE month IN ({placeholders}) AND event_type = 'SEND_GIFT'
            GROUP BY month, uid
            """, months)
        self._conn.execute(
            f"""
            INSERT INTO monthly_blindbox_stats
                (month, uid, uname, blind_box_count, cost_total, actual_total, profit_total, last_ts)
            SELECT month, uid,
                   (SELECT uname FROM gift_events g2 WHERE g2.month = g.month AND g2.uid = g.uid
                    ORDER BY id DESC LIMIT 1),
                   COALESCE(SUM(gift_num), 0), COALESCE(SUM(blind_box_cost), 0),
                   COALESCE(SUM(actual_value), 0), COALESCE(SUM(profit_value), 0),
                   COALESCE(MAX(ts), 0)
            FROM gift_events g
            WHERE month IN ({placeholders}) AND is_blind_box = 1
              AND event_type = 'SEND_GIFT'
            GROUP BY month, uid
            """, months)
        self._conn.commit()
        return len(months)

    # ── 统计自检 / 修复 ─────────────────────────────────────
    #
    # 聚合是**增量**累加的：每次写礼物都会 +1/+num/+value。这条路上任何一次
    # 「写了明细但没写聚合」（旧版本、中断、手工改库、跨版本迁移）都会留下
    # 永久偏差，用户看到的现象就是「排行榜/季度统计跟明细对不上」「统计比实际少」。
    # 无法追溯历史原因，但可以检出并重算 —— 所以提供这两个方法。

    def consistency_report(self, limit: int = 20) -> dict[str, Any]:
        """比对「礼物明细」与「月度聚合」，返回偏差清单。

        只读，不改数据。偏差按 (月份, uid) 聚合，取绝对值最大的若干条。
        """
        detail = {
            (m, u): (int(c), int(n), int(v)) for m, u, c, n, v in self._conn.execute(
                """
                SELECT month, uid, COUNT(1), COALESCE(SUM(gift_num), 0),
                       COALESCE(SUM(actual_value), 0)
                FROM gift_events WHERE event_type = 'SEND_GIFT' GROUP BY month, uid
                """)
        }
        agg = {
            (m, u): (int(c), int(n), int(v)) for m, u, c, n, v in self._conn.execute(
                """
                SELECT month, uid, COALESCE(gift_count, 0), COALESCE(gift_num_total, 0),
                       COALESCE(value_total, 0)
                FROM monthly_gift_stats
                """)
        }
        blind_detail = {
            (m, u): (int(n), int(c), int(a), int(p)) for m, u, n, c, a, p in self._conn.execute(
                """
                SELECT month, uid, COALESCE(SUM(gift_num), 0),
                       COALESCE(SUM(blind_box_cost), 0), COALESCE(SUM(actual_value), 0),
                       COALESCE(SUM(profit_value), 0)
                FROM gift_events WHERE is_blind_box = 1 AND event_type = 'SEND_GIFT'
                GROUP BY month, uid
                """)
        }
        blind_agg = {
            (m, u): (int(n), int(c), int(a), int(p)) for m, u, n, c, a, p in self._conn.execute(
                """
                SELECT month, uid, COALESCE(blind_box_count, 0), COALESCE(cost_total, 0),
                       COALESCE(actual_total, 0), COALESCE(profit_total, 0)
                FROM monthly_blindbox_stats
                """)
        }

        def _diff(detail_map, agg_map) -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            for key in set(detail_map) | set(agg_map):
                d = detail_map.get(key, tuple(0 for _ in agg_map.get(key, ())))
                a = agg_map.get(key, tuple(0 for _ in d))
                # 两边长度对齐（盲盒 4 项、礼物 3 项）
                if len(d) != len(a):
                    pad = max(len(d), len(a))
                    d = tuple(d) + (0,) * (pad - len(d))
                    a = tuple(a) + (0,) * (pad - len(a))
                if d != a:
                    # 「只剩汇总、明细已被保留期清掉」不算错：那是正常的生命周期。
                    # 单独标出来，不计入 ok，也不参与重算（重算会把它抹成 0）。
                    if sum(abs(x) for x in d) == 0:
                        kind = "aggregate_only"
                    elif sum(abs(x) for x in a) == 0:
                        kind = "detail_only"
                    else:
                        kind = "drift"
                    out.append({"month": key[0], "uid": key[1], "kind": kind,
                                "detail": list(d), "aggregate": list(a),
                                "delta": [x - y for x, y in zip(d, a)]})
            out.sort(key=lambda r: -sum(abs(x) for x in r["delta"]))
            return out

        gift_diff = _diff(detail, agg)
        blind_diff = _diff(blind_detail, blind_agg)
        real = [r for r in gift_diff + blind_diff if r["kind"] != "aggregate_only"]

        def _delta_sum(diffs: list[dict[str, Any]], width: int) -> list[int]:
            """把「真正需要重算」的那些行的 delta 加起来（用户看得懂的量级）。

            `aggregate_only`（只剩汇总、明细已被保留期清掉）不算偏差，排除掉 ——
            否则老房间会永远显示「少了 N 件」，而那是正常生命周期。
            """
            out = [0] * width
            for r in diffs:
                if r["kind"] == "aggregate_only":
                    continue
                for i, v in enumerate(r["delta"][:width]):
                    out[i] += int(v)
            return out

        return {
            "ok": not real,
            "gift_mismatch_count": len(gift_diff),
            "blindbox_mismatch_count": len(blind_diff),
            "aggregate_only_count": sum(
                1 for r in gift_diff + blind_diff if r["kind"] == "aggregate_only"),
            "gift_mismatch": gift_diff[:limit],
            "blindbox_mismatch": blind_diff[:limit],
            # 需要重算的月份（只剩汇总的月份重算也修不了，不列进来）
            "months": sorted({r["month"] for r in real}),
            # 总量偏差：正数 = 明细比汇总多（汇总少记了），负数 = 汇总多记了。
            # 礼物： [事件数, 件数, 价值]；盲盒： [件数, 成本, 实际价值, 盈亏]
            # 这是「统计不对/全是 0」最有说服力的一个数：真实库 1946287911
            # 实测明细 354 事件 / 聚合只有 254 —— 差了整整 100 个事件。
            "gift_delta": _delta_sum(gift_diff, 3),
            "blindbox_delta": _delta_sum(blind_diff, 4),
        }

    def _monthly_deltas(self) -> list[tuple[str, int, int, int, int, int, int, int, int]]:
        """按月算「明细 - 汇总」的差，**只扫一遍明细**。

        返回 `[(month, gΔc, gΔn, gΔv, bΔc, bΔn, bΔv, bΔp, ...)]`
        （礼物 3 维 + 盲盒 4 维；礼物没有盈亏维度，`bΔp` 是盲盒盈亏）。

        **`d LEFT JOIN a` 的方向是有意的**：从明细出发左连汇总，于是
        「只有汇总、明细已被保留期清掉」的 (month, uid) 自动被排除 —— 那是正常
        生命周期，不能算成偏差。反过来从汇总出发会把它们全算进来，
        每个跑过清理的老房间都会显示「汇总多记了 N 件」。

        字段口径与 `consistency_report()` 的 detail/agg 元组**逐项一致**：
            礼物 c=COUNT(*), n=SUM(gift_num), v=SUM(actual_value)
                 c=gift_count, n=gift_num_total, v=value_total
            盲盒 c=SUM(gift_num)（仅 is_blind_box=1）, n=SUM(blind_box_cost), ...
                 c=blind_box_count, n=cost_total, v=actual_total, p=profit_total
        """
        # 一趟扫描同时算礼物和盲盒：盲盒那几列用 CASE 把非盲盒行归零。
        # 分两趟（一趟礼物一趟盲盒）要扫 200k 行两次，实测慢一倍。
        sql = """
            WITH d AS (
                SELECT month, uid,
                       COUNT(*)                                      AS gc,
                       SUM(gift_num)                                 AS gn,
                       SUM(actual_value)                             AS gv,
                       SUM(CASE WHEN is_blind_box = 1 THEN gift_num      ELSE 0 END) AS bc,
                       SUM(CASE WHEN is_blind_box = 1 THEN blind_box_cost ELSE 0 END) AS bn,
                       SUM(CASE WHEN is_blind_box = 1 THEN actual_value   ELSE 0 END) AS bv,
                       SUM(CASE WHEN is_blind_box = 1 THEN profit_value   ELSE 0 END) AS bp
                FROM gift_events WHERE event_type = 'SEND_GIFT'
                GROUP BY month, uid
            ), ag AS (
                SELECT month, uid, gift_count, gift_num_total, value_total
                FROM monthly_gift_stats
            ), ab AS (
                SELECT month, uid, blind_box_count, cost_total, actual_total, profit_total
                FROM monthly_blindbox_stats
            )
            SELECT d.month,
                   SUM(d.gc - COALESCE(ag.gift_count, 0)),
                   SUM(d.gn - COALESCE(ag.gift_num_total, 0)),
                   SUM(d.gv - COALESCE(ag.value_total, 0)),
                   SUM(CASE WHEN ab.uid IS NULL THEN 0
                            ELSE d.bc - COALESCE(ab.blind_box_count, 0) END),
                   SUM(CASE WHEN ab.uid IS NULL THEN 0
                            ELSE d.bn - COALESCE(ab.cost_total, 0) END),
                   SUM(CASE WHEN ab.uid IS NULL THEN 0
                            ELSE d.bv - COALESCE(ab.actual_total, 0) END),
                   SUM(CASE WHEN ab.uid IS NULL THEN 0
                            ELSE d.bp - COALESCE(ab.profit_total, 0) END)
            FROM d
            LEFT JOIN ag ON ag.month = d.month AND ag.uid = d.uid
            LEFT JOIN ab ON ab.month = d.month AND ab.uid = d.uid
            GROUP BY d.month
        """
        rows = self._conn.execute(sql).fetchall()
        return [(str(r[0]),) + tuple(int(x or 0) for x in r[1:]) for r in rows]

    def stats_drift_summary(self) -> dict[str, Any]:
        """给心跳用的**紧凑**偏差摘要（不要 per-uid 明细）。

        房间机器人启动时算一次（在**线程里**，见 `LiveRobot._refresh_stats_drift`），
        写进心跳；WebUI 从心跳读，卡片上就能提示「汇总比明细少了 N 件」。

        **不能用 `consistency_report(limit=0)`**：那是 4 个全表 GROUP BY 再在
        Python 里建 per-uid 字典，20 万行实测 694 ms —— 而它是同步调的，
        会直接卡住事件循环（exe 下所有房间一起哑）。
        """
        try:
            rows = self._monthly_deltas()
        except sqlite3.Error:
            # 老库缺表/缺列：退回原来的实现（慢但兼容）
            return self._stats_drift_summary_slow()
        months = sorted({m for m, *d in rows if any(d)})
        return {
            "ok": not months,
            "gift_missing_events": sum(d[0] for _, *d in rows),
            "gift_missing_items": sum(d[1] for _, *d in rows),
            "gift_missing_value": sum(d[2] for _, *d in rows),
            "blindbox_missing_items": sum(d[3] for _, *d in rows),
            "months": len(months),
            "month_list": months[:6],
        }

    def _stats_drift_summary_slow(self) -> dict[str, Any]:
        """兼容路径（老库缺表/缺列时用 `consistency_report`）。"""
        rep = self.consistency_report(limit=0)
        gd = rep.get("gift_delta") or [0, 0, 0]
        bd = rep.get("blindbox_delta") or [0, 0, 0, 0]
        months = rep.get("months") or []
        return {
            "ok": bool(rep.get("ok")),
            # 汇总比明细少的**件数**（负数时用绝对值显示「多记了」）
            "gift_missing_events": int(gd[0]) if len(gd) > 0 else 0,
            "gift_missing_items": int(gd[1]) if len(gd) > 1 else 0,
            # 金额（电池）。真实库里就有「事件数和件数都对、只有金额不一样」的库
            # （1992696442），只看件数会显示「少了 0 件」，等于没说。
            "gift_missing_value": int(gd[2]) if len(gd) > 2 else 0,
            "blindbox_missing_items": int(bd[0]) if len(bd) > 0 else 0,
            "months": len(months),
            "month_list": months[:6],
        }

    def repair_stats(self) -> dict[str, Any]:
        """按明细重算月度聚合，返回修复前后的偏差情况。

        `rebuild_monthly_stats(None)` 会跳过「没有任何明细」的月份，
        所以保留期已经清掉明细的月份不会被抹成 0。
        """
        before = self.consistency_report()
        months = before.get("months") or []
        rebuilt = self.rebuild_monthly_stats(months or None)
        after = self.consistency_report()
        return {"rebuilt_months": int(rebuilt), "before": before, "after": after}

    def list_import_sources(self) -> list[dict[str, Any]]:
        """已导入的批次（按 source 归并），供「撤销导入」列表用。"""
        out: list[dict[str, Any]] = []
        # 必须把 gift_events 和 guard_events 都算进来：只含上舰记录的 XML（没有礼物）
        # 也是合法导入，如果只查 gift_events，这种批次在界面上根本不出现，就撤不掉了。
        # 一次聚合两张表，避免每批再来一次 COUNT（批次多时是 N+1）。
        gift_rows = {
            r[0]: (r[1], r[2], r[3], r[4]) for r in self._conn.execute(
                """
                SELECT source, COUNT(1), COALESCE(SUM(gift_num), 0), MIN(ts), MAX(ts)
                FROM gift_events WHERE source LIKE 'xml:%' GROUP BY source
                """
            ).fetchall()
        }
        guard_rows = {
            r[0]: (r[1], r[2], r[3]) for r in self._conn.execute(
                """
                SELECT source, COUNT(1), MIN(ts), MAX(ts)
                FROM guard_events WHERE source LIKE 'xml:%' GROUP BY source
                """
            ).fetchall()
        }
        for source in set(gift_rows) | set(guard_rows):
            events, num, g_first, g_last = gift_rows.get(source, (0, 0, 0, 0))
            guard, d_first, d_last = guard_rows.get(source, (0, 0, 0))
            first_ts = min([t for t in (g_first, d_first) if t] or [0])
            last_ts = max([t for t in (g_last, d_last) if t] or [0])
            # source 形如 xml:文件名#内容摘要；摘要只用于区分同名文件，界面默认不显示
            raw_name = str(source)[4:] or str(source)
            name, _, short = raw_name.partition("#")
            out.append({
                "source": source,
                "name": name or raw_name,
                "short": short,
                "gift_events": int(events),
                "gift_num": int(num),
                "guard_events": int(guard),
                "first_ts": int(first_ts or 0),
                "last_ts": int(last_ts or 0),
            })
        # 最近导入/最近的场次排前面（原来是 SQL 的 ORDER BY last_ts DESC）
        out.sort(key=lambda x: (-x["last_ts"], x["name"]))
        # 同名批次同时存在时，把摘要补到名字后面，否则两个「danmaku.xml」看着一模一样
        seen: dict[str, int] = {}
        for item in out:
            seen[item["name"]] = seen.get(item["name"], 0) + 1
        for item in out:
            if seen.get(item["name"], 0) > 1 and item["short"]:
                item["name"] = f"{item['name']} ({item['short']})"
        return out

    def delete_gift_events_by_source(self, source: str) -> dict[str, int]:
        """撤销一次导入：按行精确扣回月度聚合，再删行（不重算，避免与保留期清理打架）。

        整个撤销必须在一个**写事务**里完成。先 SELECT 出要扣的明细、再 DELETE、
        再按差额扣聚合，这三步之间一旦让别的连接提交（导入是分批提交的），
        DELETE 删掉的行数就和 SELECT 时看到的不一样了 —— 聚合会与明细永久对不上。
        （实测：撤销时明细 2000 行，DELETE 删掉 4000 行，聚合仍记着 2000 条/20000 电池，
        再点撤销也修不回来，因为明细已经没了。）
        BEGIN IMMEDIATE 先拿写锁，后面的数据集才是稳定的。
        """
        conn = self._conn
        if conn.in_transaction:
            conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        try:
            rows = conn.execute(
                """
                SELECT month, uid, is_blind_box, gift_num, blind_box_cost,
                       actual_value, profit_value, ts
                FROM gift_events WHERE source = ? AND event_type = 'SEND_GIFT'
                """,
                (source,),
            ).fetchall()
            # 注意：这里**不能**在 rows 为空时直接 return —— 只含上舰记录的批次
            # 在 gift_events 里一行都没有，直接返回就撤不掉那批上舰记录了。
            if not rows:
                guard_deleted = conn.execute(
                    "DELETE FROM guard_events WHERE source = ?", (source,)).rowcount
                conn.commit()
                return {"deleted": 0, "guard_deleted": int(guard_deleted)}

            blind_delta: dict[tuple[str, int], list[int]] = {}
            gift_delta: dict[tuple[str, int], list[int]] = {}
            for month, uid, is_blind, num, cost, actual, profit, _ts in rows:
                g = gift_delta.setdefault((month, uid), [0, 0, 0, 0])
                g[0] += 1
                g[1] += int(num)
                g[2] += int(actual)
                g[3] = max(g[3], int(_ts))
                if is_blind:
                    b = blind_delta.setdefault((month, uid), [0, 0, 0, 0])
                    b[0] += int(num)
                    b[1] += int(cost)
                    b[2] += int(actual)
                    b[3] += int(profit)

            for (month, uid), d in gift_delta.items():
                conn.execute(
                    """
                    UPDATE monthly_gift_stats
                       SET gift_count = gift_count - ?,
                           gift_num_total = gift_num_total - ?,
                           value_total = value_total - ?
                     WHERE month = ? AND uid = ?
                    """,
                    (d[0], d[1], d[2], month, uid),
                )
            for (month, uid), d in blind_delta.items():
                conn.execute(
                    """
                    UPDATE monthly_blindbox_stats
                       SET blind_box_count = blind_box_count - ?,
                           cost_total = cost_total - ?,
                           actual_total = actual_total - ?,
                           profit_total = profit_total - ?
                     WHERE month = ? AND uid = ?
                    """,
                    (d[0], d[1], d[2], d[3], month, uid),
                )
            # 扣到全 0 的行直接删掉，别在排行榜里留空壳
            conn.execute(
                "DELETE FROM monthly_gift_stats WHERE gift_count <= 0 AND value_total <= 0")
            conn.execute(
                "DELETE FROM monthly_blindbox_stats WHERE blind_box_count <= 0 AND cost_total <= 0")

            deleted = conn.execute(
                "DELETE FROM gift_events WHERE source = ?", (source,)).rowcount
            guard_deleted = conn.execute(
                "DELETE FROM guard_events WHERE source = ?", (source,)).rowcount
            conn.commit()
            return {"deleted": int(deleted), "guard_deleted": int(guard_deleted)}
        except BaseException:
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            raise

    def get_guard_totals(self, date_from: str = "", date_to: str = "") -> dict[str, Any]:
        """上舰数量与价值汇总（value 单位：电池）。"""
        where = ["1=1"]
        params: list[Any] = []
        lo, hi = _date_bounds(date_from, date_to, self._tz)
        if lo is not None:
            where.append("ts >= ?")
            params.append(lo)
        if hi is not None:
            where.append("ts <= ?")
            params.append(hi)
        row = self._conn.execute(
            f"""
            SELECT COUNT(*), COALESCE(SUM(value), 0),
                   COALESCE(SUM(CASE WHEN guard_level = 3 THEN 1 ELSE 0 END), 0),
                   COALESCE(SUM(CASE WHEN guard_level = 2 THEN 1 ELSE 0 END), 0),
                   COALESCE(SUM(CASE WHEN guard_level = 1 THEN 1 ELSE 0 END), 0)
            FROM guard_events WHERE {' AND '.join(where)}
            """,
            params,
        ).fetchone()
        return {
            "count": int(row[0] or 0),
            "value": int(row[1] or 0),
            "captain": int(row[2] or 0),
            "commander": int(row[3] or 0),
            "governor": int(row[4] or 0),
        }

    def close(self) -> None:
        self._conn.close()

    def delete_events_before(self, before_ts: int) -> dict[str, int]:
        """删除指定时间戳之前的所有数据，返回删除条数。

        **边界月份必须重算聚合**：月度汇总（`monthly_*_stats`）是增量累加的，
        只删掉「已经没有明细的月份」是不够的 —— 部分删除的月份里，汇总仍然
        把已删除的那部分算在里面，于是聚合永远大于明细（第 5/12 轮同样的问题）。
        受影响月份必须在删除**之前**取（删完就查不到了）。
        """
        affected = [r[0] for r in self._conn.execute(
            "SELECT DISTINCT month FROM gift_events WHERE ts < ?", (before_ts,)
        ).fetchall()]
        affected_guard = [r[0] for r in self._conn.execute(
            "SELECT DISTINCT month FROM guard_events WHERE ts < ?", (before_ts,)
        ).fetchall()]

        deleted_gift = self._conn.execute(
            "DELETE FROM gift_events WHERE ts < ?", (before_ts,)
        ).rowcount
        deleted_guards = self._conn.execute(
            "DELETE FROM guard_events WHERE ts < ?", (before_ts,)
        ).rowcount

        if deleted_gift and affected:
            self.rebuild_monthly_stats(sorted(set(affected)))

        # 整月已经没有明细的汇总行直接删掉（rebuild 之后这里通常已经没东西可删）
        deleted_blind = self._conn.execute(
            "DELETE FROM monthly_blindbox_stats WHERE month NOT IN (SELECT DISTINCT month FROM gift_events WHERE event_type = 'SEND_GIFT')"
        ).rowcount

        deleted_gift_stats = self._conn.execute(
            "DELETE FROM monthly_gift_stats WHERE month NOT IN (SELECT DISTINCT month FROM gift_events WHERE event_type = 'SEND_GIFT')"
        ).rowcount

        self._conn.commit()
        return {
            "deleted_gift_events": deleted_gift,
            "deleted_guard_events": deleted_guards,
            "deleted_blindbox_stats": deleted_blind,
            "deleted_gift_stats": deleted_gift_stats,
        }
