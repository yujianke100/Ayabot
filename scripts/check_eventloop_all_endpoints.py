"""**所有** async 端点都不许在事件循环里做同步 SQLite/大文件活。

为什么单独一个脚本：`check_eventloop_block.py` 的 `[3]` 用的是**硬编码端点名单**，
名单外的端点它根本看不见。而 exe（冻结）模式下 WebUI 和**所有房间机器人共用
同一个事件循环** —— 任何一个漏掉的端点在慢查询里跑，就是「所有机器人同时哑」。

本轮靠这个枚举法抓到的真实问题（弹幕链路，之前一条都没覆盖）：

    GET    /api/rooms/{id}/danmaku/dates    整表扫 + 逐行 ayabot_date() 回调
    GET    /api/rooms/{id}/danmaku/export   10 万条实测阻塞 305 ms
    DELETE /api/rooms/{id}/danmaku/clear    整表 DELETE
    GET    /api/danmaku_log                 取数 + 计数

规则：端点的**函数体**里出现同步 IO/SQL 记号（`StatsStore(` / `_connect(` /
`sqlite3.connect(` / `store.` / `_get_db(`）时，必须有 `asyncio.to_thread`。
唯一豁免是 `SMALL_FILE_OK` 里那几类「读几百字节的配置文件」—— 它们必须写明理由。

    ./.venv/Scripts/python.exe scripts/check_eventloop_all_endpoints.py
"""
from __future__ import annotations

import ast
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

#: 只读**小**配置文件（几百字节 ~ 几 KB）的端点。读一次是微秒级，
#: 为它套 to_thread 属于过度设计；但必须逐个写明理由，不能整类放过。
SMALL_FILE_OK: dict[str, str] = {
    "api_save_llm_config": "读 config.yaml（几 KB）后合并写回，写本身是原子写",
    "api_llm_config_import": "读上传的 config.yaml（用户手填，几 KB）",
    "api_delete_account": "读 accounts/<uid>/meta.yaml（几百字节）",
    "api_update_account_nickname": "读 accounts/<uid>/meta.yaml（几百字节）",
    "api_verify_account_credential": "读 accounts/<uid>/credential.json（几百字节）",
    "api_external_generate_key": "读房间 config.yaml（几 KB）",
    "api_external_clear_key": "读房间 config.yaml（几 KB）",
    "api_external_save_domain": "读房间 config.yaml（几 KB）",
    "api_room_log_export": "FileResponse 流式返回，没有 read_text（注释里提到的）",
}

#: 只读遗留接口（单房间模式）。修复方式同样是 to_thread，但允许单独放行，
#: 因为它们在多房间部署里根本不会被调用（`_get_db()` 直接 404）。
DB_TOKENS = ("StatsStore(", "_connect(", "sqlite3.connect(", "store.", "_get_db(")


