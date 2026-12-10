"""房间 config.yaml 保存失败时，用户看到的是成功还是失败。

`/api/rooms/{id}/api_toggle` 和 `/api/rooms/{id}/api_regenerate` 都要改
房间的 config.yaml。旧代码里 `_save_room_raw_config()` 是裸的

    except Exception:
        return False

—— 一行日志都没有，而**唯一两个调用方都把返回值丢了**。实测（注入
`os.replace` 的 WinError 32，这是 Windows 上真实会发生的：`config.yaml`
每几秒就被另一个请求读一次）：

  - `api_regenerate` → `200 {"ok": true, "full_key": "80b24c…"}`，
    磁盘上还是旧 token。用户把新密钥抄进 overlay / 插件 → 外部查询全部 401，
    而界面上显示的就是那把「看起来对但从来不对」的密钥。
  - `api_toggle`（关闭）→ `200 {"ok": true, "api_enabled": false, "message": "API 已关闭"}`，
    磁盘上仍是 `api_enabled: true` → **公开查询接口继续能被任何人查到**。

本脚本断言：
  [1] 写入失败时两个接口都必须回失败，且不能把新密钥交出去
  [2] 写入失败必须留下 WARNING 日志（提示语里写的是「详见服务端日志」）
  [3] 正常路径：磁盘内容与响应一致（读回验证，不看返回值）
  [4] 「关闭 API」之后外部接口真的 401，重新开启后同一 token 又能用
  [5] config.yaml 写坏时是 422 + 文件名，不是 404「房间不存在」
  [6] config.yaml 是空文件时不许往里写半份配置（会产出一份起不来的配置）
  [7] 房间真的不存在时仍然是 404
  [8] 结构：保存函数必须有日志、两个调用方必须检查返回值

    ./.venv/Scripts/python.exe scripts/check_room_config_save.py
"""
from __future__ import annotations

import ast
import json
import logging
import re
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

PORT = 18961
ROOM = "1946287911"
TOKEN = "rcs-token"
OLD_KEY = "OLDKEY_" + "a" * 60

ROOM_CFG = """room_display_id: {room}
anchor_uid: 111
credential:
  sessdata: ''
features: {{}}
web_ui:
  api_enabled: {enabled}
  api_token: {tok}
  bot_name: bot
"""


