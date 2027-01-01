// 豆包签到「常驻预热浏览器」worker（只在 vivo proot Ubuntu 内运行）。
// 架构：按账号独立的 Chrome 进程 + 直连页面 WebSocket（与已验证可用的 doubao_browser_sign.mjs / sms_worker 同模型），
//       进程与 profile 目录物理隔离 Cookie；每个账号会话只冷启动一次，后续复用已就绪页面与 msToken/bdms。
// 资源约束：只保留 MAX_CHROME=1 个 Chrome（换账号先销毁旧 Chrome 再起新的，手机内存有限同时多开会拖慢到超时）；单 Chrome 闲置 5 分钟自动关闭清理；
//           整个 worker 连续 10 分钟无任何 warm/sign 请求自动退出并清理全部资源。
// 安全硬约束：
// 1) HTTP 只监听 127.0.0.1，强制 Authorization: Bearer <token>；token 由 0600 临时文件读入后立即删除；
// 2) 全局串行执行 sign，绝不并发对多个账号发写请求；
// 3) 每次 sign 校验页内 UID == expected_uid（不一致立即中止，0 写请求）；sessionid 不变则复用已核验 UID；
// 4) Fetch 出口硬闸：intercept_mode 非空时一律本地 fulfillRequest（0 字节外发）；正式模式必须同时带有效 a_bogus(>=20)
//    与 msToken 且未超过 deadlineAt，否则 failRequest 本地掐死；单次 sign 累计放行写请求 <= 1；
// 5) Cookie 只经 loopback 内存传递，绝不写磁盘、绝不打印到日志/响应；
// 6) dispatched_total 只统计真实放行到网络的 live checkin，供超时对账（0 增量 = 确认未发写）。
import http from 'node:http';
import crypto from 'node:crypto';
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const sleep = ms => new Promise(r => setTimeout(r, ms));

export function evaluateCheckinUrl(url) {
  try {
    const uo = new URL(url);
    const ab = uo.searchParams.get('a_bogus') || '';
    const ms = uo.searchParams.get('msToken') || '';
    return {
      ok: ab.length >= 20 && ms.length > 0,
      has_a_bogus: ab.length >= 20,
      ab_len: ab.length,
      has_msToken: ms.length > 0,
    };
  } catch {
    return { ok: false, has_a_bogus: false, ab_len: 0, has_msToken: false };
  }
}

function guardSelfTest() {
  const base = 'https://www.doubao.com/alice/ug/campaign/landing/checkin';
  const cases = [
    [`${base}?aid=497858&msToken=abc123&a_bogus=${'x'.repeat(196)}`, true],
    [`${base}?aid=497858&msToken=abc123`, false],
    [`${base}?aid=497858&msToken=abc123&a_bogus=short`, false],
    [`${base}?aid=497858&a_bogus=${'x'.repeat(196)}`, false],
    [`${base}?aid=497858`, false],
    ['not a url', false],
  ];
  for (const [u, expected] of cases) {
    if (evaluateCheckinUrl(u).ok !== expected) {
      process.stderr.write('GUARD_SELF_TEST_FAIL\n');
      process.exit(1);
    }
  }
  process.stdout.write('GUARD_SELF_TEST_OK cases=' + cases.length + '\n');
  process.exit(0);
}

if (process.argv.includes('--self-test-guard')) guardSelfTest();

function argVal(name, def) {
  const i = process.argv.indexOf(name);
  return i >= 0 && i + 1 < process.argv.length ? process.argv[i + 1] : def;
}

const cfgFile = String(argVal('--config-file', ''));
let token = '';
try {
  token = String(JSON.parse(fs.readFileSync(cfgFile, 'utf8')).token || '');
} catch {
  process.stderr.write('worker token config missing\n');
  process.exit(2);
}
try { fs.unlinkSync(cfgFile); } catch {}
if (!token || token.length < 16) process.exit(2);

const WORKER_IDLE_MS = Math.max(120000, Number(argVal('--idle-ms', '600000')) || 600000);
const CHROME_IDLE_MS = 5 * 60 * 1000;
const MAX_CHROME = 1;
const TAG = String(argVal('--tag', 'default'));
const STATE_FILE = String(argVal('--state-file', ''));

function writeSelfState(port) {
  if (!STATE_FILE) return;
  try {
    const tmp = STATE_FILE + '.tmp-' + process.pid;
    fs.writeFileSync(tmp, JSON.stringify({ port, token, tag: TAG, pid: process.pid }), { mode: 0o600 });
    fs.renameSync(tmp, STATE_FILE);
    try { fs.chmodSync(STATE_FILE, 0o600); } catch {}
  } catch (e) {
    log('STATE_WRITE_WARN:' + String(e && e.message || e).slice(0, 60));
  }
}

