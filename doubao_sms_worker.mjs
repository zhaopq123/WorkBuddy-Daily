// 豆包手机号登录常驻浏览器工作进程（仅在登录会话期间按需存活，闲置 4 分钟或父进程退出自动销毁 Chrome）。
// 背景：发码与验码必须处在同一浏览器 CookieJar、同一域（www.doubao.com 同源）、同一设备指纹与 bdms 签名环境下，
// 否则一边 Python HTTP accounts.doubao.com 发码、一边浏览器 www.doubao.com 验码会因 Cookie 域/指纹不一致触发 2046。
// 协议：stdin 每行一个 JSON {"cmd":"ensure_ready"|"send"|"login"|"shutdown", ...}，
//       stdout 每行一条响应 "SMS_WORKER_RESP:{...json...}"（仅作内存管道传输，Cookie 绝不打印日志）。
// 测试模式：环境变量 SMS_WORKER_DRY=1 或命令携带 dry:true 时（单向锁存，置真后本进程终身有效），
// 用 CDP Fetch 在浏览器出口前对 send_code/sms_login 本地伪造响应（零包外发）。
// 不依赖 proot-distro 透传环境变量（proot-distro login 会清洗 env，命令内 dry 标志更可靠）。
import { spawn } from 'node:child_process';
import readline from 'node:readline';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

let dryFlag = process.env.SMS_WORKER_DRY === '1';
const CHROME = process.env.DB_SMS_CHROME || '/home/zpq/apps/qr-bridge/chrome-linux-arm64/chrome';
const IDLE_MS = Number(process.env.SMS_WORKER_IDLE_MS || 240000); // 默认 4 分钟闲置自动退出
const sleep = ms => new Promise(r => setTimeout(r, ms));

let child = null;
let ws = null;
let tmpDir = '';
const allTmpDirs = new Set();
let cdpPort = 0;
let msgId = 0;
const pend = new Map();
let bdmsReady = false;
let msToken = '';
let lastAb = false;
let pageLoaded = false;

// per-command network gate state (limits send_code and sms_login to at most ONE upstream request per command)
let curCmdName = '';
let cmdSendCount = 0;
let curAb = false, curMs = false;

function sendResp(obj) {
  const payload = Object.assign({}, obj || {});
  payload.dry = dryFlag;
  process.stdout.write('SMS_WORKER_RESP:' + JSON.stringify(payload) + '\n');
}

function killChromeNow() {
  if (!child) return;
  try { process.kill(-child.pid, 'SIGKILL'); } catch {}
  try { process.kill(child.pid, 'SIGKILL'); } catch {}
}

function wipeAllTmpDirs() {
  for (const d of allTmpDirs) {
    try { fs.rmSync(d, { recursive: true, force: true, maxRetries: 3, retryDelay: 200 }); } catch {}
  }
  allTmpDirs.clear();
  tmpDir = '';
}

let cleaning = false;
async function cleanupAndExit(code) {
  if (cleaning) return;
  cleaning = true;
  try { if (ws) ws.close(); } catch {}
  killChromeNow();
  await sleep(500);
  try {
    for (const n of fs.readdirSync('/proc')) {
      if (!/^\d+$/.test(n) || Number(n) === process.pid) continue;
      try {
        const cmd = fs.readFileSync(`/proc/${n}/cmdline`, 'utf8');
        if (cmd.includes('db-smswork-')) process.kill(Number(n), 'SIGKILL');
      } catch {}
    }
  } catch {}
  wipeAllTmpDirs();
  process.exit(code);
}

function cdp(method, params = {}, timeoutMs = 15000) {
  return new Promise(res => {
    if (!ws) return res(null);
    const i = ++msgId;
    const t = setTimeout(() => { if (pend.has(i)) { pend.delete(i); res(null); } }, timeoutMs);
    pend.set(i, m => { clearTimeout(t); res(m); });
    try { ws.send(JSON.stringify({ id: i, method, params })); } catch { clearTimeout(t); pend.delete(i); res(null); }
  });
}