def main() -> int:
    fails: list[str] = []

    def ok(label: str, cond: bool, extra="") -> None:
        print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
        if not cond:
            fails.append(label)

    # ── [8] 先做结构断言（不需要起服务）─────────────────────────
    print("[8] 结构：保存失败必须有日志，调用方必须检查返回值")
    src = (ROOT / "app" / "web" / "server.py").read_text(encoding="utf-8")
    tree = ast.parse(src)

    def find_func(name: str):
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
                return node
        return None

    save_fn = find_func("_save_room_raw_config")
    ok("_save_room_raw_config 存在", save_fn is not None)
    if save_fn is not None:
        handlers = [n for n in ast.walk(save_fn) if isinstance(n, ast.ExceptHandler)]
        ok("保存函数里有 except 分支", bool(handlers), len(handlers))
        logs = [
            n for n in ast.walk(save_fn)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and n.func.attr in ("warning", "error", "exception")
        ]
        ok("保存失败会记 WARNING/ERROR（否则「详见服务端日志」是空话）", bool(logs), len(logs))
        bare = [h for h in handlers if h.type is None]
        ok("没有裸 except（要能打印异常类型）", not bare, len(bare))

    for fn_name in ("api_room_api_toggle", "api_room_api_regenerate"):
        fn = find_func(fn_name)
        ok(f"{fn_name} 存在", fn is not None)
        if fn is None:
            continue
        # 必须出现 `if not _save_room_raw_config(...)` 这种「检查返回值」的形状
        guarded = [
            n for n in ast.walk(fn)
            if isinstance(n, ast.If)
            and isinstance(n.test, ast.UnaryOp) and isinstance(n.test.op, ast.Not)
            and isinstance(n.test.operand, ast.Call)
            and isinstance(n.test.operand.func, ast.Name)
            and n.test.operand.func.id == "_save_room_raw_config"
        ]
        ok(f"{fn_name} 检查了保存结果", bool(guarded), len(guarded))

    # ── 起真 uvicorn ────────────────────────────────────────────
    tmp = Path(tempfile.mkdtemp(prefix="rcsave_"))
    (tmp / "data").mkdir(parents=True, exist_ok=True)
    (tmp / "config.yaml").write_text("room_display_id: 1\nanchor_uid: 1\n", encoding="utf-8")
    room_dir = tmp / "rooms" / ROOM
    (room_dir / "data").mkdir(parents=True, exist_ok=True)
    cfg_path = room_dir / "config.yaml"
    cfg_path.write_text(ROOM_CFG.format(room=ROOM, enabled="false", tok=f"'{OLD_KEY}'"),
                        encoding="utf-8")

    import uvicorn

    from app import config as cfgmod
    from app import process_manager as pm
    from app.web import server as srv

    pm.set_rooms_base_dir(str(tmp))
    srv._ROOMS_BASE_DIR = str(tmp)
    _pm_iso.set_rooms_base_dir(str(tmp))
    srv._ROOM_DB_PATH_CACHE.clear()
    srv._DB_PATH = str(tmp / "data" / "bot.db")
    srv._CONFIG_YAML_PATH = str(tmp / "config.yaml")
    srv._API_TOKEN = TOKEN
    srv._grant_session("rcs", "t", "admin", [])
    srv._rate_limited = lambda ip: False  # type: ignore[assignment]

    records: list[logging.LogRecord] = []

    class _H(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    h = _H(level=logging.DEBUG)
    for name in ("", "app.web.server"):
        lg = logging.getLogger(name)
        lg.addHandler(h)
        lg.setLevel(logging.DEBUG)

    ucfg = uvicorn.Config(srv.app, host="127.0.0.1", port=PORT, log_level="critical")
    server = uvicorn.Server(ucfg)
    threading.Thread(target=server.run, daemon=True).start()

    def base(path: str) -> str:
        return f"http://127.0.0.1:{PORT}{path}"

    def get(path: str) -> tuple[int, str]:
        req = urllib.request.Request(base(path))
        req.add_header("Cookie", "session=rcs")
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", "replace")

    def post(path: str) -> tuple[int, str]:
        req = urllib.request.Request(base(path), data=b"", method="POST")
        req.add_header("Cookie", "session=rcs")
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", "replace")

    for _ in range(80):
        try:
            with urllib.request.urlopen(base("/api/session_status"), timeout=1):
                break
        except Exception:  # noqa: BLE001
            time.sleep(0.2)

    def disk() -> dict:
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        return raw

    def disk_web() -> dict:
        return (disk().get("web_ui") or {})

    def payload(body: str) -> dict:
        try:
            return json.loads(body)
        except Exception:  # noqa: BLE001
            return {}

    # ── [3] 正常路径：磁盘与响应一致 ────────────────────────────
    print("[3] 正常路径：响应必须反映磁盘真实内容")
    code, body = post(f"/api/rooms/{ROOM}/api_toggle")   # false → true
    ok("开启 API 回 200", code == 200, code)
    ok("开启后磁盘 api_enabled=True", disk_web().get("api_enabled") is True,
       disk_web().get("api_enabled"))
    key_on_disk = str(disk_web().get("api_token") or "")
    ok("开启后有密钥落盘", bool(key_on_disk), len(key_on_disk))

    code, body = post(f"/api/rooms/{ROOM}/api_toggle")   # true → false
    d = payload(body)
    ok("关闭 API 回 200", code == 200, code)
    ok("关闭后磁盘 api_enabled=False", disk_web().get("api_enabled") is False,
       disk_web().get("api_enabled"))
    ok("关闭后密钥仍在（重新开启可复用）", disk_web().get("api_token") == key_on_disk)
    ok("关闭时 has_key 说的是实话（密钥还在）", d.get("has_key") is True, d.get("has_key"))

    # ── [4] 关闭要真的挡住外部查询 ──────────────────────────────
    print("[4] 「API 已关闭」之后外部接口必须 401，重新开启后同一密钥可用")
    # 造一条真实礼物，让「开启后能查到数据」是可断言的
    from app.storage import GiftEvent, StatsStore
    store = StatsStore(str(tmp / "rooms" / ROOM / "data" / "bot.db"))
    store.record_gift_event(GiftEvent(
        ts=int(time.time()), month="", uid=111, uname="tester",
        event_type="SEND_GIFT", gift_name="辣条", gift_num=1, is_blind_box=0,
        blind_box_cost=0, actual_value=100, profit_value=0, raw_json="{}"))
    store.close()

    q = f"/api/external/ranking?room_id={ROOM}&period=all&limit=10&token={key_on_disk}"
    code_off, _ = get(q)
    ok("关闭后外部查询被拒", code_off in (401, 403), code_off)
    post(f"/api/rooms/{ROOM}/api_toggle")                # false → true
    code_on, body_on = get(q)
    ok("重新开启后同一密钥能查到数据", code_on == 200 and "tester" in body_on,
       f"HTTP {code_on} {body_on[:80]}")

    # ── [1][2] 注入写入失败 ─────────────────────────────────────
    print("[1] 写入失败：不许回成功，也不许把新密钥交出去")
    real_write = cfgmod.atomic_write_text

    def boom(*a, **kw):
        raise OSError("[WinError 32] 另一个程序正在使用此文件，进程无法访问。")

    cfgmod.atomic_write_text = boom  # type: ignore[assignment]
    try:
        before_tok = str(disk_web().get("api_token") or "")
        before_enabled = disk_web().get("api_enabled")

        records.clear()
        code, body = post(f"/api/rooms/{ROOM}/api_regenerate")
        d = payload(body)
        ok("regenerate 失败时不是 2xx", code >= 400, code)
        ok("regenerate 失败时 ok 不为 true", d.get("ok") is not True, d.get("ok"))
        ok("regenerate 失败时不交出 full_key", not d.get("full_key"), d.get("full_key"))
        ok("磁盘 token 没变", str(disk_web().get("api_token") or "") == before_tok)
        warns = [r for r in records if r.levelno >= logging.WARNING]
        ok("regenerate 失败有 WARNING 日志", bool(warns), [w.getMessage()[:60] for w in warns][:2])
        ok("日志里点名了房间和文件",
           any(ROOM in w.getMessage() for w in warns)
           and any("config.yaml" in w.getMessage() for w in warns),
           [w.getMessage()[:70] for w in warns][:1])

        records.clear()
        code, body = post(f"/api/rooms/{ROOM}/api_toggle")
        d = payload(body)
        ok("toggle 失败时不是 2xx", code >= 400, code)
        ok("toggle 失败时 ok 不为 true", d.get("ok") is not True, d.get("ok"))
        ok("toggle 失败时报告的是磁盘真实状态", d.get("api_enabled") == before_enabled,
           f"{d.get('api_enabled')} vs {before_enabled}")
        ok("磁盘 api_enabled 没变", disk_web().get("api_enabled") == before_enabled)
        warns = [r for r in records if r.levelno >= logging.WARNING]
        ok("toggle 失败有 WARNING 日志", bool(warns), [w.getMessage()[:60] for w in warns][:2])
    finally:
        cfgmod.atomic_write_text = real_write  # type: ignore[assignment]

    # ── [5][6][7] 读不出来的配置不能伪装成别的错误 ──────────────
    print("[5] config.yaml 写坏时是 422 + 文件名，不是「房间不存在」")
    good_text = cfg_path.read_text(encoding="utf-8")
    cfg_path.write_text("room_display_id: 1\n  anchor_uid: 2\n", encoding="utf-8")
    for ep, method in ((f"/api/rooms/{ROOM}/api_config", "GET"),
                       (f"/api/rooms/{ROOM}/api_toggle", "POST"),
                       (f"/api/rooms/{ROOM}/api_regenerate", "POST")):
        code, body = (get(ep) if method == "GET" else post(ep))
        d = payload(body)
        ok(f"{method} {ep.rsplit('/', 1)[-1]} 回 422", code == 422, code)
        ok(f"{method} {ep.rsplit('/', 1)[-1]} 不是「room not found」",
           "room not found" not in body, body[:80])
        ok(f"{method} {ep.rsplit('/', 1)[-1]} 提到配置文件名",
           "config.yaml" in body or d.get("config_error") is True, body[:80])

    print("[6] 空 config.yaml 不许被写进半份配置")
    cfg_path.write_text("", encoding="utf-8")
    code, body = post(f"/api/rooms/{ROOM}/api_regenerate")
    ok("空配置回 422", code == 422, code)
    ok("空配置没有被写脏", cfg_path.read_text(encoding="utf-8").strip() == "",
       cfg_path.read_text(encoding="utf-8")[:40])

    cfg_path.write_text(good_text, encoding="utf-8")

    print("[7] 房间真的不存在时仍然是 404")
    for ep in ("/api/rooms/2999999999/api_config", "/api/rooms/2999999999/api_toggle"):
        code, _body = get(ep) if ep.endswith("api_config") else post(ep)
        ok(f"{ep.rsplit('/', 1)[-1]} 回 404", code in (404, 403), code)

    # ── [9] 前端读配置失败不能默默 return ───────────────────────
    print("[9] 前端读 API 配置失败时要显示原因（不是默默 return 留着旧值）")
    m = re.search(r"async function loadRoomApiConfig\(\)\s*\{(.*?)\n        \}",
                  src, re.S)
    ok("找得到 loadRoomApiConfig", m is not None)
    if m:
        seg = m.group(1)
        ok("读配置失败时没有裸 `return`",
           not re.search(r"if \(!res\.ok\)\s*return\s*;", seg), seg[:100])
        ok("读配置失败时往 apiMsg 里写原因", "apiMsg.value" in seg)

    server.should_exit = True
    for name in ("", "app.web.server"):
        logging.getLogger(name).removeHandler(h)
    shutil.rmtree(tmp, ignore_errors=True)

    print()
    if fails:
        print(f"FAILED {len(fails)} 项: {fails[:6]}")
        return 1
    print("ROOM CONFIG SAVE OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
