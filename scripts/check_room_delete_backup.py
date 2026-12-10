"""删房间 = 最彻底的破坏性操作，必须先备份。

`DELETE /api/rooms/{id}` 会 `rmtree` 整个房间目录，里面 `bot.db` 装着几年的
礼物 / 弹幕 / 上舰记录。而 `delete_old` / 撤销导入 / 重算统计**都**做了备份
（`backup_before_destructive`），唯独这里没有 —— 一次误点就永久丢数据。

本轮修的：
  1. 删之前用 SQLite `backup()` 打一份一致性快照到
     `<root>/data/deleted_rooms/<room>_<时间>/`（**在 rooms/ 外**，不会被
     同一次 rmtree 带走），config.yaml 也一并留下；只保留最近 10 份。
  2. `rmtree` 与备份都放进 `asyncio.to_thread` —— 几百 MB 的库在事件循环里删
     会把所有房间的机器人一起卡住（exe 共用同一个循环）。
  3. 备份不成（超过 300 MB / 普通异常）时如实告诉用户「没有备份」，
     不能让用户以为有后悔药。
  4. 遗留 `/api/delete_old` 也补上备份，并把 `guard_events` 一起删
     （和房间版对齐；以前删完礼物但大航海页还留着几年的记录）。

用法: ./.venv/Scripts/python.exe scripts/check_room_delete_backup.py
"""
from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
import sys
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import app.process_manager as _pm_iso

SCRATCH = Path("C:/Users/shinshi/AppData/Local/hermes/cache/scratch/room_delete_bk")
FAILS: list[str] = []
N = {"ok": 0}
ROOM = "1946287911"


def ok(name: str, cond: bool, extra=None) -> None:
    if cond:
        N["ok"] += 1
        print(f"  OK   {name}")
    else:
        FAILS.append(name)
        print(f"  FAIL {name}" + ("" if extra is None else f" -> {extra!r}"))


def make_room(root: Path, room: str, *, gifts: int = 30, with_db: bool = True) -> Path:
    src = yaml.safe_load((ROOT / "rooms" / ROOM / "config.yaml").read_text(encoding="utf-8"))
    src["room_display_id"] = int(room)
    src["storage"] = {"sqlite_path": "data/bot.db"}
    src["auth"] = dict(src.get("auth") or {}, credential_store_path="data/credential.json")
    d = root / "rooms" / room
    (d / "data").mkdir(parents=True, exist_ok=True)
    (d / "config.yaml").write_text(
        yaml.safe_dump(src, allow_unicode=True, sort_keys=False), encoding="utf-8")
    if with_db:
        from app.storage import GiftEvent, StatsStore
        st = StatsStore(str(d / "data" / "bot.db"))
        now = int(time.time())
        for i in range(gifts):
            st.record_gift_event(GiftEvent(
                ts=now - i, month=time.strftime("%Y-%m", time.localtime(now - i)),
                uid=1000 + i, uname=f"观众{i}", event_type="SEND_GIFT",
                gift_name="辣条", gift_num=1, is_blind_box=0, blind_box_cost=0,
                actual_value=0, profit_value=0,
                raw_json=json.dumps({"giftName": "辣条", "num": 1, "total_coin": 100})))
        st.record_guard_event(
            ts=now, month=time.strftime("%Y-%m", time.localtime(now)),
            uid=999, uname="舰长甲", guard_level=3, guard_name="舰长",
            months=1, price_coin=198000, value=1980, start_time=now)
        st.close()
    return d


def count_rows(db: Path, table: str) -> int:
    """数行数；文件不存在 / 表不存在都返回 -1。

    **反向验证时备份会被拿掉** —— 直接 connect 会抛异常，整个脚本在第一组
    就崩掉，后面几组的红/绿全看不见（skill 里记过的坑）。
    """
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    except Exception:
        return -1
    try:
        return int(conn.execute(f"SELECT COUNT(1) FROM {table}").fetchone()[0])
    except Exception:
        return -1
    finally:
        conn.close()


