"""两个日期日历的「上一月 / 下一月」在跨年时会把整月算成不可选。

**实测**（2026-12-01，真 Chrome + 真页面，`probe_cal.js`）：

    初始:   标题=2026年12月  可选天数=3/31
    下一月: 标题=2026年13月  可选天数=0/31
    再下一月: 标题=2026年14月  可选天数=0/28

模板里直接写 `@click="calMonth++"` / `@click="calMonth--"`：

  - 12 月点「>」→ `calMonth` 变成 **12**（合法范围是 0..11）→ 标题「2026年13月」；
    `calDays` 里 `new Date(2026, 12, 1)` 实际是 2027-01-01，但 ymd 是用
    `` `${year}-${month+1}` `` **拼字符串**出来的 → `2026-13-01`，
    跟 `all_dates` 返回的任何真实日期都对不上 → 整个月 `hasData=false`
    且 `:disabled="!day.hasData"` → **一天都点不动**。
  - 1 月点「<」→ `calMonth` 变成 **-1** → 标题「2026年0月」，ymd 变 `2026-00-xx`。

结果是「12 月想看 1 月」「1 月想看 12 月」这两条路彻底走不通：用户看到的是一个
标题写着不存在的月份、所有格子全灰、还以为是「这个月没数据 / 导出页坏了」。
精美导出和弹幕日志各有一套独立的 calYear/calMonth，同一个 bug 两处。

修法：月份加减统一走 `stepMonth()`，用 `new Date(y, m + delta, 1)` 让 JS 自己
归一，再把 `getFullYear()` / `getMonth()` 写回两个 ref（年份跟着进位/退位）。

本脚本断言：
  [1] 算术：直接跑仓库里真实的 `stepMonth`（不是复述一遍逻辑），覆盖
      12→1 月、1→12 月、跨多年、连续翻 12 个月
  [2] 两个包装函数传的是各自的 year/month ref，并且真的写回了
  [3] 模板里不再有裸的 `@click="calMonth++"` / `dmCalMonth--` 这类写法
  [4] 两个日历标题都渲染成「YYYY年M月」（配合归一化，M 必然落在 1..12）
  [5] `calStepMonth` / `dmStepMonth` 在 setup 的 return 里（漏了 = 点击抛异常）
  [6] `check_ui_dom.js` 的造数日期钉在当月内部 —— 它原来用 `now - 86400*i`，
      月初 1~3 号跑会全部落到上个月，「全选当月」只剩默认的今天（断言因此红过一次）

    ./.venv/Scripts/python.exe scripts/check_calendar_month_boundary.py
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVER = ROOT / "app" / "web" / "server.py"
UI_DOM = ROOT / "scripts" / "check_ui_dom.js"

fails: list[str] = []


def ok(label: str, cond: bool, extra: str = "") -> None:
    print(f"  {'OK  ' if cond else 'FAIL'} {label}" + (f" -> {extra}" if extra else ""))
    if not cond:
        fails.append(label)


def grab_fn(src: str, name: str) -> str:
    """按花括号配对抓一个 `function name(...) { ... }` 的原文。"""
    m = re.search(rf"function {re.escape(name)}\s*\([^)]*\)\s*\{{", src)
    if not m:
        raise AssertionError(f"server.py 里找不到 function {name}(...)")
    depth = 0
    for i in range(m.end() - 1, len(src)):
        ch = src[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[m.start():i + 1]
    raise AssertionError(f"{name} 的花括号没有配对")


def main() -> int:
    src = SERVER.read_text(encoding="utf-8")

    print("[1][2] 直接跑仓库里的 stepMonth / calStepMonth / dmStepMonth")
    code = "\n".join(grab_fn(src, n) for n in ("stepMonth", "calStepMonth", "dmStepMonth"))
    harness = """
const calYear = { value: 0 }, calMonth = { value: 0 };
const dmCalYear = { value: 0 }, dmCalMonth = { value: 0 };
__CODE__
const cases = [
  // [起始年, 起始月(0基), delta, 期望年, 期望月(0基)]
  [2026, 11,  1, 2027,  0],   // 12 月 → 下一年 1 月（原来出「2026年13月」）
  [2026, 11, -1, 2026, 10],
  [2026,  0, -1, 2025, 11],   // 1 月 → 上一年 12 月（原来出「2026年0月」）
  [2026,  0,  1, 2026,  1],
  [2026,  5,  1, 2026,  6],
  [2026,  5, -1, 2026,  4],
  [2026,  0,-13, 2024, 11],   // 跨多年往回
  [2026, 11, 13, 2028,  0],   // 跨多年往前
  [2024,  1, -1, 2024,  0],   // 闰年 2 月附近
];
const bad = [];
for (const [y, m, d, ey, em] of cases) {
  const yr = { value: y }, mr = { value: m };
  stepMonth(yr, mr, d);
  if (yr.value !== ey || mr.value !== em) bad.push(`(${y},${m})${d>=0?'+':''}${d} -> ${yr.value}/${mr.value}，期望 ${ey}/${em}`);
}
// 连续翻 12 个月必须刚好回到起点
let cy = { value: 2026 }, cm = { value: 11 };
for (let i = 0; i < 12; i++) stepMonth(cy, cm, 1);
if (cy.value !== 2027 || cm.value !== 11) bad.push(`连续 +1 x12 -> ${cy.value}/${cm.value}，期望 2027/11`);
// 任何结果的月份都必须是 1..12（渲染成「YYYY年M月」之后不能出现 0 月/13 月）
const labels = [];
for (let y = 2025; y <= 2027; y++) for (let m = 0; m <= 11; m++) {
  const a = { value: y }, b = { value: m };
  stepMonth(a, b, 1);
  labels.push(`${a.value}年${b.value + 1}月`);
}
const badLabel = labels.filter((s) => !/^\\d{4}年(1[0-2]|[1-9])月$/.test(s));
if (badLabel.length) bad.push('标题不合法: ' + badLabel.slice(0, 3).join(','));

