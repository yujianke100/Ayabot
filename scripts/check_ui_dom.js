#!/usr/bin/env node
/**
 * 真浏览器 UI 回归（零依赖：Node 原生 WebSocket 直接说 CDP）。
 *
 * 为什么要有它：这一堆 UI 故障都不会让任何后端自检变红，是用户先看到的：
 *   - vendor 里的 Vue 没加载 → 整页 `v-cloak` 白屏（v1.2.6 之前所有用户中招）
 *   - 凭证失效 → 需要"引导重新扫码"，而不是把后端异常直接糊在屏幕上
 *   - 崩溃提示里的"下次自动重试"文案格式一旦变，截图看着没问题但用户看不懂
 *   - 日志面板是 `v-html`，日志里出现 `<img onerror>` 就会在本机执行
 *   - 换房间是纯前端状态，后端接口全绿也照样能坏
 *
 * 以前这些断言散落在临时目录的 puppeteer 脚本里，被临时目录的 24h 清理删掉了 ——
 * 也就是最有价值的回归测试从来没进过仓库。这里用 Node 自带的 WebSocket 说 CDP，
 * 不依赖 puppeteer / 不下载 Chromium，只借本机已装的 Chrome。
 *
 *   node scripts/check_ui_dom.js [--keep]
 *
 * 由 scripts/check_ui_dom.py 包一层，好让 run_all_checks.py 认得。
 */
'use strict';

const { spawn, execFile } = require('child_process');
const fs = require('fs');
const os = require('os');
const path = require('path');

const ROOT = path.resolve(__dirname, '..');
const APP_PORT = Number(process.env.AYABOT_UI_PORT || 18091);
const CDP_PORT = Number(process.env.AYABOT_CDP_PORT || 19222);
const ROOM = '1946287911';
const ROOM2 = '2000000002';
const USER = 'preview';
const PASS = 'preview123';
const KEEP = process.argv.includes('--keep');

// 临时目录放在 Hermes 的 scratch 下（系统 temp 会被别的工具乱清）
const SCRATCH = process.env.AYABOT_SCRATCH
  || path.join(process.env.LOCALAPPDATA || os.homedir(), 'hermes', 'cache', 'scratch');
const PREVIEW_ROOT = path.join(SCRATCH, 'preview_root');
const DATA_DIR = path.join(PREVIEW_ROOT, 'rooms', ROOM, 'data');
const PROFILE = path.join(SCRATCH, `ui-cdp-${process.pid}`);

const CHROME_CANDIDATES = [
  process.env.CHROME_PATH,
  'C:/Program Files/Google/Chrome/Application/chrome.exe',
  'C:/Program Files (x86)/Google/Chrome/Application/chrome.exe',
  '/usr/bin/google-chrome',
  '/usr/bin/chromium',
  '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
].filter(Boolean);

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// ─────────────────────────── CDP 最小客户端 ───────────────────────────
class CDP {
  constructor(url) {
    this.ws = new WebSocket(url);
    this.seq = 0;
    this.pending = new Map();
    this.listeners = [];
    this.closed = false;
    this.ready = new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error('CDP 连接超时')), 10000);
      this.ws.addEventListener('open', () => { clearTimeout(timer); resolve(); });
      this.ws.addEventListener('error', () => { clearTimeout(timer); reject(new Error('CDP 连接失败')); });
    });
    this.ws.addEventListener('message', (ev) => this._onMessage(ev.data));
    this.ws.addEventListener('close', () => { this.closed = true; });
  }

  _onMessage(raw) {
    let msg;
    try { msg = JSON.parse(typeof raw === 'string' ? raw : Buffer.from(raw).toString('utf8')); }
    catch { return; }
    if (msg.id && this.pending.has(msg.id)) {
      const p = this.pending.get(msg.id);
      this.pending.delete(msg.id);
      clearTimeout(p.timer);
      if (msg.error) p.reject(new Error(msg.error.message || 'CDP 错误'));
      else p.resolve(msg.result);
      return;
    }
    if (msg.method) for (const fn of this.listeners) fn(msg);
  }

  on(fn) { this.listeners.push(fn); }

  send(method, params = {}, timeoutMs = 30000) {
    return new Promise((resolve, reject) => {
      const id = ++this.seq;
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`CDP 超时 ${timeoutMs}ms: ${method}`));
      }, timeoutMs);
      this.pending.set(id, { resolve, reject, timer });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }

  async eval(expression) {
    const r = await this.send('Runtime.evaluate', {
      expression, returnByValue: true, awaitPromise: true, userGesture: true,
    });
    if (r.exceptionDetails) {
      const d = r.exceptionDetails;
      throw new Error('页面 JS 抛异常: ' + (d.exception?.description || d.text));
    }
    return r.result.value;
  }

  close() { try { this.ws.close(); } catch { /* ignore */ } }
}

async function waitFor(cdp, expression, timeoutMs, label) {
  const t0 = Date.now();
  let last = null;
  while (Date.now() - t0 < timeoutMs) {
    try { last = await cdp.eval(expression); } catch (e) { last = 'ERR ' + e.message; }
    if (last) return last;
    await sleep(150);
  }
  throw new Error(`等待超时 ${timeoutMs}ms: ${label}（最后一次：${JSON.stringify(last)}）`);
}

// ─────────────────────────── 按键 / 点击 ───────────────────────────
// puppeteer 的 page.type() 会吞掉部分字符；这里直接用原生 value setter + input 事件，
// 和真实键入走同一条 Vue v-model 通路。
const FILL = (placeholder, value) => `(() => {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
  const el = [...document.querySelectorAll('input')]
    .find(i => (i.placeholder || '').trim() === ${JSON.stringify(placeholder)});
  if (!el) return 'NO_INPUT';
  setter.call(el, ${JSON.stringify(value)});
  el.dispatchEvent(new Event('input', { bubbles: true }));
  el.dispatchEvent(new Event('change', { bubbles: true }));
  return 'ok';
})()`;

const CLICK_TEXT = (text, tag = 'button') => `(() => {
  const els = [...document.querySelectorAll(${JSON.stringify(tag)})];
  const el = els.find(e => (e.textContent || '').replace(/\\s+/g, '').includes(${JSON.stringify(text)}));
  if (!el) return 'NO_EL';
  el.click();
  return 'ok';
})()`;

async function login(cdp) {
  // 先等页面「安定」下来：要么出现登录表单，要么已经进了主界面（会话恢复成功）。
  // 不能只等登录表单 —— 会话还有效时根本没有表单；也不能只等 header ——
  // 页面刚开始 boot 时两者都还没渲染（这就是一次假红）。
  await waitFor(cdp,
    `!!document.querySelector('input[placeholder="账号"]') || !!document.querySelector('header')`,
    25000, '页面安定（登录框或主界面）');
  if (!(await cdp.eval(`!!document.querySelector('input[placeholder="账号"]')`))) {
    return;   // 会话已恢复，直接算已登录
  }
  for (let i = 0; i < 3; i++) {
    const a = await cdp.eval(FILL('账号', USER));
    const b = await cdp.eval(FILL('密码', PASS));
    if (a !== 'ok' || b !== 'ok') throw new Error(`填表单失败：账号=${a} 密码=${b}`);
    await sleep(120);
    if ((await cdp.eval(CLICK_TEXT('登录'))) !== 'ok') throw new Error('找不到登录按钮');
    try {
      await waitFor(cdp, `!!document.querySelector('header')`, 8000, '登录后主界面');
      return;
    } catch (e) {
      const err = await cdp.eval(`(() => {
        const e = [...document.querySelectorAll('.text-red-500')].map(n => n.textContent.trim());
        return e.join(' | ');
      })()`);
      if (i === 2) throw new Error('登录失败：' + err);
    }
  }
}

async function openRoom(cdp, roomId) {
  const r = await cdp.eval(`(() => {
    const cards = [...document.querySelectorAll('div.cursor-pointer')]
      .filter(d => (d.textContent || '').includes(${JSON.stringify('#' + roomId)}));
    if (!cards.length) return 'NO_CARD';
    cards[0].click();
    return 'ok';
  })()`);
  if (r !== 'ok') throw new Error(`房间列表里找不到 #${roomId}`);
  await waitFor(cdp, `document.body.innerText.includes('主播 UID')`, 8000, `进入房间 #${roomId} 详情`);
}

