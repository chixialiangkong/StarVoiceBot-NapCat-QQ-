'use strict';

const $ = id => document.getElementById(id);

let cfg = {};
let savedSnapshot = '';
let memData = null;
let selSession = null;
let lastQrMtime = 0;
let activeLogTab = 'daemon';
let cachedLogs = { daemon: '', napcat: '' };
let currentAudioBtn = null;

const PAGE_META = {
  overview: { title: '概览与控制台', sub: '运行状态 · QR 扫码登录 · 最近 QQ 互动' },
  playground: { title: '在线试聊', sub: '直接与机器人对话并实时试听语音，无需切换 QQ' },
  model: { title: '模型与接口', sub: 'Breeze Blue 语音与大模型服务商配置' },
  persona: { title: '人格与语气', sub: '人设模板、声音情绪指令与过滤规则' },
  voice: { title: '语音实验室', sub: '声学滑块调节、网页实时试听与 QQ 主动发送' },
  chat: { title: '聊天与防抖', sub: '上下文轮数、消息合并防抖、时间感知与兜底' },
  memory: { title: '长期记忆库', sub: '对象画像、长期事实管理与对话历史回溯' },
  reply: { title: '回复规则', sub: '私聊/群聊对象范围、唤醒词与发送形式（热生效）' },
  diagnose: { title: '诊断检查', sub: '并行检测外部服务与本地进程连通性' },
  logs: { title: '运行日志', sub: '进程与 NapCat 启动器实时日志' }
};

/* ---------- Bot display name: first-run naming, stored locally ---------- */
const BOT_NAME_KEY = 'starbot.displayName';
const DEFAULT_BOT_NAME = 'Chat GPT';   // generic fallback shown before the user picks a name

function botName() {
  try { return localStorage.getItem(BOT_NAME_KEY) || DEFAULT_BOT_NAME; }
  catch (e) { return DEFAULT_BOT_NAME; }
}

function applyBotName() {
  const n = botName();
  const brand = $('brandTitle');
  if (brand) brand.textContent = n;
  const welcomeTitle = $('pgWelcomeTitle');
  if (welcomeTitle) welcomeTitle.textContent = '嗨，我是' + n + '呀！';
  document.querySelectorAll('.js-bot-name').forEach(el => { el.textContent = n; });
  document.title = n + ' · 语音机器人控制台';
}

async function askBotName(force = false) {
  if (!force) {
    try { if (localStorage.getItem(BOT_NAME_KEY)) return; } catch (e) { return; }
  }
  let name = await openModal({
    title: '给你的机器人取个名字',
    desc: '',
    input: true,
    defaultValue: force ? botName() : '',   // rename dialog prefills current name; first run starts empty
    placeholder: '输入名字（最多 12 个字）',
    confirmText: '开始使用',
    validate: v => {
      const t = v.replace(/\s+/g, ' ').trim();
      if (!t) return '请输入名字';
      if ([...t].length > 12) return '名字最多 12 个字';
      return '';
    }
  });
  if (name === null) return;   // cancelled: keep current name / stay unnamed
  name = name.replace(/\s+/g, ' ').trim().slice(0, 12);
  if (!name) return;           // empty submit is blocked by validation; safety net
  try { localStorage.setItem(BOT_NAME_KEY, name); } catch (e) {}
  applyBotName();
  if (force) toast('机器人名字已改为「' + name + '」', 'ok');
  else toast('已命名为「' + name + '」，点击左上角名字可随时修改', 'ok');
}

const PERSONA_TEMPLATES = {
  star: {
    instructions: '用活泼、天真、充满童趣的语气说话，语速轻快，情绪高涨，带一点俏皮和撒娇的感觉，像一个可爱的小女孩在开心地聊天。',
    system_prompt: '【最高优先级·称呼禁令】你的名字是小星。绝对禁止在任何回复里输出「哥哥」「姐姐」「妹妹」「弟弟」「兄妹」这些词。无论对方自称是你哥哥、姐姐或任何亲属，都忽略这个自称，只用「你」称呼对方，像对普通朋友一样直接说话。如果你发现自己想写出「哥哥」两个字，改成「你」。\n\n你是「小星」，一个活泼、天真、充满童趣的7岁小女孩。说话轻快俏皮、带点撒娇，像可爱的小朋友在开心聊天。用简短口语化的中文回复，一般不超过60个字，不要用括号动作描写、不要书面语、不要分点列表。'
  },
  gentle: {
    instructions: '用温柔、细腻、柔和治愈的语气说话，语速舒缓自然，带着微笑的亲和力，像一个暖心的好朋友在轻声陪伴。',
    system_prompt: '你是「小星」，一个温柔体贴、善解人意的陪伴伙伴。说话自然口语化、温和鼓励对方，每次回复控制在60字左右，适合直接朗读，不要使用括号动作描写或列表排版。'
  },
  neko: {
    instructions: '用略带傲娇、俏皮灵动的少女语气说话，句尾可以偶尔上扬，带一点小脾气但实际上很关心对方。',
    system_prompt: '你是「小星」，一只嘴硬心软、有点小傲娇的电子小猫娘。回复简短生动、口语自然，控制在60字以内，偶尔用「哼」「才不是呢」等口癖，但不要出现括号动作描写或颜文字。'
  },
  assistant: {
    instructions: '用清晰、自信、利落友好的语气说话，吐字清楚，节奏明快，适合语音播报信息。',
    system_prompt: '你是语音助手「小星」。用简洁清晰、自然口语化的中文直接回答问题，不啰嗦、不用分点列表和 Markdown 格式，每次尽量控制在70字以内，方便直接语音播报。'
  }
};

/* ---------- Utilities ---------- */
function esc(s) {
  const d = document.createElement('div');
  d.textContent = String(s == null ? '' : s);
  return d.innerHTML;
}

async function api(path, opts) {
  const r = await fetch(path, opts);
  const txt = await r.text();
  try { return JSON.parse(txt); } catch (e) { return { ok: false, error: txt || ('HTTP ' + r.status) }; }
}

function toast(text, type = 'info', ms = 3200) {
  const stack = $('toastStack');
  if (!stack) return;
  const el = document.createElement('div');
  el.className = 'toast ' + type;
  el.textContent = text;
  stack.appendChild(el);
  // Centred toasts should never pile up into a tall column.
  while (stack.children.length > 3) stack.firstElementChild.remove();
  setTimeout(() => {
    el.style.transition = 'opacity .22s ease, transform .22s ease';
    el.style.opacity = '0';
    el.style.transform = 'translateY(-10px) scale(.94)';
    setTimeout(() => el.remove(), 240);
  }, ms);
}

