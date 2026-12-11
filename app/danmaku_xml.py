"""录播弹幕 XML 解析：把历史录播的弹幕文件还原成可入库的礼物 / 上舰事件。

为什么需要它
------------
机器人只能记录「运行时」的礼物，用户想补历史排行只能从录播工具导出的弹幕 XML 里捞。
本模块只负责**解析与换算**，不碰数据库；写库在 `app/storage.py`（带 dedupe_key，可重复导入）。

支持的 XML 形态（BililiveRecorder / 录播姬，兼容 mikufans 主站格式）
------------------------------------------------------------------
    <i>
      <metadata><record_start_time>2024-12-01T18:05:02+08:00</record_start_time>…</metadata>
      <BililiveRecorderRecordInfo roomid name start_time/>          <!-- 新版，ISO8601 -->
      <d p="12.345,1,25,16777215,1750000000000,0,<uid>,0" uid="" user="昵称">弹幕文本</d>
      <gift ts="13.000" uid="123" user="昵称" giftname="辣条" giftcount="1" [raw='{…}']/>
      <guard ts="18.000" uid="123" user="昵称" level="3" count="1" [raw='{…}']/>
      <sc ts="50.000" uid="123" user="昵称" price="30" time="60">醒目留言</sc>
    </i>

时间口径
--------
`<gift>` / `<guard>` / `<sc>` 的 `ts` 是**相对录制开始**的秒数（浮点），不是时间戳。
换算成绝对时间必须拿到录制起始时间，三种来源按优先级：

1. `<metadata><record_start_time>`（ISO8601，带时区）
2. `<BililiveRecorderRecordInfo start_time>`
3. 从 `<d>` 的 `p` 第 5 段（发送时间戳，毫秒）反推 base = send_ts/1000 - p[0]

三者都没有时**不可导入**（无法确定是哪一天的数据），直接报错，绝不瞎猜。

金额口径（与实时记录保持一致）
------------------------------
实时事件里 `raw_json.total_coin` 是金瓜子（1000 金瓜子 = 1 元），排行 SQL 用 /1000 换算成元。
录播姬**默认不写 raw**（`RecordDanmakuRaw` 默认关闭），此时 XML 里只有礼物名和数量、没有金额，
只能按礼物名查表估算：

  * 有 `raw`                     → 用真实字段，盲盒也能完整还原（最准）
  * 无 `raw`、礼物名查得到价格   → price × giftcount
  * 无 `raw`、礼物名查不到价格   → 数量照样入库，金额记 0，并在结果里报「未知价格」条数

盲盒：XML 里的开盒结果就是普通的 `<gift>`，**没有 raw 时无法区分是否盲盒**，
所以无 raw 的 XML 不做盲盒统计（不会把普通礼物误判成盲盒，也不会算出假的盈亏）。
"""
from __future__ import annotations

import io
import json
import hashlib
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime

# 大航海单价（金瓜子），按 guard_level：B站 只有这三档
GUARD_UNIT_PRICE = {3: 198000, 2: 1998000, 1: 19998000}
GUARD_NAMES = {1: "总督", 2: "提督", 3: "舰长"}

# 一条录播 XML 允许的最大体积：解析时要整个读进内存，给太大只会把用户机器拖死。
# 典型一场 8 小时直播的弹幕文件是几 MB 到十几 MB，64 MB 已经很宽松。
MAX_XML_BYTES = 64 * 1024 * 1024

# 单份文件里礼物 + 上舰的最大条数。每个事件都要在内存里留一条记录等着算时间，
# 异常文件（比如把好几个月的合并成一个、或者结构异常）会把内存吃满，这里兜个底。
MAX_EVENTS = 200_000

_ISO_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})")


@dataclass(slots=True)
class GiftRec:
    ts: int
    uid: int
    uname: str
    name: str
    num: int
    raw: dict | None = None


@dataclass(slots=True)
class GuardRec:
    ts: int
    uid: int
    uname: str
    level: int
    months: int
    raw: dict | None = None


