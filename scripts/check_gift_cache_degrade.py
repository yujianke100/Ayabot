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
import json
import os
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
    # **必须在 import 之前设总闸**：`_save_gift_prices_to_disk` 只在
    # `AYABOT_TEST_GUARD=1` 且目标是仓库根时拒绝写盘。本脚本第一版忘了设，
    # 于是「风控空响应 → 保存价格表」那条用例把用户的
    # `data/gift_prices.json`（831 条）覆盖成了探针用的 2 条 —— 真实数据被我搞坏了
    # （后来从 B站 完整目录重建回来，844 条）。这类脚本**永远**要带这个闸。
    os.environ["AYABOT_TEST_GUARD"] = "1"
    tmp = Path(tempfile.mkdtemp(prefix="giftcache_"))
    import app.web.server as srv

    # 让价格表落盘走临时目录，别碰用户真实的 data/gift_prices.json
    prices_file = tmp / "gift_prices.json"
    # **必须连读路径一起换掉**：只桩 `_save_gift_prices_to_disk` 时，
    # `_build_gift_cache` 里的 `_load_gift_prices_from_disk()` 还是会读用户真实的
    # `data/gift_prices.json`（恢复后 844 条），于是「价格表 2 条」这类断言全错。
    # 把 `_gift_price_file()` 指到临时目录之后，读和写都落在临时目录里。
    orig_save = srv._save_gift_prices_to_disk
    orig_price_file = srv._gift_price_file
    srv._gift_price_file = lambda: prices_file        # type: ignore[assignment]

    def _save(prices):        # noqa: ANN001
        # **形状必须和真实实现一致**（`{"updated_at":..., "prices":{...}}`）。
        # 第一版写成扁平 map，于是「落盘的那份是合并后的」这条断言读不到
        # "prices" 键直接 KeyError —— 桩和真实现的形状不一样，测的就不是真东西。
        prices_file.write_text(json.dumps(
            {"updated_at": 0, "prices": {k: list(v) for k, v in prices.items()}},
            ensure_ascii=False), encoding="utf-8")
    srv._save_gift_prices_to_disk = _save
    try:
        print("[1] 正常响应：图标与价格都建起来")
        srv._GIFT_CACHE_BUILT = False
        srv._GIFT_CACHE_RETRY_AT = 0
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
        # 合并语义：旧的两条 + 新响应的两条 = 4 条。
        # 原来断言 == 2 是按「替换」写的，改成合并后它必然错。
        ok("价格表是合并的（旧 2 + 新 2 = 4 条）",
           len(srv._GIFT_PRICE_CACHE) == 4, sorted(srv._GIFT_PRICE_CACHE))
        ok("新响应的两条真的进来了",
           {"小心心", "小花花"} <= set(srv._GIFT_PRICE_CACHE),
           sorted(srv._GIFT_PRICE_CACHE))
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

        print("[4b] 价格表必须是**合并**：接口这次没返回的老礼物不许丢")
        # 这是被我自己的脚本暴露出来的真 bug：旧代码 `_GIFT_PRICE_CACHE = prices`
        # 再整份存盘，接口这次没给的老礼物（下架/改名/按分区过滤只给一部分）
        # 会从价格表里永久消失。而价格表是录播 XML 导入算金额的**唯一依据** ——
        # 对应礼物导入时金额算成 0，用户看到「导入了 N 条但金额是 0」。
        srv._GIFT_CACHE_BUILT = False
        srv._GIFT_CACHE_RETRY_AT = 0
        srv._GIFT_PRICE_CACHE = {"辣条": (100, "silver"), "老礼物": (5200, "gold")}
        ok("前置：有 2 个价格（含一个「接口不会再返回」的老礼物）",
           len(srv._GIFT_PRICE_CACHE) == 2, sorted(srv._GIFT_PRICE_CACHE))

        class _LivePartial:
            async def get_gift_config(self):        # noqa: ANN201
                # 只返回 catalog 里现存的礼物，老礼物不在里面
                return {"list": GOOD_LIST}

        srv.live = _LivePartial()
        asyncio.run(srv._build_gift_cache())
        ok("老礼物还在（合并而不是替换）",
           "老礼物" in srv._GIFT_PRICE_CACHE, sorted(srv._GIFT_PRICE_CACHE))
        ok("新返回的礼物也进来了",
           "辣条" in srv._GIFT_PRICE_CACHE and "情书" in srv._GIFT_PRICE_CACHE,
           sorted(srv._GIFT_PRICE_CACHE))
        ok("价格没被清成空", len(srv._GIFT_PRICE_CACHE) >= 3,
           len(srv._GIFT_PRICE_CACHE))
        # 落盘的那份也必须是合并后的（否则重启一次又丢）
        saved = json.loads(prices_file.read_text(encoding="utf-8"))["prices"]
        ok("落盘的价格表也是合并后的（重启不会丢）",
           "老礼物" in saved, sorted(saved))

        # 新值优先：B站 调价要能生效
        srv._GIFT_CACHE_BUILT = False
        srv._GIFT_CACHE_RETRY_AT = 0
        srv._GIFT_PRICE_CACHE = {"辣条": (999, "silver")}

        class _LiveNewPrice:
            async def get_gift_config(self):        # noqa: ANN201
                return {"list": GOOD_LIST}

        srv.live = _LiveNewPrice()
        asyncio.run(srv._build_gift_cache())
        ok("接口返回的新价格覆盖旧值", srv._GIFT_PRICE_CACHE["辣条"][0] == 100,
           srv._GIFT_PRICE_CACHE["辣条"])

        print("[5] 网络异常：同样要设重试且不动缓存")
        # **`_GIFT_CACHE_BUILT` 必须一起复位**：上一段（[4b]）成功建过缓存并把它
        # 置 True，这里只清重试时间的话 `_build_gift_cache` 进来第一句就 return，
        # 后面两条断言测的是「什么都没发生」而不是「异常被兜住了」——假绿。
        srv._GIFT_CACHE_BUILT = False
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
        srv._gift_price_file = orig_price_file        # type: ignore[assignment]
        srv._GIFT_CACHE_BUILT = False
        srv._GIFT_CACHE_RETRY_AT = 0
        shutil.rmtree(tmp, ignore_errors=True)

    print("[5b] 自检闸：连环境变量都不设也必须拒绝写真实数据目录")
    # 这条守的是**真实事故**：本脚本第一版只在环境变量存在时才有闸，
    # 而直接 `python scripts/check_xxx.py` 根本没设它 —— 用户的
    # `data/gift_prices.json`（831 条）被覆盖成 2 条。
    from app.testguard import is_repo_data_path
    from app.testguard import refuse_real_write as _refuse

    # **必须在子进程里、把环境变量清掉再验**。
    # 本脚本开头自己设了 `AYABOT_TEST_GUARD=1`，在同一个进程里断言
    # 「看脚本名前缀就能识别」永远为真 —— 把前缀判据删掉也照样绿（L6 假绿）。
    import subprocess as _sp
    _env = {k: v for k, v in os.environ.items() if k != "AYABOT_TEST_GUARD"}
    _probe_code = (
        "import sys; sys.path.insert(0, r'%s');"
        "from app.testguard import is_self_test_process as f;"
        "print('YES' if f() else 'NO')" % ROOT
    )
    # ① 名字像自检脚本 → 认
    _fake = Path(tempfile.mkdtemp(prefix="tg_")) / "check_fake_probe.py"
    _fake.write_text(_probe_code, encoding="utf-8")
    out1 = _sp.run([sys.executable, str(_fake)], capture_output=True, text=True,
                   encoding="utf-8", errors="replace", env=_env).stdout.strip()
    ok("不设环境变量时，check_*.py 仍被识别为自检进程", out1.endswith("YES"), out1)
    # ② 名字不像（模拟真实启动入口）→ 不认，绝不误拦线上写盘
    _real = _fake.with_name("run_app_now.py")
    _real.write_text(_probe_code, encoding="utf-8")
    out2 = _sp.run([sys.executable, str(_real)], capture_output=True, text=True,
                   encoding="utf-8", errors="replace", env=_env).stdout.strip()
    ok("不设环境变量时，普通入口不被当成自检（不许误拦线上写盘）",
       out2.endswith("NO"), out2)
    shutil.rmtree(_fake.parent, ignore_errors=True)
    ok("仓库 data/ 下的路径被判定为真实数据",
       is_repo_data_path(ROOT / "data" / "gift_prices.json") is True)
    ok("临时目录下的同名文件不算真实数据",
       is_repo_data_path(prices_file) is False, prices_file)
    ok("对真实路径的写入会被拒绝",
       _refuse(ROOT / "data" / "gift_prices.json") is True)
    ok("对临时路径的写入不会被拒绝",
       _refuse(prices_file) is False)
    # 反方向：真实的启动入口不能被误拦
    ok("闸的判据里没有把 app.main / exe 当自检",
       "_SELF_TEST_PREFIXES" in (ROOT / "app" / "testguard.py").read_text(encoding="utf-8")
       and "app.main" not in (ROOT / "app" / "testguard.py").read_text(encoding="utf-8"))

    print("[6] 重试必须**真的会发生**（否则 _GIFT_CACHE_RETRY_AT 是死代码）")
    # 这一段在 finally 之后 —— 上面的临时目录**已经被 rmtree 删掉**了。
    # 直接把 `_gift_price_file` 指回去会让 `_save` 每次写都 FileNotFoundError，
    # 于是重试循环永远建不成（实测刷了 231 次、断言红）。
    # 所以这里新建一个活着的临时目录。
    prices_file = Path(tempfile.mkdtemp(prefix="giftcache6_")) / "gift_prices.json"
    srv._gift_price_file = lambda: prices_file        # type: ignore[assignment]
    srv._save_gift_prices_to_disk = _save             # type: ignore[assignment]
    srv._GIFT_PRICE_CACHE = {}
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

    shutil.rmtree(prices_file.parent, ignore_errors=True)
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