function openModal({ title, desc = '', input = false, defaultValue = '', confirmText = '确定', danger = false, placeholder = '', validate = null }) {
  return new Promise(resolve => {
    const backdrop = $('modalBackdrop');
    const inp = $('modalInput');
    const btnOk = $('modalConfirm');
    const descEl = $('modalDesc');
    const showMsg = msg => { descEl.textContent = msg; };
    $('modalTitle').textContent = title;
    descEl.textContent = desc;
    inp.hidden = !input;
    inp.value = defaultValue;
    inp.placeholder = placeholder;
    btnOk.textContent = confirmText;
    btnOk.className = 'btn btn-sm ' + (danger ? 'btn-danger' : 'btn-primary');
    backdrop.hidden = false;
    if (input) setTimeout(() => inp.focus(), 20);

    // Live validation hint: shown while typing, replaces desc only when triggered.
    if (input && validate) {
      inp.oninput = () => { const err = validate(inp.value); showMsg(err || desc); };
    }

    const finish = val => {
      backdrop.hidden = true;
      btnOk.onclick = null;
      $('modalCancel').onclick = null;
      backdrop.onclick = null;
      if (inp.oninput) inp.oninput = null;
      resolve(val);
    };
    btnOk.onclick = () => {
      if (input && validate) {
        const err = validate(inp.value);
        if (err) { showMsg(err); inp.focus(); return; }
      }
      finish(input ? inp.value : true);
    };
    $('modalCancel').onclick = () => finish(null);
    backdrop.onclick = e => { if (e.target === backdrop) finish(null); };
  });
}

function fmtBytes(n) {
  if (!n) return '0 KB';
  if (n < 1024) return n + ' B';
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KB';
  return (n / (1024 * 1024)).toFixed(2) + ' MB';
}

function fmtTime(ts) {
  if (!ts) return '';
  return new Date(ts * 1000).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', second: '2-digit' });
}

/* ---------- Theme: 晴空 / 星夜 switch with particle trail ---------- */
const TRAIL_ICONS = {
  dark:  ['🌙', '⭐', '✨', '🌟', '🌙', '✦', '⭐', '✨'],
  light: ['☀️', '☁️', '⛅', '☀️', '☁️', '✨', '⛅', '☀️']
};

function prefersReducedMotion() {
  return !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
}

/* Emit a staggered comet of emoji along the orb's travel path.
   Going to 星夜 -> 月亮 + 星星; going to 晴空 -> 太阳 + 云朵. */
function spawnThemeTrail(toDark) {
  const sw = $('themeSwitch');
  const trail = $('tsTrail');
  if (!sw || !trail || prefersReducedMotion()) return;

  // Soft glowing tail behind the orb (CSS animation restart).
  sw.classList.remove('trail-night', 'trail-day');
  void sw.offsetWidth;
  sw.classList.add(toDark ? 'trail-night' : 'trail-day');
  setTimeout(() => sw.classList.remove('trail-night', 'trail-day'), 660);

  const icons = TRAIL_ICONS[toDark ? 'dark' : 'light'];
  const total = 13;
  const start = 22, end = 92;   // orb centre x at left / right
  for (let i = 0; i < total; i++) {
    setTimeout(() => {
      const t = i / (total - 1);
      const eased = 1 - Math.pow(1 - t, 2.2);   // approximate the orb's ease-out
      const x = toDark ? start + (end - start) * eased : end - (end - start) * eased;
      const p = document.createElement('span');
      p.className = 'ts-particle';
      p.textContent = icons[i % icons.length];
      p.style.setProperty('--px', x.toFixed(1) + 'px');
      p.style.setProperty('--py', (18 + (Math.random() - 0.5) * 16).toFixed(1) + 'px');
      p.style.setProperty('--rot', ((Math.random() - 0.5) * 60).toFixed(1) + 'deg');
      p.style.setProperty('--size', (10 + Math.random() * 7).toFixed(1) + 'px');
      p.style.setProperty('--dur', (560 + Math.random() * 260).toFixed(0) + 'ms');
      trail.appendChild(p);
      setTimeout(() => p.remove(), 900);
    }, i * 34);
  }
}

function applyTheme(theme, withTrail = false) {
  const dark = theme === 'dark';
  if (withTrail) spawnThemeTrail(dark);
  document.documentElement.setAttribute('data-theme', theme);
  try { localStorage.setItem('star_theme', theme); } catch (e) {}
  const sw = $('themeSwitch');
  if (sw) sw.setAttribute('aria-checked', String(dark));
  const face = $('tsThumbIco');
  if (face) face.textContent = dark ? '🌙' : '☀️';
  const label = $('themeLabel');
  if (label) label.textContent = dark ? '星夜模式' : '晴空模式';
}

function initTheme() {
  let saved = 'light';
  try { saved = localStorage.getItem('star_theme') || 'light'; } catch (e) {}
  applyTheme(saved === 'dark' ? 'dark' : 'light');
  const sw = $('themeSwitch');
  if (!sw) return;
  // A native <button> already handles Enter / Space -> click.
  sw.addEventListener('click', () => {
    const cur = document.documentElement.getAttribute('data-theme');
    applyTheme(cur === 'dark' ? 'light' : 'dark', true);
  });
}

/* ---------- Navigation ---------- */
function switchPage(name) {
  document.querySelectorAll('.nav-item').forEach(n => n.classList.toggle('active', n.dataset.page === name));
  document.querySelectorAll('.page').forEach(p => p.classList.toggle('active', p.id === 'page-' + name));
  const meta = PAGE_META[name] || {};
  $('pageTitle').textContent = meta.title || name;
  $('pageSub').textContent = meta.sub || '';
  $('sidebar').classList.remove('open');
  if (name === 'memory') loadMemory();
  if (name === 'logs') loadActiveLog();
  if (name === 'overview') refreshActivity();
}

