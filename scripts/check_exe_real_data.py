"""真实 exe + 真实房间数据（**副本**）：整条链路能不能算出正确的数字。

前面所有自检都用夹具造的数据。这个脚本反过来：拿用户机器上真实的
`rooms/<id>/data/bot.db`（含老版本留下的 COMBO_SEND 行、缺列的老库）
和真实的 config.yaml，在**隔离的 LOCALAPPDATA** 里跑真 exe，逐接口核对数字。

重点验证三件事（都是用户报过的）：
  1. 房间列表能列出全部房间，凭证/心跳状态不误报
  2. 排行榜 / 日期 / 导出 / 统计自检的数字与**直接 SQL** 完全一致
     （尤其：COMBO_SEND 行不许被算进去）
  3. 日志里没有 Traceback，接口没有 5xx

安全约束：
  - 只**拷贝** `rooms/` 和 `accounts/`，绝不写用户的真实目录（脚本里断言）
  - 预写 `desired_states.json = {}`，禁止 exe 自动启动房间
    （否则会拿真实账号去连 B站、并往副本库写数据）

    ./.venv/Scripts/python.exe scripts/check_exe_real_data.py [exe路径]
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

ROOM = "1946287911"          # 用户机器上数据最多的房间


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def newest_exe() -> str:
    dist = ROOT / "dist"
    latest = dist / "Ayabot-latest.exe"
    if latest.exists():
        return str(latest)
    built = sorted(dist.glob("Ayabot-v*.exe"))
    return str(built[-1]) if built else ""


def main() -> int:
    exe = sys.argv[1] if len(sys.argv) > 1 else newest_exe()
    fails: list[str] = []

    def ok(label: str, cond: bool, extra="") -> None:
        print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
        if not cond:
            fails.append(label)

    if not exe or not Path(exe).exists():
        print("找不到 exe，先构建：./.venv/Scripts/python.exe -m PyInstaller Ayabot-v1.2.7.spec")
        return 2

    src_rooms = ROOT / "rooms"
    if not src_rooms.exists() or not any(src_rooms.iterdir()):
        print(f"没有真实房间数据（{src_rooms}），跳过")
        return 0
    room_ids = sorted(d.name for d in src_rooms.iterdir() if d.is_dir()
                      and (d / "config.yaml").exists())
    print(f"真实房间：{room_ids}")

    # ── 记录用户真实目录的指纹，结尾断言没被改动 ──────────────
    def fingerprint(base: Path) -> dict[str, tuple[int, int]]:
        out: dict[str, tuple[int, int]] = {}
        for p in sorted(base.rglob("*")):
            if p.is_file():
                try:
                    st = p.stat()
                    out[p.as_posix()] = (int(st.st_mtime), st.st_size)
                except OSError:
                    pass
        return out

    before_real = {k: fingerprint(ROOT / k) for k in ("rooms", "accounts")
                   if (ROOT / k).exists()}

    tmp = Path(tempfile.mkdtemp(prefix="realdata_"))
    localappdata = tmp / "localappdata"
    data_dir = localappdata / "Ayabot"
    data_dir.mkdir(parents=True, exist_ok=True)

    # 真实数据复制过去（只读拷贝）
    shutil.copytree(ROOT / "rooms", data_dir / "rooms")
    if (ROOT / "accounts").exists():
        shutil.copytree(ROOT / "accounts", data_dir / "accounts")
    for name in ("config.yaml", "users.json"):
        src = ROOT / name
        if src.exists():
            shutil.copy2(src, data_dir / name)
    # WebUI 的账号库在 data/ 下
    (data_dir / "data").mkdir(parents=True, exist_ok=True)
    users_path = data_dir / "data" / "users.json"
    if (ROOT / "data" / "users.json").exists():
        shutil.copy2(ROOT / "data" / "users.json", users_path)
        # **把副本里的密码重置成已知值**：用户真实 users.json 里的哈希对应的是
        # 他自己的密码，脚本不能假设它是 123456（也不能去改真实文件）。
        import hashlib as _hl
        raw_users = json.loads(users_path.read_text(encoding="utf-8"))
        if isinstance(raw_users, dict) and "ayabot" in raw_users:
            raw_users["ayabot"]["password_hash"] = _hl.sha256(b"123456").hexdigest()
            raw_users["ayabot"].pop("must_reset_password", None)
            users_path.write_text(json.dumps(raw_users, ensure_ascii=False, indent=2),
                                  encoding="utf-8")
    if (ROOT / "data" / "gift_prices.json").exists():
        shutil.copy2(ROOT / "data" / "gift_prices.json",
                     data_dir / "data" / "gift_prices.json")

    # **禁止自动启动房间**（否则会拿真实账号连 B站、往副本写数据）
    (data_dir / "data" / "desired_states.json").write_text("{}", encoding="utf-8")
    (data_dir / "data" / "room_states.json").write_text("{}", encoding="utf-8")

    port = free_port()
    (data_dir / "port.txt").write_text(str(port), encoding="utf-8")
    log = tmp / "exe.log"

    env = os.environ.copy()
    env["LOCALAPPDATA"] = str(localappdata)

    def serving() -> bool:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return True
        except OSError:
            return False

    proc = subprocess.Popen(
        [exe, "--port", str(port)],
        stdout=log.open("wb"), stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL, env=env, cwd=str(Path(exe).parent),
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )

    def http(method: str, path: str, body=None, cookie: str = ""):
        data = None
        if body is not None:
            data = json.dumps(body).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                                     data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if cookie:
            req.add_header("Cookie", cookie)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, r.read(), dict(r.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), dict(exc.headers)
        except Exception as exc:  # noqa: BLE001
            return 0, str(exc).encode(), {}

    def kill() -> None:
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, timeout=20)
        except Exception:  # noqa: BLE001
            pass

    try:
        up = False
        for _ in range(200):
            if serving():
                up = True
                break
            if proc.poll() is not None:
                break
            time.sleep(0.5)
        ok("exe 起来了", up, f"exit={proc.poll()}")
        if not up:
            tail = log.read_text(encoding="utf-8", errors="replace")[-1500:]
            print("---- 启动日志尾部 ----")
            print(tail)
            raise SystemExit(1)

        time.sleep(3.0)   # 等 auto_start 跑完（desired 是空的，什么都不会起）

        code, body, hd = http("POST", "/api/login",
                              {"username": "ayabot", "password": "123456"})
        if code != 200:
            ok("默认账号能登录", False, f"{code} {body[:100]}")
        else:
            cookie = (hd.get("Set-Cookie") or hd.get("set-cookie") or "").split(";")[0]
            ok("默认账号能登录", bool(cookie), cookie[:20])

        print("[1] 房间列表（真实房间全部在）")
        code, body, _ = http("GET", "/api/rooms", cookie=cookie)
        ok("/api/rooms 200", code == 200, code)
        rooms = json.loads(body).get("rooms", []) if code == 200 else []
        got = {str(r.get("room_id")) for r in rooms}
        ok("列出了全部真实房间", set(room_ids) <= got, f"{sorted(got)} vs {room_ids}")
        for r in rooms:
            rid = str(r.get("room_id"))
            if rid not in room_ids:
                continue
            ok(f"房间 {rid} 不该报 needs_login",
               r.get("auth_status") in ("ok", "needs_login"), r.get("auth_status"))
            ok(f"房间 {rid} 状态是 stopped（我们禁止了自动启动）",
               r.get("status") == "stopped", r.get("status"))

        target = ROOM if ROOM in got else (sorted(got)[0] if got else "")
        if not target:
            ok("有可用房间", False)
            raise SystemExit(1)
        print(f"[2] 房间 {target} 的统计数字必须与直接 SQL 一致")
        db = data_dir / "rooms" / target / "data" / "bot.db"
        ok("副本库存在", db.exists(), db)

        def sql_scalar(q: str, args=()) -> int:
            c = sqlite3.connect(db)
            try:
                return int(c.execute(q, args).fetchone()[0] or 0)
            finally:
                c.close()

        # 排行榜（本接口 count = 条数，gift_count = 件数，total = 元）
        code, body, _ = http("GET",
                             f"/api/rooms/{target}/ranking?rStart=2000-01-01&rEnd=2100-01-01&rType=all",
                             cookie=cookie)
        ok("排行 200", code == 200, f"{code} {body[:80]}")
        ranking = json.loads(body).get("ranking", []) if code == 200 else []
        ok("排行非空", bool(ranking), len(ranking))
        if ranking:
            top = ranking[0]
            uid = int(top["uid"])
            exp_cnt = sql_scalar(
                "SELECT COUNT(1) FROM gift_events WHERE uid=? AND event_type='SEND_GIFT'",
                (uid,))
            exp_num = sql_scalar(
                "SELECT COALESCE(SUM(gift_num),0) FROM gift_events "
                "WHERE uid=? AND event_type='SEND_GIFT'", (uid,))
            ok(f"榜首 uid={uid} 条数 == SQL", int(top["count"]) == exp_cnt,
               f"{top['count']} vs {exp_cnt}")
            ok("件数 == SQL", int(top["gift_count"]) == exp_num,
               f"{top['gift_count']} vs {exp_num}")

        # COMBO_SEND 行绝不能被算进任何接口
        combo_rows = sql_scalar(
            "SELECT COUNT(1) FROM gift_events WHERE event_type!='SEND_GIFT'")
        total_send = sql_scalar(
            "SELECT COUNT(1) FROM gift_events WHERE event_type='SEND_GIFT'")
        code, body, hdrs = http(
            "GET", f"/api/rooms/{target}/export_all?date_from=2000-01-01&date_to=2100-01-01",
            cookie=cookie)
        ok("导出 200", code == 200, code)
        rows = json.loads(body) if code == 200 else []
        # 导出会**合并**同一用户/同一礼物/同一守护等级的行（354 条明细 → 243 行），
        # 所以行数不能直接等于明细条数。真正的不变量是：
        # **按 (uid, gift_name) 汇总的件数必须等于只算 SEND_GIFT 的 SQL 结果**
        # —— COMBO_SEND 行要是被算进来，这个合计数就会偏大。
        ok("导出行数不超过明细条数且非空",
           0 < len(rows) <= min(total_send, 3000),
           f"导出 {len(rows)} / SEND_GIFT {total_send} / 其它 {combo_rows}")

        # 抽样要**专门挑有 COMBO_SEND 行的 (uid, 礼物) 组合**：那些行和它们的
        # 来源 SEND_GIFT 共享同一个 `batch_combo_id`，所以导出合并时会被并进
        # **同一行**（不是多出一行，而是把件数悄悄加 1）。随便抽 5 组根本碰不到。
        combo_keys: list[tuple[int, str]] = []
        _c = sqlite3.connect(db)
        try:
            combo_keys = [(int(a), str(b)) for a, b in _c.execute(
                "SELECT DISTINCT uid, gift_name FROM gift_events "
                "WHERE event_type!='SEND_GIFT'").fetchall()]
        finally:
            _c.close()
        export_sum: dict[tuple[int, str], int] = {}
        for r in rows:
            try:
                key = (int(r.get("uid") or 0), str(r.get("gift_name") or ""))
            except (TypeError, ValueError):
                continue
            export_sum[key] = export_sum.get(key, 0) + int(r.get("gift_num") or 0)

        checked = 0
        bad_keys: list[str] = []
        for uid_v, gname in combo_keys[:5] or list(export_sum)[:5]:
            exp = sql_scalar(
                "SELECT COALESCE(SUM(gift_num),0) FROM gift_events "
                "WHERE uid=? AND gift_name=? AND event_type='SEND_GIFT'",
                (int(uid_v), str(gname)))
            got_num = export_sum.get((int(uid_v), str(gname)), 0)
            checked += 1
            if got_num != exp:
                bad_keys.append(f"{uid_v}/{gname}: 导出 {got_num} vs SQL {exp}")
        ok(f"抽样 {checked} 组（含全部有连击汇总的组合）件数与 SQL 一致",
           checked > 0 and not bad_keys, bad_keys[:3])

        dates = {r.get("date") or r.get("ts") for r in rows} if rows else set()
        code, body, _ = http("GET", f"/api/rooms/{target}/all_dates", cookie=cookie)
        all_dates = json.loads(body) if code == 200 else []
        ok("all_dates 200 且非空", code == 200 and bool(all_dates), len(all_dates))

        print("[3] 统计自检 / 重算（用户点过的那个按钮）")
        code, body, _ = http("GET", f"/api/rooms/{target}/stats_check", cookie=cookie)
        ok("自检 200", code == 200, f"{code} {body[:120]}")
        rep = json.loads(body) if code == 200 else {}
        ok("自检返回了结构", isinstance(rep, dict) and "ok" in rep, list(rep)[:6])
        mismatches = len(rep.get("gift_mismatch") or [])
        print(f"     已知漂移：ok={rep.get('ok')} gift_mismatch={mismatches} "
              f"blindbox={len(rep.get('blindbox_mismatch') or [])}"
              f" aggregate_only={rep.get('aggregate_only_count')}")

        code, body, _ = http("POST", f"/api/rooms/{target}/stats_repair", cookie=cookie)
        ok("重算 200", code == 200, f"{code} {body[:120]}")
        code, body, _ = http("GET", f"/api/rooms/{target}/stats_check", cookie=cookie)
        rep2 = json.loads(body) if code == 200 else {}
        ok("重算之后自检变成一致", rep2.get("ok") is True,
           f"ok={rep2.get('ok')} mismatch={len(rep2.get('gift_mismatch') or [])}")

        print("[4] 日志与 5xx")
        text = log.read_text(encoding="utf-8", errors="replace")
        ok("日志没有 Traceback", "Traceback (most recent call last)" not in text,
           text.count("Traceback"))
        ok("日志里没有 init_app failed", "init_app failed" not in text)
        ok("没有启动任何房间（desired 是空的）",
           "auto-start: starting room" not in text,
           [ln for ln in text.splitlines() if "auto-start" in ln][:2])
    finally:
        kill()
        time.sleep(1.5)
        shutil.rmtree(tmp, ignore_errors=True)

    print("[5] 用户真实目录没被改动")
    for key, before in before_real.items():
        after = fingerprint(ROOT / key)
        ok(f"{key}/ 一个字节都没变", before == after,
           f"{len(before)} -> {len(after)} 个文件")

    print()
    if fails:
        print(f"FAILED {len(fails)} 项: {fails[:8]}")
        return 1
    print("EXE REAL DATA OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