const evalJs = async (expression, timeoutMs = 20000) => {
  const r = await Promise.race([
    cdp('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true }, timeoutMs),
    sleep(timeoutMs).then(() => null)
  ]);
  return r && r.result && r.result.result ? r.result.result.value : null;
};

async function getCsrfFromJar() {
  const ck = await cdp('Network.getAllCookies');
  const list = (ck && ck.result && ck.result.cookies) || [];
  const c = list.find(x => x.name === 'passport_csrf_token' && x.value);
  return c ? String(c.value) : '';
}

async function ensureReady() {
  if (ws && ws.readyState === 1 && pageLoaded && bdmsReady) {
    // quick liveness check (retry once before tearing down a healthy browser)
    let alive = await evalJs(`1 + 1`, 5000);
    if (alive !== 2) { await sleep(500); alive = await evalJs(`1 + 1`, 5000); }
    if (alive === 2) return { ok: true, ready: true, already_warm: true };
    console.error('[sms-worker] liveness failed twice, restarting chrome');
  } else {
    console.error(`[sms-worker] not warm: hasWs=${!!ws} rs=${ws && ws.readyState} pageLoaded=${pageLoaded} bdmsReady=${bdmsReady}`);
  }

  // clean any previous broken browser state
  if (child || ws) {
    try { if (ws) ws.close(); } catch {}
    killChromeNow();
    await sleep(500);
  }
  wipeAllTmpDirs();

  tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'db-smswork-'));
  allTmpDirs.add(tmpDir);
  cdpPort = 33000 + Math.floor(Math.random() * 12000);
  child = spawn(CHROME, [
    '--headless=new', '--no-sandbox', '--disable-dev-shm-usage', '--disable-gpu', '--no-first-run',
    '--no-default-browser-check', '--disable-blink-features=AutomationControlled',
    '--remote-debugging-address=127.0.0.1', `--remote-debugging-port=${cdpPort}`,
    `--user-data-dir=${tmpDir}`, '--window-size=1366,900', 'about:blank'
  ], { stdio: 'ignore', detached: true });

  ws = null; bdmsReady = false; pageLoaded = false;
  let targets = null;
  const bootDeadline = Date.now() + 20000;
  while (Date.now() < bootDeadline) {
    try {
      targets = await (await fetch(`http://127.0.0.1:${cdpPort}/json/list`)).json();
      if (targets.find(t => t.type === 'page')) break;
    } catch {}
    await sleep(200);
  }
  if (!targets || !targets.find(t => t.type === 'page')) {
    await cleanupAndExit(1);
    return { ok: false, error: '浏览器启动超时' };
  }

  ws = new WebSocket(targets.find(t => t.type === 'page').webSocketDebuggerUrl);
  await new Promise((res, rej) => {
    const t = setTimeout(() => rej(new Error('ws open timeout')), 10000);
    ws.addEventListener('open', () => { clearTimeout(t); res(); }, { once: true });
    ws.addEventListener('error', () => { clearTimeout(t); rej(new Error('ws error')); }, { once: true });
  });
  ws.addEventListener('close', () => { pageLoaded = false; bdmsReady = false; console.error('[sms-worker] cdp ws closed'); });
  ws.addEventListener('message', ev => {
    const m = JSON.parse(ev.data);
    if (m.id && pend.has(m.id)) { pend.get(m.id)(m); pend.delete(m.id); return; }
    if (m.method === 'Network.requestWillBeSent') {
      const u = (m.params.request && m.params.request.url) || '';
      if (u.includes('/alice/') || u.includes('/passport/')) {
        try {
          const ab = new URL(u).searchParams.get('a_bogus') || '';
          if (ab.length >= 20) { lastAb = true; bdmsReady = true; }
        } catch {}
      }
    }
    if (m.method === 'Fetch.requestPaused') {
      const { requestId, request } = m.params;
      const url = (request && request.url) || '';
      if (curCmdName && url.includes('/passport/web/')) {
        try {
          const uo = new URL(url);
          const ab = uo.searchParams.get('a_bogus') || '';
          curAb = ab.length >= 20;
          curMs = Boolean(uo.searchParams.get('msToken'));
        } catch {}
        cmdSendCount++;
        // hard limit: at most ONE upstream passport request per command (prevents duplicate SMS or duplicate login)
        if (cmdSendCount > 1) {
          cdp('Fetch.failRequest', { requestId, errorReason: 'Aborted' }).catch(() => {});
          return;
        }
        if (dryFlag) {
          const bodyObj = url.includes('send_code')
            ? { message: 'success', data: {} }
            : { message: 'success', data: {} };
          const headers = [{ name: 'Content-Type', value: 'application/json' }];
          if (url.includes('sms_login')) {
            headers.push({ name: 'Set-Cookie', value: 'sessionid=dry_sess_worker_cookie; Domain=.doubao.com; Path=/; Secure' });
          }
          cdp('Fetch.fulfillRequest', {
            requestId, responseCode: 200, responseHeaders: headers,
            body: Buffer.from(JSON.stringify(bodyObj), 'utf8').toString('base64'),
          }).catch(() => {});
          return;
        }
        cdp('Fetch.continueRequest', { requestId }).catch(() => {});
        return;
      }
      cdp('Fetch.continueRequest', { requestId }).catch(() => {});
    }
  });

  await cdp('Page.enable');
  await cdp('Runtime.enable');
  await cdp('Network.enable');
  await cdp('Fetch.enable', { patterns: [
    { urlPattern: '*passport/web/send_code/*', requestStage: 'Request' },
    { urlPattern: '*passport/web/sms_login/*', requestStage: 'Request' },
  ] });
  await cdp('Page.navigate', { url: 'https://www.doubao.com/chat/' });

  // warm up csrf cookie via official passport csrf endpoint in page context (no SMS sent)
  await evalJs(`fetch('/passport/safe/csrf_token/?aid=497858', {credentials:'include'}).then(r=>r.text()).catch(()=> '')`, 12000);

  // wait until bdms actively appends a_bogus on read-only launch probe (max ~35s on cold proot)
  const warmDeadline = Date.now() + 38000;
  while (Date.now() < warmDeadline) {
    lastAb = false;
    const r = await evalJs(`(async () => {
      try {
        const resp = await fetch('https://www.doubao.com/alice/user/launch?aid=497858&language=zh&device_platform=web&doubao_device_platform=web', {
          method: 'POST', credentials: 'include', headers: {'Content-Type': 'application/json'}, body: '{}'
        });
        const h = resp.headers.get('x-ms-token') || '';
        return h;
      } catch { return ''; }
    })()`, 12000);
    await sleep(500);
    if (r && !msToken) msToken = r;
    if (lastAb) { pageLoaded = true; bdmsReady = true; break; }
    await sleep(1500);
  }

  // csrf fallback
  let csrf = await getCsrfFromJar();
  if (!csrf) {
    await evalJs(`fetch('/passport/safe/csrf_token/?aid=497858', {credentials:'include'}).then(r=>r.text()).catch(()=> '')`, 10000);
  }
  pageLoaded = true;
  return { ok: true, ready: pageLoaded, bdms_ready: bdmsReady, csrf_present: Boolean(csrf || (await getCsrfFromJar())) };
}