function writeJson(name, obj) {
  fs.writeFileSync(path.join(DATA_DIR, name), JSON.stringify(obj, null, 2), 'utf8');
}

// ─────────────────────────── 主流程 ───────────────────────────
const results = [];
function check(label, ok, extra) {
  results.push({ label, ok: !!ok, extra });
  const tail = extra === undefined || extra === '' ? '' : ` -> ${extra}`;
  console.log(`  ${ok ? 'OK  ' : 'FAIL'} ${label}${tail}`);
}

async function main() {
  const chromePath = CHROME_CANDIDATES.find((p) => fs.existsSync(p));
  if (!chromePath) {
    console.log('SKIP：本机找不到 Chrome，跳过真浏览器 UI 回归');
    return 0;
  }

  const py = process.platform === 'win32'
    ? path.join(ROOT, '.venv', 'Scripts', 'python.exe')
    : 'python3';

  let app = null;
  let chrome = null;
  let cdp = null;
  const children = [];

  const kill = (pid) => new Promise((res) => {
    if (!pid) return res();
    if (process.platform === 'win32') {
      execFile('taskkill', ['/PID', String(pid), '/T', '/F'], { windowsHide: true }, () => res());
    } else {
      try { process.kill(pid, 'SIGKILL'); } catch { /* ignore */ }
      res();
    }
  });

  try {
    fs.rmSync(PROFILE, { recursive: true, force: true });

    // 1) 隔离的预览站（只用临时目录，不碰真实 rooms/）
    app = spawn(py, [path.join(ROOT, 'scripts', 'preview_ui.py'), String(APP_PORT)], {
      cwd: ROOT, stdio: ['ignore', 'pipe', 'pipe'], windowsHide: true,
      env: { ...process.env, AYABOT_PREVIEW_ROOT: PREVIEW_ROOT },
    });
    children.push(app.pid);
    let appLog = '';
    app.stdout.on('data', (d) => { appLog += d.toString(); });
    app.stderr.on('data', (d) => { appLog += d.toString(); });

    let up = false;
    for (let i = 0; i < 200; i++) {
      try {
        const r = await fetch(`http://127.0.0.1:${APP_PORT}/`);
        if (r.ok) { up = true; break; }
      } catch { /* 还没起来 */ }
      if (app.exitCode !== null) break;
      await sleep(150);
    }
    if (!up) throw new Error('预览站没起来：\n' + appLog.slice(-1500));
    console.log(`  预览站 http://127.0.0.1:${APP_PORT} 就绪`);
    console.log(`  Chrome ${chromePath}`);

    // 1.5) 给预览房间造一点真实数据：导出页的日历只让「有数据的日子」可选，
    //      空库的话「全选当月」永远是 1 天，这条路径就等于没测。
    //      用真 StatsStore 写，确保 DB 结构与生产一致（不手写 SQL）。
    //
    //      **日期必须钉在当月内部，不能用 now - 86400*i**：月初 1~3 号跑的话那几天
    //      全落到上个月 → 当月日历 0 天有数据 →「全选当月」只剩默认的今天，
    //      断言变成看日历日子波动（2026-12-01 实测就是 1 天、红了）。
    //      再额外往**上个月**塞两天，用来验「翻到上个月能不能选」这条跨年路径。
    const nowD = new Date();
    const thisMonthDays = new Date(nowD.getFullYear(), nowD.getMonth() + 1, 0).getDate();
    const seedThisMonth = [...new Set([1, 10, Math.min(20, thisMonthDays), nowD.getDate()])]
      .filter((d) => d >= 1 && d <= thisMonthDays).sort((a, b) => a - b);
    // `new Date(y, -1, 1)` 会被 JS 归一成上一年的 12 月，1 月跑也不会错
    const prevRef = new Date(nowD.getFullYear(), nowD.getMonth() - 1, 1);
    const prevMonthDays = new Date(prevRef.getFullYear(), prevRef.getMonth() + 1, 0).getDate();
    const seedPrevMonth = [...new Set([prevMonthDays, Math.max(1, prevMonthDays - 5)])].sort((a, b) => a - b);
    const seedRows = [
      ...seedThisMonth.map((d) => [nowD.getFullYear(), nowD.getMonth() + 1, d]),
      ...seedPrevMonth.map((d) => [prevRef.getFullYear(), prevRef.getMonth() + 1, d]),
    ];
    const seedPy = path.join(SCRATCH, `seed_${process.pid}.py`);
    fs.mkdirSync(SCRATCH, { recursive: true });
    fs.writeFileSync(seedPy, `
import sys, json, datetime
from pathlib import Path
sys.path.insert(0, ${JSON.stringify(ROOT)})
from app.storage import GiftEvent, StatsStore
db = Path(${JSON.stringify(DATA_DIR)}) / "bot.db"
db.parent.mkdir(parents=True, exist_ok=True)
st = StatsStore(str(db))
names = [("辣条", 3, 300), ("小花花", 1, 100), ("情书", 1, 5200)]
rows = ${JSON.stringify(seedRows)}
for i, (y, m, d) in enumerate(rows):
    name, num, coin = names[i % len(names)]
    ts = int(datetime.datetime(y, m, d, 12, 0, 0).timestamp())
    payload = {"giftName": name, "num": num, "total_coin": coin}
    st.record_gift_event(GiftEvent(
        ts=ts, month="%04d-%02d" % (y, m), uid=1234 + i,
        uname="观众" + str(i), event_type="SEND_GIFT", gift_name=name, gift_num=num,
        is_blind_box=0, blind_box_cost=0, actual_value=coin // 100, profit_value=0,
        raw_json=json.dumps(payload, ensure_ascii=False)))
if hasattr(st, "close"):
    st.close()
print("seeded", rows)
`, 'utf8');
    const seed = require('child_process').spawnSync(py, [seedPy], { cwd: ROOT, encoding: 'utf8' });
    if (seed.status !== 0) {
      check('给预览房间造测试数据', false, String(seed.stderr || seed.stdout).slice(0, 200));
    } else {
      check('给预览房间造测试数据', true, String(seed.stdout).trim().slice(0, 60));
    }

    // 2) 真 Chrome（headless），只用本机已装的
    chrome = spawn(chromePath, [
      '--headless=new', '--disable-gpu', '--no-sandbox', '--no-first-run',
      '--no-default-browser-check', '--disable-extensions', '--hide-scrollbars',
      '--disable-dev-shm-usage', '--remote-allow-origins=*',
      `--remote-debugging-port=${CDP_PORT}`, `--user-data-dir=${PROFILE}`,
      '--window-size=1280,900', 'about:blank',
    ], { stdio: 'ignore', windowsHide: true });
    children.push(chrome.pid);

    let target = null;
    for (let i = 0; i < 200; i++) {
      try {
        const list = await (await fetch(`http://127.0.0.1:${CDP_PORT}/json/list`)).json();
        target = list.find((t) => t.type === 'page');
        if (target && target.webSocketDebuggerUrl) break;
      } catch { /* 还没起来 */ }
      await sleep(150);
    }
    if (!target) throw new Error('Chrome DevTools 端口没起来（可能被占用：' + CDP_PORT + '）');

    cdp = new CDP(target.webSocketDebuggerUrl);
    await cdp.ready;

    // 3) 收错误：请求失败 / 页面异常 / console error
    const badAssets = [];
    const exceptions = [];
    const consoleErrors = [];
    cdp.on((m) => {
      if (m.method === 'Network.responseReceived') {
        const { response, type } = m.params;
        const url = response.url || '';
        if (response.status >= 400 && (type === 'Script' || type === 'Stylesheet'
          || type === 'Font' || type === 'Image' || /\.(js|css|woff2?|png|svg)(\?|$)/.test(url))) {
          badAssets.push(`${response.status} ${url}`);
        }
      }
      if (m.method === 'Network.loadingFailed' && !m.params.canceled) {
        badAssets.push(`${m.params.errorText} ${m.params.requestId}`);
      }
      if (m.method === 'Runtime.exceptionThrown') {
        const d = m.params.exceptionDetails;
        exceptions.push(d.exception?.description || d.text || '?');
      }
      if (m.method === 'Runtime.consoleAPICalled' && m.params.type === 'error') {
        consoleErrors.push(m.params.args.map((a) => a.value || a.description || '').join(' '));
      }
    });

    await cdp.send('Page.enable');
    await cdp.send('Runtime.enable');
    await cdp.send('Network.enable');
    await cdp.send('Page.navigate', { url: `http://127.0.0.1:${APP_PORT}/` });
    await waitFor(cdp, `document.readyState === 'complete'`, 20000, '页面加载');

    // ── 阶段一：前端自己先得能跑起来 ──
    console.log('[1] 前端库自带、Vue 挂载');
    await waitFor(cdp, `document.getElementById('app') && !document.getElementById('app').hasAttribute('v-cloak')`,
      15000, 'Vue 挂载（v-cloak 移除）');
    check('Vue 已挂载（不再是白屏）', true);
    check('Vue 库来自本机 /vendor/，不依赖 CDN',
      await cdp.eval(`(() => {
        const e = performance.getEntriesByType('resource').filter(x => /vue/i.test(x.name));
        return e.length > 0 && e.every(x => new URL(x.name).origin === location.origin);
      })()`));
    check('页面没有 JS 异常', exceptions.length === 0, exceptions.slice(0, 2).join(' | '));
    check('没有资源加载失败（400+）', badAssets.length === 0, badAssets.slice(0, 3).join(' | '));

    console.log('[2] 登录 + 房间列表');
    await login(cdp);
    await waitFor(cdp, `document.body.innerText.includes('#${ROOM}')`, 15000, '房间列表出现');
    check('登录成功并列出房间', true);
    check('两个房间都在', await cdp.eval(
      `document.body.innerText.includes('#${ROOM}') && document.body.innerText.includes('#${ROOM2}')`));

    // ── 阶段一·补：刷新页面不能要求重新登录 ──
    // session cookie 是 httponly 的，`document.cookie` 永远读不到它。
    // 前端以前就是用 document.cookie 猜登录态 → 每按一次 F5 都弹登录框，
    // 而服务端会话其实还有效（实测刷新后 /api/rooms 仍 200）。
    console.log('[1.5] 刷新页面保持登录');
    await cdp.send('Page.reload', { ignoreCache: true });
    await waitFor(cdp, `document.readyState === 'complete'`, 20000, '刷新');
    let keptLogin = false;
    try {
      await waitFor(cdp, `!!document.querySelector('header')`, 12000, '刷新后主界面');
      keptLogin = true;
    } catch { /* 记失败 */ }
    const loginFormAfterReload = await cdp.eval(
      `!!document.querySelector('input[placeholder="账号"]')`);
    check('**刷新后仍然在主界面**（不用重新登录）', keptLogin && !loginFormAfterReload,
      `header=${keptLogin} 登录框=${loginFormAfterReload}`);
    const stillAuthed = await cdp.eval(
      `fetch('/api/rooms',{credentials:'include'}).then(r=>r.status)`);
    check('刷新后会话在服务端依然有效', stillAuthed === 200, stillAuthed);

    // ── 阶段二：三个用户真实抱怨的界面状态 ──
    // 一次性把三种状态写进去，再刷新页面 —— 用户看到这些提示的场景就是「打开后台」。
    console.log('[3] 凭证失效 / 崩溃 / 礼物丢统计 三种提示');
    fs.mkdirSync(DATA_DIR, { recursive: true });
    const nowSec = Math.floor(Date.now() / 1000);
    writeJson('bot_status.json', {
      ts: nowSec, status: 'running', gift_seen: 9, gift_recorded: 0,
      gift_dropped_dup: 0, gift_dropped_decode: 0, dropped_no_uid: 0, gift_dropped_no_uname: 0,
    });
    writeJson('auth_status.json', { status: 'needs_login', reason: 'Cookie 已过期或被踢下线' });
    writeJson('crash_info.json', {
      ts: nowSec, paused: true, reason: '测试用：连续崩溃', exit_code: 1,
      retry_at: nowSec + 600,
    });
    // 日志面板是 v-html —— 塞一条 XSS 载荷，必须只当文本显示
    fs.writeFileSync(path.join(PREVIEW_ROOT, 'rooms', ROOM, 'bot.log'),
      '2026-11-25 10:00:00,000 [INFO] bili-live-robot: 正常一行\n'
      + '2026-11-25 10:00:01,000 [INFO] bili-live-robot: <img src=x onerror="window.__XSS=1">\n'
      + '2026-11-25 10:00:02,000 [ERROR] bili-live-robot: <script>window.__XSS=2</script>\n',
      'utf8');

    await cdp.send('Page.reload', { ignoreCache: true });
    await waitFor(cdp, `document.readyState === 'complete'`, 20000, '刷新后加载');
    await login(cdp);
    await waitFor(cdp, `document.body.innerText.includes('#${ROOM}')`, 15000, '刷新后房间列表');

    check('列表卡片上有「登录已失效」红标',
      await cdp.eval(`document.body.innerText.includes('登录已失效')`));

    await openRoom(cdp, ROOM);
    const text = () => cdp.eval('document.body.innerText');
    let body = await text();

    check('凭证失效：说出「B站 登录凭证已失效」而不是甩后端报错',
      body.includes('登录凭证已失效'));
    check('凭证失效：给出去扫码的按钮',
      await cdp.eval(`[...document.querySelectorAll('button')]
        .some(b => (b.textContent || '').includes('去扫码登录'))`));
    check('凭证失效：说明「扫码后自动恢复，无需重启」',
      body.includes('自动恢复') && body.includes('无需重启'));

    // 「去扫码登录」必须真的把人带到二维码 —— 这是用户最需要的那一步。
    // 真去请求 B站 生成二维码会让测试依赖外网，所以用 CDP 把那个接口拦住并
    // 回一个假二维码，只验证前端接线（tab 切换 + 图片渲染 + 状态文字）。
    {
      const png = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg==';
      let stubErr = '';
      // 这个监听器注册后就一直在，后面 [6] 还会用 Fetch 拦别的请求 ——
      // 不加开关会把别人的请求提前 continue 掉（实测报
      // Invalid state for continueInterceptedRequest）
      let biliStubActive = true;
      cdp.on(async (m) => {
        if (!biliStubActive) return;
        if (m.method !== 'Fetch.requestPaused') return;
        try {
          if (m.params.request.url.includes('/api/bili_accounts')) {
            await cdp.send('Fetch.fulfillRequest', {
              requestId: m.params.requestId,
              responseCode: 200,
              responseHeaders: [
                { name: 'Content-Type', value: 'application/json' },
                { name: 'Access-Control-Allow-Origin', value: '*' },
              ],
              body: Buffer.from(JSON.stringify({
                ok: true, qr_image: 'data:image/png;base64,' + png, session_id: 'ui-test',
              })).toString('base64'),
            });
          } else {
            await cdp.send('Fetch.continueRequest', { requestId: m.params.requestId });
          }
        } catch (e) { stubErr = String(e.message || e); }
      });
      await cdp.send('Fetch.enable', { patterns: [{ urlPattern: '*/api/bili_accounts*' }] });
      const clickRelogin = await cdp.eval(CLICK_TEXT('去扫码登录'));
      check('「去扫码登录」按钮点得动', clickRelogin === 'ok', clickRelogin);
      let qrShown = false;
      try {
        await waitFor(cdp,
          `!!document.querySelector('img[src^="data:image"]')`, 10000, '二维码图片');
        qrShown = true;
      } catch { /* 记失败 */ }
      const switchedTab = await cdp.eval(
        `document.body.innerText.includes('用户管理') && document.body.innerText.includes('B站账号')
         || !!document.querySelector('img[src^="data:image"]')`);
      check('点了之后切到「用户管理」并渲染出二维码', qrShown && switchedTab,
        qrShown ? '二维码已渲染' : ('桩错误=' + stubErr).slice(0, 80));
      biliStubActive = false;
      await cdp.send('Fetch.disable').catch(() => {});
      // 收尾：关掉二维码面板，别让它影响后面的断言
      await cdp.eval(CLICK_TEXT('取消'));
      await sleep(200);
      // 回到房间列表并重新进房间，继续后面的检查。
      // 注意：goRelogin 不会清 selectedRoom，点回「房间管理」看到的仍是详情页，
      // 所以要先点「返回房间列表」。
      await cdp.eval(CLICK_TEXT('房间管理'));
      await sleep(300);
      await cdp.eval(CLICK_TEXT('返回房间列表'));
      await waitFor(cdp, `document.body.innerText.includes('#${ROOM}')`, 8000, '回到房间列表');
      await openRoom(cdp, ROOM);
    }

    check('崩溃：提示已暂停自动重启', body.includes('暂停自动重启'));
    check('崩溃：写出「下次自动重试」的具体时间（不是只有原因）',
      /下次自动重试：\d{2}-\d{2}\s+\d{2}:\d{2}/.test(body));
    check('崩溃：原因原样透出', body.includes('连续崩溃'));

    check('礼物：收到但一条没记上要明确报出来', body.includes('收到礼物但没能记进统计'));
    check('礼物：说出「排行/统计会是 0」这个后果', body.includes('排行/统计会是 0'));

    // 问题修好之后红条必须**自己**消失：`loadRooms` 每 15 秒拉一次 /api/rooms。
    // 以前写的是 `Object.assign(selectedRoom.value, fresh)` —— assign 只覆盖出现的键，
    // 服务端不再返回的 `gift_issue` 会留在旧对象上，红条永远摘不掉；
    // 用户看着「已经修好」的机器人和一条红字，只会说「修了半天没修好」。
    console.log('[3.5] 问题消失后红条要自己摘掉（不用刷新页面）');
    writeJson('bot_status.json', {
      ts: Math.floor(Date.now() / 1000), status: 'running',
      gift_seen: 9, gift_recorded: 9, gift_dropped_dup: 0, gift_dropped_decode: 0,
      dropped_no_uid: 0, no_uid_age_seconds: -1, gift_dropped_no_uname: 0,
      danmaku_task_alive: true, danmaku_connected: true, event_silent_seconds: 12,
    });
    let bannerCleared = false;
    try {
      await waitFor(cdp,
        `!document.body.innerText.includes('收到礼物但没能记进统计')`,
        25000, '礼物流失红条自动消失');
      bannerCleared = true;
    } catch { /* 记为失败 */ }
    check('**红条会自己消失**（轮询到新状态，不用 F5）', bannerCleared);

    // ── [3.6] 四类「机器人还在跑但已经坏了」的现场提示 ──────────────
    // 这四个字段（conn_issue / stale_heartbeat / stats_issue / bg_restarts）
    // 从前端角度看是**纯渲染**：后端算好了，模板 key 写错一个字母页面就空白，
    // 而 python 侧自检（check_conn_visibility）照样全绿。
    //
    // 这里用 CDP 拦截 `/api/rooms` 直接回一份构造好的 payload，而不是去伪造
    // 进程状态。上一版写 `bot.pid` 指望 room_status() 说 running —— 实测
    // 服务端会把它当「pid 已死」删掉（预览站是 uvicorn 单进程，pid 对不上），
    // 于是整段断言变成「页面本来就不该显示」，因为错误的原因而通过。
    console.log('[3.6] 心跳/连接/写库/后台任务 四类现场提示');
    const roomsPayload = JSON.parse(await cdp.eval(
      `(async () => JSON.stringify(await (await fetch('/api/rooms')).json()))()`));
    const roomObj = (roomsPayload.rooms || []).find((x) => x.room_id === ROOM) || {};
    const buildRooms = (over) => JSON.stringify({
      rooms: [{ ...roomObj, status: 'running', auth_status: 'ok', recent_crash: false, ...over }],
    });
    const stubFour = buildRooms({
      conn_issue: { kind: 'task_dead', silent: 5 },
      stats_issue: { dropped: 3, age: 30 },
      bg_restarts: 2,
      status_note: '运行中（弹幕连接不正常）',
    });
    const stubStale = buildRooms({
      stale_heartbeat: 130,
      status_note: '运行中但已 130 秒没有心跳（可能已经卡死）',
    });
    let roomsStub = null;          // 当前要回哪一份（null = 不拦截）
    let roomsStubOn = false;       // **必须有开关**
    let roomsStubErr = '';
    // 监听器注册之后就一直挂在 CDP 连接上，`Fetch.disable` 也不会摘掉它。
    // 没有开关的话，后面 [6] 自己开 Fetch 拦别的请求时，这个回调会先
    // `continueRequest` 掉同一个 requestId → 那边收到
    // `Invalid state for continueInterceptedRequest`，整段静默跳过。
    // （这个坑第 46 轮就记在 skill 里了，这次又踩了一遍。）
    cdp.on(async (m) => {
      if (m.method !== 'Fetch.requestPaused') return;
      if (!roomsStubOn) return;
      try {
        // 必须只匹配**列表**端点 `/api/rooms`。以前用 `includes('/api/rooms')`，
        // 连 `/api/rooms/<id>/ranking` 这种也会被拦下来回成房间列表 ——
        // 在列表页碰不到，一进详情页就会把整页的请求全部打坏。
        let pathname = '';
        try { pathname = new URL(m.params.request.url).pathname; } catch { /* 保持空 */ }
        if (pathname !== '/api/rooms' || roomsStub === null) {
          await cdp.send('Fetch.continueRequest', { requestId: m.params.requestId });
          return;
        }
        await cdp.send('Fetch.fulfillRequest', {
          requestId: m.params.requestId,
          responseCode: 200,
          responseHeaders: [{ name: 'Content-Type', value: 'application/json' }],
          body: Buffer.from(roomsStub).toString('base64'),
        });
      } catch (e) { roomsStubErr = String(e.message || e); }
    });
    await cdp.send('Fetch.enable', { patterns: [{ urlPattern: '*/api/rooms*' }] });
    roomsStubOn = true;
    roomsStub = stubFour;
    let fourShown = false;
    try {
      await waitFor(cdp, `(() => {
        const t = document.body.innerText;
        return t.includes('写进统计（写库失败）')
            && t.includes('收弹幕的后台任务已经停了')
            && t.includes('已被自动重建')
            && t.includes('运行中（弹幕连接不正常）');
      })()`, 30000, '四类现场提示');
      fourShown = true;
    } catch { /* 记为失败 */ }
    check('写库失败 / 弹幕任务死 / 后台重建 / 状态副标题 四项都渲染',
      fourShown, roomsStubErr.slice(0, 120));

    // 心跳停了：status 仍说 running（按 pid 判断），但心跳 130 秒没更新。
    // 这是用户最容易误解的状态 —— 页面绿点 + 实际什么都不做。
    roomsStub = stubStale;
    let staleShown = false;
    try {
      await waitFor(cdp, `(() => {
        const t = document.body.innerText;
        return t.includes('秒没有写心跳了')
            && t.includes('没有心跳（可能已经卡死）')
            && t.includes('礼物不会统计、弹幕不会回复');
      })()`, 30000, '心跳停摆提示');
      staleShown = true;
    } catch { /* 记为失败 */ }
    check('心跳停摆：说出「礼物不会统计、弹幕不会回复」并给出重启建议', staleShown);

    // 放开拦截 → 页面拿到真实 payload，提示必须自己消失（不残留旧状态）
    roomsStub = null;
    let clearedAgain = false;
    try {
      await waitFor(cdp, `(() => {
        const t = document.body.innerText;
        return !t.includes('秒没有写心跳了')
            && !t.includes('收弹幕的后台任务已经停了')
            && !t.includes('写进统计（写库失败）');
      })()`, 30000, '现场提示自动消失');
      clearedAgain = true;
    } catch { /* 记为失败 */ }
    check('**这些提示也会自己消失**（不残留旧状态）', clearedAgain);
    roomsStubOn = false;
    await cdp.send('Fetch.disable').catch(() => {});

    console.log('[4] 日志面板不许执行注入');
    await cdp.eval(CLICK_TEXT('日志'));
    await waitFor(cdp, `(() => {
      const el = document.querySelector('.whitespace-pre-wrap.font-mono');
      return !!el && (el.textContent || '').includes('正常一行');
    })()`, 15000, '日志面板渲染');
    const xss = await cdp.eval(`(() => {
      const box = document.querySelector('.whitespace-pre-wrap.font-mono');
      return {
        flag: window.__XSS === undefined ? 0 : window.__XSS,
        img: !!box.querySelector('img'),
        script: !!box.querySelector('script'),
        literal: (box.textContent || '').includes('onerror'),
        rendered: box.innerHTML.includes('&lt;img'),
      };
    })()`);
    check('日志里的 <img onerror> 没有执行', xss.flag === 0, `__XSS=${xss.flag}`);
    check('没有真的插进 <img>/<script> 节点', !xss.img && !xss.script);
    check('载荷以文本形式显示（转义成 &lt;img）', xss.literal && xss.rendered);

    console.log('[5] 换房间');
    // .click() 不是真手势，Vue 的 @click 挂在根上靠事件冒泡 —— 直接派发点击事件即可
    const backOk = await cdp.eval(CLICK_TEXT('返回房间列表'));
    if (backOk !== 'ok') throw new Error('找不到「返回房间列表」');
    await waitFor(cdp, `document.body.innerText.includes('#${ROOM2}')`, 8000, '回到列表');
    await openRoom(cdp, ROOM2);
    const hdr = await text();
    // 详情页头显示的是房间名；第二个房间在预览目录里叫「测试房间02」
    check('换到第二个房间后头部换成它', hdr.includes('测试房间02'), hdr.slice(0, 60).replace(/\s+/g, ' '));
    check('换房间后不再残留上一个房间的凭证提示', !hdr.includes('登录凭证已失效'));

    // 上一个房间的 bot.log 不能继续挂在这个房间的「日志」标签上
    // （以前 _clearRoomState 不清 botLogContent，两间房的日志长得一模一样）
    await cdp.eval(CLICK_TEXT('日志'));
    await sleep(800);
    const log2 = await cdp.eval(`(() => {
      const box = document.querySelector('.whitespace-pre-wrap.font-mono');
      return { found: !!box, text: box ? (box.textContent || '') : '' };
    })()`);
    // 必须真的在「日志」标签里再看：元素不在的话 textContent 也是空，
    // 那种「因为没渲染所以没残留」的通过等于没测。
    check('换房间后日志面板确实是空的（不是没渲染）', log2.found,
      log2.found ? '在页面上' : '找不到日志面板');
    check('换房间后日志面板不残留别的房间的日志', !log2.text.includes('正常一行'),
      JSON.stringify(log2.text.slice(0, 40)));

    // ── 阶段三：迟到的响应 ──
    // 上舰记录是进房间就自动查的；库大时查一次要一两秒。手快切个房间，
    // 上家的响应回来会把数据写进当前页面 —— 排行/弹幕/日志长得一样，看错都不知道。
    // 用 CDP 的 Fetch 域把房间 A 的日志请求扣住，切到 B 之后再放回去。
    console.log('[6] 切房间时迟到的响应');
    const pausedReqs = [];
    cdp.on((m) => { if (m.method === 'Fetch.requestPaused') pausedReqs.push(m.params); });
    const waitPaused = async (pred, timeoutMs, label) => {
      const t0 = Date.now();
      while (Date.now() - t0 < timeoutMs) {
        const i = pausedReqs.findIndex(pred);
        if (i >= 0) return pausedReqs.splice(i, 1)[0];
        await sleep(50);
      }
      throw new Error('等不到被拦下的请求：' + label);
    };

    try {
      await cdp.send('Fetch.enable', { patterns: [{ urlPattern: '*/api/rooms/*/log?*' }] });
      const logBox = `(() => {
        const b = document.querySelector('.whitespace-pre-wrap.font-mono');
        return b ? (b.textContent || '') : 'NOBOX';
      })()`;

      await cdp.eval(CLICK_TEXT('返回房间列表'));
      await waitFor(cdp, `document.body.innerText.includes('#${ROOM}')`, 8000, '回到列表');
      await openRoom(cdp, ROOM);
      await cdp.eval(CLICK_TEXT('日志'));
      // 房间 A 有 bot.log（上面写过），请求被扣住 → 界面还拿不到
      const reqA = await waitPaused(
        (p) => p.request.url.includes(`/rooms/${ROOM}/log`), 10000, '房间 A 的日志');

      await cdp.eval(CLICK_TEXT('返回房间列表'));
      await waitFor(cdp, `document.body.innerText.includes('#${ROOM2}')`, 8000, '回到列表 2');
      await openRoom(cdp, ROOM2);
      await cdp.eval(CLICK_TEXT('日志'));
      const reqB = await waitPaused(
        (p) => p.request.url.includes(`/rooms/${ROOM2}/log`), 10000, '房间 B 的日志');
      await cdp.send('Fetch.continueRequest', { requestId: reqB.requestId });
      await sleep(500);
      const beforeLate = await cdp.eval(logBox);
      check('房间 B 自己没日志 → 面板是空的', !beforeLate.includes('正常一行'),
        beforeLate === 'NOBOX' ? 'NOBOX' : JSON.stringify(beforeLate.slice(0, 30)));

      // 现在才放行房间 A 的响应 —— 它已经是一个「过期的」结果
      await cdp.send('Fetch.continueRequest', { requestId: reqA.requestId });
      await sleep(1000);
      const afterLate = await cdp.eval(logBox);
      check('**迟到的房间 A 日志没有写进房间 B 的页面**', !afterLate.includes('正常一行'),
        JSON.stringify(String(afterLate).slice(0, 40)));
      await cdp.send('Fetch.disable').catch(() => {});
    } catch (e) {
      check('切房间迟到响应（CDP 拦截不可用则跳过）', false, String(e.message || e).slice(0, 80));
    }

    // ── 阶段四：把每一个标签都点一遍 ──
    // 用户报「点开某个页面就白/就报错」时，我们从来没有一条断言能自动发现：
    // 房间详情 7 个子标签 + 3 个顶层标签，只有「日志」一条被覆盖过。
    // 主界面任何一处渲染抛错，Vue 都会把那一块留成空白，用户看到的就是「坏了」。
    console.log('[7] 每个标签都要能打开');
    await cdp.send('Page.reload', { ignoreCache: true });
    await waitFor(cdp, `document.readyState === 'complete'`, 20000, '刷新（走标签前）');
    await login(cdp);
    await waitFor(cdp, `document.body.innerText.includes('#${ROOM}')`, 15000, '房间列表');
    await openRoom(cdp, ROOM);

    // ── 「查不到直播间状态」的详情页红条 ────────────────────────────
    // 后端算好了 `live_issue`（第 58 轮三态判定的配套字段），列表页靠
    // `status_note` 提示，**详情页那段红条一条断言都没有覆盖**。
    // 「后端算了前端不读」是这个项目踩过的坑（`status_note` 当初就是只在
    // 卡片上渲染），所以这里必须真的让它在浏览器里出现一次。
    roomsStub = buildRooms({
      live_issue: { count: 7, age: 12 },
      status_note: '运行中（查不到直播间状态）',
    });
    await cdp.send('Fetch.enable', { patterns: [{ urlPattern: '*/api/rooms*' }] });
    roomsStubOn = true;
    let liveIssueShown = false;
    try {
      await waitFor(cdp, `(() => {
        const t = document.body.innerText;
        return t.includes('查不到直播间状态')
            && t.includes('已经连续失败 7 次')
            && t.includes('整场都不去连弹幕');
      })()`, 30000, 'live_issue 详情红条');
      liveIssueShown = true;
    } catch { /* 下面记失败 */ }
    check('查不到开播状态：详情页给出失败次数 + 「整场都不去连弹幕」的后果',
      liveIssueShown);

    // 放开拦截 → 真数据回来，红条必须自己消失（不能残留旧状态）。
    // **必须先确认它真的出现过**：上一版这条写的是 `!includes(...)`，
    // 把模板整段删掉它照样绿（红条从来没渲染 → 当然「不残留」）。
    // 这就是「因为错误的原因通过」，所以把前置条件并进来。
    roomsStub = null;
    let liveIssueCleared = false;
    try {
      await waitFor(cdp, `!document.body.innerText.includes('整场都不去连弹幕')`,
        30000, 'live_issue 自动消失');
      liveIssueCleared = true;
    } catch { /* 下面记失败 */ }
    check('**先出现、再自己消失**（不残留旧状态）', liveIssueShown && liveIssueCleared,
      `shown=${liveIssueShown} cleared=${liveIssueCleared}`);

    // 配置漂移：界面读新库、机器人写旧库 → 统计可能是 0，但机器人是正常的
    roomsStub = buildRooms({
      config_drift: { fields: ['db_path', 'account_uid'] },
      status_note: '运行中（配置已改，需要重启）',
    });
    let driftShown = false;
    try {
      await waitFor(cdp, `(() => {
        const t = document.body.innerText;
        return t.includes('机器人还在用启动时的旧设置')
            && t.includes('数据库路径')
            && t.includes('B站账号')
            && t.includes('统计可能是 0')
            && t.includes('运行中（配置已改，需要重启）');
      })()`, 30000, 'config_drift 红条');
      driftShown = true;
    } catch { /* 记失败 */ }
    check('配置不同步：点明是哪几个字段 + 解释「统计可能是 0」', driftShown);

    // 只改直播号时只说直播号那条（不许把三句都渲染出来）
    roomsStub = buildRooms({
      config_drift: { fields: ['room_display_id'] },
      status_note: '运行中（配置已改，需要重启）',
    });
    let driftOnlyRoom = false;
    try {
      await waitFor(cdp, `(() => {
        const t = document.body.innerText;
        return t.includes('机器人连的还是')
            && !t.includes('统计可能是 0')
            && !t.includes('发弹幕用的还是');
      })()`, 30000, 'config_drift 单字段');
      driftOnlyRoom = true;
    } catch { /* 记失败 */ }
    check('只改直播号时只解释直播号（不把三句都倒出来）', driftOnlyRoom);

    roomsStub = null;
    let driftCleared = false;
    try {
      await waitFor(cdp, `!document.body.innerText.includes('机器人还在用启动时的旧设置')`,
        30000, 'config_drift 消失');
      driftCleared = true;
    } catch { /* 记失败 */ }
    check('**重启后这条会自己消失**', driftShown && driftCleared,
      `shown=${driftShown} cleared=${driftCleared}`);

    // 心跳写入失败：界面上的数字全是冻结的旧值，用户会以为机器人卡死。
    roomsStub = buildRooms({
      heartbeat_write_issue: { streak: 4, age: 25 },
      status_note: '运行中（心跳写入曾失败）',
    });
    let hbWriteShown = false;
    try {
      await waitFor(cdp, `(() => {
        const t = document.body.innerText;
        return t.includes('心跳写入曾经失败')
            && t.includes('连续失败')
            && t.includes('停在旧值')
            && t.includes('运行中（心跳写入曾失败）');
      })()`, 30000, 'heartbeat_write_issue 红条');
      hbWriteShown = true;
    } catch { /* 记失败 */ }
    check('心跳写入失败：说明「数字是冻结的、不是卡死」并给出原因', hbWriteShown);
    roomsStub = null;
    let hbWriteCleared = false;
    try {
      await waitFor(cdp, `!document.body.innerText.includes('心跳写入曾经失败')`,
        30000, 'heartbeat_write_issue 消失');
      hbWriteCleared = true;
    } catch { /* 记失败 */ }
    check('**这条也会自己消失**', hbWriteShown && hbWriteCleared,
      `shown=${hbWriteShown} cleared=${hbWriteCleared}`);

    // ── 「统计是 0 但什么都没丢」的诊断面板 ─────────────────────────
    // 这一段必须证明三件事，缺一条它就又会变成「python 侧全绿、页面上什么都没有」：
    //   ① 事件清单真的渲染出来（含事件名和次数）
    //   ② 三种 verdict 说的人话不一样（不能三种都显示同一句）
    //   ③ verdict 空了以后面板自己消失
    const gaStub = (over) => buildRooms({
      gift_activity: {
        event_types: { DANMU_MSG: 300, INTERACT_WORD_V2: 88 },
        gift_event_types: [],
        last_gift_age_seconds: -1,
        last_danmaku_age_seconds: 20,
        verdict: 'no_gift_events',
        ...over,
      },
      gift_issue: null,
      status_note: '运行中',
    });
    roomsStub = gaStub({});
    await cdp.send('Fetch.enable', { patterns: [{ urlPattern: '*/api/rooms*' }] });
    roomsStubOn = true;
    let gaShown = false;
    let gaDetail = '';
    try {
      await waitFor(cdp, `(() => {
        const t = document.body.innerText;
        return t.includes('统计可能一直是 0')
            && t.includes('收到了事件，但没有任何礼物类事件')
            && t.includes('DANMU_MSG')
            && t.includes('300')
            && t.includes('20 秒前');
      })()`, 30000, 'gift_activity 面板');
      gaShown = true;
    } catch {
      gaDetail = String(await cdp.eval(
        `document.body.innerText.slice(0, 400).replace(/\\n/g, '|')`)).slice(0, 200);
    }
    check('统计为空：详情页列出事件类型 + 次数 + 最后一条弹幕', gaShown, gaDetail);

    // 三种 verdict 必须是三句不同的人话（复制粘贴写错就看不出来了）
    roomsStub = gaStub({
      verdict: 'no_events', event_types: {},
      last_danmaku_age_seconds: -1, last_gift_age_seconds: -1,
    });
    let gaNoEvents = false;
    try {
      await waitFor(cdp, `document.body.innerText.includes('连弹幕/心跳事件都没有')`,
        30000, 'no_events 文案');
      gaNoEvents = true;
    } catch { /* 记失败 */ }
    check('no_events 说的是「连接没打通」而不是「没人送礼」', gaNoEvents);

    roomsStub = gaStub({
      verdict: 'gift_stale', event_types: { SEND_GIFT: 42 },
      gift_event_types: ['SEND_GIFT'], last_gift_age_seconds: 3600,
    });
    let gaStale = false;
    try {
      await waitFor(cdp, `(() => {
        const t = document.body.innerText;
        return t.includes('最近一次收到礼物在 3600 秒前')
            && !t.includes('连弹幕/心跳事件都没有');
      })()`, 30000, 'gift_stale 文案');
      gaStale = true;
    } catch { /* 记失败 */ }
    check('gift_stale 用「最后一件礼物在 N 秒前」而不是复用别人的文案', gaStale);

    // verdict 为空 → 面板必须消失（不能挂着一个「统计可能是 0」）
    roomsStub = gaStub({ verdict: '', last_gift_age_seconds: 30 });
    let gaCleared = false;
    try {
      await waitFor(cdp, `!document.body.innerText.includes('统计可能一直是 0')`,
        30000, 'gift_activity 消失');
      gaCleared = true;
    } catch { /* 记失败 */ }
    check('**有礼物在记的时候这块自己消失**', gaShown && gaCleared,
      `shown=${gaShown} cleared=${gaCleared}`);

    roomsStub = null;
    roomsStubOn = false;
    await cdp.send('Fetch.disable').catch(() => {});

    const SUBTABS = [
      { label: '送礼排行', expect: '上舰' },
      { label: '精美导出', expect: '所有人' },   // 日历要点开才出现，这里只断言面板本体
      { label: '弹幕记录', expect: '弹幕' },
      { label: 'AI回复', expect: 'LLM' },
      { label: '机器人配置', expect: '机器人配置' },
      { label: '数据管理', expect: '数据管理' },
      { label: '日志', expect: 'Bot 日志' },
    ];
    const TOPTABS = [
      { label: '全局配置', expect: '全局配置' },
      { label: '用户管理', expect: '用户管理' },
      { label: '帮助', expect: '使用指南' },
    ];

    let excMark = exceptions.length;
    let conMark = consoleErrors.length;
    const tabFailures = [];

    for (const t of SUBTABS) {
      const clicked = await cdp.eval(CLICK_TEXT(t.label));
      if (clicked !== 'ok') { tabFailures.push(`${t.label}: 找不到标签按钮`); continue; }
      let shown = false;
      try {
        await waitFor(cdp, `document.body.innerText.includes(${JSON.stringify(t.expect)})`,
          10000, `子标签 ${t.label} 内容`);
        shown = true;
      } catch { /* 下面记失败 */ }
      const newExc = exceptions.slice(excMark);
      const newCon = consoleErrors.slice(conMark)
        .filter((s) => !/favicon|Failed to load resource/i.test(s));
      excMark = exceptions.length;
      conMark = consoleErrors.length;
      if (!shown) tabFailures.push(`${t.label}: 面板没有渲染出「${t.expect}」`);
      if (newExc.length) tabFailures.push(`${t.label}: 渲染抛异常 ${newExc[0].slice(0, 60)}`);
      if (newCon.length) tabFailures.push(`${t.label}: console error ${newCon[0].slice(0, 60)}`);
    }
    check('房间详情 7 个子标签全部能打开且不报错', tabFailures.length === 0,
      tabFailures.join(' / '));

    // 导出页的日历是「点日期框才展开」的，所以要先把日历打开再断言。
    // 这一页出过真 bug（731baa4：进页面没加载日期 → 整月全灰、点不动），
    // 所以这里不只断言「渲染出来了」，还要断言「全选当月 → 确定」这条实际路径能走完。
    // 上面的循环最后停在「日志」，断言日历前必须先切回「精美导出」
    await cdp.eval(CLICK_TEXT('精美导出'));
    await waitFor(cdp, `document.body.innerText.includes('所有人')`, 8000, '回到精美导出');
    const clickedDate = await cdp.eval(`(() => {
      const el = [...document.querySelectorAll('input[placeholder="点击选择日期"]')][0];
      if (!el) return 'NO_INPUT';
      el.click();
      return 'ok';
    })()`);
    check('导出页有日期输入框', clickedDate === 'ok', clickedDate);
    // eDateLabel 曾经没出现在 setup 的 return 里 → 这个框永远是空的（选了哪天看不见）
    const dateShown = await cdp.eval(`(() => {
      const el = [...document.querySelectorAll('input[placeholder="点击选择日期"]')][0];
      return el ? el.value : 'NO_INPUT';
    })()`);
    check('**日期框显示出了当前日期**（不是空框）', /^\d{4}-\d{2}-\d{2}$/.test(dateShown),
      JSON.stringify(dateShown));
    let calOpen = false;
    try {
      await waitFor(cdp, `document.body.innerText.includes('全选当月')`, 5000, '日历展开');
      calOpen = true;
    } catch { /* 记失败 */ }
    check('点日期框能展开日历', calOpen);
    const dayCells = await cdp.eval(`(() => {
      const grid = [...document.querySelectorAll('div.grid.grid-cols-7.gap-1')];
      const last = grid[grid.length - 1];
      return last ? last.querySelectorAll('button').length : -1;
    })()`);
    check('日历画出了日期格子（28~31 天）', dayCells >= 28 && dayCells <= 31, dayCells);

    if (calOpen) {
      // 日历标题必须是「YYYY年M月」，M 只能是 1..12。
      // 这里专门覆盖跨年：12 月点「>」看 1 月、1 月点「<」看 12 月。
      // 原实现模板里直接 `calMonth++` / `calMonth--`，会得到 12/-1 →
      // 标题「2026年13月」/「2026年0月」，ymd 拼成 2026-13-xx / 2026-00-xx，
      // 跟真实日期全对不上 → 那个月 0 天可选（翻页等于死路）。
      const calLabel = () => cdp.eval(`(() => {
        const s = [...document.querySelectorAll('span.text-sm.font-bold')]
          .map(n => (n.textContent || '').trim())
          .find(t => /^\\d+年\\d+月$/.test(t));
        return s || '';
      })()`);
      const calArrow = (which) => cdp.eval(`(() => {
        const span = [...document.querySelectorAll('span.text-sm.font-bold')]
          .find(s => /^\\d+年\\d+月$/.test((s.textContent || '').trim()));
        if (!span) return 'NO_SPAN';
        const btns = [...span.parentElement.querySelectorAll('button')];
        if (btns.length < 2) return 'NO_BTN';
        btns[${JSON.stringify(which)} === 'prev' ? 0 : btns.length - 1].click();
        return 'ok';
      })()`);
      const calEnabled = () => cdp.eval(`(() => {
        const grids = [...document.querySelectorAll('div.grid.grid-cols-7')];
        const last = grids[grids.length - 1];
        if (!last) return -1;
        return [...last.querySelectorAll('button')].filter(b => !b.disabled).length;
      })()`);
      const nSel = () => cdp.eval(`(() => {
        const m = document.body.innerText.match(/确定（(\\d+)天）/);
        return m ? Number(m[1]) : -1;
      })()`);

      const curLabel = `${nowD.getFullYear()}年${nowD.getMonth() + 1}月`;
      const nextRef = new Date(nowD.getFullYear(), nowD.getMonth() + 1, 1);
      const nextLabel = `${nextRef.getFullYear()}年${nextRef.getMonth() + 1}月`;
      const prevLabel = `${prevRef.getFullYear()}年${prevRef.getMonth() + 1}月`;

      const startLabel = await calLabel();
      check('日历默认停在当月', startLabel === curLabel,
        startLabel === curLabel ? `当前 ${curLabel}` : `${startLabel} ≠ ${curLabel}`);
      // ← 这一条在 12 月跑就是反向验证：没修之前是「2026年13月」
      const nextClick = await calArrow('next');
      await sleep(300);
      const afterNext = await calLabel();
      check('点「>」进下个月（跨年时年份要进位、月份 1..12）', nextClick === 'ok' && afterNext === nextLabel,
        afterNext === nextLabel ? `进到 ${nextLabel}` : `${nextClick} / ${afterNext} ≠ ${nextLabel}`);
      await calArrow('prev');
      await sleep(250);
      check('点「<」能回到当月', (await calLabel()) === curLabel, await calLabel());

      const all = await cdp.eval(CLICK_TEXT('全选当月'));
      check('「全选当月」点得动', all === 'ok', all);
      let multiShown = false;
      try {
        await waitFor(cdp, `/确定（\\d+天）/.test(document.body.innerText)`, 5000, '多选确认按钮');
        multiShown = true;
      } catch { /* 记失败 */ }
      const nDays = await nSel();
      // 夹具把数据钉在当月的 seedThisMonth 天（含今天），所以选中天数必须正好等于它
      check('「全选当月」选中的天数 == 当月有数据的天数', multiShown && nDays === seedThisMonth.length,
        `${nDays} vs ${seedThisMonth.length}`);

      await cdp.eval(CLICK_TEXT('清除'));
      await sleep(200);
      // 翻到上个月：格子必须真的对应上月日期（跨年时也不能变灰）
      await calArrow('prev');
      await sleep(300);
      check('点「<」进上个月（跨年时年份要退位）', (await calLabel()) === prevLabel, await calLabel());
      const prevEnabled = await calEnabled();
      check('上个月里「有数据的日子」是可点的', prevEnabled === seedPrevMonth.length,
        `${prevEnabled} vs ${seedPrevMonth.length}`);
      await cdp.eval(CLICK_TEXT('全选当月'));
      await sleep(300);
      const nPrev = await nSel();
      check('翻月后「全选当月」选中的就是上个月的那几天', nPrev === seedPrevMonth.length,
        `${nPrev} vs ${seedPrevMonth.length}`);

      const applied = await cdp.eval(CLICK_TEXT('确定（'));
      check('「确定」点得动', applied === 'ok', applied);
      const dateVal = await cdp.eval(`(() => {
        const el = [...document.querySelectorAll('input[placeholder="点击选择日期"]')][0];
        return el ? el.value : '';
      })()`);
      // 多选后输入框会显示成一段区间/多日期，绝不能是空的
      check('选完之后日期框显示出来了（不是空）', !!dateVal && dateVal.length > 3, JSON.stringify(dateVal));
    }

    const topFailures = [];
    excMark = exceptions.length;
    conMark = consoleErrors.length;
    for (const t of TOPTABS) {
      const clicked = await cdp.eval(CLICK_TEXT(t.label));
      if (clicked !== 'ok') { topFailures.push(`${t.label}: 找不到按钮`); continue; }
      let shown = false;
      try {
        await waitFor(cdp, `document.body.innerText.includes(${JSON.stringify(t.expect)})`,
          10000, `顶层标签 ${t.label}`);
        shown = true;
      } catch { /* 记失败 */ }
      const newExc = exceptions.slice(excMark);
      const newCon = consoleErrors.slice(conMark)
        .filter((s) => !/favicon|Failed to load resource/i.test(s));
      excMark = exceptions.length;
      conMark = consoleErrors.length;
      if (!shown) topFailures.push(`${t.label}: 没渲染`);
      if (newExc.length) topFailures.push(`${t.label}: 抛异常 ${newExc[0].slice(0, 60)}`);
      if (newCon.length) topFailures.push(`${t.label}: console error ${newCon[0].slice(0, 60)}`);
    }
    check('全局配置 / 用户管理 / 帮助 全部能打开且不报错', topFailures.length === 0,
      topFailures.join(' / '));

    // ── 阶段四·补：请求失败时不能报成功 ──
    // `fetch` 对 4xx/5xx 不抛异常。以前「保存并重启」不看状态码就直接写
    // 「✅ 已触发重启」，后端 500（配置写错）时用户照样看到成功。
    // 这里用 CDP 把 restart 接口改成返回 500，界面上必须出现失败提示。
    console.log('[7.5] 请求失败时界面必须说失败');
    {
      // 上一段停在「帮助」标签，先回房间管理；详情页还开着就先退出详情
      await cdp.eval(CLICK_TEXT('房间管理'));
      await sleep(300);
      if (await cdp.eval(`document.body.innerText.includes('返回房间列表')`)) {
        await cdp.eval(CLICK_TEXT('返回房间列表'));
        await sleep(200);
      }
      await waitFor(cdp, `document.body.innerText.includes('#${ROOM}')`, 8000, '回列表');
      await openRoom(cdp, ROOM);
      let failActive = true;
      cdp.on(async (m) => {
        if (!failActive) return;
        if (m.method !== 'Fetch.requestPaused') return;
        if (!m.params.request.url.includes('/restart')) {
          try { await cdp.send('Fetch.continueRequest', { requestId: m.params.requestId }); }
          catch (e) { /* ignore */ }
          return;
        }
        try {
          await cdp.send('Fetch.fulfillRequest', {
            requestId: m.params.requestId,
            responseCode: 500,
            responseHeaders: [{ name: 'Content-Type', value: 'application/json' }],
            body: Buffer.from(JSON.stringify({
              error: '启动失败：配置文件 rooms/x/config.yaml：anchor_uid 必须是数字',
            })).toString('base64'),
          });
        } catch (e) { /* ignore */ }
      });
      await cdp.send('Fetch.enable', { patterns: [{ urlPattern: '*/restart*' }] });
      // 点「机器人配置」里的「🔄 重启此机器人」——它走 restartSingleBot，
      // 正是以前会误报「✅ 已触发重启」的那条路径
      await cdp.eval(CLICK_TEXT('机器人配置'));
      await waitFor(cdp, `document.body.innerText.includes('重启此机器人')`, 10000, '机器人配置页');
      const clicked = await cdp.eval(CLICK_TEXT('重启此机器人'));
      check('「重启此机器人」点得动', clicked === 'ok', clicked);
      // ⚠️ 不能等 /失败/ ——「机器人配置」页上本来就有静态文字「设得过大时超长回复会发送失败」，
      // 那样的断言会立刻通过，等于什么都没测（这正是本轮修掉的一个假通过）。
      // 必须等这个动作专属的文案。
      let failedMsg = false;
      try {
        await waitFor(cdp,
          `document.body.innerText.includes('❌ 重启失败')`, 10000, '重启失败的提示');
        failedMsg = true;
      } catch { /* 记失败 */ }
      const bodyNow = await cdp.eval('document.body.innerText');
      check('**后端 500 时界面显示失败（不是「✅ 已触发重启」）**', failedMsg,
        bodyNow.includes('已触发重启') ? '仍然显示成功！' : '已显示失败');
      const failSeg = bodyNow.includes('❌')
        ? bodyNow.slice(bodyNow.indexOf('❌'), bodyNow.indexOf('❌') + 120)
        : '(界面上没有 ❌)';
      check('失败提示里带有后端给的原因',
        bodyNow.includes('anchor_uid') || bodyNow.includes('启动失败'), failSeg);
      failActive = false;
      await cdp.send('Fetch.disable').catch(() => {});
    }

    // ── 阶段五：退出登录必须真的注销 ──
    // 以前 doLogout 只写 `document.cookie='session=;max-age=0'`，
    // 而 cookie 是 httponly 的 —— 这行代码改不动它，token 一直有效到过期。
    console.log('[8] 退出登录');
    await cdp.eval(`(() => {
      const b = [...document.querySelectorAll('button')]
        .find(x => (x.textContent || '').includes('preview') && (x.textContent || '').includes('▾'));
      if (b) b.click();
      return 'ok';
    })()`);
    await sleep(300);
    const logoutClicked = await cdp.eval(CLICK_TEXT('退出登录'));
    check('找到「退出登录」', logoutClicked === 'ok', logoutClicked);
    await sleep(1500);
    const backToLogin = await cdp.eval(
      `!!document.querySelector('input[placeholder="账号"]')`);
    check('退回登录框', backToLogin);
    const afterLogout = await cdp.eval(
      `fetch('/api/rooms',{credentials:'include'}).then(r=>r.status)`);
    check('**服务端会话真的失效了**（不是只把界面藏起来）', afterLogout === 401, afterLogout);
    // 刷新一次确认没有「退出后又自己登回去」
    await cdp.send('Page.reload', { ignoreCache: true });
    await waitFor(cdp, `document.readyState === 'complete'`, 20000, '注销后刷新');
    await sleep(1200);
    check('注销后刷新仍停在登录框',
      await cdp.eval(`!!document.querySelector('input[placeholder="账号"]')`));
    // 换个账号登录时不能带着上一个人的用户名/房间列表
    check('注销后登录框是空的（没残留上一个用户名）',
      await cdp.eval(`(() => {
        const el = document.querySelector('input[placeholder="账号"]');
        return el ? el.value === '' : false;
      })()`));
    await login(cdp);
    await waitFor(cdp, `document.body.innerText.includes('#${ROOM}')`, 15000, '重新登录后房间列表');
    check('重新登录后能正常进入', true);

    check('全程没有未捕获的页面异常', exceptions.length === 0,
      exceptions.slice(0, 2).join(' | '));
    const hardConsole = consoleErrors.filter((s) => !/favicon|404|Failed to load resource/i.test(s));
    check('没有 JS console error', hardConsole.length === 0, hardConsole.slice(0, 2).join(' | '));
  } finally {
    try { cdp?.close(); } catch { /* ignore */ }
    if (KEEP) {
      console.log(`\n--keep：预览站 :${APP_PORT}，CDP :${CDP_PORT} 保持运行，自行清理`);
    } else {
      for (const pid of children.reverse()) await kill(pid);
      await sleep(300);
      fs.rmSync(PROFILE, { recursive: true, force: true });
    }
  }

  const failed = results.filter((r) => !r.ok);
  console.log('');
  if (failed.length) {
    console.log(`FAILED ${failed.length} 项: ${failed.map((f) => f.label).join(' / ')}`);
    return 1;
  }
  console.log(`UI DOM OK (${results.length} 项断言)`);
  return 0;
}

main().then((code) => process.exit(code)).catch((e) => {
  console.error('FAIL ' + (e && e.stack ? e.stack : e));
  process.exit(1);
});