def main() -> int:
    from app.web import server as srv

    if SCRATCH.exists():
        shutil.rmtree(SCRATCH)
    SCRATCH.mkdir(parents=True, exist_ok=True)
    srv._ROOMS_BASE_DIR = str(SCRATCH)
    _pm_iso.set_rooms_base_dir(str(SCRATCH))
    srv._ROOM_DB_PATH_CACHE.clear()
    srv._CONFIG_YAML_PATH = str(SCRATCH / "config.yaml")
    (SCRATCH / "config.yaml").write_text("web_ui: {username: ayabot, password: '123456'}\n",
                                         encoding="utf-8")
    srv._DB_PATH = str(SCRATCH / "data" / "bot.db")
    (SCRATCH / "data").mkdir(parents=True, exist_ok=True)

    # ── [1] 正常删房间：必须先备份，且备份里有真数据 ─────────
    print("[1] 删房间会先备份，备份内容完整")
    a = make_room(SCRATCH, "1900002001", gifts=30)
    orig_db = a / "data" / "bot.db"
    orig_gifts = count_rows(orig_db, "gift_events")
    orig_guards = count_rows(orig_db, "guard_events")
    resp = asyncio.run(srv.api_delete_room("1900002001"))
    ok("接口返回 ok", isinstance(resp, dict) and resp.get("ok") is True, resp)
    backup = Path(str(resp.get("backup_path") or ""))
    ok("响应里给出 backup_path", bool(str(resp.get("backup_path") or "")), resp)
    ok("房间目录已删除", not a.exists())
    ok("备份放在 rooms/ **之外**（不会被同一次 rmtree 带走）",
       backup.exists() and (SCRATCH / "rooms") not in backup.parents, str(backup))
    ok("备份里的 bot.db 存在", (backup / "bot.db").exists())
    ok(f"备份礼物行数与原来一致（{orig_gifts}）",
       count_rows(backup / "bot.db", "gift_events") == orig_gifts,
       count_rows(backup / "bot.db", "gift_events"))
    ok(f"备份上舰行数与原来一致（{orig_guards}）",
       count_rows(backup / "bot.db", "guard_events") == orig_guards,
       count_rows(backup / "bot.db", "guard_events"))
    ok("配置也留了一份", (backup / "config.yaml").exists())
    ok("有 info.txt 记录房间号/删除时间", (backup / "info.txt").exists())
    ok("响应文案里说清备份在哪", "备份" in str(resp.get("message") or ""), resp.get("message"))

    # ── [2] 没有库（空房间）时不该造出空备份 ─────────────────
    print("[2] 空房间：不生成无意义的备份")
    b = make_room(SCRATCH, "1900002002", with_db=False)
    resp2 = asyncio.run(srv.api_delete_room("1900002002"))
    ok("返回 ok 且没有 backup_path", resp2.get("ok") is True and not resp2.get("backup_path"),
       resp2)
    ok("目录已删", not b.exists())

    # ── [3] 超过上限时如实说「没有备份」──────────────────────
    print("[3] 库太大备份不了 -> 必须明说，不能假装备份过")
    c = make_room(SCRATCH, "1900002003", gifts=5)
    old_cap = srv._DELETED_ROOM_MAX_BYTES
    try:
        srv._DELETED_ROOM_MAX_BYTES = 1          # 强制触发超限分支
        resp3 = asyncio.run(srv.api_delete_room("1900002003"))
    finally:
        srv._DELETED_ROOM_MAX_BYTES = old_cap
    ok("仍然删除成功", resp3.get("ok") is True, resp3)
    ok("没有 backup_path", not resp3.get("backup_path"), resp3)
    ok("给出 backup_warning", bool(resp3.get("backup_warning")), resp3)
    ok("文案里出现「没有备份」", "没有备份" in str(resp3.get("message") or ""),
       resp3.get("message"))
    ok("目录已删", not c.exists())

    # ── [4] 备份目录只保留最近 N 份 ──────────────────────────
    print("[4] deleted_rooms 只保留最近 10 份（不会把磁盘塞满）")
    base = SCRATCH / "data" / "deleted_rooms"
    for i in range(srv._DELETED_ROOMS_KEEP + 3):
        d = base / f"99{i:06d}_20260101_0000{i:02d}"
        d.mkdir(parents=True, exist_ok=True)
    make_room(SCRATCH, "1900002004", gifts=3)
    asyncio.run(srv.api_delete_room("1900002004"))
    left = sorted(x.name for x in base.iterdir() if x.is_dir())
    ok(f"目录数被裁到 {srv._DELETED_ROOMS_KEEP}",
       len(left) <= srv._DELETED_ROOMS_KEEP, len(left))
    ok("最新那份还在", any(x.startswith("1900002004_") for x in left), left)

    # ── [5] 遗留 /api/delete_old 也要备份 + 删上舰 ───────────
    print("[5] 遗留 /api/delete_old：备份 + guard_events 一起删")
    legacy = make_room(SCRATCH, "1900002005", gifts=8)
    legacy_db = legacy / "data" / "bot.db"
    srv._DB_PATH = str(legacy_db)
    from app import tzutil
    # 截止点要**晚于**夹具数据的 ts（造的是「现在」），否则一条都删不到，
    # 断言会以「0 == 8 失败」的形式报错，而不是测到删除逻辑本身。
    tomorrow = time.strftime("%Y-%m-%d", time.localtime(time.time() + 86400))
    before = tzutil.range_before(tomorrow)
    cut_month = tzutil.month_str(before)
    info = srv._delete_old_legacy_blocking(before, cut_month)
    ok("返回里带 backup_path", bool(info.get("backup_path")), info)
    ok("老字段 deleted_events 还在", "deleted_events" in info, info)
    ok("一并删了 guard_events（对齐房间版）", "deleted_guards" in info, info)
    ok(f"礼物被删掉（{info.get('deleted_events')} 条）",
       int(info.get("deleted_events") or 0) == 8, info)
    ok(f"上舰被删掉（{info.get('deleted_guards')} 条）",
       int(info.get("deleted_guards") or 0) == 1, info)
    ok("备份文件真的存在", Path(str(info.get("backup_path"))).exists(), info.get("backup_path"))

    # ── [6] 结构：不能退回「不备份 / 在事件循环里 rmtree」───────
    print("[6] 结构断言")
    SRC = (ROOT / "app" / "web" / "server.py").read_text(encoding="utf-8")
    i = SRC.index("async def api_delete_room")
    j = SRC.index("\ndef ", SRC.index("return result", i))
    body = SRC[i:j]
    ok("删除流程里有备份调用", "_backup_before_room_delete" in body)
    ok("备份与 rmtree 都在 to_thread 里", body.count("asyncio.to_thread") >= 2,
       body.count("asyncio.to_thread"))
    ok("备份目录不在 rooms/ 下",
       '_DELETED_ROOMS_DIR = "data/deleted_rooms"' in SRC)
    ok("r 树删除仍有重试（Windows 句柄占用）", "_rmtree_with_retry" in body)
    legacy_src = SRC[SRC.index("def _delete_old_legacy_blocking"):]
    legacy_src = legacy_src[:legacy_src.index("\ndef ")]
    ok("遗留 delete_old 有 backup_before_destructive",
       "backup_before_destructive" in legacy_src)

    print()
    if FAILS:
        print(f"FAILED: {len(FAILS)}")
        for f in FAILS:
            print(" -", f)
        return 1
    print(f"ROOM DELETE BACKUP OK ({N['ok']} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