function clearSelfState() {
  if (!STATE_FILE) return;
  try {
    const cur = JSON.parse(fs.readFileSync(STATE_FILE, 'utf8'));
    if (cur && cur.tag === TAG) fs.unlinkSync(STATE_FILE);
  } catch {}
}
const CHROME = process.env.DB_SIGN_CHROME || '/home/zpq/apps/qr-bridge/chrome-linux-arm64/chrome';
const SCENE = 'pc_incentive_task_mvp_v3';
const HOME_PAGE = 'https://www.doubao.com/chat/';
const DETAIL_URL = 'https://www.doubao.com/alice/ug/campaign/v3/detail/?aid=497858&language=zh&device_platform=web&doubao_device_platform=web&web_platform=desktop';
const LAUNCH_URL = 'https://www.doubao.com/alice/user/launch?aid=497858&language=zh&device_platform=web&doubao_device_platform=web';

const procs = new Map(); // key -> session object
let globalDispatched = 0;
let busyCount = 0;
let lastActivity = Date.now();
let opTail = Promise.resolve();
let cleanedUp = false;

function log(line) {
  try { process.stdout.write(String(line) + '\n'); } catch {}
}

function enqueueOp(fn) {
  const run = opTail.then(fn, fn);
  opTail = run.catch(() => {});
  return run;
}

function cookieVal(cookie, name) {
  for (const part of String(cookie || '').split(';')) {
    const i = part.indexOf('=');
    if (i > 0 && part.slice(0, i).trim() === name) return part.slice(i + 1).trim();
  }
  return '';
}

function parseCookiePairs(cookie) {
  return String(cookie || '').split(';').map(s => s.trim()).filter(Boolean).map(kv => {
    const i = kv.indexOf('=');
    if (i <= 0) return null;
    return { name: kv.slice(0, i), value: kv.slice(i + 1), domain: '.doubao.com', path: '/', secure: true };
  }).filter(Boolean);
}

async function destroyProc(sess) {
  if (!sess) return;
  procs.delete(sess.key);
  try { if (sess.ws) sess.ws.close(); } catch {}
  if (sess.child) {
    try { process.kill(-sess.child.pid, 'SIGKILL'); } catch {}
    try { sess.child.kill('SIGKILL'); } catch {}
  }
  await sleep(250);
  if (sess.tmpDir) {
    try {
      for (const n of fs.readdirSync('/proc')) {
        if (!/^\d+$/.test(n) || Number(n) === process.pid) continue;
        try {
          const cmd = fs.readFileSync(`/proc/${n}/cmdline`, 'utf8');
          if (cmd.includes(sess.tmpDir)) process.kill(Number(n), 'SIGKILL');
        } catch {}
      }
    } catch {}
    try { fs.rmSync(sess.tmpDir, { recursive: true, force: true, maxRetries: 3, retryDelay: 200 }); } catch {}
  }
}

async function cleanupAll() {
  if (cleanedUp) return;
  cleanedUp = true;
  for (const s of Array.from(procs.values())) {
    await destroyProc(s);
  }
  procs.clear();
  clearSelfState();
}

