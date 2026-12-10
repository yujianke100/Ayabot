"""托盘看门狗：判「WebUI 健康」不能用 `server.started`。

用户反馈原话：「win上有的时候会出现机器人意外关闭（说是点击直播间机器人
重启就会恢复）」。

exe（冻结）模式下**所有房间机器人都是 WebUI 进程里的 Task**。托盘那个
`_webui_watchdog()` 号称「uvicorn 线程意外死亡时自动重启」，判据却是：

    if server.started and not server.should_exit:   # 认为健康
        continue

这两个字段都**不会因为线程死掉而改变**：

  - `server.started` 在 startup 完成时置 True，之后永远不再变；
  - `server.should_exit` 只在有人主动请它退出时才是 True。

uvicorn 线程里抛任何异常（startup 里的 handler 炸了、配置写坏、依赖缺失）
都会让线程直接结束，而判据仍然是 True/False → 看门狗每一轮都判「健康」，
**永远不重启**。托盘图标还在、菜单还能点，但所有房间机器人都没了。

正确判据是**线程是否还活着**。

用法: ./.venv/Scripts/python.exe scripts/check_tray_watchdog.py
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

FAILS: list[str] = []
N = {"ok": 0}


def ok(name: str, cond: bool, extra=None) -> None:
    if cond:
        N["ok"] += 1
        print(f"  OK   {name}")
    else:
        FAILS.append(name)
        print(f"  FAIL {name}" + ("" if extra is None else f" -> {extra!r}"))


def main() -> int:
    src = (ROOT / "scripts" / "tray_win.py").read_text(encoding="utf-8")
    tree = ast.parse(src)

    # 判定函数必须是**纯函数**才测得动（这里就是为了把它从 sleep 循环里摘出来）
    fn = next((n for n in tree.body
               if isinstance(n, ast.FunctionDef) and n.name == "_webui_needs_restart"), None)
    ok("存在纯函数 _webui_needs_restart", fn is not None)
    if fn is None:
        print("\nFAILED: 没有可测的判定函数")
        return 1

    # 直接取出来跑（模块本身要在 import 时碰 Windows 托盘库，不能整体 import）
    ns: dict = {}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "<fn>", "exec"), ns)
    decide = ns["_webui_needs_restart"]

    print("[1] 线程死了就必须重启（这是原来的 bug）")
    # 复刻崩溃现场：启动成功过、线程已退出，而 started/should_exit 仍是 True/False
    ok("线程已退出 + started=True + should_exit=False → 要重启",
       decide(thread_alive=False, ever_started=True,
              intentional_stop=False, should_exit=False) is True)

    print("[2] 健康状态不许误重启")
    ok("线程活着且没被请停 → 不重启",
       decide(thread_alive=True, ever_started=True,
              intentional_stop=False, should_exit=False) is False)

    print("[3] 三类「不该自动重启」")
    ok("用户主动停止 → 不重启",
       decide(thread_alive=False, ever_started=True,
              intentional_stop=True, should_exit=False) is False)
    ok("从没启动成功（端口被占）→ 不重启（只弹窗）",
       decide(thread_alive=False, ever_started=False,
              intentional_stop=False, should_exit=False) is False)
    ok("线程活着但已被请求退出 → 交给它自己收尾，不抢着重启",
       decide(thread_alive=True, ever_started=True,
              intentional_stop=False, should_exit=True) is True)

    print("[4] 看门狗真的用上了这个判定（不能只是定义在那里）")
    wd = next((n for n in tree.body
               if isinstance(n, ast.FunctionDef) and n.name == "_webui_watchdog"), None)
    ok("存在 _webui_watchdog", wd is not None)
    if wd is not None:
        body = "\n".join(src.splitlines()[wd.lineno - 1: wd.end_lineno])
        ok("调用 _webui_needs_restart", "_webui_needs_restart(" in body)
        ok("传了 thread_alive=_thread.is_alive()",
           re.search(r"thread_alive=bool\(thread is not None and thread\.is_alive\(\)\)", body)
           is not None)

    print("[5] 旧的坏判据不许回来")
    ok("没有 `server.started and not server.should_exit` 当健康判据",
       "started\", False) and not getattr(server, \"should_exit\"" not in src
       and 'started", False) and not server.should_exit' not in src)

    print("[6] 重启次数上限仍在（不能修好一个 bug 造出无限重启）")
    wd_src = "\n".join(src.splitlines()[wd.lineno - 1: wd.end_lineno]) if wd else ""
    ok("10 分钟窗口内最多 3 次", ">= 3" in wd_src and "600" in wd_src)
    ok("放弃时会写日志/弹窗告知用户",
       "_show_message" in wd_src and "暂停自动重启" in wd_src)
    # 以前这里写的是「已停止自动重启」，而代码其实只是把 600 秒窗口内的重启
    # 压住 —— 窗口一过就自己接着重启。用户读到「已停止」只会去重装软件。
    ok("告知文案不许说「已停止自动重启」（代码并没有永久放弃）",
       "已停止自动重启" not in wd_src and "已放弃自动重启" not in wd_src,
       "文案与行为不一致会让用户误以为要重装")
    ok("文案说明了「过一会儿会再试」", "自动再试" in wd_src or "再试一次" in wd_src)
    ok("文案说明了「这段时间没有监管」这个真实后果", "没有在监管" in wd_src)
    # 提醒只发一次的标记必须在重启成功后清掉，否则第二次风暴用户完全收不到消息。
    ok("重启成功后清掉 gave_up（下次风暴还能提醒）",
       "gave_up = False" in wd_src.split("if not _restart_webui():")[-1])

    print()
    if FAILS:
        print(f"FAILED: {len(FAILS)}")
        for f in FAILS:
            print(" -", f)
        return 1
    print(f"TRAY WATCHDOG OK ({N['ok']} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