async function doSend(msg) {
  const t0 = Date.now();
  const r = await ensureReady();
  const tEnsure = Date.now() - t0;
  if (!r.ok) return { http_status: 0, data: { message: 'error', data: { description: '浏览器预热失败' } } };
  const csrf = await getCsrfFromJar();
  const query = new URLSearchParams({ aid: '497858', language: 'zh', device_platform: 'web', doubao_device_platform: 'web', passport_jssdk_version: '4.4.6', passport_jssdk_type: 'normal' });
  if (msToken) query.set('msToken', msToken);
  const url = 'https://www.doubao.com/passport/web/send_code/?' + query.toString();

  curCmdName = 'send'; cmdSendCount = 0; curAb = false; curMs = false;
  try {
    const resp = await evalJs(`(async () => {
      try {
        const r = await fetch(${JSON.stringify(url)}, {
          method: 'POST', credentials: 'include',
          headers: { 'Content-Type': 'application/x-www-form-urlencoded', 'Accept': 'application/json, text/plain, */*', 'x-tt-passport-csrf-token': ${JSON.stringify(csrf)} },
          body: ${JSON.stringify(String(msg.form_string || ''))}
        });
        const t = await r.text();
        let j = null; try { j = JSON.parse(t); } catch {}
        return { httpStatus: r.status, data: j || { message: 'error', data: { description: t.slice(0, 100) || '非 JSON 响应' } } };
      } catch (e) {
        return { httpStatus: 0, data: { message: 'error', data: { description: '页内发码异常: ' + String(e && e.message || e) } } };
      }
    })()`, 25000);
    console.error(`[sms-worker] doSend totalMs=${Date.now() - t0} ensureMs=${tEnsure} warmReuse=${!!r.already_warm} ab=${curAb} ms=${curMs}`);
    return {
      http_status: (resp && resp.httpStatus) || 0,
      data: (resp && resp.data) || { message: 'error', data: { description: '发码响应超时或为空' } },
      ab_present: curAb, ms_present: curMs,
    };
  } finally {
    curCmdName = '';
  }
}

