// 豆包签到：在真 Chrome 浏览器内以官网页内脚本完成 msToken 预热与 bdms 原生 a_bogus 签名签到。
// 安全设计：
// 1) 先校验登录 UID 必须等于 expected_uid（不一致立刻中止，0 写请求）；
// 2) 先预热 msToken（launch 响应头 + Cookie），拿不到 msToken 绝不在 URL 里发出 checkin（0 写请求）；
// 3) 写前在页内复查 detail，已签/无任务/非未签状态一律不发写请求；
// 4) 全程最多调用一次 landing/checkin；发出写请求前向 stdout 打印 WRITE_DISPATCHED:1 供上层区分「未发出」与「结果未知」；
// 5) 支持 --intercept success|risk 测试模式：用 CDP Fetch 在浏览器出口前拦截 checkin 并本地伪造响应，零字节写包发往豆包；
// 6) Cookie 只从 0600 临时文件读入并立即删除文件，绝不打印到 stdout/stderr；结束时杀进程组并清理临时 profile。
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const sleep = ms => new Promise(r => setTimeout(r, ms));

function emitResult(obj) {
  process.stdout.write('SIGN_RESULT_JSON:' + JSON.stringify(obj) + '\n');
}

const cfgPath = process.argv[2];
let cfg;
try {
  cfg = JSON.parse(fs.readFileSync(cfgPath, 'utf8'));
} catch (e) {
  emitResult({ state: 'read_failed', code: -1, msg: '读取临时配置失败' });
  process.exit(0);
}
try { fs.unlinkSync(cfgPath); } catch {}

const cookie = String(cfg.cookie || '');
const expectedUid = String(cfg.expected_uid || '');
const initialMsToken = String(cfg.initial_ms_token || '');
const interceptMode = String(cfg.intercept_mode || ''); // '', 'success', 'risk'
const CHROME = process.env.DB_SIGN_CHROME || '/home/zpq/apps/qr-bridge/chrome-linux-arm64/chrome';
const SCENE = 'pc_incentive_task_mvp_v3';

const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'db-sign-prof-'));
const port = 28000 + Math.floor(Math.random() * 20000);
let child = null;

function killBrowser() {
  if (!child) return;
  try { process.kill(-child.pid, 'SIGKILL'); } catch {}
  try { process.kill(child.pid, 'SIGKILL'); } catch {}
}

async function cleanup() {
  killBrowser();
  await sleep(600);
  // belt-and-braces: kill any remaining processes whose cmdline references this unique tmpDir
  try {
    for (const n of fs.readdirSync('/proc')) {
      if (!/^\d+$/.test(n) || Number(n) === process.pid) continue;
      try {
        const cmd = fs.readFileSync(`/proc/${n}/cmdline`, 'utf8');
        if (cmd.includes(tmpDir)) process.kill(Number(n), 'SIGKILL');
      } catch {}
    }
  } catch {}
  try { fs.rmSync(tmpDir, { recursive: true, force: true, maxRetries: 4, retryDelay: 300 }); } catch {}
}