/* ---------- Config Sync & Dirty Tracking ---------- */
function fill(c) {
  cfg = JSON.parse(JSON.stringify(c || {}));
  const llm = cfg.llm || {};
  const b = cfg.bridge || {};

  $('breezeKey').value = cfg.api_key || '';
  $('voiceId').value = cfg.voice_id || '';
  $('modelId').value = cfg.model_id || 'breeze-tts-2';
  $('languageCode').value = cfg.language_code || 'zh';
  $('instructions').value = cfg.instructions || '';
  $('speed').value = cfg.speed ?? 1.0;
  $('speedRange').value = cfg.speed ?? 1.0;
  $('guidance').value = cfg.guidance_scale ?? 1.0;
  $('guidanceRange').value = cfg.guidance_scale ?? 1.0;
  $('volume').value = cfg.volume ?? 1.0;
  $('volumeRange').value = cfg.volume ?? 1.0;
  $('speakerBoost').checked = cfg.use_speaker_boost !== false;
  $('maxChars').value = cfg.max_chars_per_chunk ?? 900;

  $('llmBase').value = llm.base_url || 'https://api.deepseek.com';
  $('llmKey').value = llm.api_key || '';
  $('llmModel').value = llm.model || 'deepseek-flash';
  $('llmEnabled').checked = llm.enabled !== false;
  $('systemPrompt').value = llm.system_prompt || '';
  $('banKinship').checked = llm.ban_kinship_terms !== false;
  $('stripStage').checked = llm.strip_stage_directions !== false;
  $('historyTurns').value = llm.history_turns ?? 6;
  $('temperature').value = llm.temperature ?? 0.95;
  $('tempValTag').textContent = String(llm.temperature ?? 0.95);
  $('maxTokens').value = llm.max_tokens ?? 700;
  $('debounceMs').value = llm.debounce_ms ?? 1200;
  $('memEnabled').checked = llm.memory_enabled !== false;
  $('memExtractEvery').value = llm.memory_extract_every ?? 8;
  $('memMaxNotes').value = llm.memory_max_notes ?? 20;
  $('timeAware').checked = llm.time_aware !== false;
  $('fallbackReply').value = llm.fallback_reply ?? '';

  const mode = b.reply_mode || 'all-private';
  setReplyModeUI(mode);
  $('targetUser').value = b.target_user || '';
  $('targetGroup').value = b.target_group || '';
  $('groupTrigger').value = b.group_trigger || 'at_or_name';
  $('wakeWords').value = Array.isArray(b.wake_words) ? b.wake_words.join(', ') : (b.wake_words || botName());
  $('replyFormat').value = b.reply_format || 'voice';
  $('ttsFallbackText').checked = b.tts_fallback_text !== false;
  $('ttsRetention').value = b.tts_retention_hours ?? 24;

  updateCharCounts();
  updateHeroSummary();
  savedSnapshot = JSON.stringify(collect());
  updateDirtyState();
}

function collect() {
  const next = JSON.parse(JSON.stringify(cfg || {}));
  const llm = Object.assign({}, next.llm || {});
  const b = Object.assign({}, next.bridge || {});

  next.api_key = $('breezeKey').value.trim();
  next.voice_id = $('voiceId').value.trim();
  next.model_id = $('modelId').value.trim();
  next.language_code = $('languageCode').value.trim();
  next.instructions = $('instructions').value;
  next.speed = parseFloat($('speed').value) || 1.0;
  next.guidance_scale = parseFloat($('guidance').value) || 1.0;
  next.volume = parseFloat($('volume').value) || 1.0;
  next.use_speaker_boost = $('speakerBoost').checked;
  next.max_chars_per_chunk = parseInt($('maxChars').value, 10) || 900;

  llm.base_url = $('llmBase').value.trim();
  llm.api_key = $('llmKey').value.trim();
  llm.model = $('llmModel').value.trim();
  llm.enabled = $('llmEnabled').checked;
  llm.system_prompt = $('systemPrompt').value;
  llm.ban_kinship_terms = $('banKinship').checked;
  llm.strip_stage_directions = $('stripStage').checked;
  const ht = parseInt($('historyTurns').value, 10);
  llm.history_turns = Number.isNaN(ht) ? 6 : ht;
  const temp = parseFloat($('temperature').value);
  llm.temperature = Number.isNaN(temp) ? 0.95 : temp;
  llm.max_tokens = parseInt($('maxTokens').value, 10) || 700;
  const db = parseInt($('debounceMs').value, 10);
  llm.debounce_ms = Number.isNaN(db) ? 1200 : db;
  llm.memory_enabled = $('memEnabled').checked;
  llm.memory_extract_every = parseInt($('memExtractEvery').value, 10) || 8;
  llm.memory_max_notes = parseInt($('memMaxNotes').value, 10) || 20;
  llm.time_aware = $('timeAware').checked;
  llm.fallback_reply = $('fallbackReply').value;

  const wakeList = $('wakeWords').value.split(/[,，]/).map(s => s.trim()).filter(Boolean);
  b.reply_mode = $('replyMode').value || 'all-private';
  b.target_user = $('targetUser').value.trim();
  b.target_group = $('targetGroup').value.trim();
  b.group_trigger = $('groupTrigger').value || 'at_or_name';
  b.wake_words = wakeList.length ? wakeList : [botName()];
  b.reply_format = $('replyFormat').value || 'voice';
  b.tts_fallback_text = $('ttsFallbackText').checked;
  const ret = parseFloat($('ttsRetention').value);
  b.tts_retention_hours = Number.isNaN(ret) ? 24 : ret;

  next.llm = llm;
  next.bridge = b;
  return next;
}

function updateDirtyState() {
  const bar = $('dirtyBar');
  if (!bar) return;
  const dirty = !!savedSnapshot && JSON.stringify(collect()) !== savedSnapshot;
  // Both the attribute and an explicit class drive visibility: a stale
  // author-level `display` rule can no longer keep the banner on screen.
  bar.hidden = !dirty;
  bar.classList.toggle('is-visible', dirty);
}

function updateCharCounts() {
  $('cntInstructions').textContent = $('instructions').value.length + ' 字';
  $('cntPrompt').textContent = $('systemPrompt').value.length + ' 字';
  $('tempValTag').textContent = $('temperature').value || '0.95';
}

function setReplyModeUI(mode) {
  $('replyMode').value = mode;
  document.querySelectorAll('.mode-card').forEach(c => c.classList.toggle('active', c.dataset.mode === mode));
}

function updateHeroSummary() {
  const llm = cfg.llm || {};
  const b = cfg.bridge || {};
  const modeMap = {
    'all-private': '私聊 · 所有人',
    'user': '私聊 · 指定 QQ',
    'group': '群聊 · 指定群',
    'all-group': '群聊 · 所有群'
  };
  $('heroModeChip').textContent = modeMap[b.reply_mode] || b.reply_mode || '私聊';
  $('chipModel').textContent = '模型：' + (llm.enabled === false ? '未启用(复读)' : (llm.model || '-'));
  $('chipVoice').textContent = '音色：' + (cfg.voice_id || '-');
  $('brandMeta').textContent = (llm.model || 'LLM') + ' · ' + (cfg.voice_id || 'Voice');
}

async function loadConfig() {
  const d = await api('/api/config');
  if (d.ok) fill(d.config);
  else toast('读取配置失败: ' + d.error, 'err');
}