@dataclass(slots=True)
class ParseResult:
    gifts: list[GiftRec] = field(default_factory=list)
    guards: list[GuardRec] = field(default_factory=list)
    chat_count: int = 0
    sc_count: int = 0
    base_ts: int | None = None
    base_source: str = ""
    start_ts: int | None = None
    end_ts: int | None = None
    dropped_no_uid: int = 0
    dropped_bad: int = 0
    has_raw: bool = False
    warnings: list[str] = field(default_factory=list)
    room_id_hint: str = ""
    anchor_hint: str = ""
    # 相对录制开始的秒数（解析时先收着，base 确定后再换算成绝对时间）
    gift_rel: list[float] = field(default_factory=list)
    guard_rel: list[float] = field(default_factory=list)


class DanmakuXmlError(ValueError):
    """XML 无法用于导入（格式不对 / 缺少录制时间）。"""


def _safe_int(val, default: int = 0) -> int:
    try:
        if val is None or val == "":
            return default
        return int(float(str(val).strip()))
    except (TypeError, ValueError):
        return default
    except OverflowError:
        # `float("inf")` / `"1e400"` → OverflowError，窄 except 漏掉的话
        # 一条畸形 XML 就能让整份导入崩掉（用户看到「解析失败」而不知道是哪条）
        return default


#: 录播时间基准的合理区间。低于 2010 的一律当成「录制器没拿到真实起始时间」——
#: 录播姬 2017 年才有，B站 弹幕录制更没有 2010 年以前的数据。
#: 上界留两天余量给「时区/时钟快了一点」的录制机。
MIN_RECORD_TS = 1262304000          # 2010-01-01 00:00:00 UTC
MAX_RECORD_TS_SKEW = 2 * 86400


def _plausible_ts(ts: int) -> bool:
    """这个时间戳像一个**真实的录播时间**吗。"""
    now = int(time.time())
    return MIN_RECORD_TS <= ts <= now + MAX_RECORD_TS_SKEW


def _parse_iso_ts(text: str) -> int | None:
    """把 ISO8601 时间串转成时间戳（支持 +08:00 与 Z）。解析不了返回 None。

    **Windows 上 naive datetime 的 `.timestamp()` 会抛 OSError**：
    `datetime(1970,1,1).timestamp()` 在本机时区（UTC+8）算出来是负数，
    而 Windows 的 `mktime` 不支持 1970 以前的时间 →
    `OSError: [Errno 22] Invalid argument`。只 catch ValueError 会漏掉它，
    而 `1970-01-01T00:00:00` 恰恰是「录制器没拿到真实起始时间」最常见的零值。

    这里**只负责解析**，不做合理性判断 —— 「时间不合理」要由调用方统一报
    「这份 XML 的录制起始时间是 1970-01-01（来源：…），不像真实录制时间」，
    而不是含糊地说「没有录制起始时间」。
    """
    text = (text or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return int(datetime.fromisoformat(text).timestamp())
    except (ValueError, OSError, OverflowError):
        pass
    m = _ISO_RE.match(text)
    if m:
        try:
            return int(datetime(*(int(g) for g in m.groups())).timestamp())
        except (ValueError, OSError, OverflowError):
            return None
    return None


def _parse_p(p: str) -> tuple[float, int]:
    """`p="12.345,1,25,color,send_ts_ms,pool,uid,rowid"` → (出现秒数, 发送时间戳ms)。"""
    parts = (p or "").split(",")
    try:
        appear = float(parts[0]) if parts and parts[0].strip() else 0.0
    except ValueError:
        appear = 0.0
    send_ms = 0
    if len(parts) >= 5:
        send_ms = _safe_int(parts[4])
        # 主站弹幕 XML 的 p[4] 也是毫秒时间戳，但可能为 0
        if send_ms < 946684800000:  # < 2000-01-01
            send_ms = 0
    return appear, send_ms


def _load_json_attr(raw: str | None) -> dict | None:
    if not raw:
        return None
    try:
        obj = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if isinstance(obj, dict):
        # 录播姬写的是 RawObject["data"]
        data = obj.get("data")
        return data if isinstance(data, dict) else obj
    return None


def _fmt_ts(ts) -> str:
    """把时间戳格式化成人话；坏值不许再抛异常（报错路径里不能再出错）。"""
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OverflowError, OSError):
        return f"{ts!r}（无法显示）"


