"""「下次启动自动恢复」的开关没写进磁盘时，用户能不能知道。

`data/desired_states.json` 决定 WebUI 启动 3 秒后要不要把房间拉起来。
`_save_desired_states()` 以前是 `except: logger.warning(...)`，
而 `/start`、`/restart` 里 `_mark_desired()` 的返回值根本不存在 ——
接口照旧回 `{"ok": true}`。

后果链（用户原话：「有时候机器人会意外关闭，点一下重启又好了」）：

    点「启动」→ 机器人跑起来 → 期望状态没写进磁盘（磁盘满/目录只读/杀软锁）
    → 关掉软件再打开 → `_auto_start_rooms()` 读到的 desired 里没有这个房间
    → `saved.get(room_id, False)` 也多半同样写失败 → 房间不启动
    → 用户以为「机器人又自己关了」，点一下重启就恢复（这次写成功了）

本脚本断言：
  [1] 正常：`/start` 回 `persist_warning: ""`，且磁盘上 desired 里是 true
  [2] 注入写失败：`/start` 回非空 persist_warning，文案说清后果与文件路径
  [3] 注入写失败：`/restart` 同样带上 persist_warning
  [4] `_save_desired_states` / `_mark_desired` 返回 bool（结构 + 行为）
  [5] 前端两个入口都消费 persist_warning（否则后端白算）
  [6] 正常路径不被误报（写成功时不许出现 persist_warning）

    ./.venv/Scripts/python.exe scripts/check_desired_state_persist.py
"""
from __future__ import annotations

import ast
import json
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import app.process_manager as _pm_iso

PORT = 18973
ROOM = "1946287911"


