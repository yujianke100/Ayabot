"""POST/PUT/DELETE 请求体模糊测试：坏 JSON、错类型、超深嵌套、超大字段。

GET 参数已经用 `check_get_param_fuzz.py` 扫过一遍（1018 个请求，挖出 5 个接口
把日期错误当成 500）。**写接口一条都没扫过** —— 而它们更容易 500：

  - `await request.json()` 对 `{` / `不是 JSON` / 空 body 抛 `JSONDecodeError`；
  - 字段类型不对（`{"port": [1]}`、`{"username": {"a":1}}`）在 `int()` /
    `str.strip()` / 下标处炸；
  - **深度嵌套**让 `json.loads` 抛 `RecursionError`（`RuntimeError` 子类，
    一般 `except Exception` 能接住，但接不住就是 500）；
  - 超大字符串字段撑爆内存/响应。

本脚本断言：**任何写接口在任何请求体下都不许回 5xx**。
4xx（400/401/403/413/422）都是正常语义。

    ./.venv/Scripts/python.exe scripts/check_post_body_fuzz.py [--verbose]
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import app.process_manager as _pm_iso  # noqa: E402

PORT = 18965
ROOM = "1946287911"
TOKEN = "post-fuzz"

#: 这些接口会真的动别人的东西（重启进程 / 删房间 / 改密钥），
#: 但在隔离的临时目录里跑它们是无害的 —— 唯一要跳过的是 `restart`，
#: 它会 `os.execl`（在测试进程里等于自杀）。
SKIP_PATHS = {
    "/api/restart",      # 会 os.execl —— 在测试进程里等于自杀
    "/api/logout",       # 会把会话清掉，掩盖后续请求的真实状态
    "/api/llm_test",     # 真的往外部 LLM 端点发请求，30s 超时 × 21 种 body
    "/api/external/restart",   # 同上，重启 WebUI
    "/api/rooms/{room_id}/start",   # 会真的 spawn 子进程；启动验证另有专项脚本
    "/api/rooms/{room_id}/restart",
}

BODIES: list[tuple[str, bytes]] = [
    ("空 body", b""),
    ("半个对象", b"{"),
    ("不是 JSON", b"not json at all"),
    ("顶层数组", b"[1,2,3]"),
    ("顶层字符串", b'"hello"'),
    ("顶层 null", b"null"),
    ("顶层数字", b"12345"),
    ("空对象", b"{}"),
    ("非法 UTF-8", b'{"a": "\xff\xfe"}'),
    ("嵌套 2000 层", b"[" * 2000 + b"]" * 2000),
    ("超深对象", b'{"a":' * 900 + b"1" + b"}" * 900),
    ("字段是数组", json.dumps({"port": [1, 2], "room_id": [3],
                          "username": ["x"], "role": ["admin"]}).encode()),
    ("字段是对象", json.dumps({"port": {"a": 1}, "room_id": {"b": 2},
                          "username": {"c": 3}, "password": {"d": 4}}).encode()),
    ("字段是 null", json.dumps({"port": None, "room_id": None,
                           "username": None, "password": None,
                           "role": None, "allowed_rooms": None}).encode()),
    ("数字是字符串", json.dumps({"port": "abc", "room_id": "xyz",
                           "limit": "lots", "uid": "none"}).encode()),
    ("超大字符串", json.dumps({"username": "a" * 100_000,
                          "content": "b" * 100_000}).encode()),
    ("Infinity", b'{"port": Infinity, "room_id": NaN}'),
    ("布尔当字段值", json.dumps({"port": True, "room_id": False,
                            "username": True}).encode()),
    ("allowed_rooms 是字符串", json.dumps({"allowed_rooms": "1946287911"}).encode()),
    ("dates 是数组", json.dumps({"dates": ["2026-06-01"]}).encode()),
    ("日期字段写成数组", json.dumps({"date_from": ["2026-06-01"],
                              "date_to": {"x": 1}}).encode()),
]


def main() -> int:
    verbose = "--verbose" in sys.argv
    import uvicorn
    from fastapi.routing import APIRoute

    from app.storage import GiftEvent, StatsStore
    from app.web import server as srv

    tmp = Path(tempfile.mkdtemp(prefix="postfuzz_"))
    (tmp / "data").mkdir(parents=True)
    example = (ROOT / "config.example.yaml").read_text(encoding="utf-8")
    (tmp / "config.yaml").write_text(example, encoding="utf-8")
    room = tmp / "rooms" / ROOM
    (room / "data").mkdir(parents=True)
    (room / "config.yaml").write_text(example, encoding="utf-8")
    (tmp / "data" / "users.json").write_text("{}", encoding="utf-8")
    db = room / "data" / "bot.db"
    st = StatsStore(str(db))
    st.record_gift_event(GiftEvent(
        ts=int(time.time()), month=time.strftime("%Y-%m"), uid=1, uname="u",
        event_type="SEND_GIFT", gift_name="辣条", gift_num=1, is_blind_box=0,
        blind_box_cost=0, actual_value=100, profit_value=0,
        raw_json=json.dumps({"total_coin": 100})))
    st.close()

    srv._ROOMS_BASE_DIR = str(tmp)
    _pm_iso.set_rooms_base_dir(str(tmp))
    srv._ROOM_CFG_CACHE.clear()
    srv._ROOM_DB_PATH_CACHE.clear()
    srv._DB_PATH = str(db)
    srv._CONFIG_YAML_PATH = str(tmp / "config.yaml")
    srv._grant_session(TOKEN, "fuzz", "admin", [])
    srv._rate_limited = lambda ip: False  # type: ignore[assignment]
    srv._image_rate_limited = lambda ip: False  # type: ignore[assignment]

    cfg = uvicorn.Config(srv.app, host="127.0.0.1", port=PORT, log_level="critical")
    server = uvicorn.Server(cfg)
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(160):
        if getattr(server, "started", False):
            break
        time.sleep(0.05)

    targets: list[tuple[str, str]] = []
    for r in srv.app.routes:
        if not isinstance(r, APIRoute):
            continue
        path = r.path
        methods = r.methods or set()
        for m in ("POST", "PUT", "DELETE", "PATCH"):
            if m in methods:
                if path in SKIP_PATHS:
                    continue
                targets.append((m, path.replace("{room_id}", ROOM)
                                .replace("{username}", "ayabot")
                                .replace("{uid}", "1")
                                .replace("{name}", "x")))
    # 去重（同一路径可能注册了多种方法）
    targets = sorted(set(targets))
    print(f"写接口 {len(targets)} 个 × {len(BODIES)} 种请求体 = "
          f"{len(targets) * len(BODIES)} 个请求")
    print("-" * 78)

    def call(method: str, url: str, body: bytes):
        req = urllib.request.Request(f"http://127.0.0.1:{PORT}{url}",
                                     data=body, method=method)
        req.add_header("Cookie", f"session={TOKEN}")
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=12) as r:
                return r.status, r.read(200).decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            try:
                return e.code, e.read(300).decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                return e.code, ""
        except Exception as exc:  # noqa: BLE001
            return 0, f"{type(exc).__name__}: {exc}"

    bad: list[str] = []
    total = 0
    for method, path in targets:
        for label, body in BODIES:
            code, text = call(method, path, body)
            total += 1
            if code >= 500 or code == 0:
                bad.append(f"{method} {path} [{label}] -> {code} {text[:140]}")
                if verbose:
                    print(f"  [{code}] {method} {path} ({label})")
                    print(f"        {text[:200]}")
            # 重新发一个有效会话：有些接口（登出、改密码）会清掉当前会话，
            # 之后的请求就全变 401 —— 那会把真正的 500 掩盖掉。
            if not srv._SESSIONS.get(TOKEN):
                srv._grant_session(TOKEN, "fuzz", "admin", [])

    server.should_exit = True
    time.sleep(0.8)
    shutil.rmtree(tmp, ignore_errors=True)

    # ── 结构断言：这些「防护」不能被下一次重构悄悄删掉 ──
    print("[结构] 请求体读取必须只有一个入口，且认非对象")
    src = (ROOT / "app" / "web" / "server.py").read_text(encoding="utf-8")
    struct_bad: list[str] = []

    def chk(label: str, cond: bool, extra="") -> None:
        print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
        if not cond:
            struct_bad.append(label)

    chk("有 _json_object helper", "async def _json_object(" in src)
    chk("_json_object 检查 isinstance(body, dict)", "isinstance(body, dict)" in src)
    chk("_json_object 单独捕 RecursionError", "except RecursionError:" in src)
    chk("有 _sfield（字符串字段不许 .get().strip()）", "def _sfield(" in src)
    chk("有 _listfield（房间列表不许直接存 body 值）", "def _listfield(" in src)
    # `_listfield` 的行为：字符串要按分隔符拆开（不然手写接口传
    # "1946287911,1946287912" 会被静默当成「没有任何房间」= 悄悄清空授权）
    chk("_listfield 接受逗号分隔的字符串",
        srv._listfield({"allowed_rooms": "1946287911,1946287912"},
                       "allowed_rooms") == ["1946287911", "1946287912"])
    chk("_listfield 不会把单个房间号拆成字符",
        srv._listfield({"allowed_rooms": "1946287911"},
                       "allowed_rooms") == ["1946287911"])
    chk("_listfield 接受数组并统一转字符串",
        srv._listfield({"rooms": [1946287911, "2000000002"]},
                       "rooms") == ["1946287911", "2000000002"])
    chk("_listfield 对 dict 返回空（宁可少授权也不能授权错房间）",
        srv._listfield({"allowed_rooms": {"a": 1}}, "allowed_rooms") == [])
    chk("_listfield 缺失字段返回空", srv._listfield({}, "rooms") == [])
    # 除了 helper 自己，别处不许再裸读 request.json()
    outside = src.count("await request.json()") - src.split(
        "async def _json_object(")[1].split("def _error_response(")[0].count(
        "await request.json()")
    chk("没有端点绕过 _json_object 裸读 body", outside == 0, outside)
    # body 上的 .strip() 必须走 _sfield
    import re as _re
    raw_strip = _re.findall(r"body\.get\([^)]*\)\.(?:strip|lower|upper|split)\(", src)
    chk("没有 body.get(...).strip() 这种会抛 AttributeError 的写法",
        not raw_strip)
    if struct_bad:
        bad.extend(f"结构: {x}" for x in struct_bad)

    print(f"共发出 {total} 个请求")
    print("-" * 78)
    if bad:
        print(f"FAIL 发现 {len(bad)} 个 5xx/异常：")
        seen = set()
        for b in bad:
            key = b.split(" -> ")[0]
            if key in seen:
                continue
            seen.add(key)
            print(f"  {b}")
        return 1
    print("POST BODY FUZZ OK：没有任何写接口返回 5xx")
    return 0


if __name__ == "__main__":
    sys.exit(main())