def parse_danmaku_xml(data: bytes, filename: str = "") -> ParseResult:
    """解析一份录播弹幕 XML。失败抛 DanmakuXmlError（带人能看懂的原因）。"""
    if not data:
        raise DanmakuXmlError("文件是空的")
    if len(data) > MAX_XML_BYTES:
        raise DanmakuXmlError(
            f"文件太大（{len(data) / 1048576:.1f} MB），上限 {MAX_XML_BYTES // 1048576} MB")

    res = ParseResult()
    meta_record_start = ""
    info_start = ""
    derived_base: int | None = None

    # 逐元素解析，避免把几十 MB 的树整个建起来
    try:
        for _event, el in ET.iterparse(io.BytesIO(data), events=("end",)):
            tag = el.tag.lower() if isinstance(el.tag, str) else ""
            if tag == "record_start_time":
                meta_record_start = (el.text or "").strip()
            elif tag.endswith("recordinfo"):
                info_start = (el.get("start_time") or "").strip()
                res.room_id_hint = (el.get("roomid") or "").strip()
                res.anchor_hint = (el.get("name") or "").strip()
            elif tag == "d":
                res.chat_count += 1
                appear, send_ms = _parse_p(el.get("p") or "")
                if derived_base is None and send_ms:
                    derived_base = int(send_ms / 1000 - appear)
            elif tag == "gift":
                uid = _safe_int(el.get("uid"))
                name = (el.get("giftname") or "").strip()
                num = _safe_int(el.get("giftcount"), 1)
                rel = _safe_float(el.get("ts"))
                if uid <= 0 or not name:
                    res.dropped_no_uid += 1
                    continue
                raw = _load_json_attr(el.get("raw"))
                if raw:
                    res.has_raw = True
                res.gifts.append(GiftRec(
                    ts=0,  # 相对时间先记在 rel_ts 里，等 base 确定后再补
                    uid=uid,
                    uname=(el.get("user") or "").strip(),
                    name=name,
                    num=max(num, 1),
                    raw=raw,
                ))
                res.gift_rel.append(rel)
                if len(res.gifts) > MAX_EVENTS:
                    raise DanmakuXmlError(
                        f"文件里的礼物超过 {MAX_EVENTS} 条，太夸张了。"
                        "请把文件按场次拆开分别导入。")
            elif tag == "guard":
                uid = _safe_int(el.get("uid"))
                level = _safe_int(el.get("level"))
                months = max(_safe_int(el.get("count"), 1), 1)
                rel = _safe_float(el.get("ts"))
                if uid <= 0 or level not in GUARD_UNIT_PRICE:
                    res.dropped_no_uid += 1
                    continue
                raw = _load_json_attr(el.get("raw"))
                if raw:
                    res.has_raw = True
                res.guards.append(GuardRec(
                    ts=0,
                    uid=uid,
                    uname=(el.get("user") or "").strip(),
                    level=level,
                    months=months,
                    raw=raw,
                ))
                res.guard_rel.append(rel)
            elif tag == "sc":
                res.sc_count += 1
            el.clear()
    except ET.ParseError as exc:
        raise DanmakuXmlError(f"不是合法的 XML：{exc}") from exc

    # 补绝对时间
    base = None
    if meta_record_start:
        base = _parse_iso_ts(meta_record_start)
        # `is not None` 而不是真值判断：base=0（1970-01-01T00:00:00Z）也要记下来源，
        # 否则「时间不合理」的报错里写「来源：未知」，用户不知道怎么自查。
        if base is not None:
            res.base_source = "metadata.record_start_time"
    if base is None and info_start:
        base = _parse_iso_ts(info_start)
        if base is not None:
            res.base_source = "BililiveRecorderRecordInfo.start_time"
    if base is None and derived_base:
        base = derived_base
        res.base_source = "弹幕时间戳反推"

    gift_rels = res.gift_rel
    guard_rels = res.guard_rel
    if not res.gifts and not res.guards:
        raise DanmakuXmlError(
            "文件里没有可用的事件（礼物 0 条、上舰 0 条）。"
            "如果录制时没开「弹幕录制-礼物」，这个 XML 里就只有普通弹幕，无法补历史排行。")

    if base is None:
        raise DanmakuXmlError(
            "这份 XML 没有录制起始时间（<metadata> 和 <d p> 里都没有可靠时间戳），"
            "无法确定是哪一天的数据，不能导入。")

    # 时间基准离谱时**必须拒收**，不能「导入成功」然后数据落进 1970/2199：
    # 用户在日期选择器里按真实日期查，永远查不到这批数据，而界面告诉他成功了。
    if not _plausible_ts(int(base)):
        raise DanmakuXmlError(
            f"这份 XML 的录制起始时间是 {_fmt_ts(base)}"
            f"（来源：{res.base_source or '未知'}），不像真实录制时间。"
            f"请确认文件是否完整、录制软件有没有拿到正确的时间；"
            f"如果时间确实没问题，说明文件被改过时间戳，无法导入。")

    res.base_ts = base
    dropped_bad_ts = 0
    for rec, rel in zip(res.gifts, gift_rels):
        ts = int(base + rel)
        if not _plausible_ts(ts):
            dropped_bad_ts += 1
            rec.ts = 0
        else:
            rec.ts = ts
    for rec, rel in zip(res.guards, guard_rels):
        ts = int(base + rel)
        if not _plausible_ts(ts):
            dropped_bad_ts += 1
            rec.ts = 0
        else:
            rec.ts = ts
    if dropped_bad_ts:
        # 单条事件的相对时间坏掉（例如 ts="1e9"）：只丢那几条，整份照常导入
        res.gifts = [r for r in res.gifts if r.ts > 0]
        res.guards = [r for r in res.guards if r.ts > 0]
        res.dropped_bad += dropped_bad_ts
        res.warnings.append(
            f"有 {dropped_bad_ts} 条事件的时间戳落在合理范围之外，已跳过（可能是文件损坏）。")
    stamps = [r.ts for r in res.gifts] + [r.ts for r in res.guards]
    if stamps:
        res.start_ts, res.end_ts = min(stamps), max(stamps)

    if not res.has_raw:
        res.warnings.append(
            "这份 XML 没有保存原始数据（录播姬的「保存原始数据」默认关闭），"
            "礼物金额是按礼物名估算的；盲盒无法还原。")
    return res


