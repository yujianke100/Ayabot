"""状态文件里的脏值能��把接口打成 500 —— 以及图片请求不该饿死业务接口。

两个都是**磁盘上的文件**惹的祸，用户实实在在会撞上。

[A] `bot_status.json` / `auth_status.json` / `crash_info.json` / `templates.json`
    都是 JSON 文件：被手改过、被旧版本写过（字段类型不同）、半截写入后被补全、
    或者含 json 允许的 `Infinity` / `NaN`（`json.loads` 接受）。

    而这些值里有两类直接炸接口：
      1. `int(hb.get("gift_seen"))` → ValueError / TypeError / **OverflowError**
      2. 值被原样塞进响应体 → Starlette 的 `json.dumps(..., allow_nan=False)`
         抛 `ValueError: Out of range float values are not JSON compliant`

    `/api/rooms` 是打开界面第一个调的接口 —— 它 500 就是「后台打不开」。
    实测（真 uvicorn）：24 个字段 × 8 种脏值，**24 个字段全都能把它打成 500**，
    连 `phase` / `live` / `danmaku_connected` 这种只做字符串/布尔比较的字段都能。

[B] `_rate_limited()` 以前是「每 IP 每分钟 60 次」，对所有非静态路径共用一个桶。
    exe 模式下**所有请求都来自 127.0.0.1**：打开房间排行榜，前 50 名各一个
    `/api/proxy_image` 头像 = 50 次；再加十几次正常请求就到 60 —— 用户随后点
    「保存」拿到 429 `{"error":"rate limited"}`（英文，也不知道多久能重试）。

本脚本断言：
  [1] 无脏值的心跳 → 200（基线，防止断言因为别的原因通过）
  [2] 24 个数值字段 × 8 种脏值 → /api/rooms 全部 200
  [3] 心跳/凭证/崩溃信息整份坏掉（截断 / 顶层非对象 / 空 / 二进制）→ 200
  [4] templates.json 含 Infinity → /api/templates 200
  [5] 图片请求走**独立**的桶：50 次图片之后业务接口仍然 200
  [6] 429 文案是中文、带 Retry-After、不再出现 "rate limited"
  [7] 结构：读盘入口都过 `_json_safe`；`_rooms_list_blocking` 里没有裸 `int(hb.get(...))`

    ./.venv/Scripts/python.exe scripts/check_state_file_robustness.py
"""
from __future__ import annotations

import ast
import json
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import app.process_manager as _pm_iso  # noqa: E402

PORT = 18945
ROOM = "1946287911"
TOKEN = "dirty-state"

FIELDS = [
    "gift_seen", "gift_recorded", "gift_dropped_decode", "gift_dropped_no_uname",
    "dropped_no_uid", "gift_dropped_dup", "dropped_stats", "live_check_fail_count",
    "gift_decode_fail_age_seconds", "stats_fail_age_seconds", "event_silent_seconds",
    "live_check_fail_age_seconds", "bg_restarts", "bg_restart_age_seconds",
    "heartbeat_write_fail_streak", "heartbeat_write_fail_age_seconds",
    "room_display_id", "ts", "no_uid_age_seconds", "danmaku_connected",
    "danmaku_task_alive", "waiting_login", "phase", "live",
]
BAD_VALUES = [
    ("Infinity", "Infinity"),      # json.loads 接受；int() 抛 OverflowError；
                                   # 原样进响应时 json.dumps(allow_nan=False) 抛 ValueError
    ("-Infinity", "-Infinity"),
    ("NaN", "NaN"),
    ("str", '"abc"'),
    ("list", "[1]"),
    ("dict", '{"a":1}'),
    ("null", "null"),
    ("1e400", "1e400"),            # 解析成 inf
]


