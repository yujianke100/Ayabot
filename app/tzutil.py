"""全项目统一的时区口径。

**问题背景**
以前这个项目里同时存在三套时间算法，用户机器时区不是东八区时会各自飘：

1. `app/bot.py` 的 `_now()` —— 用 `config.runtime.timezone`（默认 Asia/Shanghai），
   写 `gift_events.month` / `guard_events.month` / `anchor_stream_dates.date` 都是它。
2. `app/storage.py` 的 `month_of_ts()` / `datetime.now()` —— 用**系统本地时区**。
3. 所有 SQL 里的 `date(ts, 'unixepoch', 'localtime')` —— SQLite 的 `localtime`
   也是**系统本地时区**（跟配置完全无关），还有一处 `date(ts, 'unixepoch')`
   干脆是 **UTC**。

结果是同一份数据在「按月统计」（配置时区）和「按日期筛选 / 导出 / 删除」
（系统时区 / UTC）之间对不上，跨天、跨月的场次会错位。

**本模块的口径**
所有「今天 / 某天 / 某月」一律用 `config.runtime.timezone`：

- Python 侧：`now()` / `today_str()` / `day_str()` / `month_str()` / `day_range()`
- SQL 侧：连接上注册 `ayabot_date(ts)` 与 `ayabot_month(ts)`，替代
  `date(ts,'unixepoch','localtime')`。凡是按天分组/过滤的 SQL 都必须用这两个函数，
  不要再写 `localtime`。

时区在进程启动时由配置设定一次（`set_config_timezone`），之后全局只读。

**但一个进程里可能同时有多个不同时区的房间**（exe 模式下所有房间都是同一个
进程里的 Task）。所以「按房间」的东西不能只读全局：数据库连接用
`install_sqlite_functions(conn, tz_for_db_path(db))`，日期窗口用
`day_range(date, tz)`，Bot 写入用自己的 `_tz`。全局只作兜底。
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, tzinfo
from pathlib import Path

_TZ_NAME = "Asia/Shanghai"
_TZ: tzinfo | None = None
_TZ_READY = False


def _load_tz(name: str) -> tzinfo | None:
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(str(name))
    except Exception:
        return None


def set_config_timezone(name: str | None) -> None:
    """由配置初始化（`config.runtime.timezone`）。解析失败退回系统本地时区。"""
    global _TZ_NAME, _TZ, _TZ_READY
    _TZ_NAME = (str(name) if name else "Asia/Shanghai").strip() or "Asia/Shanghai"
    _TZ = _load_tz(_TZ_NAME)
    _TZ_READY = True


def get_tz() -> tzinfo | None:
    global _TZ_READY, _TZ
    if not _TZ_READY:
        _TZ = _load_tz(_TZ_NAME)
        _TZ_READY = True
    return _TZ


def tz_name() -> str:
    return _TZ_NAME


def now() -> datetime:
    """配置时区的当前时间（带 tzinfo；解析不到时区时退回本地时间）。"""
    tz = get_tz()
    return datetime.now(tz) if tz else datetime.now()


def today_str() -> str:
    return now().strftime("%Y-%m-%d")


def day_str(ts: int | float) -> str:
    """时间戳 → 配置时区的 YYYY-MM-DD。"""
    return datetime.fromtimestamp(int(ts), get_tz()).strftime("%Y-%m-%d")


def month_str(ts: int | float | None = None) -> str:
    """时间戳（默认当前）→ 配置时区的 YYYY-MM。"""
    if ts is None:
        return now().strftime("%Y-%m")
    return datetime.fromtimestamp(int(ts), get_tz()).strftime("%Y-%m")


class BadDateError(ValueError):
    """日期字符串不合法（格式不对 / 不存在的日期 / 超出可表示范围）。

    **单独一个类型是为了让 WebUI 能统一转 400**：以前 `day_range` 直接抛
    `ValueError` / `OverflowError`，只有少数几个端点自己 catch 了 ValueError，
    其余一律冒到容器层变成 500 —— 用户在手改 URL / 日期框留着旧值 / 选了
    一个很远的年份时，看到的是 `{"error":"time data 'abc' does not match
    format '%Y-%m-%d'"}`（英文）或者干脆一片空白。

    实测（模糊测试，38 条 GET 路由 × 20 种敌意值）：`/api/danmaku_log`、
    `/api/rooms/{id}/danmaku/export`、`/api/rooms/{id}/export_all`、
    `/api/rooms/{id}/guards`、`/api/rooms/{id}/ranking` 都会 500。
    """


def day_range(date_str: str, tz: tzinfo | None = None) -> tuple[int, int]:
    """`YYYY-MM-DD`（按配置时区解释）→ 当天的 [起, 止] 时间戳，闭区间。

    `tz` 给了就用它（房间自己的时区），否则用进程全局的配置时区。见
    `tz_for_db_path()` 的说明：一个进程里可能同时挂着多个不同时区的房间。

    非法日期一律抛 `BadDateError`（`ValueError` 的子类，老的
    `except ValueError` 仍然有效），绝不把 `OverflowError` 漏出去。
    """
    try:
        d = datetime.strptime(str(date_str).strip()[:10], "%Y-%m-%d")
        tz = tz or get_tz()
        start = d.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=tz)
    except (ValueError, TypeError) as exc:
        raise BadDateError(f"日期 {date_str!r} 不合法，应为 YYYY-MM-DD") from exc
    try:
        end = start + timedelta(days=1) - timedelta(seconds=1)
    except OverflowError:
        # `9999-12-31` 是 datetime 能表示的最后一天：再 +1 天就溢出。
        # 用户选一个很远的年份（日期控件拖到头 / 手输 9999）能真实撞上，
        # 报 "date value out of range" 完全没意义 —— 当天结束就是
        # 9999-12-31 23:59:59，用秒偏移算出来即可。
        end = start + timedelta(seconds=86399)
    try:
        return int(start.timestamp()), int(end.timestamp())
    except (OverflowError, OSError) as exc:
        raise BadDateError(f"日期 {date_str!r} 超出可表示范围") from exc


def day_start_ts(dt: datetime | None = None) -> int:
    """配置时区下「当天 00:00」的时间戳。

    不要写成 `datetime(d.year, d.month, d.day).timestamp()` —— 那是 **naive** datetime，
    `.timestamp()` 会按**系统本地时区**解释它。系统时区不是配置时区时，取到的「今天零点」
    会整体偏移（东八区 vs UTC 差 8 小时），`#今日盲盒` 这类按「今天」统计的功能就错窗口。
    """
    d = dt or now()
    return int(d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())


def day_end_ts(dt: datetime | None = None) -> int:
    """配置时区下「当天 23:59:59」之后一刻的时间戳（当天上界，开区间）。"""
    return day_start_ts(dt) + 86400


def range_before(date_str: str) -> int:
    """`YYYY-MM-DD`（配置时区）当天 00:00:00 的时间戳，用于「删除某日之前」。"""
    return day_range(date_str)[0]


def period_range(period: str) -> tuple[int, int]:
    """today / week / month / all → [起, 止] 时间戳（配置时区，周一为一周起点）。"""
    n = now()
    tz = get_tz()
    if period == "today":
        start = n.replace(hour=0, minute=0, second=0, microsecond=0)
        return int(start.timestamp()), int(time.time())
    if period == "week":
        monday = (n - timedelta(days=n.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0)
        return int(monday.timestamp()), int(time.time())
    if period == "month":
        start = n.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return int(start.timestamp()), int(time.time())
    return 0, int(time.time())


# ── SQL 函数 ──────────────────────────────────────────────────────

def install_sqlite_functions(conn, tz: tzinfo | None = None) -> None:
    """在 sqlite 连接上注册时区函数，供 SQL 里按配置时区分组/过滤。

    用法：把 `date(ts, 'unixepoch', 'localtime')` 换成 `ayabot_date(ts)`，
    把 `strftime('%Y-%m', ts, 'unixepoch', 'localtime')` 换成 `ayabot_month(ts)`。

    `tz` 给了就**钉死在这个连接上**（房间自己的时区），不读进程全局变量 ——
    否则同一进程里的另一个房间改了全局时区，这个房间的查询就会整体偏移。
    """
    conn.create_function("ayabot_date", 1, _make_sql_fn("%Y-%m-%d", tz), deterministic=True)
    conn.create_function("ayabot_month", 1, _make_sql_fn("%Y-%m", tz), deterministic=True)


def _make_sql_fn(fmt: str, tz: tzinfo | None):
    """造一个 `ts -> 格式化字符串` 的 SQL 回调，tz 固定在闭包里。"""
    def _fn(ts) -> str | None:
        if ts is None:
            return None
        try:
            return datetime.fromtimestamp(int(ts), tz or get_tz()).strftime(fmt)
        except (ValueError, OSError, OverflowError):
            return None
    return _fn


def _sql_date(ts) -> str | None:
    return _make_sql_fn("%Y-%m-%d", None)(ts)


def _sql_month(ts) -> str | None:
    return _make_sql_fn("%Y-%m", None)(ts)


def parse_tz(name: str | None) -> tzinfo | None:
    """`Asia/Shanghai` → tzinfo；名字为空/非法返回 None（调用方退回本地时间）。"""
    return _load_tz(str(name)) if name else None


#: `<rooms>/<id>/config.yaml` → (mtime, tz)。房间数很少，上限只是防手滑。
_TZ_FOR_DB_CACHE: dict[str, tuple[float, tzinfo | None]] = {}
_TZ_FOR_DB_CACHE_MAX = 512


def tz_for_db_path(db_path) -> tzinfo | None:
    """从房间数据库路径推出**这个房间自己**的时区。

    路径约定（全项目唯一口径）：`<base>/rooms/<room_id>/data/bot.db`，
    房间配置在同级 `config.yaml` 的 `runtime.timezone`。

    为什么必须按路径取、不能只信全局：exe（冻结）模式下所有房间机器人都是
    **同一个进程里的 Task**，`set_config_timezone` 是进程级全局变量，最后一个
    启动的房间会覆盖其它房间。实测复现（两个房间 A=Asia/Shanghai、B=UTC）：

        礼物发生在 2026-12-01 02:00 +08（= 2026-11-30 18:00 UTC）
        A 写入 monthly_gift_stats.month = '2026-12'
        B 启动后 ayabot_month(ts) = '2026-11'
        → 查 2026-12 的明细命中 **0 条**，用户看到「这个月统计全是 0」

    读不到配置（旧版全局库、非房间路径、配置损坏）返回 None，调用方退回
    `get_tz()` —— 和改动之前的行为一致，不会把没有房间配置的调用方搞坏。
    """
    try:
        cfg = Path(db_path).parent.parent / "config.yaml"
    except (TypeError, ValueError):
        return None
    key = str(cfg)
    try:
        mtime = cfg.stat().st_mtime
    except OSError:
        return None
    hit = _TZ_FOR_DB_CACHE.get(key)
    if hit is not None and hit[0] == mtime:
        return hit[1]
    name = ""
    try:
        import yaml  # noqa: PLC0415
        try:
            from yaml import CSafeLoader as _Loader  # noqa: PLC0415
        except Exception:  # noqa: BLE001
            _Loader = yaml.SafeLoader
        raw = yaml.load(cfg.read_text(encoding="utf-8", errors="replace"), Loader=_Loader)
        if isinstance(raw, dict):
            name = str(((raw.get("runtime") or {}) if isinstance(raw.get("runtime"), dict)
                        else {}).get("timezone") or "")
    except Exception:  # noqa: BLE001
        name = ""
    tz = parse_tz(name)
    if len(_TZ_FOR_DB_CACHE) > _TZ_FOR_DB_CACHE_MAX:
        _TZ_FOR_DB_CACHE.clear()      # 只丢缓存，不用它存状态
    _TZ_FOR_DB_CACHE[key] = (mtime, tz)
    return tz