def _safe_float(val) -> float:
    try:
        return float(str(val).strip()) if val not in (None, "") else 0.0
    except (TypeError, ValueError):
        return 0.0


def resolve_tz(tz_name: str):
    """把配置里的时区名解析成 tzinfo；解析不了就返回 None（= 用系统本地时区）。"""
    if not tz_name:
        return None
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(str(tz_name))
    except Exception:
        return None


def month_of(ts: int, tz=None) -> str:
    """按指定时区算 YYYY-MM。

    必须和实时链路用同一个时区（`app/bot.py` 的 `_now()` 用 `config.runtime.timezone`），
    否则同一场直播的实时数据和导入数据会落到不同的月份桶里，
    `#盲盒统计` 这类按月查询的功能就查不全。
    """
    return datetime.fromtimestamp(int(ts), tz).strftime("%Y-%m")


def current_month(tz=None) -> str:
    """当前月份（配置时区）。导入时用，与实时链路同口径。"""
    if tz is not None:
        return datetime.now(tz).strftime("%Y-%m")
    from app import tzutil
    return tzutil.month_str()


def dedupe_key_for(*parts) -> str:
    """稳定去重键：同一份 XML 重复导入、或分片重叠时不会重复计数。"""
    return hashlib.sha1("\x1f".join(str(p) for p in parts).encode("utf-8")).hexdigest()


# ══════════════════════════════════════════════════════════════════
#  解析结果 → 入库事件
# ══════════════════════════════════════════════════════════════════

@dataclass(slots=True)
class ImportPlan:
    """一次导入要写的全部内容（预检时只看它，不落库）。"""
    gifts: list[tuple[object, str]] = field(default_factory=list)   # (GiftEvent, dedupe_key)
    guards: list[dict] = field(default_factory=list)                # record_guard_event 的关键字参数
    stats: dict = field(default_factory=dict)