def main() -> int:
    import uvicorn
    from app.web import server as srv

    fails: list[str] = []

    def ok(label: str, cond: bool, extra="") -> None:
        print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
        if not cond:
            fails.append(label)

    tmp = Path(tempfile.mkdtemp(prefix="dirtystate_"))
    (tmp / "data").mkdir(parents=True)
    example = (ROOT / "config.example.yaml").read_text(encoding="utf-8")
    (tmp / "config.yaml").write_text(example, encoding="utf-8")
    room = tmp / "rooms" / ROOM
    (room / "data").mkdir(parents=True)
    (room / "config.yaml").write_text(example, encoding="utf-8")
    (tmp / "data" / "users.json").write_text("{}", encoding="utf-8")

    srv._ROOMS_BASE_DIR = str(tmp)
    _pm_iso.set_rooms_base_dir(str(tmp))
    srv._ROOM_CFG_CACHE.clear()
    srv._ROOM_DB_PATH_CACHE.clear()
    srv._DB_PATH = str(tmp / "data" / "bot.db")
    srv._CONFIG_YAML_PATH = str(tmp / "config.yaml")
    srv._grant_session(TOKEN, "t", "admin", [])
    srv._RATE_LIMIT.clear()
    srv._RATE_LIMIT_IMAGE.clear()

    cfg = uvicorn.Config(srv.app, host="127.0.0.1", port=PORT, log_level="critical")
    server = uvicorn.Server(cfg)
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(160):
        if getattr(server, "started", False):
            break
        time.sleep(0.05)

    def call(path: str):
        req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}")
        req.add_header("Cookie", f"session={TOKEN}")
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, r.read(300).decode("utf-8", "replace"), dict(r.headers)
        except urllib.error.HTTPError as e:
            try:
                return e.code, e.read(300).decode("utf-8", "replace"), dict(e.headers)
            except Exception:  # noqa: BLE001
                return e.code, "", dict(e.headers)
        except Exception as exc:  # noqa: BLE001
            return 0, type(exc).__name__, {}

    hb = room / "data" / "bot_status.json"
    # [1]-[4] 要打 200+ 次业务请求；限流本身在 [5][6] 单独验，这里先关掉，
    # 否则 429 会把真正的 500 盖住（第一版就是这么假红的）。
    _real_rate_limited = srv._rate_limited
    srv._rate_limited = lambda *a, **k: False  # type: ignore[assignment]
    try:
        # ── [1] 基线 ──
        print("[1] 正常心跳 → 200（基线）")
        hb.write_text(json.dumps({"ts": int(time.time()), "phase": "running"}),
                      encoding="utf-8")
        code, body, _h = call("/api/rooms")
        ok("正常心跳", code == 200, f"{code} {body[:60]}")

        # ── [2] 24 × 8 脏值 ──
        print(f"[2] {len(FIELDS)} 个字段 × {len(BAD_VALUES)} 种脏值 → /api/rooms 必须 200")
        bad_pairs: list[str] = []
        for field in FIELDS:
            for label, raw in BAD_VALUES:
                hb.write_text(
                    '{"ts": %d, "phase": "running", "%s": %s}'
                    % (int(time.time()), field, raw), encoding="utf-8")
                code, body, _h = call("/api/rooms")
                if code != 200:
                    bad_pairs.append(f"{field}={label}->{code}")
        ok("全部 200（一个都不许 500）", not bad_pairs,
           f"{len(bad_pairs)} 组失败，如 {bad_pairs[:3]}")

        # ── [3] 整份文件坏掉 ──
        print("[3] 状态文件整份坏掉也要 200")
        for label, body in (("截断", '{"ts": 1, "gift_seen":'),
                            ("顶层 list", '[1,2,3]'),
                            ("顶层 str", '"hello"'),
                            ("空文件", ""),
                            ("二进制", "\x00\x01\x02")):
            hb.write_text(body, encoding="utf-8", errors="replace")
            code, text, _h = call("/api/rooms")
            ok(f"心跳{label}", code == 200, f"{code} {text[:50]}")
        for label, payload in (("Infinity", '{"status": "needs_login", "ts": Infinity}'),
                               ("顶层 list", "[]")):
            (room / "data" / "auth_status.json").write_text(payload, encoding="utf-8")
            code, text, _h = call("/api/rooms")
            ok(f"auth_status {label}", code == 200, f"{code} {text[:50]}")
            (room / "data" / "auth_status.json").unlink(missing_ok=True)
        hb.write_text(json.dumps({"ts": int(time.time()), "phase": "running"}),
                      encoding="utf-8")

        # ── [4] templates.json ──
        print("[4] templates.json 含 Infinity → /api/templates 200")
        (tmp / "data" / "templates.json").write_text(
            '{"llm_templates": [{"name": "x", "config": {"temperature": Infinity}}],'
            ' "bot_templates": []}', encoding="utf-8")
        code, body, _h = call("/api/templates")
        ok("模板页不 500", code == 200, f"{code} {body[:80]}")
        (tmp / "data" / "templates.json").unlink(missing_ok=True)

        # ── [5] 图片桶独立 ──
        print("[5] 图片请求走独立的桶：50 次图片之后业务接口仍然 200")
        srv._rate_limited = _real_rate_limited  # type: ignore[assignment]
        srv._RATE_LIMIT.clear()
        srv._RATE_LIMIT_IMAGE.clear()
        bad_url = urllib.parse.quote("http://127.0.0.1/x.jpg", safe="")
        img_codes: dict[int, int] = {}
        for _ in range(50):
            c, _t, _h = call(f"/api/proxy_image?url={bad_url}")
            img_codes[c] = img_codes.get(c, 0) + 1
        code, body, _h = call("/api/rooms")
        ok("50 次图片后 /api/rooms 仍然 200", code == 200, f"{code} {body[:60]}")
        ok("图片请求确实走了图片桶", len(srv._RATE_LIMIT_IMAGE.get("127.0.0.1", [])) >= 45,
           f"image 桶 {len(srv._RATE_LIMIT_IMAGE.get('127.0.0.1', []))} 条")
        ok("业务桶没被图片占满", len(srv._RATE_LIMIT.get("127.0.0.1", [])) <= 5,
           f"业务桶 {len(srv._RATE_LIMIT.get('127.0.0.1', []))} 条")

        # ── [6] 429 文案 ──
        print("[6] 业务桶真的打满时：429 必须是中文 + Retry-After")
        srv._RATE_LIMIT.clear()
        srv._RATE_LIMIT["127.0.0.1"] = [time.time()] * srv._RATE_MAX
        code, body, headers = call("/api/rooms")
        ok("打满后是 429", code == 429, code)
        ok("文案是中文，不是 'rate limited'", "频繁" in body and "rate limited" not in body,
           body[:80])
        ok("带 Retry-After", str(headers.get("retry-after") or "") != "",
           headers.get("retry-after"))
        srv._RATE_LIMIT.clear()

        # ── [7] 结构 ──
        print("[7] 结构：读盘入口都过 _json_safe；没有裸 int(hb.get(...))")
        src = (ROOT / "app" / "web" / "server.py").read_text(encoding="utf-8")
        ok("_read_room_json 过 _json_safe",
           "return _json_safe(data)" in src.split("def _read_room_json")[1][:1200])
        ok("_read_crash_info 过 _json_safe",
           "_json_safe(data)" in src.split("def _read_crash_info")[1][:600])
        ok("_load_templates 过 _json_safe",
           "_json_safe(data)" in src.split("def _load_templates")[1][:600])
        tree = ast.parse(src)
        rooms_fn = next((n for n in ast.walk(tree)
                         if isinstance(n, ast.FunctionDef) and n.name == "_rooms_list_blocking"),
                        None)
        ok("存在 _rooms_list_blocking", rooms_fn is not None)
        if rooms_fn is not None:
            seg = ast.get_source_segment(src, rooms_fn) or ""
            bare = re.findall(r"(?<!_safe_)\bint\(hb\.get", seg)
            ok("_rooms_list_blocking 里没有裸 int(hb.get(...))", not bare, len(bare))
        # 名字只许定义一次（同名赋值会静默覆盖，改的人会以为没生效）
        names: dict[str, int] = {}
        for n in tree.body:
            if isinstance(n, (ast.Assign, ast.AnnAssign)):
                tgts = ([t.id for t in n.targets if isinstance(t, ast.Name)]
                        if isinstance(n, ast.Assign)
                        else ([n.target.id] if isinstance(n.target, ast.Name) else []))
                for t in tgts:
                    names[t] = names.get(t, 0) + 1
        dup = [k for k, v in names.items() if v > 1 and k != "INDEX_HTML"]
        ok("没有同名模块级常量被赋值两次", not dup, dup[:4])
        ok("图片桶有独立上限", "_RATE_MAX_IMAGE" in src)
        ok("_purge_stale_state 也清图片桶", "_RATE_LIMIT_IMAGE.pop" in src)

        # ── [8] OverflowError：`json.loads` 把 Infinity / 1e400 读成 float('inf')，
        # 而 `int(float('inf'))` 抛的是 OverflowError，`(TypeError, ValueError)`
        # **抓不到**。它出现在四个吃外部 JSON 的地方，每一处都真的会出事。
        print("[8] Infinity 不只是「值脏」：int(inf) 抛的是 OverflowError")
        gp = tmp / "data" / "gift_prices.json"
        gp.parent.mkdir(parents=True, exist_ok=True)
        gp.write_text(json.dumps({"prices": {
            "辣条": [float("inf"), "gold"],
            "小花花": [100, "gold"],
            "坏值": ["abc", "gold"],
            "结构不对": "100",
        }}, ensure_ascii=False), encoding="utf-8")
        srv._GIFT_PRICE_CACHE = {}
        try:
            prices = srv._load_gift_prices_from_disk()
            ok("gift_prices.json 里带 Infinity 不会抛异常", True)
            ok("坏条目被跳过、好条目仍在",
               prices.get("小花花") == (100, "gold") and "辣条" not in prices,
               prices)
        except Exception as exc:  # noqa: BLE001
            ok("gift_prices.json 里带 Infinity 不会抛异常", False,
               f"{type(exc).__name__}: {exc}")

        try:
            waiting = srv._room_waiting_login(ROOM)
            ok("auth_status.json 的 pid=Infinity 不会让巡检抛异常", waiting is False, waiting)
        except Exception as exc:  # noqa: BLE001
            ok("auth_status.json 的 pid=Infinity 不会让巡检抛异常", False,
               f"{type(exc).__name__}: {exc}")

        from app.storage import StatsStore  # noqa: PLC0415
        try:
            got = StatsStore.normalize_guard_start_time(float("inf"))  # type: ignore[arg-type]
            ok("大航海 start_time=inf 归一成 0", got == 0, got)
        except Exception as exc:  # noqa: BLE001
            ok("大航海 start_time=inf 归一成 0", False, f"{type(exc).__name__}: {exc}")

        ok("四处 int() 的 except 都认 OverflowError",
           src.count("except (TypeError, ValueError, OverflowError)") >= 2,
           src.count("except (TypeError, ValueError, OverflowError)"))
        ok("storage 的 start_time 归一化也认 OverflowError",
           "(TypeError, ValueError, OverflowError)" in
           (ROOT / "app" / "storage.py").read_text(encoding="utf-8"))
        ok("bot.py 的 ctx_max 也认 OverflowError",
           "(TypeError, ValueError, OverflowError)" in
           (ROOT / "app" / "bot.py").read_text(encoding="utf-8"))

        server.should_exit = True
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if fails:
        print(f"FAILED {len(fails)} 项: {fails[:6]}")
        return 1
    print("STATE FILE ROBUSTNESS OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