async function createProc(key, cookie, timings) {
  const t0 = Date.now();
  // 超出 MAX_CHROME 时淘汰最久未使用的空闲会话
  while (procs.size >= MAX_CHROME) {
    const oldest = Array.from(procs.values()).sort((a, b) => (a.lastUsed || 0) - (b.lastUsed || 0))[0];
    if (!oldest) break;
    await destroyProc(oldest);
  }
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'db-signwork-'));
  const sess = {
    key, tmpDir, child: null, ws: null, wsSeq: 0, pend: new Map(),
    uid: '', sidVal: '', msToken: '', lastMsAt: 0, group: SCENE,
    lastAbAt: 0, bdmsReadyAt: 0, activeGate: null, lastUsed: Date.now(), dead: false,
  };
  sess.child = spawn(CHROME, [
    '--headless=new', '--no-sandbox', '--disable-dev-shm-usage', '--disable-gpu', '--no-first-run',
    '--no-default-browser-check', '--disable-blink-features=AutomationControlled',
    '--disable-background-timer-throttling', '--disable-backgrounding-occluded-windows', '--disable-renderer-backgrounding',
    '--remote-debugging-address=127.0.0.1', '--remote-debugging-port=0',
    `--user-data-dir=${tmpDir}`, '--window-size=1366,900', 'about:blank',
  ], { stdio: 'ignore', detached: true });

  sess.cdp = (method, params = {}, timeoutMs = 15000) => new Promise(resolve => {
    if (!sess.ws || sess.ws.readyState !== 1) return resolve(null);
    const id = ++sess.wsSeq;
    const t = setTimeout(() => {
      if (sess.pend.has(id)) { sess.pend.delete(id); resolve(null); }
    }, timeoutMs);
    sess.pend.set(id, m => { clearTimeout(t); resolve(m); });
    try { sess.ws.send(JSON.stringify({ id, method, params })); } catch {
      clearTimeout(t);
      if (sess.pend.has(id)) { sess.pend.delete(id); resolve(null); }
    }
  });
  sess.evalJs = async (expression, timeoutMs = 15000) => {
    const r = await sess.cdp('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true }, timeoutMs);
    return r && r.result && r.result.result ? r.result.result.value : null;
  };
  sess.evalFetch = async (bodyJs, pageMs = 6000, cdpMs = 9000) => {
    const expr = `(async () => {
      const ac = new AbortController();
      const timer = setTimeout(() => { try { ac.abort(); } catch (_) {} }, ${Number(pageMs)});
      try { ${bodyJs} } catch (e) { return {code: -1, thrown: String(e && e.message || e)}; }
      finally { clearTimeout(timer); }
    })()`;
    return sess.evalJs(expr, cdpMs);
  };

  const portFile = path.join(tmpDir, 'DevToolsActivePort');
  let pageWsUrl = '';
  for (let i = 0; i < 80; i++) {
    try {
      const txt = fs.readFileSync(portFile, 'utf8').split('\n');
      if (txt[0] && Number(txt[0]) > 0) {
        const targets = await (await fetch(`http://127.0.0.1:${Number(txt[0])}/json/list`)).json();
        const page = (targets || []).find(t => t.type === 'page');
        if (page && page.webSocketDebuggerUrl) { pageWsUrl = page.webSocketDebuggerUrl; break; }
      }
    } catch {}
    await sleep(150);
  }
  if (!pageWsUrl) {
    await destroyProc(sess);
    return null;
  }

  sess.ws = new WebSocket(pageWsUrl);
  sess.ws.addEventListener('message', ev => {
    let m = null;
    try { m = JSON.parse(ev.data); } catch { return; }
    if (m.id && sess.pend.has(m.id)) {
      const fn = sess.pend.get(m.id);
      sess.pend.delete(m.id);
      fn(m);
      return;
    }
    if (m.method === 'Network.requestWillBeSent') {
      const u = (m.params && m.params.request && m.params.request.url) || '';
      if (u.includes('/alice/') || u.includes('/passport/')) {
        try {
          if ((new URL(u).searchParams.get('a_bogus') || '').length >= 20) {
            sess.lastAbAt = Date.now();
          }
        } catch {}
      }
      return;
    }
    if (m.method === 'Fetch.requestPaused') {
      const { requestId, request } = m.params || {};
      const url = (request && request.url) || '';
      const send = (method, params) => {
        try { if (sess.ws && sess.ws.readyState === 1) sess.ws.send(JSON.stringify({ id: ++sess.wsSeq, method, params })); } catch {}
      };
      if (!url.includes('/alice/ug/campaign/landing/checkin')) {
        send('Fetch.continueRequest', { requestId });
        return;
      }
      const gate = sess.activeGate;
      if (!gate) {
        send('Fetch.failRequest', { requestId, errorReason: 'Aborted' });
        return;
      }
      const ev2 = evaluateCheckinUrl(url);
      gate.observed.push(ev2);
      if (gate.interceptMode) {
        const payload = gate.interceptMode === 'risk'
          ? { data: null, code: 710010702, msg: '系统错误', message: 'system error' }
          : { code: 0, msg: '', data: { checked_in: true, idempotent: false, reward_amount: 200, reward_status: 3 } };
        send('Fetch.fulfillRequest', {
          requestId, responseCode: 200,
          responseHeaders: [{ name: 'Content-Type', value: 'application/json' }],
          body: Buffer.from(JSON.stringify(payload), 'utf8').toString('base64'),
        });
        return;
      }
      if (!ev2.ok || gate.releasedCount >= 1 || (gate.deadlineAt && Date.now() > gate.deadlineAt)) {
        if (!ev2.ok) gate.guardBlocked = true;
        send('Fetch.failRequest', { requestId, errorReason: 'Aborted' });
        return;
      }
      gate.releasedCount += 1;
      gate.dispatched = true;
      globalDispatched += 1;
      log('SIGN_WORKER_DISPATCHED:1');
      send('Fetch.continueRequest', { requestId });
    }
  });
  sess.ws.addEventListener('close', () => {
    for (const [id, fn] of sess.pend) { clearTimeout(id); fn(null); }
    sess.pend.clear();
  });

  const opened = await new Promise(resolve => {
    const t = setTimeout(() => resolve(false), 10000);
    sess.ws.addEventListener('open', () => { clearTimeout(t); resolve(true); }, { once: true });
    sess.ws.addEventListener('error', () => { clearTimeout(t); resolve(false); }, { once: true });
  });
  if (!opened) {
    await destroyProc(sess);
    return null;
  }

  await sess.cdp('Page.enable', {}, 8000);
  await sess.cdp('Runtime.enable', {}, 8000);
  await sess.cdp('Network.enable', {}, 8000);
  await sess.cdp('Network.setBlockedURLs', { urls: ['*.png*', '*.jpg*', '*.jpeg*', '*.webp*', '*.gif*', '*.ico*', '*.woff*', '*.ttf*', '*.mp4*', '*.webm*'] }, 5000);
  await sess.cdp('Fetch.enable', { patterns: [{ urlPattern: '*landing/checkin*', requestStage: 'Request' }] }, 8000);
  const cookies = parseCookiePairs(cookie);
  await sess.cdp('Network.setCookies', { cookies }, 8000);
  await sess.cdp('Page.navigate', { url: HOME_PAGE }, 10000);
  // 等页面进入可执行状态再返回，避免冷启动瞬间页面上下文的 fetch 全部失败被误判成登录态问题
  for (let i = 0; i < 24; i++) {
    const rs = await sess.evalJs('document.readyState', 2000);
    if (rs === 'complete' || rs === 'interactive') break;
    await sleep(250);
  }

  procs.set(key, sess);
  if (timings) timings.chrome_spawn_ms = Date.now() - t0;
  return sess;
}

