"""配置文件写错时，用户到底看到什么。

用户会手改 `config.yaml`：少一个字段、把数字写成「两秒」、用 Tab 缩进、
记事本存成 GBK、端口写成 70000……这些都是真实发生过的。

以前的样子：
- `KeyError: 'anchor_uid'` / `ValueError: invalid literal for int() with base 10`
  / `yaml.ScannerError: while scanning for the next token ...`
- 界面上只有 alert「启动失败: {"error":"启动失败，请查看该房间的日志"}」
- 用户去翻 200 行配置，完全不知道是哪一项、错在哪

本脚本断言：
  [1] 每个典型错误都变成 `ConfigError`，消息里带**文件名 + 字段名 + 当前值**
  [2] 必填项缺失也点名
  [3] 端口范围有校验（0 和 70000 都会变成「服务起不来」且无提示）
  [4] YAML 语法错误带行号，Tab 缩进有专门提示
  [5] 非 UTF-8 文件提示换编码（Windows 记事本默认是 GBK）
  [6] `load_config` 不会漏出 KeyError/ValueError/ScannerError
  [7] 房间启动失败时，接口把原因带给前端（不是干巴巴一句「请查看日志」）

    ./.venv/Scripts/python.exe scripts/check_config_errors.py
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

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import app.process_manager as _pm_iso

PORT = 18983
ROOM = "1946287911"
TOKEN = "cfg-err"


def main() -> int:
    from app.config import ConfigError, load_config

    fails: list[str] = []

    def ok(label: str, cond: bool, extra="") -> None:
        print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
        if not cond:
            fails.append(label)

    base = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    tmp = Path(tempfile.mkdtemp(prefix="cfgerr_"))

    def write_cfg(raw) -> Path:
        p = tmp / f"c{time.time_ns()}.yaml"
        p.write_text(yaml.dump(raw, allow_unicode=True), encoding="utf-8")
        return p

    def mutate(dotted: str, value):
        raw = yaml.safe_load(yaml.dump(base))
        parts = dotted.split(".")
        cur = raw
        for part in parts[:-1]:
            cur = cur.setdefault(part, {})
        cur[parts[-1]] = value
        return raw

    def _raises(fn) -> bool:
        """调用一个应该抛异常的函数，返回是否真的抛了。"""
        try:
            fn()
            return False
        except Exception:  # noqa: BLE001
            return True

    def expect_error(label: str, raw, must_contain: tuple[str, ...]) -> None:
        p = write_cfg(raw) if isinstance(raw, dict) else raw
        try:
            load_config(str(p))
        except ConfigError as exc:
            msg = str(exc)
            missing = [m for m in must_contain if m not in msg]
            ok(f"{label:34s}", not missing,
               f"缺少 {missing}；实际: {msg[-110:]}" if missing else msg[len(str(p)) + 8:][:80])
            return
        except Exception as exc:  # noqa: BLE001
            ok(f"{label:34s}", False, f"漏出 {type(exc).__name__}: {exc}")
            return
        ok(f"{label:34s}", False, "居然加载成功了")

    print("[0] 段落形状写错（缩进掉了 / 写成一行）也要点名到字段")
    # 这类错误以前抛的是 `AttributeError: 'str' object has no attribute 'get'`：
    # 既不是 ConfigError（main.py 不接），也完全不说哪个字段。
    for section in ("features", "cooldown", "rate_limit", "runtime", "storage", "auth",
                    "llm", "web_ui"):
        expect_error(f"{section} 写成字符串", mutate(section, "随便写点什么"),
                     (section, "键值对"))
        expect_error(f"{section} 写成列表", mutate(section, [1, 2]), (section, "键值对"))

    print("[1] 常见手改错误都要点名到字段")
    expect_error("anchor_uid 写成字母", mutate("anchor_uid", "abc"),
                 ("anchor_uid", "主播 UID", "abc"))
    expect_error("room_display_id 写成汉字", mutate("room_display_id", "一号厅"),
                 ("room_display_id", "直播间号"))
    expect_error("发送间隔写成「两秒」", mutate("rate_limit.send_interval_seconds", "两秒"),
                 ("send_interval_seconds", "两秒"))
    expect_error("队列长度写成「50个」", mutate("rate_limit.max_queue_size", "50个"),
                 ("max_queue_size", "50个"))
    expect_error("弹幕保留天数写成浮点串", mutate("features.danmaku_retention_days", "15天"),
                 ("danmaku_retention_days",))

    print("[2] 必填项缺失要点名")
    raw = yaml.safe_load(yaml.dump(base)); raw.pop("anchor_uid")
    expect_error("缺 anchor_uid", raw, ("缺少必填项", "anchor_uid", "主播 UID"))
    raw = yaml.safe_load(yaml.dump(base)); raw.pop("room_display_id")
    expect_error("缺 room_display_id", raw, ("缺少必填项", "room_display_id"))

    print("[2b] `.inf` / `1.0e400`：int(inf) 抛的是 OverflowError，兜底必须接住")
    # Python 的 yaml 把 `.inf` / `1.0e400` 读成 float('inf')，而
    # `int(float('inf'))` 抛 **OverflowError** —— 它既不继承 ValueError 也不继承
    # TypeError，所以字段级校验和 `load_config` 的兜底**两处都抓不到**，
    # 裸 OverflowError 直接逃到 `main.py`（它只认 ConfigError）→ 一整段 traceback，
    # 用户看到「cannot convert float infinity to integer」，不知道是哪一行。
    for dotted in ("rate_limit.send_interval_seconds", "rate_limit.max_queue_size",
                   "features.gift_retention_days", "web_ui.port"):
        expect_error(f"{dotted} = inf", mutate(dotted, float("inf")),
                     (dotted.split(".")[-1], "inf"))
    # 结构化断言：兜底的 except 元组里必须同时有 OverflowError（防重构删掉）
    _cfg_src = (Path(__file__).resolve().parent.parent / "app" / "config.py"
                ).read_text(encoding="utf-8")
    _code = "\n".join(ln for ln in _cfg_src.splitlines()
                      if not ln.strip().startswith("#"))
    ok("load_config 兜底 except 认 OverflowError",
       "except (KeyError, ValueError, TypeError, AttributeError,\n            OverflowError, RecursionError)"
       in _code or "OverflowError, RecursionError" in _code)
    ok("字段级校验也认 OverflowError",
       _code.count("except (TypeError, ValueError, OverflowError)") >= 5,
       _code.count("except (TypeError, ValueError, OverflowError)"))

    print("[3] 端口范围")
    expect_error("端口 70000", mutate("web_ui.port", 70000), ("web_ui.port", "1–65535", "70000"))
    expect_error("端口 0", mutate("web_ui.port", 0), ("web_ui.port", "1–65535"))
    expect_error("端口写成字符串", mutate("web_ui.port", "八千"), ("web_ui.port", "八千"))

    print("[4] YAML 语法错误：要带行号，Tab 缩进要给专门提示")
    # Tab **用作缩进**才非法（YAML 规范只禁止 indentation 里的 tab），要带行号 + 提示。
    # 注意 `key:\tvalue` 这种（tab 当分隔符）是**合法** YAML —— 见下面 [4b]。
    p = tmp / "tab.yaml"
    p.write_text("anchor_uid:\n\troom_display_id: 1\n", encoding="utf-8")
    expect_error("Tab 缩进", p, ("第 2 行", "Tab", "空格"))
    p = tmp / "indent.yaml"
    p.write_text("anchor_uid: 1\n  room_display_id: 2\n", encoding="utf-8")
    expect_error("缩进多了一层", p, ("第 2 行", "缩进"))
    p = tmp / "root_list.yaml"
    p.write_text("- a\n- b\n", encoding="utf-8")
    expect_error("根节点是列表", p, ("根节点", "list"))

    print("[4b] C 版 YAML 加载器与原版的行为差异必须写死（别再当回归）")
    # 上一轮为了让 `/api/rooms` 不卡事件循环，把 YAML 换成 `CSafeLoader`
    # （解析 3.5KB 配置 2.0ms → 0.29ms）。它对 tab 的容忍度比纯 Python 版**更宽松**：
    #   `key:\tvalue`（tab 当分隔符）—— 纯 Python 版报错，C 版正常解析
    # 这不是 bug：YAML 规范只禁止 **缩进** 里的 tab。所以这条要断言「能读出来」，
    # 否则下次又有人把它当回归"修"回去，然后 UI 慢 7 倍。
    import yaml as _yaml
    _tabsep = "anchor_uid:\t1\n"
    _c = getattr(_yaml, "CSafeLoader", None)
    ok("环境里有 CSafeLoader（exe 里也打进去了 yaml\\_yaml.*.pyd）", _c is not None)
    if _c is not None:
        ok("C 版接受 `key:\\tvalue`（合法 YAML）",
           _yaml.load(_tabsep, Loader=_c) == {"anchor_uid": 1})
        ok("纯 Python 版不接受（所以以前误报成语法错误）",
           _raises(lambda: _yaml.load(_tabsep, Loader=_yaml.SafeLoader)))
        # 用一份**完整合法**的配置，只把某一行改成 `key:\tvalue`
        _full = (ROOT / "config.example.yaml").read_text(encoding="utf-8")
        _tabfull = "\n".join(
            ("anchor_uid:\t" + ln.split(":", 1)[1].lstrip()) if ln.startswith("anchor_uid:")
            else ln for ln in _full.splitlines()) + "\n"
        ok("夹具里确实改成了 tab 分隔", "anchor_uid:\t" in _tabfull)
        p2 = tmp / "tabsep.yaml"
        p2.write_text(_tabfull, encoding="utf-8")
        from app.config import load_config as _lc
        try:
            _cfg = _lc(str(p2))
            # example 里是 `anchor_uid: 0`，所以只断言「读出来了、值和原文一致」
            ok("load_config 能读 tab 当分隔符的完整配置（不再误报）",
               int(_cfg.anchor_uid) == 0, _cfg.anchor_uid)
        except Exception as exc:  # noqa: BLE001
            ok("load_config 能读 tab 当分隔符的配置（不再误报）", False,
               f"{type(exc).__name__}: {str(exc)[:80]}")
        # 但**缩进**用 tab 仍然必须报错并点名行号
        p3 = tmp / "tabindent.yaml"
        p3.write_text("anchor_uid: 1\n\troom_display_id: 2\n", encoding="utf-8")
        try:
            _lc(str(p3))
            ok("缩进用 tab 仍然报错", False, "居然读成功了")
        except Exception as exc:  # noqa: BLE001
            ok("缩进用 tab 仍然报错且带行号", "第 2 行" in str(exc), str(exc)[:90])

    print("[5] 非 UTF-8（Windows 记事本另存 GBK）")
    p = tmp / "gbk.yaml"
    p.write_bytes("anchor_uid: 1\n".encode("gbk") + b"\xd6\xd0\xce\xc4")
    expect_error("GBK 编码", p, ("UTF-8", "另存为"))

    print("[6] 空配置也要说人话")
    p = tmp / "empty.yaml"
    p.write_text("", encoding="utf-8")
    expect_error("空文件", p, ("缺少必填项",))

    print("[7] 启动失败时接口要把原因带给前端")
    example = (ROOT / "config.example.yaml").read_text(encoding="utf-8")
    (tmp / "data").mkdir(parents=True, exist_ok=True)
    (tmp / "config.yaml").write_text(example, encoding="utf-8")
    room = tmp / "rooms" / ROOM
    (room / "data").mkdir(parents=True, exist_ok=True)
    bad = yaml.safe_load(example)
    bad["anchor_uid"] = "abc"
    (room / "config.yaml").write_text(yaml.dump(bad, allow_unicode=True), encoding="utf-8")

    import uvicorn
    from app import process_manager as pm
    from app.web import server as srv

    # 子进程是 `python -m app.main --room ...`，cwd=tmp；源码模式下必须把仓库根
    # 放进 PYTHONPATH，否则它连 `app` 都 import 不到，测不到「配置写错」这条路径。
    import os
    os.environ["PYTHONPATH"] = str(ROOT) + os.pathsep + os.environ.get("PYTHONPATH", "")
    pm.set_rooms_base_dir(str(tmp))
    srv._ROOMS_BASE_DIR = str(tmp)
    _pm_iso.set_rooms_base_dir(str(tmp))
    srv._ROOM_DB_PATH_CACHE.clear()
    srv._DB_PATH = str(tmp / "data" / "bot.db")
    srv._CONFIG_YAML_PATH = str(tmp / "config.yaml")
    srv._API_TOKEN = TOKEN
    srv._grant_session(TOKEN, "t", "admin", [])
    srv._rate_limited = lambda ip: False  # type: ignore[assignment]

    cfg = uvicorn.Config(srv.app, host="127.0.0.1", port=PORT, log_level="critical")
    server = uvicorn.Server(cfg)
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(120):
        if getattr(server, "started", False):
            break
        time.sleep(0.1)

    # 起点必须干净：上一轮（或上一次单独跑）留下的 Bot 进程会占着 pidfile，
    # 于是 `_is_running()` 直接返回 True → `/start` 回 200「已在运行」，
    # 断言变成「启动失败要 500」却拿到 200（实测踩过一次，看起来像代码回归）。
    try:
        pm.stop_room(ROOM)
    except Exception:  # noqa: BLE001
        pass
    srv.cleanup_all_stale_pidfiles()
    ok("起点干净：房间没在跑（否则下面测的是「已在运行」分支）",
       pm.room_status(ROOM) == "stopped", pm.room_status(ROOM))

    req = urllib.request.Request(f"http://127.0.0.1:{PORT}/api/rooms/{ROOM}/start",
                                 data=b"", method="POST")
    req.add_header("Cookie", f"session={TOKEN}")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            code, body = r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        code, body = exc.code, exc.read().decode("utf-8", "replace")
    print(f"  POST /start -> HTTP {code} {body[:160]}")
    # 契约有两条，缺一不可：
    #   ① **绝不谎报「已启动」** —— 起不来（或没确认）就不能说 running；
    #   ② **最终要给出原因**（字段名 + 当前值），不能只剩一句「请查看日志」。
    # 以前这里只断言 ①的强形式（必须 5xx）。但机器负载高时子进程 8 秒都进不到
    # `load_config()`，接口只能如实说「启动中」—— 那不是谎报，是当时确实不知道。
    # 所以现在：5xx 带原因 或 200 但 status != "running"，二者之一即可。
    try:
        payload = json.loads(body)
    except Exception:  # noqa: BLE001
        payload = {}
    status = str(payload.get("status") or "")
    ok("接口说法如实（5xx 带原因，或 200 但 status 不是 running）",
       code >= 500 or status in ("starting", ""), f"HTTP {code} status={status!r}")
    ok("绝不谎报「已启动」", not (code < 400 and status == "running"),
       f"HTTP {code} status={status!r}")

    # ② 等原因：一开始没确认的话，前端靠轮询房间卡片拿到原因。
    # 这里模拟前端的行为，最多等 90 秒（子进程要 import bilibili_api，负载高时很慢）。
    reason = ""
    if code < 500:
        import urllib.request as _ur
        deadline = time.time() + 90
        while time.time() < deadline:
            try:
                req2 = _ur.Request(f"http://127.0.0.1:{PORT}/api/rooms")
                req2.add_header("Cookie", f"session={TOKEN}")
                with _ur.urlopen(req2, timeout=30) as r2:
                    rooms = json.loads(r2.read().decode("utf-8"))
                row = next((x for x in rooms if str(x.get("room_id")) == ROOM), {})
                reason = str(row.get("config_error") or "")
                if reason:
                    break
                if row.get("status") == "stopped":
                    # 进程已经退了但还没写出原因 —— 再给一次机会（后台观察者 0.5s 一轮）
                    time.sleep(2)
                    if reason:
                        break
            except Exception:  # noqa: BLE001
                pass
            time.sleep(1.0)
        ok("启动没成功时，房间卡片上能看到原因", bool(reason), reason[:120] or "(空)")
        ok("卡片上的原因里带字段名", "anchor_uid" in reason, reason[:120])
        ok("卡片上的原因里带当前值", "abc" in reason, reason[:120])
    else:
        ok("错误信息里有字段名", "anchor_uid" in body, body[:120])
        ok("错误信息里有当前值", "abc" in body, body[:120])
        ok("启动没成功时，房间卡片上能看到原因", True, "(接口已直接给出)")
        ok("卡片上的原因里带字段名", True, "(接口已直接给出)")
        ok("卡片上的原因里带当前值", True, "(接口已直接给出)")
    ok("不是干巴巴一句「请查看该房间的日志」", "请查看该房间的日志" not in body, body[:120])
    ok("响应是合法 JSON", isinstance(payload, dict) and bool(payload), body[:60])

    server.should_exit = True
    shutil.rmtree(tmp, ignore_errors=True)

    print()
    if fails:
        print(f"FAILED {len(fails)} 项: {fails[:6]}")
        return 1
    print("CONFIG ERRORS OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
