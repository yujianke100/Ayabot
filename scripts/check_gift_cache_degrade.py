"""礼物配置缓存遇到风控/空响应时，不许把已有图标永久清空。

`_build_gift_cache()` 只在 `_GIFT_CACHE_BUILT` 为假时跑，跑完置 True。旧代码
无条件覆盖缓存：

    _GIFT_ICON_CACHE = cache_id        # 风控返回 {"list": []} → 空 dict，图标全丢
    if prices:  _GIFT_PRICE_CACHE = prices   # 价格表有保护
    _GIFT_CACHE_BUILT = True           # 永不重试，只能重启软件

B站 的 `get_gift_config()` 在风控（-352）、灰度改版、返回 `{"code":-352}`
（没有 `list` 键）时一条都进不了循环。现象是「金额都对、图标全没」，
很容易被误判成前端问题；用户撞上它的方式就是「风控时段打开软件」。

    ./.venv/Scripts/python.exe scripts/check_gift_cache_degrade.py
"""
from __future__ import annotations

import asyncio
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path("C:/Users/shinshi/ayabot_dir/Ayabot")
sys.path.insert(0, str(ROOT))

BAD: list[str] = []


def ok(label: str, cond: bool, extra="") -> None:
    print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
    if not cond:
        BAD.append(label)