async function ensureAlive(sess, cookie) {
  if (sess && !sess.dead && sess.ws && sess.ws.readyState === 1 && sess.child && sess.child.exitCode === null) return true;
  await destroyProc(sess);
  return false;
}

async function ensureReadySession(key, cookie, timings) {
  let sess = procs.get(key) || null;
  if (sess && !(await ensureAlive(sess, cookie))) sess = null;
  if (!sess) {
    sess = await createProc(key, cookie, timings);
  } else {
    // 复用已有页面时把最新 Cookie 合并进去（sessionid 不变则 uid/msToken 缓存继续有效）
    const cookies = parseCookiePairs(cookie);
    if (cookies.length) await sess.cdp('Network.setCookies', { cookies }, 5000);
  }
  return sess;
}

async function verifyUid(sess, cookie, expectedUid) {
  const sid = cookieVal(cookie, 'sessionid');
  if (sess.uid && sess.sidVal === sid) {
    if (expectedUid && sess.uid !== String(expectedUid)) {
      return { err: { state: 'read_failed', code: -1, msg: `浏览器内登录 UID(${sess.uid}) 与目标 UID(${expectedUid}) 不一致，安全中止（0 写请求）` } };
    }
    return { uid: sess.uid };
  }
  // 必须区分「上游明确未登录」与「页面/网络瞬时失败」：后者绝不能判成 auth_expired 终态
  let lastReason = '';
  let explicitLoggedOut = 0;
  for (let i = 0; i < 5; i++) {
    const u = await sess.evalFetch(
      `try {
         const r = await fetch('https://www.doubao.com/passport/account/info/v2/?aid=497858', {credentials:'include', signal: ac.signal});
         let j = null; try { j = await r.json(); } catch (_) {}
         const d = (j && j.data) || {};
         const uid = String(d.user_id_str || d.user_id || d.uid || '');
         return {httpStatus: r.status, code: j ? j.code : null, msg: String((j && (j.msg || j.message)) || ''), uid};
       } catch (e) { return {thrown: String((e && e.message) || e)}; }`,
      5000, 8000);
    if (u && u.uid) {
      sess.uid = String(u.uid);
      sess.sidVal = sid;
      if (expectedUid && sess.uid !== String(expectedUid)) {
        return { err: { state: 'read_failed', code: -1, msg: `浏览器内登录 UID(${sess.uid}) 与目标 UID(${expectedUid}) 不一致，安全中止（0 写请求）` } };
      }
      return { uid: sess.uid };
    }
    if (u && u.httpStatus) {
      const jc = u.code === null || u.code === undefined ? 0 : Number(u.code);
      if ((u.httpStatus === 200 || u.httpStatus === 401 || u.httpStatus === 403) && (jc === 0 || jc === 710012001)) {
        explicitLoggedOut += 1;
      }
      lastReason = `passport HTTP ${u.httpStatus}` + (jc ? ` code=${jc}` : '') + (u.msg ? ` ${String(u.msg).slice(0, 40)}` : '');
    } else if (u && u.thrown) {
      lastReason = 'passport 请求异常 ' + String(u.thrown).slice(0, 60);
    } else {
      lastReason = 'passport 查询超时或无返回';
    }
    await sleep(1200);
  }
  if (explicitLoggedOut >= 2) {
    return { err: { state: 'auth_expired', code: 710012001, msg: '浏览器内登录态核查未返回有效 UID（' + lastReason + '；未发送写请求）' } };
  }
  return { err: { state: 'read_failed', code: -1, msg: '浏览器内登录态查询未完成（' + lastReason + '；瞬时失败，未发送写请求，可重试）' } };
}