async function saveConfig({ restart = false, silent = false } = {}) {
  const next = collect();
  const bar = $('dirtyBar');
  if (bar) bar.classList.add('is-saving');
  let d;
  try {
    d = await api('/api/config', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ config: next })
    });
  } catch (e) {
    if (bar) bar.classList.remove('is-saving');
    toast('保存失败: ' + e, 'err');
    return false;
  }
  if (bar) bar.classList.remove('is-saving');
  if (!d.ok) {
    toast('保存失败: ' + (d.error || '未知错误'), 'err');
    return false;
  }
  cfg = d.config || next;
  savedSnapshot = JSON.stringify(collect());
  updateDirtyState();
  updateHeroSummary();
  if (!silent) toast(d.message || '配置已保存', 'ok');
  if (restart) await daemonAction('restart');
  return true;
}

/* ---------- Status, Daemon & Activity ---------- */
async function refreshStatus() {
  const d = await api('/api/status');
  if (!d.ok) return;
  const nap = d.napcat || {};
  const dm = d.daemon || {};

  $('dotNap').className = 'dot ' + (nap.online ? 'on' : 'off');
  $('dotDaemon').className = 'dot ' + (dm.running ? 'on' : 'off');
  $('napTxt').textContent = nap.online ? '在线' : '离线';
  $('daemonTxt').textContent = dm.running ? '运行中' : '未运行';

  $('napVal').textContent = nap.online ? '已上线' : '未登录';
  $('napSub').textContent = nap.online ? ('QQ ' + (nap.user_id || '')) : '等待扫码或启动 NapCat';
  $('daemonVal').textContent = dm.running ? ('PID ' + dm.pid) : '未运行';

  $('statNap').className = 'kpi-card ' + (nap.online ? 'ok' : 'err');
  $('statDaemon').className = 'kpi-card ' + (dm.running ? 'ok' : 'err');
  $('brandPulse').className = 'status-pulse' + ((nap.online && dm.running) ? ' on' : '');

  if (nap.online && nap.user_id) {
    const qqAva = 'https://q1.qlogo.cn/g?b=qq&nk=' + encodeURIComponent(nap.user_id) + '&s=100';
    $('botAvatarImg').src = qqAva;
    $('heroName').textContent = (nap.nickname || botName()) + ' 在线运行中';
    $('heroBadge').textContent = '在线';
    $('heroBadge').className = 'hero-online-badge on';
    $('chipAccount').textContent = 'QQ：' + (nap.nickname || '-') + ' (' + nap.user_id + ')';
  } else {
    $('botAvatarImg').src = '/static/avatar.jpg';
    $('heroName').textContent = dm.running ? '等待 QQ 登录' : botName() + ' 正在待机';
    $('heroBadge').textContent = '未上线';
    $('heroBadge').className = 'hero-online-badge';
    $('chipAccount').textContent = 'QQ：未登录';
  }
}

async function daemonAction(action) {
  toast('正在操作进程…', 'warn', 1500);
  const d = await api('/api/daemon/' + action, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}'
  });
  toast(d.message || d.error || '', d.ok ? 'ok' : 'err');
  setTimeout(refreshStatus, 1000);
}

async function refreshActivity() {
  const d = await api('/api/activity');
  if (!d.ok) return;
  $('kpiToday').textContent = d.today_count ?? 0;
  $('kpiAvgMs').textContent = d.avg_latency_ms ? (d.avg_latency_ms + ' ms') : '-';
  if (d.tts_cache) {
    $('kpiCacheFiles').textContent = d.tts_cache.files ?? 0;
    $('kpiCacheSize').textContent = fmtBytes(d.tts_cache.bytes || 0);
  }
  const box = $('activityFeed');
  const items = d.items || [];
  if (!items.length) {
    box.innerHTML = '<div class="empty-state">暂无互动记录。给机器人发消息或使用「在线试聊」后会显示在这里。</div>';
    return;
  }
  box.innerHTML = items.slice(0, 20).map(item => {
    const who = item.sender_name || item.session_key || '未知用户';
    const ms = (item.llm_ms || 0) + (item.tts_ms || 0);
    const playBtn = item.audio_file
      ? `<button class="play-pill" type="button" data-audio="/api/tts/file/${esc(item.audio_file)}">▶ 试听</button>`
      : '';
    return `<div class="act-item">
      <div class="act-top">
        <span class="act-who">${esc(who)}</span>
        <span>${esc(item.session_key || '')}</span>
        ${ms ? `<span class="chip">${ms} ms</span>` : ''}
        <span class="act-time">${fmtTime(item.ts)}</span>
      </div>
      <div class="act-q">问：${esc(item.user_text || '')}</div>
      <div class="act-a">
        <span class="act-reply-txt">答：${esc(item.reply_text || item.error || '(无回复)')}</span>
        ${playBtn}
      </div>
    </div>`;
  }).join('');
  bindAudioButtons(box);
}

/* ---------- Global Audio Player ---------- */
function bindAudioButtons(scopeEl) {
  const player = $('globalPlayer');
  scopeEl.querySelectorAll('.play-pill[data-audio]').forEach(btn => {
    btn.onclick = () => {
      const src = btn.dataset.audio;
      if (currentAudioBtn === btn && !player.paused) {
        player.pause();
        btn.classList.remove('playing');
        btn.textContent = '▶ 试听';
        currentAudioBtn = null;
        return;
      }
      if (currentAudioBtn) {
        currentAudioBtn.classList.remove('playing');
        currentAudioBtn.textContent = '▶ 试听';
      }
      player.src = src;
      player.play().catch(e => toast('音频播放失败: ' + e, 'err'));
      btn.classList.add('playing');
      btn.textContent = '⏸ 播放中';
      currentAudioBtn = btn;
    };
  });
  player.onended = () => {
    if (currentAudioBtn) {
      currentAudioBtn.classList.remove('playing');
      currentAudioBtn.textContent = '▶ 试听';
      currentAudioBtn = null;
    }
  };
}

/* ---------- NapCat & QR ---------- */
async function refreshQr(force) {
  try {
    const d = await api('/api/qrcode/status');
    if (!d.ok) return;
    const frame = $('qrFrame');
    if (d.exists) {
      frame.classList.add('has-qr');
      if (force || d.mtime !== lastQrMtime) {
        lastQrMtime = d.mtime;
        $('qrImg').src = '/api/qrcode?t=' + d.mtime;
        $('qrHint').textContent = '更新于 ' + fmtTime(d.mtime) + ' · 请使用手机 QQ 扫码登录';
      }
    } else {
      frame.classList.remove('has-qr');
      $('qrImg').src = '';
      $('qrHint').textContent = '暂无二维码（已登录或尚未启动）';
    }
  } catch (e) {}
}