def main() -> int:
    fails: list[str] = []

    def ok(label: str, cond: bool, extra="") -> None:
        print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
        if not cond:
            fails.append(label)

    src = (ROOT / "app" / "web" / "server.py").read_text(encoding="utf-8")
    tree = ast.parse(src)

    def fn(name: str):
        for n in ast.walk(tree):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name:
                return n
        return None

    # ── [4] 结构 ───────────────────────────────────────────────
    print("[4] 结构：写期望状态的函数必须有返回值，两个入口必须接住")
    for name in ("_save_desired_states", "_mark_desired"):
        node = fn(name)
        ok(f"{name} 存在", node is not None)
        if node is not None:
            seg = ast.get_source_segment(src, node) or ""
            ok(f"{name} 有 return（能报成功/失败）",
               any(isinstance(n, ast.Return) for n in ast.walk(node)), seg[:50])
    for name in ("api_start_room", "api_room_restart" if fn("api_room_restart")
                 else "api_restart_room"):
        node = fn(name)
        seg = ast.get_source_segment(src, node) or "" if node else ""
        ok(f"{name} 把 persist_warning 带给前端", "persist_warning" in seg, seg[:40])

    # ── [5] 前端 ───────────────────────────────────────────────
    print("[5] 前端：两个入口都要消费 persist_warning")
    for fname in ("startRoom", "restartSingleBot"):
        i = src.find(f"async function {fname}(")
        ok(f"找得到 {fname}", i >= 0)
        if i >= 0:
            seg = src[i:i + 2000]
            ok(f"{fname} 读了 persist_warning", "persist_warning" in seg)
            ok(f"{fname} 会把它显示出来", "alert(warn)" in seg or "Msg.value = warn" in seg)

    # ── 起真服务 ───────────────────────────────────────────────
    tmp = Path(tempfile.mkdtemp(prefix="desired_"))
    (tmp / "data").mkdir(parents=True, exist_ok=True)
    (tmp / "config.yaml").write_text("room_display_id: 1\nanchor_uid: 1\n", encoding="utf-8")
    room = tmp / "rooms" / ROOM
    (room / "data").mkdir(parents=True, exist_ok=True)
    raw = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    raw["room_display_id"] = int(ROOM)
    raw["anchor_uid"] = 111
    raw["storage"]["sqlite_path"] = "data/bot.db"
    raw["auth"]["credential_store_path"] = "data/credential.json"
    raw["auth"]["wait_for_login"] = True
    (room / "config.yaml").write_text(
        yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")

    import uvicorn

    from app import process_manager as pm
    from app.web import server as srv

    pm.set_rooms_base_dir(str(tmp))
    srv._ROOMS_BASE_DIR = str(tmp)
    _pm_iso.set_rooms_base_dir(str(tmp))
    srv._ROOM_DB_PATH_CACHE.clear()
    srv._DB_PATH = str(tmp / "data" / "bot.db")
    srv._CONFIG_YAML_PATH = str(tmp / "config.yaml")
    srv._grant_session("ds", "t", "admin", [])
    srv._rate_limited = lambda ip: False  # type: ignore[assignment]

    # 这里不真起 Bot（会连 B站），把启动函数换成恒成功 —— 本脚本测的是「期望状态落盘」
    async def _ok_start(_rid: str) -> bool:
        return True

    async def _ok_restart(_rid: str) -> bool:
        return True

    srv.start_room_async = _ok_start        # type: ignore[assignment]
    srv.restart_room_async = _ok_restart    # type: ignore[assignment]

    ucfg = uvicorn.Config(srv.app, host="127.0.0.1", port=PORT, log_level="critical")
    server = uvicorn.Server(ucfg)
    threading.Thread(target=server.run, daemon=True).start()

    def base(path: str) -> str:
        return f"http://127.0.0.1:{PORT}{path}"

    for _ in range(80):
        try:
            urllib.request.urlopen(base("/api/session_status"), timeout=1)
            break
        except Exception:  # noqa: BLE001
            time.sleep(0.2)

    def post(path: str) -> tuple[int, dict]:
        req = urllib.request.Request(base(path), data=b"", method="POST")
        req.add_header("Cookie", "session=ds")
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read().decode("utf-8", "replace") or "{}")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            try:
                return exc.code, json.loads(body or "{}")
            except Exception:  # noqa: BLE001
                return exc.code, {"raw": body}

    desired_path = tmp / "data" / "desired_states.json"

    # ── [1] 正常路径 ───────────────────────────────────────────
    print("[1] 正常路径：persist_warning 必须是空串，磁盘上是 true")
    desired_path.parent.mkdir(parents=True, exist_ok=True)
    desired_path.write_text(json.dumps({ROOM: False}), encoding="utf-8")
    code, body = post(f"/api/rooms/{ROOM}/start")
    ok("/start 回 200", code == 200, code)
    ok("没有 persist_warning", body.get("persist_warning") == "",
       repr(body.get("persist_warning"))[:80])
    disk = json.loads(desired_path.read_text(encoding="utf-8"))
    ok("磁盘上期望状态是 true", disk.get(ROOM) is True, disk)

    # ── [2][3] 注入写失败 ──────────────────────────────────────
    print("[2] 注入写失败：/start 必须报出来，并说清后果")
    real_write = srv.atomic_write_text

    def boom(path, text, **kw):
        if "desired_states" in str(path).replace("\\", "/"):
            raise OSError("[WinError 28] 磁盘空间不足。")
        return real_write(path, text, **kw)

    srv.atomic_write_text = boom  # type: ignore[assignment]
    try:
        desired_path.write_text(json.dumps({ROOM: False}), encoding="utf-8")
        code, body = post(f"/api/rooms/{ROOM}/start")
        ok("/start 仍然成功（机器人真的起来了）", code == 200 and body.get("ok") is True,
           f"{code} {body.get('ok')}")
        warn = str(body.get("persist_warning") or "")
        ok("带上了 persist_warning", bool(warn), warn[:100])
        ok("提示里说了「下次启动」的后果", "下次启动" in warn or "自动恢复" in warn, warn[:100])
        ok("提示里点名了文件", "desired_states.json" in warn, warn[:100])
        ok("磁盘上仍是旧值（确实没写进去）",
           json.loads(desired_path.read_text(encoding="utf-8")).get(ROOM) is False)

        print("[3] 注入写失败：/restart 也要报")
        desired_path.write_text(json.dumps({ROOM: False}), encoding="utf-8")
        code, body = post(f"/api/rooms/{ROOM}/restart")
        ok("/restart 仍然成功", code == 200 and body.get("ok") is True,
           f"{code} {body.get('ok')}")
        warn2 = str(body.get("persist_warning") or "")
        ok("/restart 也带上了 persist_warning", bool(warn2), warn2[:100])
    finally:
        srv.atomic_write_text = real_write  # type: ignore[assignment]


    # ── [7] 心跳推断：凭证失效在等扫码的房间，重启后必须还在 ═══════
    print("[7] 首次运行/升级时按心跳推断期望状态")
    import json as _json
    from app.config import DEFAULT_ROOMS_DIR

    hb_root = tmp / DEFAULT_ROOMS_DIR
    cases = {
        "6000001": ("running", True),
        "6000002": ("waiting_login", True),   # ← 凭证过期在等扫码：用户是想要它跑的
        "6000003": ("stopped", False),
        "6000004": (None, False),             # 心跳里没有 phase
    }
    for rid, (phase, _want) in cases.items():
        d = hb_root / rid / "data"
        d.mkdir(parents=True, exist_ok=True)
        (d / "config.yaml").write_text(
            (ROOT / "config.example.yaml").read_text(encoding="utf-8"), encoding="utf-8")
        payload = {"ts": int(time.time()), "pid": 1}
        if phase is not None:
            payload["phase"] = phase
        (d / "bot_status.json").write_text(_json.dumps(payload), encoding="utf-8")
    # 自定义 sqlite_path 的房间心跳不在 data/ 下，也要认。
    # 注意 config.yaml 必须在 `rooms/<id>/config.yaml`（标准形状），
    # 相对路径才按房间目录解析 —— 写到 data/ 下的话 sqlite_path 会被再拼一层。
    room5 = hb_root / "6000005"
    (room5 / "data").mkdir(parents=True, exist_ok=True)
    cfg = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    cfg["storage"]["sqlite_path"] = "custom/bot.db"
    cfg["auth"]["credential_store_path"] = "custom/credential.json"
    cfg["room_display_id"] = 6000005
    (room5 / "config.yaml").write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
    (room5 / "custom").mkdir(parents=True, exist_ok=True)
    (room5 / "custom" / "bot_status.json").write_text(
        _json.dumps({"ts": int(time.time()), "pid": 1, "phase": "waiting_login"}),
        encoding="utf-8")

    boot = srv._bootstrap_desired_from_heartbeats()
    for rid, (phase, want) in cases.items():
        ok(f"phase={phase} -> {'算期望运行' if want else '不算'}",
           bool(boot.get(rid)) is want, f"{rid}: {boot.get(rid)}")
    ok("自定义 sqlite_path 的房间也能按心跳认出来", boot.get("6000005") is True,
       boot.get("6000005"))
    ok("凭证失效在等扫码的房间不会被丢掉（否则重启后房间不启动）",
       boot.get("6000002") is True, boot.get("6000002"))

    # ── [6] 恢复正常后不许残留误报 ─────────────────────────────
    print("[8] 状态文件畸形时不许把期望状态永久毒化")
    # `room_states.json` / `desired_states.json` 里若是列表/字符串/null（手改、
    # 旧版本、写到半截被别的程序补全），旧实现会把它们原样返回并**再写回去**：
    #   room_states.json = ["1946287911"] → desired_states.json 也变成列表
    #   → 之后 desired.get(...) / states[room_id] = ... 抛 TypeError
    #   → _mark_desired 抛异常，而它在 api_start_room 里是 **启动成功之后** 调的
    #   → 机器人在跑、接口回 500「启动失败」，用户再点一次就多一个 Bot。
    import tempfile as _tf
    from app.web import server as _srv
    _tmp = Path(_tf.mkdtemp(prefix="dss_"))
    (_tmp / "data").mkdir(parents=True)
    _old_base = _srv._ROOMS_BASE_DIR
    _srv._ROOMS_BASE_DIR = str(_tmp)
    _pm_iso.set_rooms_base_dir(str(_tmp))
    try:
        _p = _tmp / "data" / "desired_states.json"
        for _bad in ("[]", '"x"', "null", "123"):
            _p.write_text(_bad, encoding="utf-8")
            _d = _srv._load_desired_states()
            ok(f"desired_states.json={_bad} 时 load 必须返回 dict",
               isinstance(_d, dict), type(_d).__name__)
            # 兜底被拿掉时这里会抛 TypeError —— 必须报 FAIL 而不是让脚本崩掉，
            # 否则「变红」看起来像个环境问题。
            try:
                _mk = _srv._mark_desired("999", True)
                _err = ""
            except Exception as _exc:  # noqa: BLE001
                _mk, _err = None, f"{type(_exc).__name__}: {_exc}"
            _disk = json.loads(_p.read_text(encoding="utf-8")) if _p.exists() else None
            ok(f"desired_states.json={_bad} 时 _mark_desired 不抛且落盘成 dict",
               _mk is True and isinstance(_disk, dict),
               _err or f"{_mk} / {type(_disk).__name__}")

        # legacy room_states.json 是列表：不许迁移成 desired_states.json
        _p.unlink()
        (_tmp / "data" / "room_states.json").write_text('["1946287911"]', encoding="utf-8")
        _d = _srv._load_desired_states()
        ok("legacy room_states 是列表时 desired 仍是 dict", isinstance(_d, dict), type(_d).__name__)
        ok("legacy 是列表时不许写出 desired_states.json（否则永久毒化）", not _p.exists(),
           _p.read_text(encoding="utf-8")[:60] if _p.exists() else "未写")
        try:
            _mk2 = _srv._mark_desired("999", True)
            _e2 = ""
        except Exception as _exc:  # noqa: BLE001
            _mk2, _e2 = None, f"{type(_exc).__name__}: {_exc}"
        _d2 = json.loads(_p.read_text(encoding="utf-8")) if _p.exists() else None
        # `_mark_desired` 的「绝不抛」契约：落盘函数炸了也必须只是返回 False。
        # 这不是纸面契约 —— 它在 `api_start_room` 里是 **start_room_async 成功之后**
        # 调的，抛出去就变成「机器人在跑、接口回 500 启动失败」，用户再点一次就多一个 Bot。
        _orig_save = _srv._save_desired_states
        _srv._save_desired_states = lambda st: (_ for _ in ()).throw(OSError("磁盘满"))
        try:
            _r = _srv._mark_desired("999", True)
            _e = ""
        except Exception as _exc:  # noqa: BLE001
            _r, _e = None, f"{type(_exc).__name__}: {_exc}"
        finally:
            _srv._save_desired_states = _orig_save
        ok("落盘函数抛异常时 _mark_desired 只返回 False，不往外抛",
           _r is False, _e or _r)

        ok("legacy 是列表时 _mark_desired 仍可用",
           _mk2 is True and isinstance(_d2, dict), _e2 or f"{_mk2} / {type(_d2).__name__}")
    finally:
        _srv._ROOMS_BASE_DIR = _old_base
        _pm_iso.set_rooms_base_dir(_old_base)   # 两套 base dir 必须一起还原
        shutil.rmtree(_tmp, ignore_errors=True)

    print("[6] 恢复写能力后不许继续误报")
    code, body = post(f"/api/rooms/{ROOM}/start")
    ok("persist_warning 回到空串", body.get("persist_warning") == "",
       repr(body.get("persist_warning"))[:80])
    ok("磁盘上是 true", json.loads(desired_path.read_text(encoding="utf-8")).get(ROOM) is True)

    # ── [4b] 行为：_mark_desired 真的返回 False ────────────────
    print("[4b] 行为：_mark_desired 写失败时返回 False")
    srv.atomic_write_text = boom  # type: ignore[assignment]
    try:
        got = srv._mark_desired(ROOM, True)
    finally:
        srv.atomic_write_text = real_write  # type: ignore[assignment]
    ok("_mark_desired 返回 False", got is False, got)
    ok("写成功时返回 True", srv._mark_desired(ROOM, True) is True)

    server.should_exit = True
    time.sleep(0.3)
    shutil.rmtree(tmp, ignore_errors=True)

    print()
    if fails:
        print(f"FAILED {len(fails)} 项: {fails[:6]}")
        return 1
    print("DESIRED STATE PERSIST OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