GOOD_LIST = [
    {"id": 1, "name": "辣条", "price": 100, "coin_type": "silver",
     "img_basic": "https://i0.hdslb.com/bfs/garb/latiao.png"},
    {"id": 2, "name": "情书", "price": 5200, "coin_type": "gold",
     "img_basic": "https://i0.hdslb.com/bfs/garb/qingshu.png"},
]


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="giftcache_"))
    import app.web.server as srv

    # 让价格表落盘走临时目录，别碰用户真实的 data/gift_prices.json
    prices_file = tmp / "gift_prices.json"
    orig_save = srv._save_gift_prices_to_disk

    def _save(prices):        # noqa: ANN001
        import json
        prices_file.write_text(json.dumps({k: list(v) for k, v in prices.items()}),
                               encoding="utf-8")
    srv._save_gift_prices_to_disk = _save
    try:
        print("[1] 正常响应：图标与价格都建起来")
        srv._GIFT_CACHE_BUILT = False
        srv._GIFT_CACHE_RETRY_AT = 0
        srv._GIFT_ICON_CACHE = {}
        srv._GIFT_NAME_CACHE = {}
        srv._GIFT_PRICE_CACHE = {}

        class _LiveOK:
            async def get_gift_config(self):        # noqa: ANN201
                return {"list": GOOD_LIST}

        srv.live = _LiveOK()
        asyncio.run(srv._build_gift_cache())
        ok("按 id 建了 2 个图标", len(srv._GIFT_ICON_CACHE) == 2, srv._GIFT_ICON_CACHE)
        ok("按名字建了 2 个图标", len(srv._GIFT_NAME_CACHE) == 2)
        ok("价格表 2 条", len(srv._GIFT_PRICE_CACHE) == 2)
        ok("_GIFT_CACHE_BUILT = True", srv._GIFT_CACHE_BUILT is True)

        print("[2] 风控响应 `{'list': []}`：图标绝不能被清空")
        # 模拟「第二天重启软件，恰好撞上风控」——缓存是空的，只能靠这次的响应
        srv._GIFT_CACHE_BUILT = False
        srv._GIFT_CACHE_RETRY_AT = 0

        class _LiveEmpty:
            async def get_gift_config(self):        # noqa: ANN201
                return {"list": []}

        srv.live = _LiveEmpty()
        asyncio.run(srv._build_gift_cache())
        ok("空响应没有把已建好的图标清空",
           len(srv._GIFT_ICON_CACHE) == 2, len(srv._GIFT_ICON_CACHE))
        ok("空响应没有把价格清空", len(srv._GIFT_PRICE_CACHE) == 2,
           len(srv._GIFT_PRICE_CACHE))
        ok("空响应不算「建好」，下次还要重试",
           srv._GIFT_CACHE_BUILT is False, srv._GIFT_CACHE_BUILT)

        print("[2b] **半截响应**：有价格但没 img_basic —— 图标也不许被清空")
        # 这是 `if cache_id or cache_name:` 那层保护真正对应的场景：
        # B站 有时只给名字/价格、不给图床地址。此时 prices 非空 → 上面那条
        # 「全空」保护不会触发，但 cache_id/cache_name 是空的。若无条件覆盖，
        # 用户会看到「金额对、图标全没」。反向验证 L2 就是这一条没有牙齿。
        srv._GIFT_CACHE_BUILT = False
        srv._GIFT_CACHE_RETRY_AT = 0
        ok("前置：图标还在", len(srv._GIFT_ICON_CACHE) == 2, len(srv._GIFT_ICON_CACHE))

        class _LiveNoIcon:
            async def get_gift_config(self):        # noqa: ANN201
                return {"list": [
                    {"id": 3, "name": "小心心", "price": 0, "coin_type": "silver"},
                    {"id": 4, "name": "小花花", "price": 100, "coin_type": "gold"},
                ]}

        srv.live = _LiveNoIcon()
        asyncio.run(srv._build_gift_cache())
        ok("没图标但有价格的响应没有清空已有图标",
           len(srv._GIFT_ICON_CACHE) == 2, len(srv._GIFT_ICON_CACHE))
        ok("价格表被更新成新响应的 2 条（这是有效数据）",
           len(srv._GIFT_PRICE_CACHE) == 2, sorted(srv._GIFT_PRICE_CACHE))
        ok("这种响应算「建好了」（价格可用，不该每 5 分钟重试一次）",
           srv._GIFT_CACHE_BUILT is True, srv._GIFT_CACHE_BUILT)

        print("[3] 完全没有 list 键（`{'code': -352}`）：同上")
        srv._GIFT_CACHE_BUILT = False
        srv._GIFT_CACHE_RETRY_AT = 0
        ok("前置：图标仍是 2 个", len(srv._GIFT_ICON_CACHE) == 2)

        class _LiveC352:
            async def get_gift_config(self):        # noqa: ANN201
                return {"code": -352, "message": "风控校验失败"}

        srv.live = _LiveC352()
        asyncio.run(srv._build_gift_cache())
        ok("风控响应没有清空图标", len(srv._GIFT_ICON_CACHE) == 2, len(srv._GIFT_ICON_CACHE))
        ok("风控响应不算建好", srv._GIFT_CACHE_BUILT is False)

        print("[4] 冷启动 + 空响应：不能把 built 置 True（否则永不重试）")
        srv._GIFT_CACHE_BUILT = False
        srv._GIFT_CACHE_RETRY_AT = 0
        srv._GIFT_ICON_CACHE = {}
        srv._GIFT_NAME_CACHE = {}
        srv.live = _LiveEmpty()
        asyncio.run(srv._build_gift_cache())
        ok("冷启动空响应后 built 仍为 False", srv._GIFT_CACHE_BUILT is False,
           srv._GIFT_CACHE_BUILT)
        ok("并且设了重试时间", srv._GIFT_CACHE_RETRY_AT > 0, srv._GIFT_CACHE_RETRY_AT)

        print("[5] 网络异常：同样要设重试且不动缓存")
        srv._GIFT_CACHE_RETRY_AT = 0

        class _LiveBoom:
            async def get_gift_config(self):        # noqa: ANN201
                raise RuntimeError("connection reset")

        srv.live = _LiveBoom()
        asyncio.run(srv._build_gift_cache())
        ok("异常后 built 仍为 False", srv._GIFT_CACHE_BUILT is False)
        ok("异常后设了重试", srv._GIFT_CACHE_RETRY_AT > 0)
    finally:
        srv._save_gift_prices_to_disk = orig_save
        srv._GIFT_CACHE_BUILT = False
        srv._GIFT_CACHE_RETRY_AT = 0
        shutil.rmtree(tmp, ignore_errors=True)

    print("[6] 重试必须**真的会发生**（否则 _GIFT_CACHE_RETRY_AT 是死代码）")
    import ast
    src = (ROOT / "app" / "web" / "server.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    names = {n.name for n in ast.walk(tree)
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    ok("有 _gift_cache_loop", "_gift_cache_loop" in names)
    ok("startup 用的是重试循环而不是一次性任务",
       "asyncio.create_task(_gift_cache_loop())" in src)
    # **不能直接搜源码子串** —— 上面那句说明文字里就有
    # `asyncio.create_task(_build_gift_cache())`，纯文本断言会被注释命中（假红）。
    # 用 AST 找真正的调用点。
    spawned: list[str] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "create_task"
                and node.args):
            continue
        arg = node.args[0]
        if isinstance(arg, ast.Call):
            spawned.append(ast.unparse(arg.func))
        elif isinstance(arg, ast.Name):
            spawned.append(arg.id)
    ok("startup 不再直接 create_task(_build_gift_cache)",
       "_build_gift_cache" not in spawned, sorted(set(spawned)))
    ok("startup create_task 的是 _gift_cache_loop",
       "_gift_cache_loop" in spawned, sorted(set(spawned)))

    # 端到端：假 live + 第一次失败、第二次成功，必须自己建起来
    srv._GIFT_CACHE_BUILT = False
    srv._GIFT_CACHE_RETRY_AT = 0
    srv._GIFT_ICON_CACHE = {}
    srv._GIFT_NAME_CACHE = {}
    srv._GIFT_PRICE_CACHE = {}
    srv._GIFT_CACHE_RETRY_SECONDS = 0.01       # 别让测试等 5 分钟
    calls = {"n": 0}

    class _LiveFlaky:
        async def get_gift_config(self):        # noqa: ANN201
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("第一次就失败（模拟启动时网络抖动）")
            return {"list": GOOD_LIST}

    srv.live = _LiveFlaky()

    async def _drive() -> None:
        # 用真实循环，但给它一个很短的复查间隔（已验证常量可注入）
        task = asyncio.create_task(srv._gift_cache_loop())
        for _ in range(60):
            await asyncio.sleep(0.05)
            if srv._GIFT_CACHE_BUILT:
                break
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(_drive())
    ok("第一次失败后自己重试并建好了缓存", srv._GIFT_CACHE_BUILT is True,
       f"built={srv._GIFT_CACHE_BUILT} calls={calls['n']}")
    ok("重试后图标是好的", len(srv._GIFT_ICON_CACHE) == 2, len(srv._GIFT_ICON_CACHE))

    print()
    if BAD:
        print(f"FAILED {len(BAD)} 项:")
        for b in BAD:
            print("  -", b)
        return 1
    print("GIFT CACHE DEGRADE OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