async function fetchDetail(sess) {
  return sess.evalFetch(
    `try {
       const r = await fetch(${JSON.stringify(DETAIL_URL)}, {
         method: 'POST', credentials: 'include', headers: {'Content-Type': 'application/json', 'Agw-Js-Conv': 'str'},
         body: JSON.stringify({campaign_group_code: ${JSON.stringify(sess.group || SCENE)}}), signal: ac.signal
       });
       let j = null; try { j = await r.json(); } catch (_) {}
       if (!j || typeof j !== 'object') return {code: -1, httpStatus: r.status, thrown: 'HTTP ' + r.status + ' 非 JSON 响应'};
       const t = (j.data?.tasks || []).find(x => x.task_kind === 'daily_signin');
       return {code: j.code, httpStatus: r.status, hasTask: Boolean(t), checked: Boolean(t?.daily_checkin?.checked_in_today), reward: t?.daily_checkin?.reward?.reward_amount || 200};
     } catch (e) { return {code: -1, thrown: String((e && e.message) || e)}; }`,
    5000, 8000);
}

async function ensureMsToken(sess, forceLaunch) {
  const now = Date.now();
  if (!forceLaunch && sess.msToken && now - sess.lastMsAt < 8 * 60 * 1000) return true;
  const warm = await sess.evalFetch(
    `const r = await fetch(${JSON.stringify(LAUNCH_URL)}, {
       method: 'POST', credentials: 'include', headers: {'Content-Type': 'application/json'}, body: '{}', signal: ac.signal
     });
     const h = r.headers.get('x-ms-token') || '';
     const j = await r.json().catch(() => ({}));
     const ug = j?.data?.ug_campaign_info || {};
     return {code: 0, header_ms: h, group: ug.campaign_group_code || ''};`,
    7000, 10000);
  let ms = (warm && warm.header_ms) || '';
  if (!ms) {
    const ck = await sess.cdp('Network.getCookies', { urls: ['https://www.doubao.com/'] }, 4000);
    const list = (ck && ck.result && ck.result.cookies) || [];
    const found = list.find(x => x.name === 'msToken' && String(x.domain).includes('doubao.com') && x.value);
    if (found) ms = String(found.value);
  }
  if (ms) {
    sess.msToken = ms;
    sess.lastMsAt = Date.now();
    await sess.cdp('Network.setCookie', { name: 'msToken', value: ms, domain: '.doubao.com', path: '/', secure: true }, 4000);
  }
  if (warm && warm.group) sess.group = warm.group;
  return Boolean(sess.msToken);
}

// 复用 sms_worker 验证过的判据：探测页面 /alice/ 或 /passport/ 请求是否已带 a_bogus；就绪后缓存 60 秒
async function ensureBdms(sess, maxWaitMs = 15000) {
  const now0 = Date.now();
  if (sess.bdmsReadyAt && now0 - sess.bdmsReadyAt < 60000) return true;
  const end = now0 + maxWaitMs;
  while (Date.now() < end) {
    const prevAbAt = sess.lastAbAt || 0;
    await ensureMsToken(sess, true);
    await sleep(250);
    if ((sess.lastAbAt || 0) > prevAbAt) {
      sess.bdmsReadyAt = Date.now();
      return true;
    }
    // 页面自身脚本发起的已签名请求也会刷新 lastAbAt，快速二次确认
    await sleep(700);
    if (sess.lastAbAt && sess.lastAbAt > prevAbAt) {
      sess.bdmsReadyAt = Date.now();
      return true;
    }
  }
  return false;
}