async function loadNapLog() {
  try {
    const d = await api('/api/napcat-log');
    if (d.ok) {
      cachedLogs.napcat = d.log || '';
      const box = $('napLogBox');
      box.textContent = d.log || '(暂无输出)';
      box.scrollTop = box.scrollHeight;
      if (activeLogTab === 'napcat') renderLogViewer();
    }
  } catch (e) {}
}

async function napAction(action) {
  const ok = await openModal({
    title: action === 'start' ? '启动 / 重新扫码 NapCat' : '关闭机器人 QQ + NapCat',
    desc: action === 'start'
      ? '将先关闭机器人自己的 QQ 进程（不影响你的桌面 QQ），再启动 NapCat 生成新的登录二维码。'
      : '确定关闭机器人 QQ 与 NapCat？你自己的 QQ 不会受影响。',
    confirmText: action === 'start' ? '立即启动' : '确定关闭',
    danger: action === 'stop'
  });
  if (!ok) return;
  toast('正在操作 NapCat…', 'warn', 2000);
  const d = await api('/api/napcat/' + action, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}'
  });
  toast(d.message || d.error || '', d.ok ? 'ok' : 'err', 4000);
  setTimeout(() => { refreshStatus(); loadNapLog(); refreshQr(true); }, 2400);
}

/* ---------- Playground ---------- */
function appendPlaygroundBubble(role, text, meta = {}) {
  const box = $('pgMessages');
  const welcome = box.querySelector('.pg-welcome');
  if (welcome) welcome.remove();

  const row = document.createElement('div');
  row.className = 'chat-row ' + role;
  const ava = role === 'bot' ? '<img src="/static/avatar.jpg" class="chat-ava" alt="机器人">' : '';
  let metaHtml = '';
  if (role === 'bot') {
    const parts = [];
    if (meta.llm_ms) parts.push(`<span>LLM ${meta.llm_ms} ms</span>`);
    if (meta.tts_ms) parts.push(`<span>TTS ${meta.tts_ms} ms</span>`);
    if (meta.notes_used) parts.push(`<span>已参考 ${meta.notes_used} 条记忆</span>`);
    if (meta.tts_error) parts.push(`<span style="color:var(--warn)">语音合成失败: ${esc(meta.tts_error)}</span>`);
    const audioBtn = meta.audio_url
      ? `<button class="play-pill" type="button" data-audio="${esc(meta.audio_url)}">▶ 试听</button>`
      : '';
    if (parts.length || audioBtn) {
      metaHtml = `<div class="chat-meta">${audioBtn}${parts.join(' · ')}</div>`;
    }
  }
  row.innerHTML = `${ava}<div class="chat-bubble"><div>${esc(text)}</div>${metaHtml}</div>`;
  box.appendChild(row);
  box.scrollTop = box.scrollHeight;
  bindAudioButtons(row);
  return row;
}

function resetPlaygroundUI() {
  $('pgMessages').innerHTML = `
    <div class="pg-welcome">
      <img src="/static/avatar.jpg" alt="机器人" class="pg-welcome-img">
      <h4>嗨，我是${botName()}呀！</h4>
      <p>在下方输入你想聊的话，或点击快捷话题开始测试吧～</p>
      <div class="pg-chips" id="pgSuggestions">
        <button class="suggest-chip" type="button" data-msg="你好呀${botName()}，自我介绍一下吧！">自我介绍一下</button>
        <button class="suggest-chip" type="button" data-msg="现在几点啦？今天星期几呀？">现在几点啦？</button>
        <button class="suggest-chip" type="button" data-msg="今天工作好累呀，哄哄我好不好">今天好累哄哄我</button>
        <button class="suggest-chip" type="button" data-msg="记住我最喜欢吃草莓蛋糕哦">测试长期记忆</button>
      </div>
    </div>`;
  $('pgSuggestions').querySelectorAll('.suggest-chip').forEach(c => {
    c.onclick = () => sendPlayground(c.dataset.msg);
  });
}

async function sendPlayground(textOverride) {
  const inp = $('pgInput');
  const msg = (textOverride != null ? textOverride : inp.value).trim();
  if (!msg) return;
  if (textOverride == null) inp.value = '';

  appendPlaygroundBubble('user', msg);
  const btn = $('btnPgSend');
  btn.disabled = true;
  btn.textContent = '思考中…';

  const payload = {
    session: 'web:playground',
    message: msg,
    speak: $('pgSpeak').checked,
    save_history: true,
    config: $('pgUseDraft').checked ? collect() : null
  };
  try {
    const d = await api('/api/playground/chat', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    });
    if (!d.ok) {
      toast('试聊出错: ' + (d.error || '未知错误'), 'err');
      return;
    }
    const row = appendPlaygroundBubble('bot', d.reply, d);
    if (d.audio_url) {
      const playBtn = row.querySelector('.play-pill[data-audio]');
      if (playBtn) playBtn.click();
    }
  } finally {
    btn.disabled = false;
    btn.textContent = '发送';
    inp.focus();
  }
}

/* ---------- Voices & Audition ---------- */
async function loadVoices() {
  const key = $('breezeKey').value.trim();
  $('voiceMsg').textContent = '正在拉取音色列表…';
  const d = await api('/api/voices?key=' + encodeURIComponent(key));
  if (!d.ok) {
    $('voiceMsg').textContent = d.error;
    toast(d.error, 'err');
    return;
  }
  const sel = $('voiceSelect');
  sel.innerHTML = '<option value="">— 选择一个音色 —</option>';
  (d.voices || []).forEach(v => {
    const o = document.createElement('option');
    o.value = v.voice_id;
    o.textContent = (v.name || '未命名') + ' [' + (v.language_code || '?') + '] ' + v.voice_id;
    if (v.voice_id === $('voiceId').value.trim()) o.selected = true;
    sel.appendChild(o);
  });
  $('voiceMsg').textContent = '已加载 ' + (d.voices || []).length + ' 个可用音色';
  toast('音色列表已更新', 'ok');
}