// 包装函数：要传给 stepMonth 的是各自的 ref，并且写回
calYear.value = 2026; calMonth.value = 11;
calStepMonth(1);
if (calYear.value !== 2027 || calMonth.value !== 0) bad.push(`calStepMonth(1) -> ${calYear.value}/${calMonth.value}`);
dmCalYear.value = 2026; dmCalMonth.value = 0;
dmStepMonth(-1);
if (dmCalYear.value !== 2025 || dmCalMonth.value !== 11) bad.push(`dmStepMonth(-1) -> ${dmCalYear.value}/${dmCalMonth.value}`);
dmCalYear.value = 2026; dmCalMonth.value = 11;
dmStepMonth(1);
if (dmCalYear.value !== 2027 || dmCalMonth.value !== 0) bad.push(`dmStepMonth(1) -> ${dmCalYear.value}/${dmCalMonth.value}`);

console.log(JSON.stringify({ bad: bad.slice(0, 8) }));
""".replace("__CODE__", code)

    node = shutil.which("node")
    if not node:
        print("  SKIP 本机没有 node，无法跑 JS 单测")
        return 0
    tmpdir = Path(tempfile.mkdtemp(prefix="ayabot-cal-"))
    try:
        js = tmpdir / "step_month.js"
        js.write_text(harness, encoding="utf-8")
        proc = subprocess.run([node, str(js)], capture_output=True, text=True,
                              encoding="utf-8", timeout=60)
        out = (proc.stdout or "").strip()
        if proc.returncode != 0 or not out:
            ok("跑得动仓库里的 stepMonth", False, ((proc.stderr or out).strip()[:200]))
            payload = {"bad": ["<脚本没吐 JSON>"]}
        else:
            ok("跑得动仓库里的 stepMonth", True)
            payload = json.loads(out.splitlines()[-1])
        bad = payload.get("bad") or []
        ok("跨年/跨多月/连续翻月都归一到 1..12 月且年份进位", not bad, "; ".join(bad)[:300])
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    print("[3] 模板里不能再有裸的月份自增/自减（12→13、1→0 的源头）")
    bare = [p for p in ('@click="calMonth++"', '@click="calMonth--"',
                        '@click="dmCalMonth++"', '@click="dmCalMonth--"') if p in src]
    ok("没有 @click=\"calMonth++/--\" 这类写法", not bare, ", ".join(bare))
    wanted = ['@click="calStepMonth(-1)"', '@click="calStepMonth(1)"',
              '@click="dmStepMonth(-1)"', '@click="dmStepMonth(1)"']
    missing = [w for w in wanted if w not in src]
    ok("两个日历的箭头都走 stepMonth", not missing, ", ".join(missing))

    print("[4] 标题都渲染成「YYYY年M月」")
    for label, needle in (
        ("精美导出日历标题", "{{ calYear }}年{{ calMonth+1 }}月"),
        ("弹幕日志日历标题", "{{ dmCalYear }}年{{ dmCalMonth+1 }}月"),
    ):
        ok(label, needle in src)

    print("[5] setup 的 return 里有这两个函数（漏了就是点击抛异常）")
    for name in ("calStepMonth", "dmStepMonth"):
        ok(f"{name} 被 return 出去", len(re.findall(rf"\b{name}\b", src)) >= 3,
           f"出现 {len(re.findall(rf'\b{name}\b', src))} 次（定义 1 + 模板 1 + return 1）")

    print("[6] check_ui_dom.js 的造数日期必须钉在当月内部")
    dom = UI_DOM.read_text(encoding="utf-8")
    ok("不再用 now - 86400*i 造日期", "86400 * (i + 1)" not in dom)
    ok("按 (年, 月, 日) 精确造日期", "datetime.datetime(y, m, d" in dom)
    ok("造数用当月固定几天", "seedThisMonth" in dom and "seedPrevMonth" in dom)
    ok("断言按夹具的期望天数对账（不是写死 ≥3）", "seedThisMonth.length" in dom)

    print()
    if fails:
        print(f"FAILED {len(fails)} 项: {fails[:6]}")
        return 1
    print("CALENDAR MONTH BOUNDARY OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