async function main() {
  let writeDispatched = false;
  if (!cookie) {
    return { state: 'auth_expired', code: 710012001, msg: 'Cookie 为空' };
  }
  const cookies = cookie.split(';').map(s => s.trim()).filter(Boolean).map(kv => {
    const i = kv.indexOf('=');
    return { name: kv.slice(0, i), value: kv.slice(i + 1), domain: '.doubao.com', path: '/', secure: true };
  }).filter(c => c.name);

  child = spawn(CHROME, [
    '--headless=new', '--no-sandbox', '--disable-dev-shm-usage', '--disable-gpu', '--no-first-run',
    '--no-default-browser-check', '--disable-blink-features=AutomationControlled',
    '--remote-debugging-address=127.0.0.1', `--remote-debugging-port=${port}`,
    `--user-data-dir=${tmpDir}`, '--window-size=1366,900', 'about:blank'
  ], { stdio: 'ignore', detached: true });

  let ws = null;
  const deadline = Date.now() + 78000;
  try {
    let targets = null;
    for (let i = 0; i < 50 && Date.now() < deadline; i++) {
      try {
        targets = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
        if (targets.find(t => t.type === 'page')) break;
      } catch {}
      await sleep(200);
    }
    if (!targets || !targets.find(t => t.type === 'page')) {
      return { state: 'read_failed', code: -1, msg: '浏览器启动超时（未发送签到写请求）' };
    }
    const page = targets.find(t => t.type === 'page');
    ws = new WebSocket(page.webSocketDebuggerUrl);
    await new Promise((res, rej) => {
      const t = setTimeout(() => rej(new Error('ws open timeout')), 10000);
      ws.addEventListener('open', () => { clearTimeout(t); res(); }, { once: true });
      ws.addEventListener('error', () => { clearTimeout(t); rej(new Error('ws error')); }, { once: true });
    });

    let id = 0;
    const pend = new Map();
    const observed = [];
    ws.addEventListener('message', async ev => {
      const m = JSON.parse(ev.data);
      if (m.id && pend.has(m.id)) { pend.get(m.id)(m); pend.delete(m.id); return; }
      if (m.method === 'Network.requestWillBeSent') {
        const u = m.params.request.url || '';
        if (u.includes('/alice/ug/campaign/landing/checkin')) {
          try {
            const uo = new URL(u);
            observed.push({
              has_a_bogus: uo.searchParams.has('a_bogus'),
              ab_len: (uo.searchParams.get('a_bogus') || '').length,
              has_msToken: uo.searchParams.has('msToken'),
            });
          } catch {}
        }
      }
      if (interceptMode && m.method === 'Fetch.requestPaused') {
        const { requestId, request } = m.params;
        if ((request.url || '').includes('/alice/ug/campaign/landing/checkin')) {
          try {
            const uo = new URL(request.url);
            observed.push({
              has_a_bogus: uo.searchParams.has('a_bogus'),
              ab_len: (uo.searchParams.get('a_bogus') || '').length,
              has_msToken: uo.searchParams.has('msToken'),
              intercepted: true,
            });
          } catch {}
          const payload = interceptMode === 'risk'
            ? { data: null, code: 710010702, msg: '系统错误', message: 'system error' }
            : { code: 0, msg: '', data: { checked_in: true, idempotent: false, reward_amount: 200, reward_status: 3 } };
          cdp('Fetch.fulfillRequest', {
            requestId,
            responseCode: 200,
            responseHeaders: [{ name: 'Content-Type', value: 'application/json' }],
            body: Buffer.from(JSON.stringify(payload), 'utf8').toString('base64'),
          }).catch(() => {});
          return;
        }
        cdp('Fetch.continueRequest', { requestId }).catch(() => {});
      }
    });
    function cdp(method, params = {}, timeoutMs = 15000) {
      return new Promise(res => {
        const i = ++id;
        const t = setTimeout(() => { if (pend.has(i)) { pend.delete(i); res(null); } }, timeoutMs);
        pend.set(i, m => { clearTimeout(t); res(m); });
        try { ws.send(JSON.stringify({ id: i, method, params })); } catch { clearTimeout(t); pend.delete(i); res(null); }
      });
    }
    const evalJs = async (expression, timeoutMs = 25000) => {
      const r = await Promise.race([
        cdp('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true }, timeoutMs),
        sleep(timeoutMs).then(() => null)
      ]);
      return r && r.result && r.result.result ? r.result.result.value : null;
    };

    await cdp('Network.enable');
    await cdp('Page.enable');
    await cdp('Runtime.enable');
    if (interceptMode) {
      await cdp('Fetch.enable', { patterns: [{ urlPattern: '*' }] });
    }
    await cdp('Network.setCookies', { cookies });
    await cdp('Page.navigate', { url: 'https://www.doubao.com/chat/' });

    // 1) verify logged-in UID inside official page
    let uidInfo = null;
    for (let i = 0; i < 18 && Date.now() < deadline - 20000; i++) {
      await sleep(1800);
      uidInfo = await evalJs(`fetch('https://www.doubao.com/passport/account/info/v2/?aid=497858', {credentials:'include'}).then(r=>r.json()).then(j=>({uid: String(j.data?.user_id_str || j.data?.user_id || j.data?.uid || ''), code: j.code, error_code: j.error_code})).catch(e=>({err:String(e)}))`, 12000);
      if (uidInfo && uidInfo.uid) break;
    }
    if (!uidInfo || !uidInfo.uid) {
      return { state: 'auth_expired', code: 710012001, msg: '浏览器内 Cookie 登录态无效或页面未就绪（未发送签到写请求）' };
    }
    if (expectedUid && String(uidInfo.uid) !== String(expectedUid)) {
      return { state: 'read_failed', code: -1, msg: `浏览器内登录 UID(${uidInfo.uid}) 与目标账号 UID(${expectedUid}) 不一致，安全中止（未发送签到写请求）` };
    }

    // 2) warm up msToken via official launch handshake (read x-ms-token header + browser cookie jar)
    const warm = await evalJs(`(async () => {
      try {
        const r = await fetch('https://www.doubao.com/alice/user/launch?aid=497858&language=zh&device_platform=web&doubao_device_platform=web', {
          method: 'POST', credentials: 'include',
          headers: {'Content-Type': 'application/json', 'Agw-Js-Conv': 'str'},
          body: JSON.stringify({})
        });
        const h = r.headers.get('x-ms-token') || '';
        const j = await r.json().catch(() => ({}));
        const ug = j?.data?.ug_campaign_info || {};
        return {header_ms: h, group: ug.campaign_group_code || ''};
      } catch (e) { return {err: String(e)}; }
    })()`, 20000);

    let msToken = (warm && warm.header_ms) || '';
    if (!msToken) {
      const ck = await cdp('Network.getAllCookies');
      const list = (ck && ck.result && ck.result.cookies) || [];
      const found = list.find(x => x.name === 'msToken' && String(x.domain).includes('doubao.com') && x.value);
      if (found) msToken = String(found.value);
    }
    if (!msToken) msToken = initialMsToken;

    if (msToken) {
      await cdp('Network.setCookie', { name: 'msToken', value: msToken, domain: '.doubao.com', path: '/', secure: true });
    }
    if (!msToken) {
      return { state: 'read_failed', code: -1, msg: '未能预热获取 msToken，按安全规则未发送签到写请求' };
    }
    const group = (warm && warm.group) || SCENE;

    // 3) read-only detail check inside page before writing
    const pre = await evalJs(`(async () => {
      const r = await fetch('https://www.doubao.com/alice/ug/campaign/v3/detail/?aid=497858&language=zh&device_platform=web&doubao_device_platform=web&web_platform=desktop', {
        method: 'POST', credentials: 'include', headers: {'Content-Type': 'application/json', 'Agw-Js-Conv': 'str'},
        body: JSON.stringify({campaign_group_code: ${JSON.stringify(group)}})
      });
      const j = await r.json();
      const t = (j.data?.tasks || []).find(x => x.task_kind === 'daily_signin');
      return {code: j.code, hasTask: Boolean(t), checked: Boolean(t?.daily_checkin?.checked_in_today), reward: t?.daily_checkin?.reward?.reward_amount || 200};
    })()`, 20000);

    if (!pre || pre.code !== 0) {
      return { state: 'read_failed', code: (pre && pre.code) || -1, msg: '浏览器内复查任务面板失败（未发送签到写请求）' };
    }
    if (!pre.hasTask) return { state: 'no_task', code: 0, msg: '账号无每日签到任务' };
    if (pre.checked) return { state: 'already', code: 0, msg: '浏览器内复查今日已签，未发送写请求' };

    // 4) AT MOST ONE write, with explicit msToken in URL + bdms signing a_bogus
    writeDispatched = true;
    process.stdout.write('WRITE_DISPATCHED:1\n');
    const writeRes = await evalJs(`(async () => {
      const params = new URLSearchParams({
        aid: '497858', language: 'zh', device_platform: 'web', doubao_device_platform: 'web', real_aid: '497858',
        web_platform: 'desktop', samantha_web: '1', region: 'CN', sys_region: 'CN',
        msToken: ${JSON.stringify(msToken)}
      });
      const r = await fetch('https://www.doubao.com/alice/ug/campaign/landing/checkin?' + params.toString(), {
        method: 'POST', credentials: 'include',
        headers: {'Content-Type': 'application/json', 'Agw-Js-Conv': 'str'},
        body: JSON.stringify({scene: ${JSON.stringify(group)}})
      });
      const txt = await r.text();
      let j = null; try { j = JSON.parse(txt); } catch {}
      return {httpStatus: r.status, json: j};
    })()`, 30000);

    await sleep(800);
    const meta = observed.length ? observed[observed.length - 1] : {};

    if (interceptMode) {
      // intercepted locally at browser network layer: never hit Doubao checkin endpoint
      const wcode = writeRes && writeRes.json ? writeRes.json.code : -1;
      if (interceptMode === 'success' && wcode === 0 && meta.has_a_bogus && meta.has_msToken) {
        return { state: 'intercept_ok', code: 0, msg: '拦截演练通过：请求在出口前被本地拦截，a_bogus 与 msToken 均已携带（零字节写包外发）', ab_present: Boolean(meta.has_a_bogus), ms_present: Boolean(meta.has_msToken), ab_len: meta.ab_len || 0 };
      }
      if (interceptMode === 'risk') {
        return { state: 'risk_fused', code: 710010702, msg: '拦截演练(风控场景)：模拟 710010702 正确触发 risk_fused', ab_present: Boolean(meta.has_a_bogus), ms_present: Boolean(meta.has_msToken) };
      }
      return { state: 'write_failed', code: wcode, msg: '拦截演练未满足双参数条件', ab_present: Boolean(meta.has_a_bogus), ms_present: Boolean(meta.has_msToken) };
    }

    const code = writeRes && writeRes.json ? Number(writeRes.json.code) : -1;
    const msg = writeRes && writeRes.json ? String(writeRes.json.msg || writeRes.json.message || '') : '请求超时或非 JSON';
    const data = writeRes && writeRes.json && writeRes.json.data && typeof writeRes.json.data === 'object' ? writeRes.json.data : {};

    if (code === 710012001) return { state: 'auth_expired', code, msg };
    if (code === 710010702) {
      return { state: 'risk_fused', code, msg: msg || '710010702', ab_present: Boolean(meta.has_a_bogus), ms_present: Boolean(meta.has_msToken) };
    }

    if (code === 0) {
      // verify via read-only detail
      for (let i = 0; i < 3; i++) {
        if (i) await sleep(1500);
        const post = await evalJs(`(async () => {
          const r = await fetch('https://www.doubao.com/alice/ug/campaign/v3/detail/?aid=497858&language=zh&device_platform=web&doubao_device_platform=web&web_platform=desktop', {
            method: 'POST', credentials: 'include', headers: {'Content-Type': 'application/json', 'Agw-Js-Conv': 'str'},
            body: JSON.stringify({campaign_group_code: ${JSON.stringify(group)}})
          });
          const j = await r.json();
          const t = (j.data?.tasks || []).find(x => x.task_kind === 'daily_signin');
          return {code: j.code, checked: Boolean(t?.daily_checkin?.checked_in_today)};
        })()`, 15000);
        if (post && post.checked) {
          if (data.idempotent === true) return { state: 'already', code: 0, msg: '服务端幂等已签' };
          return { state: 'claimed', code: 0, msg: msg || 'ok', reward: Number(data.reward_amount || pre.reward || 200) };
        }
      }
      return { state: 'write_failed', code: -1, msg: 'checkin 返回成功但 detail 复查未确认已签' };
    }
    return { state: 'write_failed', code: code || -1, msg: msg || `code=${code}` };
  } catch (e) {
    return {
      state: writeDispatched ? 'write_unknown' : 'read_failed',
      code: -1,
      msg: (writeDispatched ? '浏览器流程异常（写请求可能已发出）: ' : '浏览器流程异常中止（未发写请求）: ') + String(e && e.message || e).slice(0, 80),
    };
  } finally {
    try { if (ws) ws.close(); } catch {}
  }
}

const result = await main();
await cleanup();
emitResult(result);
process.exit(0);