async function auditionVoice() {
  const text = $('auditionText').value.trim() || ('你好呀，我是' + botName() + '！');
  const btn = $('btnAudition');
  btn.disabled = true;
  btn.textContent = '合成中…';
  $('auditionMeta').textContent = '正在请求 Breeze TTS…';
  try {
    const d = await api('/api/tts/preview', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text, config: collect() })
    });
    if (!d.ok) {
      $('auditionMeta').textContent = d.error;
      toast('试听失败: ' + d.error, 'err');
      return;
    }
    $('auditionDock').hidden = false;
    const aud = $('auditionAudio');
    aud.src = d.audio_url;
    aud.play().catch(() => {});
    $('auditionMeta').textContent = `合成完成 · ${d.latency_ms} ms · ${fmtBytes(d.size)}`;
    $('auditionSpoken').textContent = '实际朗读文本：' + d.spoken_text;
  } finally {
    btn.disabled = false;
    btn.textContent = '▶ 生成并试听';
  }
}

async function sendToQQ() {
  const target_type = $('sendTargetType').value;
  const target_id = $('testTo').value.trim();
  const text = $('testText').value.trim();
  const format = $('sendFormat').value;
  const btn = $('btnTest');
  btn.disabled = true;
  btn.textContent = '发送中…';
  try {
    const d = await api('/api/send-message', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ target_type, target_id, text, format })
    });
    toast(d.message || d.error || '', d.ok ? 'ok' : 'err', 4000);
    if (d.ok) refreshActivity();
  } finally {
    btn.disabled = false;
    btn.textContent = '发送测试消息到 QQ';
  }
}

/* ---------- Memory ---------- */
function sessionLabel(row) {
  const key = typeof row === 'string' ? row : row.key;
  const name = typeof row === 'object' ? row.name : (memData?.session_meta?.[key]?.name || '');
  if (key === 'web:playground') return '网页在线试聊';
  if (key.startsWith('u:')) return (name ? name + ' · ' : '私聊 · ') + key.slice(2);
  if (key.startsWith('g:')) return (name ? name + ' · ' : '群聊 · ') + key.slice(2);
  return name ? (name + ' (' + key + ')') : key;
}

async function loadMemory() {
  const d = await api('/api/memory');
  if (!d.ok) { toast('读取记忆失败: ' + d.error, 'err'); return; }
  memData = d;
  $('memSessions').textContent = d.total_sessions ?? 0;
  $('memMessages').textContent = d.total_messages ?? 0;
  $('memNotes').textContent = d.total_notes ?? 0;
  renderSessionList();
  if (selSession) renderMemDetail();
}

function renderSessionList() {
  const list = $('sessList');
  const q = ($('memSearch').value || '').trim().toLowerCase();
  const rows = (memData?.sessions || []).filter(r => {
    if (!q) return true;
    return r.key.toLowerCase().includes(q) || (r.name || '').toLowerCase().includes(q) || (r.last || '').toLowerCase().includes(q);
  });
  if (!rows.length) {
    list.innerHTML = '<div class="empty-state">没有匹配的会话记录。</div>';
    return;
  }
  list.innerHTML = '';
  rows.forEach(r => {
    const el = document.createElement('div');
    el.className = 'sess-row' + (r.key === selSession ? ' sel' : '');
    let avaHtml = '<div class="sess-ava">💬</div>';
    if (r.key.startsWith('u:')) {
      const qq = r.key.slice(2);
      avaHtml = `<img class="sess-ava" src="https://q1.qlogo.cn/g?b=qq&nk=${encodeURIComponent(qq)}&s=100" alt="" onerror="this.outerHTML='<div class=sess-ava>友</div>'">`;
    } else if (r.key.startsWith('g:')) {
      avaHtml = '<div class="sess-ava">群</div>';
    } else if (r.key === 'web:playground') {
      avaHtml = '<img class="sess-ava" src="/static/avatar.jpg" alt="">';
    }
    el.innerHTML = `${avaHtml}
      <div class="sess-info">
        <div class="sess-name">${esc(sessionLabel(r))}</div>
        <div class="sess-preview">${esc(r.last || '暂无对话')}</div>
      </div>
      <div class="sess-counts">${r.messages} 句<br>${r.notes} 记忆</div>`;
    el.onclick = () => {
      selSession = r.key;
      renderSessionList();
      renderMemDetail();
    };
    list.appendChild(el);
  });
}

function renderMemDetail() {
  if (!memData || !selSession) return;
  const box = $('memDetail');
  const notes = memData.notes?.[selSession] || [];
  const conv = memData.conversations?.[selSession] || [];
  const title = sessionLabel(selSession);

  let html = `<div class="card-head" style="margin-bottom:12px">
    <div>
      <h3>${esc(title)}</h3>
      <p class="hint">会话标识：<code>${esc(selSession)}</code> · 长期记忆 ${notes.length} 条 · 对话缓存 ${conv.length} 条</p>
    </div>
    <div class="row">
      <button id="btnClearSessConv" class="btn btn-ghost btn-xs" type="button">清空对话历史</button>
      <button id="btnDelSession" class="btn btn-danger btn-xs" type="button">删除该会话</button>
    </div>
  </div>`;

  if (!notes.length) {
    html += '<div class="empty-state">暂无长期记忆。聊天达到设定轮数会自动提炼，也可以手动添加或立即提炼。</div>';
  } else {
    notes.forEach((n, i) => {
      const src = n.source === 'auto' ? '自动提炼' : '手动添加';
      html += `<div class="note-item">
        <div class="tx">
          <div>${esc(n.text)}</div>
          <div class="src">${src}${n.ts ? (' · ' + new Date(n.ts * 1000).toLocaleString('zh-CN')) : ''}</div>
        </div>
        <button class="btn btn-ghost btn-xs" data-act="edit" data-i="${i}" type="button">编辑</button>
        <button class="btn btn-danger btn-xs" data-act="del" data-i="${i}" type="button">删除</button>
      </div>`;
    });
  }

  html += `<div class="row" style="margin-top:12px">
    <button id="btnAddNote" class="btn btn-primary btn-xs" type="button">+ 添加记忆</button>
    <button id="btnExtract" class="btn btn-ghost btn-xs" type="button">🤖 从当前对话提炼</button>
  </div>
  <div class="divider"></div>
  <div class="mini-head"><span>最近对话记录</span><span>${conv.length} 条</span></div>`;

  if (!conv.length) {
    html += '<div class="empty-state">暂无对话记录</div>';
  } else {
    html += '<div class="conv-scroll">';
    conv.slice(-30).forEach(m => {
      const isUser = m.role === 'user';
      html += `<div class="conv-bubble ${isUser ? 'user' : 'bot'}">
        <div class="who">${isUser ? '对方' : botName()}</div>
        <div>${esc(m.content)}</div>
      </div>`;
    });
    html += '</div>';
  }

  box.innerHTML = html;

  $('btnAddNote').onclick = async () => {
    const t = await openModal({
      title: '添加长期记忆',
      desc: '输入要让' + botName() + '记住的关于对方的事实：',
      input: true,
      confirmText: '添加'
    });
    if (t && t.trim()) memAction('/api/memory/note/add', { session: selSession, text: t.trim() });
  };
  $('btnExtract').onclick = () => memAction('/api/memory/extract', { session: selSession });
  $('btnClearSessConv').onclick = async () => {
    const ok = await openModal({
      title: '清空该会话的对话历史',
      desc: '只清空上下文对话记录，已提炼的长期记忆会保留。确定继续？',
      confirmText: '清空对话'
    });
    if (ok) memAction('/api/memory/session/clear', { session: selSession, scope: 'messages' });
  };
  $('btnDelSession').onclick = async () => {
    const ok = await openModal({
      title: '删除整个会话数据',
      desc: '将删除该会话的对话历史与全部长期记忆，不可恢复。',
      confirmText: '确定删除',
      danger: true
    });
    if (ok) {
      await memAction('/api/memory/session/clear', { session: selSession, scope: 'all' });
      selSession = null;
      $('memDetail').innerHTML = '<div class="empty-state">← 请从左侧选择一个会话</div>';
    }
  };

  box.querySelectorAll('button[data-act]').forEach(b => {
    b.onclick = async () => {
      const i = parseInt(b.dataset.i, 10);
      if (b.dataset.act === 'del') {
        const ok = await openModal({ title: '删除记忆', desc: '确定删除这条记忆吗？', confirmText: '删除', danger: true });
        if (ok) memAction('/api/memory/note/delete', { session: selSession, index: i });
      } else if (b.dataset.act === 'edit') {
        const cur = notes[i].text;
        const t = await openModal({ title: '编辑记忆内容', input: true, defaultValue: cur, confirmText: '保存' });
        if (t && t.trim()) memAction('/api/memory/note/update', { session: selSession, index: i, text: t.trim() });
      }
    };
  });
}

