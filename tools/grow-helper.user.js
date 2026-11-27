// ==UserScript==
// @name         华为云成长中心助手
// @namespace    https://grow.developer.huaweicloud.com/
// @version      2.0.0
// @description  签到 + 云端实践(100分/周)与体验DevSpace(30分/天)全自动。跑在自己的浏览器里，会话天生有效。
// @match        https://grow.developer.huaweicloud.com/*
// @match        https://harmonybp.developer.huaweicloud.com/*
// @match        https://devstation.developer.huaweicloud.com/*
// @match        https://*.workspace.developer.huaweicloud.com/*
// @grant        GM_xmlhttpRequest
// @grant        GM_setValue
// @grant        GM_getValue
// @grant        GM_notification
// @connect      grow-dataset.developer.huaweicloud.com
// @connect      harmonybp.developer.huaweicloud.com
// @run-at       document-idle
// @noframes
// ==/UserScript==

(function () {
  'use strict';
  if (window.top !== window.self || window.__growHelper) return;
  window.__growHelper = true;

  const GROW = 'https://grow-dataset.developer.huaweicloud.com/api/v1/hdgrowservice';
  const HARMONY = 'https://harmonybp.developer.huaweicloud.com';
  const CASE_REPO = 'https://gitcode.com/harmony-practice-center/HarmonyOS-AtomSer-movie-seat-selection.git';
  const CYCLE = { DAILY: '每日', WEEKLY: '每周', MONTHLY: '每月', LIMIT: '一次性', UNLIMITED: '不限' };
  const HOST = location.hostname;
  const ON_GROW = HOST === 'grow.developer.huaweicloud.com';
  const ON_HARMONY = HOST === 'harmonybp.developer.huaweicloud.com';
  const ON_DEVSTATION = HOST === 'devstation.developer.huaweicloud.com';
  const ON_WORKSPACE = /\.workspace\.developer\.huaweicloud\.com$/.test(HOST);
  const UI = ON_GROW || ON_HARMONY;

  const logs = [];
  const state = { points: null, user: null, grow: [], harmony: [], error: null, at: null };

  /* ------------------------------------------------------------- 基础工具 */
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const log = (msg) => {
    const t = new Date().toLocaleTimeString('zh-CN', { hour12: false });
    logs.unshift(`${t}  ${msg}`);
    if (logs.length > 40) logs.pop();
    console.log('[grow-helper]', msg);
    render();
  };

  function flow() { return GM_getValue('flow', null); }
  function setFlow(o) { GM_setValue('flow', o); render(); }
  function flowStep() {
    const f = flow();
    if (!f || Date.now() - (f.at || 0) > 30 * 60 * 1000) return null;
    return f.step;
  }
  function periodKey() {
    const d = new Date();
    const t = new Date(d.getFullYear(), d.getMonth(), d.getDate());
    t.setDate(t.getDate() + 3 - ((t.getDay() + 6) % 7));
    const w = Math.floor((t - new Date(t.getFullYear(), 0, 4)) / 86400000 / 7) + 1;
    return `${d.getFullYear()}-W${String(w).padStart(2, '0')}`;
  }

  /* ------------------------------------------------------------- 网络 */
  function gmJson(method, url, data) {
    return new Promise((resolve, reject) => {
      GM_xmlhttpRequest({
        method, url, data: data ? JSON.stringify(data) : undefined,
        headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
        withCredentials: true, timeout: 20000,
        onload: (r) => {
          let json = null;
          try { json = JSON.parse(r.responseText); } catch (_) { /* 非 JSON */ }
          resolve({ status: r.status, json });
        },
        onerror: () => reject(new Error('网络错误（跨域可能被 WAF 拦）')),
        ontimeout: () => reject(new Error('请求超时')),
      });
    });
  }

  async function call(base, path, method = 'GET', body = null) {
    let status, json;
    if (location.origin === new URL(base).origin) {
      const r = await fetch(base + path, {
        method, credentials: 'include',
        headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
        body: body ? JSON.stringify(body) : undefined,
      });
      status = r.status;
      const text = await r.text();
      try { json = JSON.parse(text); } catch (_) { json = null; }
    } else {
      const r = await gmJson(method, base + path, body);
      status = r.status; json = r.json;
    }
    if (status === 401) throw new Error('未登录或登录已过期');
    if (json === null) throw new Error(`响应不是 JSON（HTTP ${status}，可能被风控拦截）`);
    if (status >= 400 || (json.code && json.code !== 0)) {
      throw new Error(`HTTP ${status} ${JSON.stringify(json).slice(0, 90)}`);
    }
    return json;
  }

  /* ------------------------------------------------------------- DOM 助手 */
  const norm = (s) => (s || '').replace(/\s+/g, '');

  function clickText(text, tags = 'button,a,div,span') {
    const want = norm(text);
    const els = [...document.querySelectorAll(tags)]
      .filter((e) => norm(e.textContent) === want && e.offsetParent !== null);
    const el = els[els.length - 1];
    if (!el) return false;
    el.click();
    return true;
  }

  function clickTextInCard(cardText, btnText) {
    const want = norm(btnText);
    const cards = [...document.querySelectorAll('button,a')].filter((b) => norm(b.textContent) === want);
    for (const b of cards) {
      let p = b.parentElement;
      for (let i = 0; i < 6 && p; i++, p = p.parentElement) {
        if (norm(p.textContent).includes(norm(cardText))) { b.click(); return true; }
      }
    }
    return false;
  }

  function setVal(sel, value) {
    const el = document.querySelector(sel);
    if (!el) return false;
    const setter = Object.getOwnPropertyDescriptor(el.constructor.prototype, 'value')?.set;
    if (setter) setter.call(el, value); else el.value = value;
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
    el.dispatchEvent(new Event('blur', { bubbles: true }));
    return true;
  }

  /* ------------------------------------------------------------- 业务读取 */
  async function loadGrow() {
    const info = (await call(GROW, '/user/info')).data || {};
    state.points = info.total_points;
    state.user = info.domain_name || info.iam_name || info.iam_id || '已登录';
    const t = await call(GROW, '/user/tasks', 'POST', { show: true, biz_type: 'opc', page_no: 1, page_size: 100 });
    state.grow = ((t.data || {}).records || []).map((x) => ({
      title: x.title, points: x.points, done: !!x.is_finish,
      cycle: CYCLE[x.cycle_type] || x.cycle_type || '周期', tag: x.task_tag,
    }));
  }

  async function harmonyTasks() {
    const t = await call(HARMONY, '/api/growth/tasks');
    return t.tasks || [];
  }

  async function loadHarmony() {
    state.harmony = (await harmonyTasks()).map((x) => ({
      title: x.name, points: x.points_hint,
      done: x.today_status === 'done' || x.record_status === 'done',
      cycle: x.period === 'WEEKLY' ? '每周' : '每日', tag: x.task_key,
    }));
  }

  async function practiceDone() {
    const t = await harmonyTasks();
    const x = t.find((i) => i.task_key === 'cloud-practice');
    return !!x && (x.today_status === 'done' || x.record_status === 'done');
  }

  async function refresh() {
    state.error = null;
    try { await loadGrow(); } catch (e) { state.error = '成长中心：' + e.message; }
    try { await loadHarmony(); } catch (e) { state.error = (state.error ? state.error + ' / ' : '') + '实践中心：' + e.message; }
    state.at = new Date().toLocaleTimeString('zh-CN', { hour12: false });
    render();
  }

  async function signin(manual) {
    const today = new Date().toLocaleDateString('sv-SE');
    if (!manual && GM_getValue('signDate') === today) return;
    if (!manual && state.error) return log('会话不可用，本次跳过签到');
    try {
      const r = (await call(GROW, '/user/sign-in', 'POST', {})).data || {};
      if (r.total_points === undefined) return log('签到未生效：' + JSON.stringify(r).slice(0, 80));
      GM_setValue('signDate', today);
      log(r.signed ? `签到：今日已签，总分 ${r.total_points}` : `签到成功 +${r.points}，总分 ${r.total_points}`);
      await refresh();
    } catch (e) { log('签到失败：' + e.message); }
  }

  /* ------------------------------------------------------------- 云端实践 */
  async function startPractice(manual) {
    if (!manual && GM_getValue('lite') !== true) return;
    try {
      if (await practiceDone()) { log('本周云端实践已完成，无需执行'); return; }
    } catch (e) { log('查任务失败：' + e.message); return; }

    const name = 'auto-' + periodKey().toLowerCase();
    setFlow({ step: 'enter', name, at: Date.now() });
    log('开始云端实践，尝试进入体验版…');
    if (!clickTextInCard('体验版', '立即进入')) {
      log('没找到「体验版 → 立即进入」按钮，请确认当前在 /cloud/version-select 页');
    }
  }

  async function stepOnDevstation() {
    if (!['enter', 'credential'].includes(flowStep())) return;
    log('已进入 devstation，处理临时凭据弹窗');
    for (let i = 0; i < 12; i++) {
      clickText('同意');
      await sleep(600);
    }
    setFlow({ ...flow(), step: 'workspace' });
    log('工作台加载中，下一步在 workspace 域自动执行');
  }

  async function stepOnWorkspace() {
    if (flowStep() !== 'workspace') return;
    const f = flow();
    log('workspace 就绪，开始新建项目 ' + f.name);
    for (let i = 0; i < 30; i++) {
      if (clickText('新建项目')) break;
      await sleep(1000);
    }
    await sleep(1800);
    const okName = setVal("input[placeholder='请输入项目名称']", f.name);
    const okDir = setVal("input[placeholder^='如 my-app']", f.name);
    const okRepo = setVal("input[placeholder^='https://gitcode.com/{yourOrg}']", CASE_REPO);
    log(`表单：名称=${okName} 目录=${okDir} 案例仓=${okRepo}`);
    if (!okName) { log('没找到项目名称输入框，请把当前页面截图发我'); return; }
    await sleep(400);
    if (!clickText('创建')) log('没点到「创建」按钮');
    setFlow({ ...f, step: 'verify', at: Date.now() });
    log('已提交创建，回实践中心页会自动确认');
  }

  async function stepVerify() {
    if (flowStep() !== 'verify') return;
    log('正在确认云端实践状态…');
    for (let i = 0; i < 12; i++) {
      try {
        if (await practiceDone()) {
          setFlow(null);
          log('✅ 云端实践已完成，100 分到账');
          try { GM_notification({ title: '云端实践完成', text: '本周 100 分已自动完成' }); } catch (_) { /* 忽略 */ }
          await refresh();
          return;
        }
      } catch (_) { /* 会话短暂异常，重试 */ }
      await sleep(5000);
    }
    log('暂未确认到 done；若一直不动，请看一下项目是否建成功');
  }

  /* ------------------------------------------------------------- 界面 */
  let shadow = null, box = null;

  function render() {
    if (!box) return;
    const rows = [];
    const section = (name, arr) => {
      if (!arr.length) return;
      rows.push(`<div class="sec">${name}</div>`);
      arr.forEach((x) => rows.push(
        `<div class="row"><span class="${x.done ? 'ok' : 'no'}">${x.done ? '✅' : '⬜'}</span>` +
        `<span class="tt" title="${x.tag || ''}">${x.title}</span>` +
        `<span class="pt">${x.cycle} ${x.points ?? ''}</span></div>`,
      ));
    };
    section('成长中心', state.grow);
    section('鸿蒙实践', state.harmony);

    const head = state.error
      ? `<div class="err">${state.error}</div>`
      : `<div class="who">${state.user || '…'} · <b>${state.points ?? '-'}</b> 分</div>`;
    const f = flow();
    const stepText = f ? `<div class="step">流程：${f.step} · ${f.name || ''}</div>` : '';

    box.innerHTML = `
      <div class="hd">成长中心助手 <span class="x" id="gh-hide">✕</span></div>
      ${head}${stepText}
      <div class="btns">
        <button id="gh-refresh">刷新</button>
        <button id="gh-sign">签到</button>
        <button id="gh-pr">云端实践</button>
      </div>
      <label class="opt"><input type="checkbox" id="gh-lite" ${GM_getValue('lite') === true ? 'checked' : ''}> 打开实践中心页时自动执行</label>
      ${rows.join('') || (state.error ? '<div class="row">—</div>' : '<div class="row">加载中…</div>')}
      <div class="sec">日志</div>
      <div class="logs">${logs.map((l) => `<div>${l}</div>`).join('') || '<div>—</div>'}</div>`;

    box.querySelector('#gh-refresh').onclick = (e) => { e.stopPropagation(); refresh(); };
    box.querySelector('#gh-sign').onclick = (e) => { e.stopPropagation(); signin(true); };
    box.querySelector('#gh-pr').onclick = (e) => { e.stopPropagation(); startPractice(true); };
    box.querySelector('#gh-lite').onchange = (e) => GM_setValue('lite', e.target.checked);
    box.querySelector('#gh-hide').onclick = (e) => {
      e.stopPropagation();
      box.style.display = 'none';
      shadow.querySelector('#gh-tab').style.display = 'inline-block';
    };
  }

  function mount() {
    const host = document.createElement('div');
    host.id = 'grow-helper-host';
    host.style.cssText = 'position:fixed;top:96px;right:16px;z-index:2147483000;';
    host.attachShadow({ mode: 'open' }).innerHTML = `
      <style>
        :host { all: initial; }
        .box { width: 276px; font: 12px/1.5 -apple-system,"Microsoft YaHei",sans-serif; color:#e8e8e8;
               background:#1c2532f2; border:1px solid #2f4155; border-radius:8px; box-shadow:0 6px 24px #0006;
               padding:8px 10px 10px; }
        .hd { display:flex; justify-content:space-between; font-weight:600; color:#8fd3ff; padding-bottom:4px; }
        .x { cursor:pointer; color:#8899aa; }
        .who { padding:2px 0 4px; }
        .who b { color:#ffd479; font-size:14px; }
        .step { color:#8ea6bd; font-size:11px; padding-bottom:4px; }
        .btns { display:flex; gap:6px; align-items:center; padding-bottom:6px; border-bottom:1px dashed #35495f; }
        .btns button { cursor:pointer; background:#25405c; color:#dce9f5; border:1px solid #3a5b7d;
                       border-radius:4px; padding:2px 8px; font-size:12px; }
        .btns button:hover { background:#2f5378; }
        .opt { display:flex; gap:4px; align-items:center; color:#93a7bb; font-size:11px; padding:4px 0; }
        .sec { margin-top:6px; color:#7fa8c9; font-size:11px; letter-spacing:.5px; }
        .row { display:flex; gap:4px; align-items:center; padding:1px 0; }
        .tt { flex:1; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
        .row .no { opacity:.55; }
        .pt { color:#8ea6bd; font-size:11px; }
        .err { color:#ff9c9c; padding:2px 0 6px; word-break:break-all; }
        .logs { max-height:96px; overflow:auto; color:#93a7bb; font-size:11px; }
        .tab { position:fixed; top:96px; right:16px; background:#1c2532f2; color:#8fd3ff; border:1px solid #2f4155;
               border-radius:6px; padding:3px 8px; cursor:pointer; font:12px sans-serif; }
      </style>
      <div class="box" id="gh-box"></div>
      <div class="box tab" id="gh-tab" style="display:none">成长中心助手</div>`;
    shadow = host.shadowRoot;
    box = shadow.querySelector('#gh-box');
    const tab = shadow.querySelector('#gh-tab');
    tab.onclick = () => { tab.style.display = 'none'; box.style.display = 'block'; };
    document.documentElement.appendChild(host);
    render();
  }

  /* ------------------------------------------------------------- 启动 */
  async function boot() {
    if (UI) {
      mount();
      log('脚本已加载（' + HOST + '）');
      await refresh().catch(() => {});
      if (ON_GROW) {
        const signed = state.grow.some((x) => x.tag === 'daily_login' && x.done);
        if (signed) log('今日签到已完成');
        else signin(false);
      }
      setInterval(refresh, 10 * 60 * 1000);
    }
    if (ON_DEVSTATION) await stepOnDevstation().catch((e) => console.warn(e));
    if (ON_WORKSPACE) await stepOnWorkspace().catch((e) => console.warn(e));
    if (ON_HARMONY) {
      await stepVerify().catch(() => {});
      if (GM_getValue('lite') === true) {
        await sleep(3000);
        await startPractice(false).catch(() => {});
      }
    }
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