async function doLogin(msg) {
  const t0 = Date.now();
  const r = await ensureReady();
  const tEnsure = Date.now() - t0;
  if (!r.ok) return { http_status: 0, data: { message: 'error', data: { description: '浏览器预热失败' } }, cookie_header: '' };
  const csrf = await getCsrfFromJar();
  const query = new URLSearchParams({ aid: '497858', language: 'zh', device_platform: 'web', doubao_device_platform: 'web', passport_jssdk_version: '4.4.6', passport_jssdk_type: 'normal' });
  if (msToken) query.set('msToken', msToken);
  const url = 'https://www.doubao.com/passport/web/sms_login/?' + query.toString();

  curCmdName = 'login'; cmdSendCount = 0; curAb = false; curMs = false;
  try {
    const resp = await evalJs(`(async () => {
      try {
        const r = await fetch(${JSON.stringify(url)}, {
          method: 'POST', credentials: 'include',
          headers: { 'Content-Type': 'application/x-www-form-urlencoded', 'Accept': 'application/json, text/plain, */*', 'x-tt-passport-csrf-token': ${JSON.stringify(csrf)} },
          body: ${JSON.stringify(String(msg.form_string || ''))}
        });
        const t = await r.text();
        let j = null; try { j = JSON.parse(t); } catch {}
        return { httpStatus: r.status, data: j || { message: 'error', data: { description: t.slice(0, 100) || '非 JSON 响应' } } };
      } catch (e) {
        return { httpStatus: 0, data: { message: 'error', data: { description: '页内验证异常: ' + String(e && e.message || e) } } };
      }
    })()`, 25000);

    const tFetchDone = Date.now();
    await sleep(400);
    const ck = await cdp('Network.getAllCookies');
    console.error(`[sms-worker] doLogin totalMs=${Date.now() - t0} ensureMs=${tEnsure} fetchMs=${tFetchDone - t0 - tEnsure} cookieMs=${Date.now() - tFetchDone} warmReuse=${!!r.already_warm} ab=${curAb} ms=${curMs}`);
    const list = (ck && ck.result && ck.result.cookies) || [];
    const merged = {};
    list.filter(c => c.name && c.value && String(c.domain).endsWith('doubao.com')).forEach(c => {
      if (!(c.name in merged) || String(c.domain) === '.doubao.com') merged[c.name] = c.value;
    });
    const cookieHeader = Object.entries(merged).map(([k, v]) => `${k}=${v}`).join('; ');

    return {
      http_status: (resp && resp.httpStatus) || 0,
      data: (resp && resp.data) || { message: 'error', data: { description: '登录响应超时或为空' } },
      cookie_header: cookieHeader,
      ab_present: curAb, ms_present: curMs,
    };
  } finally {
    curCmdName = '';
  }
}

// stdin JSON-lines sequential dispatcher
let chain = Promise.resolve();
let idleTimer = null;
function touchIdle() {
  if (idleTimer) clearTimeout(idleTimer);
  idleTimer = setTimeout(() => { cleanupAndExit(0); }, IDLE_MS);
}

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
rl.on('line', line => {
  const s = line.trim();
  if (!s) return;
  touchIdle();
  chain = chain.then(async () => {
    let msg;
    try { msg = JSON.parse(s); } catch { sendResp({ ok: false, error: 'bad json' }); return; }
    // dry:true 单向锁存：只能把 worker 切到离线演练，绝不能把已处于 DRY 的 worker 切回真实外发
    if (msg && msg.dry === true) dryFlag = true;
    try {
      if (msg.cmd === 'ensure_ready') {
        const r = await ensureReady();
        sendResp(r);
      } else if (msg.cmd === 'send') {
        const r = await doSend(msg);
        sendResp(r);
      } else if (msg.cmd === 'login') {
        const r = await doLogin(msg);
        sendResp(r);
      } else if (msg.cmd === 'shutdown') {
        await cleanupAndExit(0);
      } else {
        sendResp({ ok: false, error: 'unknown cmd' });
      }
    } catch (e) {
      sendResp({ ok: false, http_status: 0, error: String(e && e.message || e).slice(0, 120) });
    }
    touchIdle();
  });
});
rl.on('close', () => { cleanupAndExit(0); });
process.on('SIGTERM', () => { cleanupAndExit(0); });
process.on('SIGINT', () => { cleanupAndExit(0); });
touchIdle();
sendResp({ ok: true, ready_worker: true });
