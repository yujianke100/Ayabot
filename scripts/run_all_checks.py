"""一次跑完所有自检脚本，给出 PASS / SKIP / FAIL 汇总。

    ./.venv/Scripts/python.exe scripts/run_all_checks.py                # 全部
    ./.venv/Scripts/python.exe scripts/run_all_checks.py --fast         # 跳过 exe 相关（慢）
    ./.venv/Scripts/python.exe scripts/run_all_checks.py gift timezone  # 只跑名字匹配的
    ./.venv/Scripts/python.exe scripts/run_all_checks.py -v             # 打印每个脚本的尾部输出

为什么需要它：以前是手写一行 shell 循环跑 `scripts/check_*.py`，结果是
- 需要 exe 参数的脚本（check_bundled_exe / check_create_room_exe / check_exe_e2e）
  拿不到参数 → 直接报红，看起来像产品坏了，其实是调用方式不对；
- 这些脚本单跑要几十秒到几分钟，混在一个循环里超时后**整批**结果都丢了；
- 没有汇总，得自己数「到底几个通过」。
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT_DIR = ROOT / "scripts"

# 需要 exe 路径参数的脚本（第一个位置参数是 exe）
EXE_SCRIPTS = {"check_bundled_exe", "check_create_room_exe", "check_exe_e2e"}

#: 依赖**线上状态**而不是代码的检查：GitHub/Gitee/镜像 CDN 缓存、CI 产物。
#: 它们会随 CDN 缓存刷新而红绿跳动（实测同一份代码，隔 10 分钟一次红一次绿），
#: 和「代码有没有 bug」无关。单独统计、不并入代码门禁，
#: 否则真正的回归会被「某个加速站还缓存着旧包」这种噪音淹没。
RELEASE_STATE_CHECKS = {"check_update_mirror", "check_release_status"}


def _version_of(path: Path) -> tuple[int, ...]:
    """`Ayabot-v1.2.10.exe` → `(1, 2, 10)`。

    **字典序会挑错包**：`sorted()` 认为 `v1.2.10 < v1.2.7`（'1' < '7'），于是
    「取最新的构建产物」拿到 v1.2.9 —— 门禁拿旧包断言新符号，报「缺少
    _UNVERIFIED_START」这种看起来像「代码没打进去」的假红（v1.2.10 实测踩到，
    单独跑 check_bundled_exe 却是绿的，因为那条路用另一个选择逻辑）。
    """
    nums = re.findall(r"\d+", path.stem)
    return tuple(int(n) for n in nums) if nums else (0,)


def newest_exe() -> str:
    dist = ROOT / "dist"
    latest = dist / "Ayabot-latest.exe"
    if latest.exists():
        return str(latest)
    built = sorted(dist.glob("Ayabot-v*.exe"), key=_version_of)
    return str(built[-1]) if built else ""


def judge(rc: int, flaky: bool, out: str) -> str:
    """单次运行的判定：PASS / SKIP / FLAKY / FAIL。

    **以前这里没有 FAIL 分支**：`rc != 0` 且不是 flaky 时直接落到最后的
    `else` → "PASS"。于是汇总里的「0 FAIL」永远成立、`fails` 列表恒为空，
    任何真失败都被报成通过。实测 `check_danmaku_liveness` 单跑 exit=1，
    批量跑却显示 PASS —— 我的整套门禁一直在说谎。
    """
    if flaky:
        return "FLAKY"
    if rc != 0:
        return "FAIL"
    # 只认「整行以 SKIP： 开头」的显式跳过。以前只要输出里出现 "SKIP"
    # 两个字就算跳过，导致中间打印过「xx 豁免 SKIP」的脚本被误报成跳过。
    if re.search(r"^SKIP[：:]", out.strip(), re.M):
        return "SKIP"
    return "PASS"


def _real_state_paths() -> list[Path]:
    """真实部署里**绝对不能被自检碰到**的文件。

    自检脚本会 `init_app()` 起真 uvicorn、会造登录会话、会写 room_states。
    这些都必须落在临时目录。实测踩过两次：一次把用户真实机器人拉起来连了 B站几分钟，
    一次是 `_grant_session()` 会把账号写进 users.json —— 只要哪个脚本忘了隔离
    `_ROOMS_BASE_DIR`，用户的账号表就被塞进测试账号。
    """
    out = [ROOT / "config.yaml"]
    out += sorted((ROOT / "data").glob("*.json"))
    out += sorted((ROOT / "rooms").glob("*/config.yaml"))
    out += sorted((ROOT / "rooms").glob("*/data/bot.db"))
    return [p for p in out if p.exists()]


#: 有 Bot 在跑时它会自己改的文件（心跳/日志/pid/库的 WAL）。
#: 只有当门禁开始时就**已有** Bot 在跑时才忽略它们，否则照样算污染 ——
#: 「自检把真机器人拉起来」最直接的证据就是这些文件在动。
_VOLATILE_WHEN_BOT_RUNS = (
    "bot.log", "bot.pid", "data/bot_status.json", "data/auth_status.json",
    "data/bot_error.json", "data/bot.db-wal", "data/bot.db-shm",
)


def _running_bot_pids() -> set[int]:
    """当前正在跑的 `python -m app.main --room ...` 进程 PID。

    比「文件变了没有」更精确：能直接证明**某个脚本 spawn 了一个真实机器人**。
    文件指纹会被用户自己正在跑的 Bot 污染，进程集合不会。
    """
    import subprocess
    if os.name != "nt":
        return set()
    try:
        cp = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "(Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
             "Where-Object {$_.CommandLine -like '*app.main*'}).ProcessId"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60)
        return {int(x) for x in (cp.stdout or "").split() if x.strip().isdigit()}
    except Exception:  # noqa: BLE001
        return set()


#: 这个端口段被 Hermes 自己的 agent bridge（hermes_bridge.py）动态占用 ——
#: 实测它拿过 18842 / 18919。自检脚本落在这一段里时，如果 bridge 先占了同一个号，
#: uvicorn 会静默 bind 失败，脚本却继续拿请求去问**那个陌生进程**
#: （实测返回 `{"ok":false,...}` 加 `BadStatusLine`，看起来像产品崩了）。
_HERMES_BRIDGE_BAND = (18842, 19100)


def _listening_ports() -> set[int]:
    """当前处于 LISTENING 的本地 TCP 端口集合（Windows: netstat -ano）。"""
    ports: set[int] = set()
    try:
        out = subprocess.run(["netstat", "-ano"], capture_output=True)
        text = out.stdout.decode("gbk", errors="replace")
    except Exception:  # noqa: BLE001
        return ports
    for line in text.splitlines():
        if "LISTENING" not in line:
            continue
        parts = line.split()
        if len(parts) < 4 or parts[0].upper() not in ("TCP", "TCPV6"):
            continue
        try:
            ports.add(int(parts[1].rsplit(":", 1)[1]))
        except (ValueError, IndexError):
            continue
    return ports


def _script_port(path: Path) -> int | None:
    """从脚本源码里抠出它要 bind 的端口（只认 `PORT = <数字>` 这种直接写法）。"""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        st = line.strip()
        if st.startswith("PORT = ") and st[7:].strip().isdigit():
            return int(st[7:].strip())
    return None


def _snapshot_real_state() -> dict[str, str]:
    """记录真实部署文件的指纹：小文件用 sha256，大库用 (size, mtime_ns)。"""
    import hashlib
    snap: dict[str, str] = {}
    for p in _real_state_paths():
        try:
            st = p.stat()
            if st.st_size <= 2_000_000:
                snap[str(p)] = hashlib.sha256(p.read_bytes()).hexdigest()
            else:
                snap[str(p)] = f"{st.st_size}:{st.st_mtime_ns}"
        except OSError as exc:                      # 正在被写 / 权限问题
            snap[str(p)] = f"ERR:{exc}"
    return snap


def _kill_pid(pid: int) -> None:
    """收掉一个被自检意外拉起来的 Bot 进程树（Windows）。"""
    import subprocess
    try:
        subprocess.run(["powershell", "-NoProfile", "-Command",
                        f"Stop-Process -Id {pid} -Force -ErrorAction SilentlyContinue"],
                       capture_output=True, timeout=30)
    except Exception:  # noqa: BLE001
        pass


def main() -> int:
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("filters", nargs="*", help="只跑名字包含这些关键词的脚本")
    ap.add_argument("--fast", action="store_true", help="跳过需要 exe 的慢检查")
    ap.add_argument("-v", "--verbose", action="store_true", help="也打印通过脚本的输出尾部")
    ap.add_argument("--timeout", type=int, default=900, help="单个脚本超时秒数（默认 900）")
    args = ap.parse_args()

    scripts = sorted(p for p in SCRIPT_DIR.glob("check_*.py") if p.resolve() != Path(__file__).resolve())
    if args.filters:
        scripts = [p for p in scripts if any(f in p.stem for f in args.filters)]
    exe = "" if args.fast else newest_exe()
    if args.fast:
        scripts = [p for p in scripts if p.stem not in EXE_SCRIPTS]
    if not scripts:
        print("没有匹配的脚本")
        return 1

    results: list[tuple[str, str, float, str]] = []
    flaky_reason: dict[str, str] = {}
    real_before = _snapshot_real_state()
    bots_at_start = _running_bot_pids()
    print(f"真实部署指纹：{len(real_before)} 个文件")
    if bots_at_start:
        print(f"  ⚠️ 检测到已有机器人在运行（pid={sorted(bots_at_start)}）—— "
              f"心跳/日志类文件的变动不算污染；若这不是你自己开的，请先关掉它再跑门禁")
    print(f"共 {len(scripts)} 个检查脚本" + (f"，exe={Path(exe).name}" if exe else ""))
    print("-" * 64)
    for p in scripts:
        cmd = [sys.executable, str(p)]
        if p.stem in EXE_SCRIPTS and exe:
            cmd.append(exe)
        started = time.time()

        def _run_once() -> tuple[int, str]:
            # **总闸**：所有自检子进程一律禁止「按真实状态管理房间」。
            # 有脚本会 `init_app()` 真实部署目录再起 uvicorn，那时
            # `@app.on_event("startup")` 会拉起 `_auto_start_rooms` / 守护巡检，
            # 实测把用户的真实机器人（真实凭证、真连 B站）起来跑了几分钟。
            # 靠「每个脚本记得隔离 base_dir」不可靠 —— 21 个脚本，漏一个就复发。
            env = dict(os.environ)
            env["AYABOT_NO_AUTOSTART"] = "1"
            # **第二道总闸**：不许对仓库里的真实 rooms/ 起 Bot（子进程或同进程都拦）。
            # NO_AUTOSTART 只挡自动启动；只要哪个脚本没隔离 rooms 根，任何一条
            # `/api/rooms/<真实房号>/start` 都会真的 spawn `python -m app.main`，
            # 用用户的真实 B站 凭证连真实直播间。实测在用户机器上攒出过 6 个孤儿进程。
            env["AYABOT_TEST_GUARD"] = "1"
            try:
                cp = subprocess.run(cmd, capture_output=True, text=True,
                                    encoding="utf-8", errors="replace",
                                    timeout=args.timeout, env=env)
                return cp.returncode, (cp.stdout or "") + (cp.stderr or "")
            except subprocess.TimeoutExpired:
                return 124, f"超时（>{args.timeout}s）"

        # ⓪ 端口预检：端口已经被别的程序占着时，uvicorn 会静默 bind 失败，
        #    脚本随后把所有断言打在那个陌生人身上 —— 结果是「莫名其妙的 FAIL」，
        #    更糟的是「假 PASS」。先显式判掉，别让它污染这一轮。
        _port = _script_port(p)
        if _port is not None and _port in _listening_ports():
            results.append((p.stem, "FAIL", 0.0,
                            f"端口 {_port} 已被其它程序占用（残留进程或 "
                            f"Hermes bridge 的 {_HERMES_BRIDGE_BAND[0]}+ 段）——"
                            f"uvicorn 起不来，脚本会去问那个陌生进程"))
            print(f"  FAIL  {p.stem:34s} 端口 {_port} 被占用")
            continue

        before_one = _snapshot_real_state()
        pids_before_one = _running_bot_pids()
        rc, out = _run_once()
        pids_after_one = _running_bot_pids()

        # **逐脚本**对账：只在整轮末尾查的话，只能告诉你「这 116 个里面有一个动了
        # 用户的真实文件」，查起来要一个个二分。这里直接在跑完每个脚本的瞬间比一次，
        # 报错行里带脚本名。
        problems: list[str] = []

        # ① 脚本有没有 spawn 出真实机器人（最严重：会用用户的真实 B站 凭证连直播间）
        spawned = sorted(pids_after_one - pids_before_one)
        if spawned:
            problems.append(f"spawn 了真实机器人进程 pid={spawned}")
            for pid in spawned:                      # 立刻收掉，别留着连 B站
                _kill_pid(pid)

        # ② 有没有改到用户的真实文件
        after_one = _snapshot_real_state()
        touched = [k for k in before_one if before_one.get(k) != after_one.get(k)]
        touched += [k for k in after_one if k not in before_one]
        if bots_at_start:
            # 门禁开始时用户自己就有 Bot 在跑：心跳/日志本来就在动，不算污染。
            touched = [k for k in touched
                       if not any(k.endswith(v) for v in _VOLATILE_WHEN_BOT_RUNS)]
        if touched:
            rel = ", ".join(sorted(Path(k).relative_to(ROOT).as_posix() for k in touched)[:6])
            problems.append(f"改动了真实部署文件 {rel}")

        if problems:
            out = (f"{out}\n\n** 这个脚本越界了：" + "；".join(problems) +
                   "\n** 自检必须只动临时目录（检查 srv._ROOMS_BASE_DIR 和 "
                   "pm.set_rooms_base_dir 是否都在 mkdtemp 里）")
            rc = 1
        # 失败**重试一次**：这些检查大多会起一个真实的 uvicorn，批量跑时偶发
        # 「连接被重置 / 端口还没释放」而单跑必过（实测 check_room_acl 就是这样）。
        # 真实回归是确定性的，重试仍会失败；靠这条把噪声和回归分开，
        # 重试才过的单独标 FLAKY 而不是 PASS，不掩盖问题。
        flaky = False
        first_fail_out = ""
        if rc != 0:
            first_fail_out = out
            rc2, out2 = _run_once()
            if rc2 == 0:
                flaky = True
                rc, out = 0, out2
        elapsed = time.time() - started
        verdict = judge(rc, flaky, out)
        results.append((p.stem, verdict, elapsed, out))
        if flaky:
            # 把**第一次**失败的原因留下来。以前只记「重试才通过」，
            # 于是这条信息等于没有 —— 真回归和端口抖动的唯一区别就在这里。
            flaky_reason[p.stem] = "\n".join(
                ln for ln in first_fail_out.splitlines()
                if ln.strip().startswith(("FAIL", "Traceback", "Error", "错误"))
                or "error" in ln.lower())[:1200] or first_fail_out.strip()[-600:]
        print(f"  {verdict:4s}  {p.stem:32s} {elapsed:6.1f}s")

    # ── 真实部署污染哨兵 ──────────────────────────────────────────────
    # 全部脚本跑完后对账。自检可以在临时目录里为所欲为，但真实 config.yaml、
    # data/*.json（users / room_states / desired_states）、每个房间的 config.yaml
    # 和 bot.db 必须一个字节都没变。变了就是「自检把用户的机器人动了」。
    real_after = _snapshot_real_state()
    polluted = [k for k in real_before if real_before.get(k) != real_after.get(k)]
    polluted += [k for k in real_after if k not in real_before]
    if polluted:
        results.append(("真实部署被自检改动", "FAIL", 0.0,
                        "以下文件在门禁运行期间被改动（自检必须只动临时目录）：\n"
                        + "\n".join(f"  - {Path(k).relative_to(ROOT)}" for k in polluted[:20])))

    fails = [r for r in results if r[1] == "FAIL"]
    skips = [r for r in results if r[1] == "SKIP"]
    flakies = [r for r in results if r[1] == "FLAKY"]
    release_fails = [r for r in fails if r[0] in RELEASE_STATE_CHECKS]
    code_fails = [r for r in fails if r[0] not in RELEASE_STATE_CHECKS]
    print("-" * 64)
    print(f"PASS {len(results) - len(fails) - len(skips) - len(flakies)} / SKIP {len(skips)}"
          f" / FLAKY {len(flakies)} / FAIL {len(fails)}"
          + (f"（其中发版状态 {len(release_fails)}）" if release_fails else ""))
    if release_fails:
        print("  发版状态未通过（不影响代码门禁）：" + ", ".join(r[0] for r in release_fails))
    if flakies:
        print("  重试才通过（首次失败原因见下）："
              + ", ".join(r[0] for r in flakies))
        for name, _v, _e, _o in flakies:
            reason = flaky_reason.get(name, "")
            if reason:
                print(f"\n  --- {name} 首次失败 ---")
                for ln in reason.strip().splitlines()[:8]:
                    print(f"      {ln.strip()[:150]}")
    if skips:
        print("  跳过：" + ", ".join(r[0] for r in skips))
    for name, _, elapsed, out in code_fails:
        print(f"\n=== FAIL {name} ({elapsed:.1f}s) ===")
        tail = out.strip().splitlines()[-25:]
        print("\n".join(tail))
    if args.verbose:
        for name, verdict, elapsed, out in results:
            if verdict == "FAIL":
                continue
            print(f"\n=== {verdict} {name} ({elapsed:.1f}s) ===")
            print("\n".join(out.strip().splitlines()[-8:]))
    if release_fails:
        print("\n（发版状态类检查失败不算代码回归：CDN 缓存刷新后就会变绿；"
              "要让它们通过需要把当前版本重新上传到国内镜像）")
    return 0 if not code_fails else 1


if __name__ == "__main__":
    sys.exit(main())