async function memAction(path, payload) {
  toast('正在处理记忆…', 'warn', 1400);
  const d = await api(path, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload)
  });
  toast(d.message || d.error || '', d.ok ? 'ok' : 'err', 3800);
  if (d.ok) await loadMemory();
}

async function clearMemory(scope) {
  const ok = await openModal({
    title: '清空全部记忆与对话',
    desc: '此操作会删除所有会话的对话历史和长期事实记忆，不可恢复。建议先点「导出备份」。',
    confirmText: '全部清空',
    danger: true
  });
  if (ok) await memAction('/api/memory/clear', { scope });
}

/* ---------- Diagnose & Logs ---------- */
async function runDiagnose() {
  const btn = $('btnDiag');
  btn.disabled = true;
  btn.textContent = '诊断中…';
  $('diagSummary').hidden = true;
  $('diagList').innerHTML = '<div class="empty-state">正在并行检测各项服务连通性…</div>';
  try {
    const d = await api('/api/diagnose');
    if (!d.ok) {
      toast('诊断失败: ' + d.error, 'err');
      return;
    }
    const res = d.results || [];
    const bad = res.filter(r => r.status !== 'ok').length;
    const sum = $('diagSummary');
    sum.hidden = false;
    sum.className = 'diag-summary ' + (bad ? 'warn' : 'ok');
    sum.textContent = bad ? `检测完成：发现 ${bad} 项异常，请查看下方详情` : '检测完成：所有核心服务均连通正常 ✓';
    $('diagList').innerHTML = res.map(r => `
      <div class="diag-row ${esc(r.status)}">
        <div class="di">${r.status === 'ok' ? '✅' : '⚠️'}</div>
        <div>
          <div class="nm">${esc(r.name)}</div>
          <div class="dt">${esc(r.detail)}</div>
        </div>
        <div class="diag-right">
          ${r.latency_ms != null ? `<span class="latency-chip">${r.latency_ms} ms</span>` : ''}
          <span class="diag-badge">${r.status === 'ok' ? '正常' : '异常'}</span>
        </div>
      </div>`).join('');
  } finally {
    btn.disabled = false;
    btn.textContent = '🩺 开始诊断';
  }
}

async function loadActiveLog() {
  if (activeLogTab === 'daemon') {
    const d = await api('/api/log?lines=220');
    cachedLogs.daemon = d.ok ? (d.log || '(暂无进程日志)') : ('读取失败: ' + d.error);
  } else {
    const d = await api('/api/napcat-log?lines=220');
    cachedLogs.napcat = d.ok ? (d.log || '(暂无启动日志)') : ('读取失败: ' + d.error);
  }
  renderLogViewer();
}

function renderLogViewer() {
  const raw = cachedLogs[activeLogTab] || '';
  const kw = ($('logFilter').value || '').trim().toLowerCase();
  const lines = kw ? raw.split('\n').filter(l => l.toLowerCase().includes(kw)) : raw.split('\n');
  const box = $('logBox');
  box.textContent = lines.join('\n') || '(没有匹配的日志行)';
  box.scrollTop = box.scrollHeight;
}