def main() -> int:
    fails: list[str] = []

    def ok(label: str, cond: bool, extra=None) -> None:
        print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra is not None else ""))
        if not cond:
            fails.append(label)

    src_path = ROOT / "app" / "web" / "server.py"
    src = src_path.read_text(encoding="utf-8")
    lines = src.splitlines()
    tree = ast.parse(src)

    endpoints: list[tuple[str, str, str, ast.AsyncFunctionDef]] = []
    for node in tree.body:
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        for dec in node.decorator_list:
            if (isinstance(dec, ast.Call)
                    and getattr(dec.func, "attr", "") in ("get", "post", "put", "delete")):
                path = dec.args[0].value if dec.args and isinstance(dec.args[0], ast.Constant) else "?"
                endpoints.append((node.name, path, dec.func.attr.upper(), node))

    # ── [0] 顶层不许有重复定义 ─────────────────────────────
    # 后一个定义**静默覆盖**前一个，所以「重复」不会报错、不会变慢、
    # 也不影响测试 —— 它就是一段彻底的死代码。真实来源：按 AST 切片恢复
    # 一大段代码时把块贴了两遍（第 50 轮把外部 API 整段恢复时发生，
    # `_verify_api_token` 被定义了两次，谁都没发现）。
    # 只有枚举全部顶层定义才看得见，读代码是读不出来的。
    print("[0] app/ 下每个模块的顶层定义唯一（复制粘贴事故审计）")
    import collections
    for rel in ("app/web/server.py", "app/bot.py", "app/storage.py", "app/auth.py",
                "app/config.py", "app/process_manager.py", "app/danmaku_xml.py",
                "app/llm_client.py", "app/gift_v2.py", "app/crashlog.py",
                "app/tzutil.py", "app/logutil.py"):
        f = ROOT / rel
        if not f.exists():
            continue
        ftree = ast.parse(f.read_text(encoding="utf-8"))
        names = collections.Counter(
            n.name for n in ftree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)))
        dups = {k: v for k, v in names.items() if v > 1}
        ok(f"{rel} 没有重复的顶层定义", not dups, dups or None)
        # **类方法也要查**：`LiveRobot` 有几十个方法，里面重复一个同样会被
        # 后一个静默覆盖（而且更难发现 —— 顶层 `def` 至少 grep 得到两处）。
        # 上面的模块级扫描对 `_accounts_credential_path` 这种类内方法完全无效，
        # 实测：追加一份同名方法进去，扫描仍然报 OK（这就是假通过）。
        for cls in (n for n in ftree.body if isinstance(n, ast.ClassDef)):
            mnames = collections.Counter(
                m.name for m in cls.body
                if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)))
            mdups = {k: v for k, v in mnames.items() if v > 1}
            ok(f"{rel}::{cls.name} 没有重复的方法", not mdups, mdups or None)

    print(f"[1] 枚举 {len(endpoints)} 个 async 端点，逐个检查同步 SQL/IO")
    bad = []
    for name, path, meth, node in endpoints:
        body = "\n".join(lines[node.lineno - 1: node.end_lineno])
        # FileResponse 那种真流式的，body 里没有 read_text 调用
        hits = [t for t in DB_TOKENS if t in body]
        if not hits:
            continue
        if "asyncio.to_thread" in body:
            continue
        if name in SMALL_FILE_OK:
            continue
        bad.append((meth, path, name, hits))
    ok("没有端点在事件循环里跑同步 SQLite", not bad, bad)

    print("[2] 弹幕链路必须在 to_thread 里跑（本轮修复重点）")
    for fn in ("api_get_danmaku_log", "api_room_danmaku_dates",
               "api_room_danmaku_export_dates", "api_room_danmaku_clear_dates"):
        node = next((nd for n, _p, _m, nd in endpoints if n == fn), None)
        ok(f"{fn} 存在", node is not None)
        if node is None:
            continue
        body = "\n".join(lines[node.lineno - 1: node.end_lineno])
        ok(f"{fn} 使用 asyncio.to_thread", "asyncio.to_thread" in body,
           [ln.strip() for ln in body.splitlines() if "StatsStore(" in ln][:2])

    print("[3] danmaku_log 必须有 ts 索引（日期过滤/保留期清理/计数都靠它）")
    tmp = Path(tempfile.mkdtemp(prefix="dmindex_"))
    try:
        from app.storage import StatsStore
        db = tmp / "bot.db"
        st = StatsStore(str(db))
        names = {r[0] for r in st._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'")}
        ok("存在 idx_danmaku_log_ts", "idx_danmaku_log_ts" in names, sorted(names))
        if "idx_danmaku_log_ts" in names:
            plan = " ".join(str(r[-1]) for r in st._conn.execute(
                "EXPLAIN QUERY PLAN SELECT id FROM danmaku_log "
                "WHERE ts >= ? AND ts <= ?", (0, 2 ** 40)))
            ok("日期过滤走索引（不是 SCAN）", "SCAN danmaku_log" not in plan, plan)
        # 迁移必须也给老库补建
        mig = src_path.parent.parent / "storage.py"
        mig_src = mig.read_text(encoding="utf-8")
        seg = mig_src[mig_src.index("def _migrate_schema"):]
        seg = seg[:seg.index("\n    def ", 10)]
        ok("_migrate_schema 里也建了 idx_danmaku_log_ts",
           "idx_danmaku_log_ts" in seg)
        st.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("[4] 同步实现里不许有 await")
    for fn in ("_danmaku_log_blocking", "_danmaku_dates_blocking",
               "_danmaku_export_blocking", "_danmaku_clear_blocking"):
        i = src.find(f"def {fn}(")
        ok(f"{fn} 存在且是纯同步", i > 0)
        if i < 0:
            continue
        body = src[i:]
        # 切片必须停在**任何一个**顶层定义处：下一个函数可能是 `async def` 或
        # `@app.xxx`，只找 "\ndef " 会把后面的 async 端点一起切进来（假红）。
        stops = [k for k in (body.find("\ndef ", 10), body.find("\nasync def ", 10),
                             body.find("\n@app.", 10)) if k > 0]
        if stops:
            body = body[:min(stops)]
        ok(f"{fn} 没有 await", "await " not in body,
           [ln.strip() for ln in body.splitlines() if "await " in ln][:2])

    print()
    if fails:
        print(f"FAILED {len(fails)} 项: {fails}")
        return 1
    print("EVENTLOOP ALL ENDPOINTS OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