def _blindbox_profit(payload: dict) -> dict:
    """复用实时链路上的盲盒判定，避免两套口径。"""
    from app.bot import _extract_blindbox_profit  # 延迟导入：app.bot 会拉起 blivedm 等依赖
    return _extract_blindbox_profit(payload)


def build_plan(
    parsed: ParseResult,
    price_map: dict[str, tuple[int, str]],
    source: str,
    *,
    room_name: str = "",
    tz=None,
) -> ImportPlan:
    """把解析结果换算成入库事件。

    price_map: 礼物名 → (单价, 币种)，来自 B站礼物配置；查不到时单价记 0。
    source:    写入 gift_events.source 的标记（形如 xml:文件名），用于事后撤销。
    tz:        房间配置里的时区（config.runtime.timezone），决定月份分桶。必须与实时链路一致。
    """
    from app.storage import GiftEvent

    plan = ImportPlan()
    seq: dict[tuple, int] = {}
    unknown_names: dict[str, int] = {}
    blind_count = 0
    value_cent = 0          # 预检用：累计价值（元 × 100，避免浮点误差）
    total_num = 0

    # SEND_GIFT_V2 的 raw 里只有 base64 protobuf（dmscore/pb），没有金额字段。
    # 一条 V2 消息可能包含多件礼物，而录播姬会给每件礼物各写一个 <gift> 且带同一份 raw，
    # 所以按 (礼物名, 数量) 把解码结果分桶、逐条取用 —— 这样精确价格和盲盒信息都能还原。
    v2_buckets: dict[str, dict[tuple[str, int], list[dict]]] = {}

    def _v2_payload(rec: GiftRec) -> dict | None:
        pb = (rec.raw or {}).get("pb")
        if not pb or not isinstance(pb, str):
            return None
        bucket = v2_buckets.get(pb)
        if bucket is None:
            bucket = {}
            try:
                from app.gift_v2 import decode_send_gift_v2
                items = decode_send_gift_v2(pb)
            except Exception:
                items = []
            for it in items:
                bucket.setdefault(
                    (str(it.get("giftName") or ""), _safe_int(it.get("num"))), []).append(it)
            v2_buckets[pb] = bucket
        pool = bucket.get((rec.name, rec.num))
        return pool.pop(0) if pool else None

    for rec in parsed.gifts:
        unit, coin = price_map.get(rec.name, (0, "gold"))
        # 先按礼物名估一份兜底值：录播姬默认不写 raw，而且 SEND_GIFT_V2 的 raw 里
        # 只有 protobuf（没有金额字段），两种情况都得靠价格表。
        payload: dict = {
            "giftName": rec.name,
            "num": rec.num,
            "price": unit,
            "discount_price": unit,
            "total_coin": unit * rec.num,
            "coin_type": coin,
            "blind_gift": None,
        }
        if rec.raw:
            payload.update({k: v for k, v in rec.raw.items() if v is not None})
            v2_item = _v2_payload(rec)
            if v2_item:
                # V2 protobuf 解出来的才是权威数据（精确价格 + 盲盒信息）
                payload.update({k: v for k, v in v2_item.items() if v is not None})

        has_amount = bool(_safe_int(payload.get("total_coin")) or _safe_int(payload.get("price")))
        # 价格表里查得到、但单价就是 0 的（银瓜子道具、免费礼物）不算「未知价格」，
        # 否则用户的警告列表里会冒出一堆本来就不值钱的礼物。
        if not has_amount and rec.name not in price_map:
            unknown_names[rec.name] = unknown_names.get(rec.name, 0) + 1
            payload["price_unknown"] = True

        payload["uid"] = rec.uid
        payload["uname"] = rec.uname
        payload["timestamp"] = rec.ts
        payload["src_protocol"] = payload.get("src_protocol") or "XML_IMPORT"
        payload["xml_import"] = True
        payload["xml_source"] = source

        # 盲盒判定只在「有真实金额数据」时做：
        # _extract_blindbox_profit 有个兜底规则是「礼物名里含『盲盒』就算盲盒」，
        # 对没有 raw 的历史数据会让「幸运盲盒」这类礼物被算成成本 0 的假盲盒。
        # 宁可不算盲盒，也不要写进错数据。
        if rec.raw and has_amount:
            blind = _blindbox_profit(payload)
        else:
            blind = {"is_blind_box": False, "blind_box_cost": 0,
                     "actual_value": 0, "profit_value": 0}
        if blind["is_blind_box"]:
            blind_count += 1
            value_cent += int(blind["actual_value"]) * 10      # 实际价值：电池 ÷10 = 元
        else:
            coin_total = _safe_int(payload.get("total_coin"))
            value_cent += coin_total // 10                      # 金瓜子 ÷1000 = 元 >> ×100
        total_num += rec.num

        key = dedupe_key_for("xml", rec.uid, rec.ts, rec.name, rec.num,
                             seq.get((rec.uid, rec.ts, rec.name, rec.num), 0))
        seq[(rec.uid, rec.ts, rec.name, rec.num)] = seq.get((rec.uid, rec.ts, rec.name, rec.num), 0) + 1

        plan.gifts.append((
            GiftEvent(
                ts=rec.ts,
                month=month_of(rec.ts, tz),
                uid=rec.uid,
                uname=rec.uname,
                event_type="SEND_GIFT",
                gift_name=rec.name,
                gift_num=rec.num,
                is_blind_box=1 if blind["is_blind_box"] else 0,
                blind_box_cost=blind["blind_box_cost"],
                actual_value=blind["actual_value"],
                profit_value=blind["profit_value"],
                raw_json=json.dumps(payload, ensure_ascii=False),
            ),
            key,
        ))

    guard_value_coin = 0
    for rec in parsed.guards:
        unit = GUARD_UNIT_PRICE.get(rec.level, 0)
        months = rec.months
        # `start_time` 必须是**秒**（全项目去重键是 `(uid, start_time)`，
        # 实时链路写的是 B站 guard_info.start_time，也是秒）。
        # 以前这里是 `rec.ts * 1000` —— 毫秒。于是「先实时记录、后导入同一场录播」
        # 会在 guard_events 里留下两行，大航海的数量和价值都翻倍。
        # rec.ts 本身就是绝对秒，直接用；raw 里有真实值时才覆盖（那也是秒）。
        start_time = rec.ts
        if rec.raw:
            raw_price = _safe_int(rec.raw.get("price"))
            raw_num = _safe_int(rec.raw.get("num"))
            if raw_price > 0:
                unit = raw_price
            if raw_num > 0:
                months = raw_num
            raw_start = _safe_int(rec.raw.get("start_time"))
            if raw_start > 0:
                # 少数录播工具写毫秒：统一成秒，绝不让两种单位进同一个唯一索引
                start_time = raw_start // 1000 if raw_start >= 10 ** 11 else raw_start
        price_coin = unit * months
        guard_value_coin += price_coin
        plan.guards.append(dict(
            ts=rec.ts,
            month=month_of(rec.ts, tz),
            uid=rec.uid,
            uname=rec.uname,
            guard_level=rec.level,
            guard_name=GUARD_NAMES.get(rec.level, ""),
            months=months,
            price_coin=price_coin,
            value=price_coin // 100,
            start_time=start_time,
            source=source,
            raw_json=json.dumps({"xml_import": True, "xml_source": source,
                                 "level": rec.level, "count": months}, ensure_ascii=False),
        ))

    plan.stats = {
        "gifts": len(plan.gifts),
        "gift_num": total_num,
        "guards": len(plan.guards),
        "blindbox": blind_count,
        "value_yuan": round(value_cent / 100, 2),
        "guard_value_yuan": round(guard_value_coin / 1000, 2),
        "unknown_price_kinds": len(unknown_names),
        "unknown_price_events": sum(unknown_names.values()),
        "unknown_price_names": sorted(unknown_names)[:12],
        "chat": parsed.chat_count,
        "sc": parsed.sc_count,
        "dropped_no_uid": parsed.dropped_no_uid,
        "dropped_bad": parsed.dropped_bad,
        "has_raw": parsed.has_raw,
        "base_source": parsed.base_source,
        "start_ts": parsed.start_ts,
        "end_ts": parsed.end_ts,
        "warnings": list(parsed.warnings),
    }
    return plan