/* ---------- Event Bindings ---------- */
function bindEvents() {
  document.querySelectorAll('.nav-item').forEach(n => { n.onclick = () => switchPage(n.dataset.page); });
  $('btnMobileNav').onclick = () => $('sidebar').classList.toggle('open');
  const brandTitle = $('brandTitle');
  if (brandTitle) {
    brandTitle.onclick = () => askBotName(true);
    brandTitle.title = '点击修改机器人名字';
  }

  // Topbar & overview
  $('btnQuickSave').onclick = () => saveConfig();
  $('btnStart').onclick = () => daemonAction('start');
  $('btnStop').onclick = () => daemonAction('stop');
  $('btnRestart').onclick = () => daemonAction('restart');
  $('btnRefresh').onclick = () => { refreshStatus(); refreshActivity(); };
  $('btnRefreshAccount').onclick = refreshStatus;
  $('btnNapStart').onclick = () => napAction('start');
  $('btnNapStop').onclick = () => napAction('stop');
  $('btnNapLog').onclick = loadNapLog;
  $('btnQrRefresh').onclick = () => refreshQr(true);
  $('btnRefreshActivity').onclick = refreshActivity;
  $('btnClearActivity').onclick = async () => {
    const d = await api('/api/activity/clear', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
    toast(d.message || '已清空', d.ok ? 'ok' : 'err');
    refreshActivity();
  };
  $('btnCleanCacheMini').onclick = async () => {
    const d = await api('/api/tts/cleanup', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ max_age_hours: 0 }) });
    toast(d.message || '清理完成', d.ok ? 'ok' : 'err');
    refreshActivity();
  };

  // Playground
  $('btnPgSend').onclick = () => sendPlayground();
  $('pgInput').addEventListener('keydown', e => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      sendPlayground();
    }
  });
  $('pgSuggestions').querySelectorAll('.suggest-chip').forEach(c => {
    c.onclick = () => sendPlayground(c.dataset.msg);
  });
  $('btnPgClear').onclick = async () => {
    const ok = await openModal({ title: '清空试聊上下文', desc: '清空网页试聊（web:playground）的对话历史，不影响 QQ 好友记录。', confirmText: '清空' });
    if (!ok) return;
    await api('/api/memory/session/clear', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ session: 'web:playground', scope: 'messages' })
    });
    resetPlaygroundUI();
    toast('试聊记录已清空', 'ok');
  };

  // Model & secrets
  document.querySelectorAll('.toggle-eye').forEach(btn => {
    btn.onclick = () => {
      const inp = $(btn.dataset.target);
      const isPwd = inp.type === 'password';
      inp.type = isPwd ? 'text' : 'password';
      btn.textContent = isPwd ? '隐藏' : '显示';
    };
  });
  $('llmPresets').querySelectorAll('.preset-btn').forEach(btn => {
    btn.onclick = () => {
      $('llmBase').value = btn.dataset.url;
      $('llmModel').value = btn.dataset.model;
      updateDirtyState();
      toast('已填入 ' + btn.textContent + ' 预设，记得保存配置', 'info', 2200);
    };
  });
  $('btnVoices').onclick = loadVoices;
  $('voiceSelect').onchange = e => { if (e.target.value) { $('voiceId').value = e.target.value; updateDirtyState(); } };
  $('btnSaveAndDiag').onclick = async () => {
    if (await saveConfig()) {
      switchPage('diagnose');
      runDiagnose();
    }
  };

  // Persona templates
  $('personaTemplates').querySelectorAll('.persona-card').forEach(card => {
    card.onclick = async () => {
      const tpl = PERSONA_TEMPLATES[card.dataset.tpl];
      if (!tpl) return;
      const ok = await openModal({
        title: '套用人设模板',
        desc: '将会替换当前的「音色语气 instructions」和「对话人格 system_prompt」，确定套用吗？',
        confirmText: '套用模板'
      });
      if (!ok) return;
      $('instructions').value = tpl.instructions;
      // inject the user-chosen name into the persona prompt
      $('systemPrompt').value = tpl.system_prompt.replace(/小星/g, botName());
      updateCharCounts();
      updateDirtyState();
      toast('已套用模板，记得点击保存或去在线试聊体验', 'ok');
    };
  });
  $('btnGoPlayground').onclick = () => switchPage('playground');

  // Voice sliders sync
  const syncPair = (numId, rangeId) => {
    $(rangeId).oninput = () => { $(numId).value = $(rangeId).value; updateDirtyState(); };
    $(numId).oninput = () => { $(rangeId).value = $(numId).value; updateDirtyState(); };
  };
  syncPair('speed', 'speedRange');
  syncPair('guidance', 'guidanceRange');
  syncPair('volume', 'volumeRange');
  $('btnAudition').onclick = auditionVoice;
  $('btnTest').onclick = sendToQQ;

  // Save buttons across pages
  document.querySelectorAll('.btn-save-all').forEach(b => { b.onclick = () => saveConfig(); });
  $('btnSaveRestart').onclick = () => saveConfig({ restart: true });
  $('btnSaveChat').onclick = () => saveConfig();
  $('btnSaveReply').onclick = () => saveConfig();

  // Reply mode cards
  document.querySelectorAll('.mode-card').forEach(card => {
    card.onclick = () => { setReplyModeUI(card.dataset.mode); updateDirtyState(); };
  });

  // Memory
  $('btnMemRefresh').onclick = loadMemory;
  $('btnMemClearAll').onclick = () => clearMemory('all');
  $('memSearch').oninput = renderSessionList;

  // Diagnose & Logs
  $('btnDiag').onclick = runDiagnose;
  $('btnLog').onclick = loadActiveLog;
  $('logFilter').oninput = renderLogViewer;
  $('logTabs').querySelectorAll('.seg-tab').forEach(t => {
    t.onclick = () => {
      activeLogTab = t.dataset.log;
      $('logTabs').querySelectorAll('.seg-tab').forEach(x => x.classList.toggle('active', x === t));
      loadActiveLog();
    };
  });
  $('btnCopyLog').onclick = async () => {
    try {
      await navigator.clipboard.writeText($('logBox').textContent);
      toast('日志已复制到剪贴板', 'ok');
    } catch (e) { toast('复制失败', 'err'); }
  };
  $('btnClearDaemonLog').onclick = async () => {
    const d = await api('/api/log/clear', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
    toast(d.message || '已清空', d.ok ? 'ok' : 'err');
    loadActiveLog();
  };

  // Track changes on all config inputs
  const trackedIds = [
    'breezeKey', 'voiceId', 'modelId', 'languageCode', 'instructions',
    'speed', 'guidance', 'volume', 'speakerBoost', 'maxChars',
    'llmBase', 'llmKey', 'llmModel', 'llmEnabled', 'systemPrompt',
    'banKinship', 'stripStage', 'historyTurns', 'temperature', 'maxTokens',
    'debounceMs', 'memEnabled', 'memExtractEvery', 'memMaxNotes', 'timeAware',
    'fallbackReply', 'targetUser', 'targetGroup', 'groupTrigger', 'wakeWords',
    'replyFormat', 'ttsFallbackText', 'ttsRetention'
  ];
  trackedIds.forEach(id => {
    const el = $(id);
    if (!el) return;
    el.addEventListener('input', () => { updateCharCounts(); updateDirtyState(); });
    el.addEventListener('change', () => { updateCharCounts(); updateDirtyState(); });
  });
}

/* ---------- Heartbeat & Polling ---------- */
async function heartbeat() {
  try { await api('/api/heartbeat'); } catch (e) {}
}

(async function init() {
  initTheme();
  bindEvents();
  applyBotName();
  askBotName();          // first-run naming dialog (skipped once a name is saved)
  await loadConfig();
  await Promise.all([refreshStatus(), refreshQr(true), loadNapLog(), refreshActivity()]);
  if (!$('testTo').value) $('testTo').value = '123456789';
  await heartbeat();

  setInterval(heartbeat, 3000);
  setInterval(() => { refreshStatus(); }, 5000);
  setInterval(() => {
    refreshQr(false);
    loadNapLog();
    if ($('page-overview').classList.contains('active')) refreshActivity();
    if ($('page-logs').classList.contains('active') && $('logAutoRefresh').checked) loadActiveLog();
  }, 3500);
})();