async function handleWarm(body) {
  const t0 = Date.now();
  const cookie = String(body.cookie || '');
  const expectedUid = String(body.expected_uid || '');
  const key = String(body.account_key || crypto.createHash('sha256').update(cookieVal(cookie, 'sessionid') || cookie).digest('hex').slice(0, 16));
  if (!cookie) return { ok: false, state: 'auth_expired', msg: 'Cookie 为空' };
  const sess = await ensureReadySession(key, cookie, {});
  if (!sess) return { ok: false, state: 'read_failed', msg: '浏览器启动失败（0 写外发）' };
  const u = await verifyUid(sess, cookie, expectedUid);
  if (u.err) return { ok: false, ...u.err };
  const okMs = await ensureMsToken(sess, false);
  const okBdms = okMs ? await ensureBdms(sess, 12000) : false;
  sess.lastUsed = Date.now();
  return { ok: true, warm: Boolean(okMs && okBdms), bdms_ready: Boolean(okBdms), uid: sess.uid, total_ms: Date.now() - t0 };
}

async function handleSign(body) {
  const t0 = Date.now();
  const budgetMs = Math.max(20000, Math.min(65000, Number(body.budget_ms) || 50000));
  const deadlineAt = t0 + budgetMs;
  const timings = {};
  const cookie = String(body.cookie || '');
  const expectedUid = String(body.expected_uid || '');
  const key = String(body.account_key || crypto.createHash('sha256').update(cookieVal(cookie, 'sessionid') || cookie).digest('hex').slice(0, 16));
  const interceptMode = String(body.intercept_mode || '');

  let sess = await ensureReadySession(key, cookie, timings);
  if (!sess) return { state: 'read_failed', code: -1, msg: '预热浏览器启动失败（0 写外发）', dispatched: false, total_ms: Date.now() - t0 };
  sess.lastUsed = Date.now();

  let u = await verifyUid(sess, cookie, expectedUid);
  timings.uid_ms = Date.now() - t0;
  if (u.err && timings.chrome_spawn_ms) {
    // 新建会话首次没查到 UID 不直接判死（页面可能刚导航未水合），已含 5 次短重试，仍失败则安全中止
    return { ...u.err, dispatched: false, total_ms: Date.now() - t0 };
  }
  if (u.err) return { ...u.err, dispatched: false, total_ms: Date.now() - t0 };

  let pre = await fetchDetail(sess);
  timings.detail1_ms = Date.now() - t0 - (timings.uid_ms || 0);
  if (pre && pre.code === 0) {
    if (!pre.hasTask) return { state: 'no_task', code: 0, msg: '账号无每日签到任务', dispatched: false, total_ms: Date.now() - t0 };
    if (pre.checked) return { state: 'already', code: 0, msg: '浏览器内复查今日已签，未发送写请求', dispatched: false, total_ms: Date.now() - t0 };
  } else if (pre && pre.code === 710012001) {
    return { state: 'auth_expired', code: 710012001, msg: '浏览器内复查任务面板返回登录失效（未发送写请求）', dispatched: false, total_ms: Date.now() - t0, timings };
  } else if (!pre || pre.code === -1 || pre.thrown) {
    return { state: 'read_failed', code: -1, msg: '浏览器内复查任务面板无响应（瞬时失败，未发送写请求，可重试）：' + String((pre && (pre.thrown || ('code=' + pre.code))) || '空响应').slice(0, 80), dispatched: false, total_ms: Date.now() - t0, timings };
  }

  const tms = Date.now();
  const okMs = await ensureMsToken(sess, false);
  const okBdms = okMs ? await ensureBdms(sess, Math.max(3000, Math.min(12000, deadlineAt - Date.now() - 12000))) : false;
  timings.ms_bdms_ms = Date.now() - tms;
  if (!okBdms) {
    return { state: 'read_failed', code: -1, msg: '官网签名环境未就绪或 msToken 缺失（已放弃写请求，0 字节外发）', dispatched: false, total_ms: Date.now() - t0, timings };
  }
  if (!pre || pre.code !== 0) {
    pre = await fetchDetail(sess);
    if (!pre || pre.code !== 0) {
      return { state: 'read_failed', code: (pre && pre.code) || -1, msg: '浏览器内复查任务面板失败（未发送签到写请求）', dispatched: false, total_ms: Date.now() - t0, timings };
    }
  }
  if (pre.checked) return { state: 'already', code: 0, msg: '浏览器内复查今日已签，未发送写请求', dispatched: false, total_ms: Date.now() - t0 };

  // 单次写 dispatch：出口 Fetch 硬闸负责最终放行（双签名+截止时间+最多 1 个）
  const gate = { interceptMode, releasedCount: 0, deadlineAt, dispatched: false, guardBlocked: false, observed: [] };
  const tw = Date.now();
  sess.activeGate = gate;
  let writeRes = null;
  try {
    writeRes = await sess.evalFetch(
      `const params = new URLSearchParams({
          aid: '497858', language: 'zh', device_platform: 'web', doubao_device_platform: 'web', real_aid: '497858',
          web_platform: 'desktop', samantha_web: '1', region: 'CN', sys_region: 'CN',
          msToken: ${JSON.stringify(sess.msToken || '')}
        });
        const r = await fetch('https://www.doubao.com/alice/ug/campaign/landing/checkin?' + params.toString(), {
          method: 'POST', credentials: 'include',
          headers: {'Content-Type': 'application/json', 'Agw-Js-Conv': 'str'},
          body: JSON.stringify({scene: ${JSON.stringify(sess.group || SCENE)}}), signal: ac.signal
        });
        const txt = await r.text();
        let j = null; try { j = JSON.parse(txt); } catch (_) {}
        return {httpStatus: r.status, json: j};`,
      20000, 25000);
    await sleep(250);
  } finally {
    sess.activeGate = null;
  }
  timings.write_ms = Date.now() - tw;

  const meta = gate.observed.length ? gate.observed[gate.observed.length - 1] : { ok: false };
  const dispatched = Boolean(gate.dispatched);
  const ab_present = Boolean(meta.has_a_bogus);
  const ms_present = Boolean(meta.has_msToken);
  sess.lastUsed = Date.now();

  if (!interceptMode && (gate.guardBlocked || !meta.ok || !dispatched)) {
    return {
      state: 'read_failed', code: -1,
      msg: `本地签名守门拦截：${gate.guardBlocked ? 'Fetch 守门员 failRequest 掐死请求' : '请求未通过守门放行'}（ab=${ab_present}, ms=${ms_present}），0 字节发往豆包`,
      ab_present, ms_present, dispatched: false, total_ms: Date.now() - t0, timings,
    };
  }

  if (interceptMode) {
    const wcode = writeRes && writeRes.json ? writeRes.json.code : -1;
    if (interceptMode === 'success' && wcode === 0 && ab_present && ms_present) {
      return { state: 'intercept_ok', code: 0, msg: '拦截演练通过：请求在出口前被本地拦截，a_bogus 与 msToken 均已携带（零字节写包外发）', ab_present, ms_present, ab_len: meta.ab_len || 0, dispatched: false, total_ms: Date.now() - t0, timings };
    }
    if (interceptMode === 'risk') {
      return { state: 'risk_fused', code: 710010702, msg: '拦截演练(风控场景)：模拟 710010702 正确触发 risk_fused', ab_present, ms_present, dispatched: false, total_ms: Date.now() - t0, timings };
    }
    return { state: 'write_failed', code: wcode, msg: '拦截演练未满足双参数条件', ab_present, ms_present, dispatched: false, total_ms: Date.now() - t0, timings };
  }

  const code = writeRes && writeRes.json ? Number(writeRes.json.code) : -1;
  const msg = writeRes && writeRes.json ? String(writeRes.json.msg || writeRes.json.message || '') : '请求超时或非 JSON';
  const data = writeRes && writeRes.json && writeRes.json.data && typeof writeRes.json.data === 'object' ? writeRes.json.data : {};

  if (code === 710012001) return { state: 'auth_expired', code, msg, ab_present, ms_present, dispatched, total_ms: Date.now() - t0, timings };
  if (code === 710010702) {
    return { state: 'risk_fused', code, msg: msg || '710010702', ab_present, ms_present, dispatched, total_ms: Date.now() - t0, timings };
  }
  if (code === 0) {
    const tp = Date.now();
    for (let i = 0; i < 3; i++) {
      if (i) await sleep(1200);
      const post = await fetchDetail(sess);
      if (post && post.code === 0 && post.checked) {
        timings.post_ms = Date.now() - tp;
        if (data.idempotent === true) {
          return { state: 'already', code: 0, msg: '服务端幂等已签', reward: pre.reward || 200, ab_present, ms_present, dispatched, total_ms: Date.now() - t0, timings };
        }
        return { state: 'claimed', code: 0, msg: msg || 'ok', reward: Number(data.reward_amount || pre.reward || 200), ab_present, ms_present, dispatched, total_ms: Date.now() - t0, timings };
      }
    }
    timings.post_ms = Date.now() - tp;
    return { state: 'write_failed', code: -1, msg: 'checkin 返回成功但 detail 复查未确认已签', ab_present, ms_present, dispatched, total_ms: Date.now() - t0, timings };
  }
  return { state: 'write_failed', code: code || -1, msg: msg || `code=${code}`, ab_present, ms_present, dispatched, total_ms: Date.now() - t0, timings };
}

function readBody(req, limit = 128 * 1024) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let size = 0;
    req.on('data', c => {
      size += c.length;
      if (size > limit) { reject(new Error('body too large')); try { req.destroy(); } catch {} return; }
      chunks.push(c);
    });
    req.on('end', () => {
      try { resolve(JSON.parse(Buffer.concat(chunks).toString('utf8') || '{}')); } catch (e) { reject(e); }
    });
    req.on('error', reject);
  });
}

function sendJson(res, code, obj) {
  const body = JSON.stringify(obj);
  try {
    res.writeHead(code, { 'Content-Type': 'application/json; charset=utf-8', 'Content-Length': Buffer.byteLength(body) });
    res.end(body);
  } catch {}
}

const server = http.createServer(async (req, res) => {
  const auth = String(req.headers.authorization || '');
  const okAuth = auth.length === token.length + 7 && crypto.timingSafeEqual(Buffer.from(auth), Buffer.from('Bearer ' + token));
  if (!okAuth) return sendJson(res, 401, { ok: false, error: 'unauthorized' });
  try {
    if (req.method === 'GET' && req.url === '/health') {
      return sendJson(res, 200, {
        ok: true, tag: TAG, busy: busyCount, sessions: procs.size,
        chrome_procs: procs.size, dispatched_total: globalDispatched,
      });
    }
    if (req.method === 'POST' && req.url === '/shutdown') {
      sendJson(res, 200, { ok: true });
      setTimeout(async () => { await cleanupAll(); process.exit(0); }, 80);
      return;
    }
    if (req.method === 'POST' && req.url === '/cancel') {
      for (const s of procs.values()) {
        if (s.activeGate) s.activeGate.deadlineAt = 0;
      }
      return sendJson(res, 200, { ok: true, dispatched_total: globalDispatched });
    }
    if (req.method === 'POST' && req.url === '/warm') {
      lastActivity = Date.now();
      busyCount += 1;
      try {
        const body = await readBody(req);
        const out = await enqueueOp(() => handleWarm(body));
        lastActivity = Date.now();
        return sendJson(res, 200, out);
      } finally { busyCount -= 1; }
    }
    if (req.method === 'POST' && req.url === '/sign') {
      lastActivity = Date.now();
      busyCount += 1;
      try {
        const body = await readBody(req);
        const out = await enqueueOp(async () => {
          try { return await handleSign(body); }
          catch (e) {
            return { state: 'read_failed', code: -1, msg: 'worker 执行异常（未确认发写）: ' + String(e && e.message || e).slice(0, 80), dispatched: false };
          }
        });
        lastActivity = Date.now();
        return sendJson(res, 200, out);
      } finally { busyCount -= 1; }
    }
    return sendJson(res, 404, { ok: false, error: 'not found' });
  } catch (e) {
    return sendJson(res, 500, { ok: false, error: String(e && e.message || e).slice(0, 120) });
  }
});

process.on('SIGTERM', async () => { await cleanupAll(); process.exit(0); });
process.on('SIGINT', async () => { await cleanupAll(); process.exit(0); });
process.on('uncaughtException', () => {});
process.on('unhandledRejection', () => {});

// 资源清理定时器：空闲超过 5 分钟的 Chrome 单独关闭回收；整个 worker 超过 idleMs 无请求直接退出
setInterval(async () => {
  const now = Date.now();
  if (busyCount === 0 && now - lastActivity > WORKER_IDLE_MS) {
    await cleanupAll();
    process.exit(0);
    return;
  }
  if (busyCount === 0) {
    for (const s of Array.from(procs.values())) {
      if (now - (s.lastUsed || now) > CHROME_IDLE_MS) {
        await destroyProc(s);
      }
    }
  }
}, 15000);

server.listen(0, '127.0.0.1', () => {
  const addr = server.address();
  writeSelfState(addr.port);
  log('SIGN_WORKER_READY:' + JSON.stringify({ port: addr.port, tag: TAG, pid: process.pid }));
});
