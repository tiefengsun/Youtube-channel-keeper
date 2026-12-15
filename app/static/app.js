'use strict';
const $ = (q, root = document) => root.querySelector(q);
const $$ = (q, root = document) => [...root.querySelectorAll(q)];
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let state, editId = null, deleteId = null, channelFilter = 'all', jobFilter = 'all', settingsDirty = false, authDirty = false, inspectedVideo = null, runtimeReport = null, batchSession = null;
let toastTimer, refreshBusy = false, restarting = false, lastChannels = '', lastJobs = '';
const pendingChannels = new Set();
let submittingScan = false;
const batchSelected = new Set();
let batchScanVersion = 0;
const colors = [
  ['#e3ebff', '#3158cc'], ['#d8f5ef', '#087865'], ['#fce5d8', '#bd5324'],
  ['#efe5ff', '#7842b8'], ['#ffe1ec', '#bc376d'], ['#dff3fc', '#096a94']
];
const icon = name => `<svg class="icon" aria-hidden="true"><use href="#i-${name}"/></svg>`;
const statuses = {queued:'排队中',downloading:'下载中',retrying:'等待重试',completed:'已完成',failed:'下载失败',cancelled:'已取消'};

function toast(message, error = false) {
  clearTimeout(toastTimer);
  const el = $('#toast'); el.textContent = message; el.classList.toggle('error', error); el.hidden = false;
  toastTimer = setTimeout(() => el.hidden = true, error ? 7000 : 3500);
}
async function api(path, method = 'GET', body, timeout = 20000) {
  const response = await fetch('/api' + path, {method, headers:{'Content-Type':'application/json','X-Local-Request':'1'}, body:body === undefined ? undefined : JSON.stringify(body), signal:AbortSignal.timeout(timeout)});
  const data = await response.json();
  if (!response.ok) {
    if (response.status === 401) { window.location.href = '/login'; throw new Error('请重新登录'); }
    let error = data.detail || '请求失败';
    if (Array.isArray(error)) error = error.map(x => x.msg.replace(/^Value error, /, '')).join('；');
    throw new Error(error);
  }
  return data;
}
const timeText = value => value ? new Date(value * 1000).toLocaleString('zh-CN',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}) : '尚未扫描';
const intervalText = n => n < 60 ? `${n} 分钟` : n < 1440 ? `${n / 60} 小时` : `${n / 1440} 天`;
const quality = c => ['mp3','m4a'].includes(c.format) ? '仅音频' : c.resolution ? `最高 ${c.resolution}p` : '可用最高画质';
function channelVisual(id, name) {
  const [bg,fg] = colors[(Number(id) - 1) % colors.length];
  return {bg,fg,initial:String(name || '?').replace(/^@/,'').slice(0,1).toUpperCase()};
}
function namedVisual(name) {
  let hash = 0;
  for (const char of String(name || '')) hash = ((hash << 5) - hash + char.codePointAt(0)) | 0;
  const [bg,fg] = colors[Math.abs(hash) % colors.length];
  return {bg,fg,initial:String(name || '?').replace(/^@/,'').slice(0,1).toUpperCase()};
}
function showView(view) {
  $$('.page').forEach(el => el.hidden = el.id !== 'view-' + view);
  $$('.nav-item').forEach(el => {
    const current = el.dataset.view === view;
    if (current) el.setAttribute('aria-current', 'page');
    else el.removeAttribute('aria-current');
  });
  document.title = $('#view-' + view + ' h1').textContent + ' · 频道收藏站';
  window.scrollTo(0, 0);
  location.hash = view;
}
function empty(title, description, action = '') {
  return `<div class="empty"><div class="empty-icon">${icon('channels')}</div><h2>${esc(title)}</h2><p>${esc(description)}</p>${action}</div>`;
}
function renderScanStatus() {
  const scan = state.scan;
  if (!scan) return;
  const now = state.server_time;
  const cooling = scan.cooldown_until > now;
  const blocked = submittingScan || cooling || state.settings.paused || scan.remaining > 0 ||
    !state.channels.some(c => c.enabled);
  $('#scan-all').disabled = blocked;
  $('#full-scan').disabled = !state.channels.some(c => c.enabled) && !state.scan_plans?.length;
  renderPlans();
  $('#scan-all').title = scan.remaining ? '本轮扫描结束后可再次提交' : '按日常范围扫描所有启用的频道';
  $('#cooldown-banner').hidden = !cooling;
  if (cooling) {
    $('#cooldown-banner').textContent = `YouTube 限流（HTTP 429）。预计 ${timeText(scan.cooldown_until)} 结束等待，期间暂停启动新扫描、解析和下载。`;
  }
  const total = scan.done + scan.remaining;
  const recent = scan.done && now - scan.last_finish < 15;
  $('#scan-progress').hidden = !scan.remaining && !recent;
  if (!scan.remaining && !recent) return;
  const parts = [`已处理 ${scan.done} / ${total} 个频道`];
  if (scan.failed) parts.push(`${scan.failed} 个失败`);
  if (scan.running) parts.push(`${scan.running} 个正在扫描`);
  if (!scan.remaining) parts.push('本轮结束');
  else if (state.settings.paused) parts.push('调度已暂停');
  else if (cooling) parts.push('等待限流解除');
  else if (scan.remaining > scan.running) {
    const wait = Math.ceil(scan.last_start + state.settings.scan_interval_seconds - now);
    parts.push(`${scan.remaining - scan.running} 个排队中`);
    if (wait > 0 && scan.running < state.settings.concurrent_scans) parts.push(`约 ${wait} 秒后继续`);
  }
  $('#scan-summary').textContent = parts.join(' · ');
  $('#scan-meter').max = total;
  $('#scan-meter').value = scan.done;
}

function renderChannels(force = false) {
  renderScanStatus();
  const query = $('#channel-search').value.trim().toLowerCase();
  const cooling = state.scan?.cooldown_until > state.server_time;
  const scanningAll = state.scan?.all_channels && state.scan.remaining > 0;
  const signature = JSON.stringify([state.channels, state.settings.paused, cooling, scanningAll, channelFilter, query, [...pendingChannels]]);
  if (!force && signature === lastChannels) return;
  lastChannels = signature;
  const channels = state.channels.filter(c => (channelFilter === 'all' || (channelFilter === 'enabled' ? c.enabled : !c.enabled)) && `${c.name} ${c.url}`.toLowerCase().includes(query));
  $('#channel-total').textContent = state.channels.length;
  if (!channels.length) {
    $('#channel-grid').innerHTML = state.channels.length ? empty('没有找到匹配的频道','试试其他关键词，或切换上方的频道分类。') : empty('还没有订阅频道','添加频道后，系统会按设定的周期扫描并下载新视频。','<button class="button primary" data-action="add">添加第一个频道</button>');
    return;
  }
  // Preserve expanded error panels while polling.
  const expanded = new Set($$('#channel-grid details[open]').map(el => el.dataset.error));
  $('#channel-grid').innerHTML = channels.map(c => {
    const {bg,fg,initial} = channelVisual(c.id, c.name);
    const paused = !c.enabled || state.settings.paused;
    const queued = c.full_scan != null;
    const full = !c.initialized || c.full_scan || !state.settings.scan_depth;
    const status = !c.enabled ? '已暂停' : state.settings.paused ? '全局已暂停' :
      c.scanning ? (full ? '完整扫描中' : '正在扫描') : queued ? '排队中' :
      c.error ? '扫描异常' : c.initialized ? '自动监控中' : '等待首次扫描';
    const next = paused ? (c.scanning ? '本次扫描结束后暂停' : '恢复后继续扫描') : c.scanning ? '正在读取频道列表…' : c.error?.startsWith('Cookies 已失效') ? '等待重新导入 Cookies' : c.next_scan > Date.now() / 1000 ? `下次 ${timeText(c.next_scan)}` : '即将开始扫描';
    const monitorLabel = pendingChannels.has(c.id) ? '正在更新…' : c.enabled ? '暂停监控' : '开始监控';
    const unread = Number(c.unread_count) || 0;
    const avatar = `<div class="avatar-wrap"><div class="avatar" style="--avatar-bg:${bg};--avatar-fg:${fg}">${esc(initial)}</div>${unread ? `<button class="unread-badge channel-unread" data-action="read-channel" data-id="${c.id}" aria-label="${esc(c.name)} 有 ${unread} 个新下载，点击标记为已读" title="${unread} 个新视频已下载，点击清除提醒">${unread > 99 ? '99+' : unread}</button>` : ''}</div>`;
    const handle = c.url.replace('https://www.youtube.com/', '');
    return `<article class="channel-card">
      <div class="card-top">
        ${avatar}
        <div class="card-identity">
          <h3 title="${esc(c.name)}">${esc(c.name)}</h3>
          <a href="${esc(c.url)}" target="_blank" rel="noreferrer" title="${esc(c.url)}">${esc(handle)} ${icon('external')}</a>
        </div>
        <div class="card-actions">
          <button class="icon-button" data-action="edit" data-id="${c.id}" aria-label="编辑 ${esc(c.name)}" title="编辑频道">${icon('edit')}</button>
          <button class="icon-button" data-action="delete" data-id="${c.id}" aria-label="移除 ${esc(c.name)}" title="移除频道">${icon('delete')}</button>
        </div>
      </div>
      <div class="card-status">
        <span class="pill ${paused?'paused':c.error?'error':''}">${status}</span>
        <span class="interval">${icon('clock')}每 ${intervalText(c.interval_minutes)}</span>
      </div>
      <div class="card-config">
        <span class="chip">${c.tab === 'shorts' ? 'Shorts' : '普通视频'}</span>
        <span class="chip">${c.format.toUpperCase()}</span>
        <span class="chip">${quality(c)}</span>
      </div>
      <div class="scan-time">
        <span>${c.last_scan ? '上次 ' + timeText(c.last_scan) : '等待首次扫描'}</span>
        <span>${queued && !c.scanning && !paused ? (full ? '等待完整扫描' : '等待日常扫描') : next}</span>
      </div>
      ${c.error ? `<details class="card-error" data-error="${c.id}" ${expanded.has(String(c.id))?'open':''}><summary>查看扫描错误</summary><p>${esc(c.error)}</p></details>` : ''}
      <div class="card-bottom">
        <button class="button small monitor-button ${c.enabled?'':'resume'}" data-action="monitor" data-id="${c.id}"
          data-enabled="${c.enabled?'0':'1'}" aria-label="${monitorLabel} ${esc(c.name)}"
          title="${c.enabled?'已开始的任务会继续完成':'开始监控并安排一次扫描'}" ${pendingChannels.has(c.id)?'disabled':''}>
          ${icon(c.enabled?'pause':'play')}${monitorLabel}
        </button>
        <button class="button small scan-button" data-action="scan" data-id="${c.id}" ${c.scanning||queued||scanningAll||cooling||paused?'disabled':''}>
          ${icon('scan')}${c.scanning?'正在扫描':queued?'排队中':'立即扫描'}
        </button>
      </div>
    </article>`;
  }).join('');
}
function renderJobs(force = false) {
  const signature = JSON.stringify([state.jobs, state.manual_jobs, jobFilter]);
  if (!force && signature === lastJobs) return;
  lastJobs = signature;
  const allJobs = [...state.jobs.map(j => ({...j,kind:'channel'})),...(state.manual_jobs||[]).map(j => ({...j,kind:'manual',channel_name:['channel_batch','playlist_batch'].includes(j.source_type)?j.uploader:'单条视频'}))].sort((a,b) => (b.status==='downloading') - (a.status==='downloading') || b.created_at - a.created_at);
  const clearable = allJobs.filter(j => ['completed','failed','cancelled'].includes(j.status)).length;
  $('#clear-jobs').disabled = clearable === 0;
  $('#clear-jobs').textContent = '清理记录';
  const jobs = allJobs.filter(j => jobFilter === 'all' || (jobFilter === 'active' ? ['queued','retrying','downloading'].includes(j.status) : jobFilter === 'failed' ? ['failed','cancelled'].includes(j.status) : j.status === jobFilter));
  const expanded = new Set($$('#job-list details[open]').map(el => el.dataset.error));
  $('#job-list').innerHTML = jobs.length ? jobs.map(j => {
    const active = ['queued','downloading','retrying'].includes(j.status);
    const path = j.kind === 'manual' ? `/manual/jobs/${j.id}` : `/jobs/${j.id}`;
    const source = j.kind === 'channel' ? channelVisual(j.channel_id, j.channel_name) : ['channel_batch','playlist_batch'].includes(j.source_type) ? namedVisual(j.channel_name) : null;
    const isUnread = j.status === 'completed' && Number(j.unread) === 1;
    const sourceIcon = source ? `<div class="video-icon channel-source" style="--avatar-bg:${source.bg};--avatar-fg:${source.fg}">${esc(source.initial)}</div>` : `<div class="video-icon">${icon(['mp3','m4a'].includes(j.format)?'audio':'play')}</div>`;
    const badge = isUnread ? '<button type="button" class="unread-badge job-unread" aria-label="新下载的视频，点击标记为已读" title="新下载，点击清除提醒"></button>' : '';
    return `<article class="job-card"${isUnread ? ` data-kind="${j.kind}" data-job-read="${j.id}"` : ''}><div class="job-icon-wrap">${sourceIcon}${badge}</div><div><a class="job-title" href="https://www.youtube.com/watch?v=${esc(j.video_id)}" target="_blank" rel="noreferrer">${esc(j.title)}</a><div class="job-meta"><span>${esc(j.channel_name)}</span><span>${j.format.toUpperCase()} · ${quality(j)}</span><span>${timeText(j.created_at)}</span><span>已尝试 ${j.attempts} 次</span></div>${j.status === 'downloading' ? `<div class="progress"><span style="width:${j.progress}%"></span></div><div class="progress-label">${esc(j.stage)} · ${j.progress.toFixed(1)}% ${esc(j.speed)} ${j.eta?'· 剩余 '+esc(j.eta):''}</div>` : ''}${j.status === 'retrying' ? `<div class="progress-label">计划重试：${timeText(j.available_at)}</div>` : ''}${j.filepath ? `<div class="filepath">${esc(j.filepath)}</div>`:''}${j.error?`<details class="card-error" data-error="${j.kind}:${j.id}" ${expanded.has(`${j.kind}:${j.id}`)?'open':''}><summary>查看失败原因</summary><p>${esc(j.error)}</p></details>`:''}</div><div class="job-controls"><span class="pill ${j.status}">${statuses[j.status]||esc(j.status)}</span>${active?`<button class="button small" data-job-action="cancel" data-kind="${j.kind}" data-id="${j.id}">取消</button>`:''}${['failed','cancelled','retrying'].includes(j.status)?`<button class="button small" data-job-action="retry" data-kind="${j.kind}" data-id="${j.id}">重试</button>`:''}${j.status==='completed'?`<button class="button small" data-job-action="open-folder" data-kind="${j.kind}" data-id="${j.id}">${icon('folder')}打开文件夹</button><a class="button small" href="/api${path}/file">${icon('downloads')}获取文件</a>`:''}</div></article>`;
  }).join('') : empty('暂无符合条件的任务','可在「单条视频」或「批量下载」中添加任务。');
}
function renderSettings() {
  if (!settingsDirty) {
    for (const [key,value] of Object.entries(state.settings)) {
      const input = $('#settings-form').elements[key];
      if (input) input.value = value;
    }
  }
  const d = state.diagnostics;
  const rows = [['Python',d.python],['yt-dlp',d.yt_dlp],['FFmpeg',d.ffmpeg?'已就绪':null],['ffprobe',d.ffprobe?'已就绪':null],['Node.js',d.node?'已就绪':null],['YouTube EJS',d.ejs],['高画质令牌服务',d.pot_provider?.ready?`已就绪 ${d.pot_provider.version}`:null]];
  $('#diagnostics-list').innerHTML = rows.map(([name,value]) => `<div class="diagnostic-row"><span>${name}</span><b class="${value?'':'missing'}">${esc(value || '未安装')}</b></div>`).join('');
  const missing = rows.filter(([,value])=>!value).map(([name])=>name);
  $('#dependency-banner').hidden = !missing.length;
  $('#dependency-banner').textContent = '运行环境缺少：' + missing.join('、') + '。请按 README 安装后重启服务。';
  $('#pause-scheduler').innerHTML = state.settings.paused ? icon('play') + '恢复调度' : icon('pause') + '暂停调度';
  $('#default-auth-banner').hidden = !state.auth?.must_change;
  if (!authDirty && state.auth) $('#auth-form').elements.username.value = state.auth.username;
  $('#manual-destination').textContent = state.settings.manual_output_dir ? '保存位置：' + state.settings.manual_output_dir : '';
  renderBatchDestination();
  renderRuntimeReport();
}
function renderRuntimeReport() {
  if (!runtimeReport) return;
  $('#diagnostics-list').innerHTML = runtimeReport.components.map(item => {
    const version = item.current || '未安装';
    const latest = item.update_available ? ` → ${item.latest}` : item.latest ? ' · 最新' : '';
    const status = item.update_available ? '可升级' : item.usable ? '可用' : '不可用';
    return `<div class="diagnostic-row runtime-row"><span>${esc(item.name)}<small>${esc(item.detail || '')}</small></span><b class="${item.usable?'':'missing'}">${esc(version + latest)}<small>${status}</small></b></div>`;
  }).join('');
  const checked = new Date(runtimeReport.checked_at * 1000).toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit',hour12:false});
  const errors = runtimeReport.lookup_errors?.length ? '；软件源查询未全部完成' : '';
  $('#runtime-check-result').textContent = runtimeReport.usable ? `环境可用 · ${checked}${errors}` : `需要处理：${runtimeReport.missing.join('、')} · ${checked}${errors}`;
  $('#runtime-check-result').classList.toggle('runtime-error', !runtimeReport.usable);
  $('#upgrade-runtime').hidden = !runtimeReport.updates.length;
  $('#upgrade-runtime').textContent = runtimeReport.updates.length ? `升级 ${runtimeReport.updates.length} 项` : '升级可更新组件';
}
async function refresh() {
  if (refreshBusy || restarting) return;
  refreshBusy = true;
  try {
    state = await api('/state');
    $('#connection-banner').hidden = true;
    $('#connection-dot').classList.remove('offline');
    $('#connection-dot').classList.toggle('paused', state.settings.paused);
    $('#connection').textContent = state.settings.paused ? '调度已暂停' : '服务运行中';
    $('#restart-service').disabled = false;
    $('#restart-service').title = state.instance_id ? '正常重启后台服务；未完成任务会在重启后恢复' : '当前后台尚不支持网页重启，请先手动重启一次';
    for (const key of ['channels','completed','pending','failed']) $('#stat-' + key).textContent = state.stats[key];
    $('#nav-count').textContent = state.stats.channels;
    $('#queue-count').textContent = state.stats.pending;
    renderChannels(); renderJobs(); renderSettings();
  } catch (e) {
    $('#connection-banner').hidden = false;
    $('#connection-dot').classList.add('offline');
    $('#connection').textContent = '连接已断开';
    $('#restart-service').disabled = true;
  } finally { refreshBusy = false; }
}
$('#restart-service').addEventListener('click', async e => {
  if (!state?.instance_id) return toast('当前后台仍是旧版本，需要手动重启一次；之后就能使用此按钮。', true);
  if (restarting) return;
  const button = e.currentTarget, before = state.instance_id;
  restarting = true; button.disabled = true; $('span', button).textContent = '正在重启…';
  $('#connection').textContent = '正在重启服务';
  try {
    try { await api('/restart', 'POST'); }
    catch(error) { if (!['TypeError','TimeoutError'].includes(error.name)) throw error; }
    const deadline = Date.now() + 60000;
    while (Date.now() < deadline) {
      await new Promise(resolve => setTimeout(resolve, 1000));
      try {
        const next = await api('/state');
        if (next.instance_id && next.instance_id !== before) {
          restarting = false; state = next; await refresh(); toast('服务已重新启动'); return;
        }
      } catch (_) { /* The socket closes briefly during restart. */ }
    }
    throw new Error('重启尚未完成，请检查服务日志或启动窗口');
  } catch(error) { toast(error.message, true); }
  finally { restarting = false; $('span', button).textContent = '重启服务'; await refresh(); }
});
$('#logout').addEventListener('click', async () => {
  try { await api('/auth/logout', 'POST'); }
  catch (_) { /* A stale session is already signed out. */ }
  location.href = '/login';
});
function openChannel(id = null) {
  editId = id;
  const form = $('#channel-form'); form.reset();
  $('#channel-error').hidden = true;
  ['url-field','tab-field','initial-field','name-optional'].forEach(key => $('#' + key).hidden = id !== null);
  $('#enabled-field').hidden = id === null;
  form.elements.urls.required = id === null;
  form.elements.name.required = id !== null;
  $('#dialog-title').textContent = id === null ? '添加频道' : '编辑频道';
  $('#save-channel').textContent = id === null ? '添加并开始监控' : '保存频道设置';
  $('#schedule-keep-option').hidden = id === null;
  form.elements.schedule_mode.value = id === null ? 'now' : 'keep';
  if (id !== null) {
    const c = state.channels.find(c => c.id === id);
    for (const key of ['name','interval_minutes','format','resolution']) form.elements[key].value = c[key];
    form.elements.enabled.checked = !!c.enabled;
  }
  updateResolution(); updateSchedule();
  $('#channel-dialog').showModal();
}
function updateResolution() {
  const f = $('#channel-form'); f.elements.resolution.disabled = ['mp3','m4a'].includes(f.elements.format.value);
}
function localDatetime(timestamp = Date.now() + 5 * 60 * 1000) {
  const date = new Date(timestamp - new Date(timestamp).getTimezoneOffset() * 60000);
  return date.toISOString().slice(0,16);
}
function updateSchedule() {
  const f = $('#channel-form'), scheduled = f.elements.schedule_mode.value === 'scheduled';
  $('#schedule-time-field').hidden = !scheduled;
  f.elements.start_at.required = scheduled;
  f.elements.start_at.min = localDatetime(Date.now() + 30000);
  if (scheduled && !f.elements.start_at.value) f.elements.start_at.value = localDatetime();
}
$('#channel-form').elements.format.addEventListener('change', updateResolution);
$('#channel-form').elements.schedule_mode.addEventListener('change', updateSchedule);
$('#add-channel').addEventListener('click', () => openChannel());
$$('[data-close]').forEach(b => b.addEventListener('click', () => $('#' + b.dataset.close).close()));
$$('[data-view]').forEach(b => b.addEventListener('click', () => showView(b.dataset.view)));
$$('[data-channel-filter]').forEach(b => b.addEventListener('click', () => {
  channelFilter = b.dataset.channelFilter;
  $$('[data-channel-filter]').forEach(x => x.classList.toggle('active', x === b));
  if (state) renderChannels(true);
}));
$$('[data-job-filter]').forEach(b => b.addEventListener('click', () => {
  jobFilter = b.dataset.jobFilter;
  $$('[data-job-filter]').forEach(x => x.classList.toggle('active', x === b));
  if (state) renderJobs(true);
}));
$('#channel-search').addEventListener('input', () => { if (state) renderChannels(true); });
$('#channel-form').addEventListener('submit', async e => {
  e.preventDefault();
  const f = e.currentTarget, button = $('#save-channel'); button.disabled = true;
  const scheduleMode = f.elements.schedule_mode.value;
  const startAt = scheduleMode === 'scheduled' ? new Date(f.elements.start_at.value).getTime() / 1000 : null;
  if (scheduleMode === 'scheduled' && (!Number.isFinite(startAt) || startAt * 1000 < Date.now() - 30000)) {
    $('#channel-error').textContent = '请选择当前时间之后的运行时间'; $('#channel-error').hidden = false; button.disabled = false; return;
  }
  const common = {name:f.elements.name.value.trim(),interval_minutes:Number(f.elements.interval_minutes.value),format:f.elements.format.value,resolution:Number(f.elements.resolution.value),schedule_mode:scheduleMode,start_at:startAt};
  try {
    if (editId !== null) {
      await api('/channels/' + editId, 'PUT', {...common,enabled:f.elements.enabled.checked});
    } else {
      const urls = f.elements.urls.value.split(/\r?\n/).map(s=>s.trim()).filter(Boolean);
      if (!urls.length) throw new Error('请至少填写一个频道链接');
      await api('/channels', 'POST', {channels:urls.map(url=>({...common,url,tab:f.elements.tab.value,initial_count:Number(f.elements.initial_count.value)}))});
    }
    $('#channel-dialog').close();
    const scheduleText = scheduleMode === 'scheduled' ? `，将在 ${new Date(startAt * 1000).toLocaleString('zh-CN')} 首次运行` : scheduleMode === 'now' ? '，已安排立即扫描' : '';
    toast((editId === null ? '频道已添加' : '频道设置已保存') + scheduleText); await refresh();
  } catch (e) { $('#channel-error').textContent = e.message; $('#channel-error').hidden = false; }
  finally { button.disabled = false; }
});
$('#channel-grid').addEventListener('click', async e => {
  const b = e.target.closest('[data-action]'); if (!b) return;
  const id = Number(b.dataset.id);
  if (b.dataset.action === 'add') return openChannel();
  if (b.dataset.action === 'read-channel') {
    b.disabled = true;
    try {
      await api('/channels/' + id + '/read', 'POST');
      const channel = state.channels.find(c => c.id === id);
      if (channel) channel.unread_count = 0;
      state.jobs.filter(j => j.channel_id === id).forEach(j => j.unread = 0);
      renderChannels(true); renderJobs(true);
    } catch(e) { toast(e.message, true); }
    finally { b.disabled = false; }
    return;
  }
  if (b.dataset.action === 'edit') return openChannel(id);
  if (b.dataset.action === 'delete') {
    deleteId = id; $('#confirm-message').textContent = `确定移除「${state.channels.find(c=>c.id===id).name}」？`;
    return $('#confirm-dialog').showModal();
  }
  if (b.dataset.action === 'monitor') {
    if (pendingChannels.has(id)) return;
    const enabled = b.dataset.enabled === '1';
    pendingChannels.add(id); renderChannels(true);
    try {
      const latest = await api('/state');
      const channel = latest.channels.find(c => c.id === id);
      if (!channel) throw new Error('频道已被移除，请刷新页面');
      const {name,interval_minutes,format,resolution} = channel;
      await api('/channels/' + id, 'PUT', {name,interval_minutes,format,resolution,enabled});
      state.channels = state.channels.map(c => c.id === id ? {...c,enabled} : c);
      state.settings.paused = latest.settings.paused;
      if (enabled && !latest.settings.paused) {
        try { await api('/channels/' + id + '/scan', 'POST'); }
        catch(e) { toast('监控已开启，但立即扫描未安排成功：' + e.message,true); return; }
      }
      toast(enabled ? (latest.settings.paused ? '频道已启用；全局调度仍暂停，请在下载任务中恢复调度' : '已开始监控，已安排扫描') : '已暂停此频道监控，正在进行的任务会继续完成');
    } catch(e) { toast(e.message,true); }
    finally { pendingChannels.delete(id); renderChannels(true); await refresh(); }
    return;
  }
  b.disabled = true;
  try { await api('/channels/' + id + '/scan','POST'); toast('已加入扫描计划'); await refresh(); }
  catch(e) { toast(e.message,true); }
  finally { renderChannels(true); }
});
$('#confirm-form').addEventListener('submit', async e => {
  e.preventDefault(); const button = $('button[type=submit]', e.currentTarget); button.disabled = true;
  try { await api('/channels/' + deleteId,'DELETE'); $('#confirm-dialog').close(); toast('频道已移除，本地文件已保留'); await refresh(); }
  catch(e) { toast(e.message,true); }
  finally { button.disabled = false; }
});
$('#scan-all').addEventListener('click', async () => {
  if (!state || submittingScan) return;
  submittingScan = true;
  renderScanStatus();
  try {
    const result = await api('/scan', 'POST');
    toast(`已安排 ${result.queued} 个频道扫描`);
    await refresh();
  } catch (error) { toast(error.message, true); }
  finally { submittingScan = false; renderScanStatus(); }
});

const scanForm = $('#full-scan-form');
const planDialog = $('#full-scan-dialog');
const planLabels = {once:'定时一次', daily:'每天', weekly:'每周'};
const planTime = timestamp => new Date(timestamp * 1000).toLocaleString('zh-CN', {
  year:'numeric', month:'2-digit', day:'2-digit', hour:'2-digit', minute:'2-digit', hour12:false
});
const targetName = c => `${c.name} · ${c.tab === 'shorts' ? 'Shorts' : '普通视频'}`;
let savingPlan = false;

function updatePlanForm() {
  const boxes = $$('#scan-targets input');
  const count = boxes.filter(box => box.checked).length;
  const all = $('#scan-select-all');
  all.checked = count > 0 && count === boxes.length;
  all.indeterminate = count > 0 && !all.checked;
  all.disabled = !boxes.length;
  $('#scan-clear').disabled = !count;
  $('#scan-selection').textContent = !boxes.length ? '暂无启用频道' : all.checked ?
    `全部启用频道（${count} 个）` : `已选 ${count} / ${boxes.length} 个频道`;
  const timed = scanForm.elements.timing.value !== 'now';
  const full = scanForm.elements.scope.value === 'full';
  const start = scanForm.elements.start_at;
  $('#plan-start-field').hidden = !timed;
  start.required = timed;
  start.disabled = !timed;
  const unavailable = state.settings.paused || state.scan.remaining || state.scan.cooldown_until > state.server_time;
  const submit = $('#submit-plan');
  submit.disabled = savingPlan || !count || (!timed && !!unavailable);
  submit.textContent = savingPlan ? '正在提交…' : timed ? '保存定时计划' : full ? '开始完整扫描' : '开始扫描';
  $('#scan-explanation').textContent = !timed && unavailable
    ? '当前有扫描正在排队或调度已暂停，可先设置定时计划。'
    : full ? '读取完整栏目，未记录的历史视频也可能加入下载队列。仍遵守扫描间隔和并发限制。'
    : '使用偏好设置中的日常扫描范围。新订阅首次扫描会读取完整栏目。';
}

function renderPlans() {
  const plans = state.scan_plans || [];
  $('#next-plan').hidden = !plans.length;
  if (plans.length) {
    const next = plans[0];
    const when = next.next_run <= state.server_time ? '已到时间，等待调度' : '下次 ' + planTime(next.next_run);
    $('#next-plan').textContent = `定时计划（${plans.length}） · ${when} · 管理`;
  }
  if (!planDialog.open) return;
  updatePlanForm();
  $('#saved-plans').hidden = !plans.length;
  const channels = new Map(state.channels.map(c => [c.id, c]));
  const rows = plans.map(plan => {
    const names = plan.channel_ids.map(id => channels.get(id)).filter(Boolean)
      .map(c => targetName(c) + (c.enabled ? '' : '（已暂停）'));
    return `<div class="plan-row">
      <div>${planLabels[plan.timing]} · ${planTime(plan.next_run)} · ${plan.full ? '完整扫描' : '日常扫描'}
        <details><summary>${names.length} 个频道</summary><small>${esc(names.join('、'))}</small></details>
      </div>
      <button class="button small" type="button" data-cancel-plan="${plan.id}">取消计划</button>
    </div>`;
  }).join('');
  const list = $('#plan-list');
  if (list.dataset.lastRows !== rows) {
    list.innerHTML = rows;
    list.dataset.lastRows = rows;
  }
}

function openScanDialog() {
  const channels = state.channels.filter(c => c.enabled);
  scanForm.reset();
  $('#scan-picker').open = false;
  $('#plan-error').hidden = true;
  $('#scan-targets').innerHTML = channels.map(c =>
    `<label><input type="checkbox" value="${c.id}" checked>${esc(targetName(c))}</label>`).join('');
  planDialog.showModal();
  renderPlans();
  $('.dialog-body', planDialog).scrollTop = 0;
}
$('#full-scan').addEventListener('click', openScanDialog);
$('#next-plan').addEventListener('click', openScanDialog);
$('#scan-clear').addEventListener('click', () => {
  $$('#scan-targets input').forEach(box => box.checked = false);
  updatePlanForm();
});
scanForm.addEventListener('change', e => {
  if (e.target === scanForm.elements.timing && e.target.value !== 'now' && !scanForm.elements.start_at.value) {
    scanForm.elements.start_at.value = localDatetime();
  }
  if (e.target === $('#scan-select-all')) {
    $$('#scan-targets input').forEach(box => box.checked = e.target.checked);
  }
  $('#plan-error').hidden = true;
  updatePlanForm();
});
function showPlanError(error) {
  $('#plan-error').textContent = error.message;
  $('#plan-error').hidden = false;
  $('#plan-error').scrollIntoView({block:'nearest'});
}
scanForm.addEventListener('submit', async e => {
  e.preventDefault();
  if (savingPlan) return;
  const ids = $$('#scan-targets input:checked').map(box => Number(box.value));
  const timing = scanForm.elements.timing.value;
  const full = scanForm.elements.scope.value === 'full';
  const start = timing === 'now' ? null : new Date(scanForm.elements.start_at.value).getTime() / 1000;
  if (!ids.length) return showPlanError(new Error('请选择频道'));
  if (start !== null && !(start > Date.now() / 1000)) return showPlanError(new Error('请选择未来的执行时间'));
  savingPlan = true;
  updatePlanForm();
  try {
    await api('/scan-plans', 'POST', {channel_ids:ids, full, timing, start_at:start});
    planDialog.close();
    toast(start ? `已为 ${ids.length} 个频道保存定时计划` : `已安排 ${ids.length} 个频道扫描`);
    await refresh();
  } catch (error) { showPlanError(error); }
  finally { savingPlan = false; updatePlanForm(); }
});
$('#plan-list').addEventListener('click', async e => {
  const button = e.target.closest('[data-cancel-plan]');
  if (!button || !confirm('确认取消此定时计划？已经排队的扫描会继续执行。')) return;
  button.disabled = true;
  try {
    await api('/scan-plans/' + button.dataset.cancelPlan, 'DELETE');
    await refresh();
  } catch (error) { showPlanError(error); }
  finally { button.disabled = false; }
});
$('#job-list').addEventListener('click', async e => {
  const card = e.target.closest('[data-job-read]');
  if (!card) return;
  const id = Number(card.dataset.jobRead), manual = card.dataset.kind === 'manual';
  try {
    await api((manual ? '/manual/jobs/' : '/jobs/') + id + '/read', 'POST');
    const job = (manual ? state.manual_jobs : state.jobs).find(j => j.id === id);
    if (job?.unread) {
      job.unread = 0;
      const channel = !manual && state.channels.find(c => c.id === job.channel_id);
      if (channel) channel.unread_count = Math.max(0, channel.unread_count - 1);
      renderJobs(true); renderChannels(true);
    }
  } catch(e) { toast(e.message, true); }
});
$('#job-list').addEventListener('click', async e => {
  const b = e.target.closest('[data-job-action]'); if (!b) return; b.disabled = true;
  try {
    const path = b.dataset.kind === 'manual' && b.dataset.jobAction !== 'open-folder' ? '/manual/jobs/' + b.dataset.id + '/action/' + b.dataset.jobAction : (b.dataset.kind === 'manual' ? '/manual/jobs/' : '/jobs/') + b.dataset.id + '/' + b.dataset.jobAction;
    await api(path,'POST');
    const messages = {retry:'任务已重新加入队列',cancel:'任务已取消','open-folder':'已打开文件所在目录'};
    toast(messages[b.dataset.jobAction]);
    if (b.dataset.jobAction !== 'open-folder') await refresh();
  }
  catch(e) { toast(e.message,true); }
  finally { b.disabled = false; }
});
$('#settings-form').addEventListener('input', e => { if (e.target.id !== 'cookie-file-picker') { settingsDirty = true; $('#settings-dirty').textContent = '有未保存的修改'; } });
$('#check-runtime').addEventListener('click', async e => {
  const button = e.currentTarget, result = $('#runtime-check-result');
  button.disabled = true; $('#upgrade-runtime').disabled = true; result.textContent = '正在检查组件版本与可用性…';
  try {
    runtimeReport = await api('/runtime/check', 'POST', undefined, 45000);
    renderRuntimeReport();
    toast(runtimeReport.usable ? '运行环境检查完成' : '检查完成，有组件需要处理', !runtimeReport.usable);
  } catch(error) { result.textContent = '检查失败：' + error.message; toast(error.message, true); }
  finally { button.disabled = false; $('#upgrade-runtime').disabled = false; }
});
$('#upgrade-runtime').addEventListener('click', async e => {
  const button = e.currentTarget, check = $('#check-runtime'), result = $('#runtime-check-result');
  button.disabled = true; check.disabled = true; result.textContent = '正在升级项目组件，完成前请勿关闭服务…';
  try {
    const response = await api('/runtime/upgrade', 'POST', undefined, 660000);
    runtimeReport = response.environment; renderRuntimeReport(); toast(response.message);
    await refresh();
  } catch(error) { result.textContent = '升级失败：' + error.message; toast(error.message, true); }
  finally { button.disabled = false; check.disabled = false; }
});
$('#import-cookies').addEventListener('click', () => $('#cookie-file-picker').click());
async function importCookieFile(file) {
  if (!file) return;
  const button = $('#import-cookies'), status = $('#cookie-import-status');
  const wasDirty = settingsDirty;
  button.disabled = true; status.textContent = '正在读取并检查文件…';
  try {
    if (!file.name.toLowerCase().endsWith('.txt')) throw new Error('请选择 .txt 格式的 Cookies 文件');
    if (file.size > 2_000_000) throw new Error('Cookies 文件不能超过 2 MB');
    const result = await api('/settings/cookies/import', 'POST', {filename:file.name,content:await file.text()});
    state.settings.cookies_file = result.cookies_file;
    $('#settings-form').elements.cookies_file.value = result.cookies_file;
    settingsDirty = wasDirty;
    const auth = result.auth_detected ? '检测到登录 Cookie 条目，实际有效性需通过视频解析确认' : '未识别常见登录项，可能无法访问需要登录的视频';
    status.textContent = `导入成功：保留 ${result.kept} 条，忽略 ${result.skipped} 条；${auth}`;
    toast(result.retried_jobs ? `Cookies 已启用，${result.retried_jobs} 个验证失败任务已重新排队` : 'Cookies 已导入并自动启用');
    await refresh();
  } catch(error) {
    status.textContent = '导入失败：' + error.message; toast(error.message, true);
  } finally {
    button.disabled = false;
  }
}
$('#cookie-file-picker').addEventListener('change', async e => {
  await importCookieFile(e.currentTarget.files[0]); e.currentTarget.value = '';
});
const cookieZone = $('#cookie-drop-zone');
for (const eventName of ['dragenter','dragover']) cookieZone.addEventListener(eventName, e => {
  e.preventDefault(); e.stopPropagation(); cookieZone.classList.add('dragging');
});
for (const eventName of ['dragleave','dragend']) cookieZone.addEventListener(eventName, e => {
  e.preventDefault(); e.stopPropagation(); cookieZone.classList.remove('dragging');
});
cookieZone.addEventListener('drop', async e => {
  e.preventDefault(); e.stopPropagation(); cookieZone.classList.remove('dragging');
  const files = [...e.dataTransfer.files];
  if (files.length !== 1) return toast('请一次拖入一个 cookies.txt 文件', true);
  await importCookieFile(files[0]);
});

let directoryState = null, directoryTarget = 'output_dir';
async function loadDirectories(path) {
  const list = $('#directory-list'), error = $('#directory-error');
  list.innerHTML = '<div class="muted directory-loading">正在读取目录…</div>'; error.hidden = true;
  try {
    directoryState = await api('/filesystem/directories?path=' + encodeURIComponent(path || ''));
    $('#directory-current').value = directoryState.current;
    $('#directory-up').disabled = !directoryState.parent;
    $('#directory-roots').innerHTML = directoryState.roots.map(root => `<button type="button" class="button small" data-root="${esc(root)}">${esc(root)}</button>`).join('');
    list.innerHTML = directoryState.directories.length ? directoryState.directories.map(item => `<button type="button" class="directory-item" data-path="${esc(item.path)}">${icon('folder')}${esc(item.name)}</button>`).join('') : '<div class="muted directory-loading">这个目录下没有子目录</div>';
    if (directoryState.truncated) list.insertAdjacentHTML('beforeend','<div class="muted directory-loading">仅显示前 500 个目录</div>');
  } catch(e) {
    directoryState = null; list.innerHTML = ''; error.textContent = e.message; error.hidden = false;
  }
}
$('#browse-output').addEventListener('click', async () => {
  directoryTarget = 'output_dir';
  $('#directory-dialog').showModal(); await loadDirectories($('#settings-form').elements.output_dir.value);
});
$('#browse-manual-output').addEventListener('click', async () => {
  directoryTarget = 'manual_output_dir';
  $('#directory-dialog').showModal(); await loadDirectories($('#settings-form').elements.manual_output_dir.value);
});
$('#directory-up').addEventListener('click', () => { if (directoryState?.parent) loadDirectories(directoryState.parent); });
$('#directory-roots').addEventListener('click', e => { const b=e.target.closest('[data-root]'); if (b) loadDirectories(b.dataset.root); });
$('#directory-list').addEventListener('click', e => { const b=e.target.closest('[data-path]'); if (b) loadDirectories(b.dataset.path); });
$('#select-directory').addEventListener('click', () => {
  if (!directoryState) return;
  $('#settings-form').elements[directoryTarget].value = directoryState.current;
  settingsDirty = true; $('#settings-dirty').textContent = '已选择目录，请保存设置';
  $('#directory-dialog').close();
});
$('#settings-form').addEventListener('submit', async e => {
  e.preventDefault(); if (!state) return;
  const f = e.currentTarget, b = $('button[type=submit]',f); b.disabled = true;
  try {
    const settings = {...state.settings, ...Object.fromEntries(new FormData(f))};
    for (const key of ['retries', 'concurrent_downloads', 'scan_depth', 'concurrent_scans', 'scan_interval_seconds', 'cooldown_minutes']) {
      settings[key] = Number(settings[key]);
    }
    await api('/settings', 'PUT', settings);
    settingsDirty = false; $('#settings-dirty').textContent = ''; toast('设置已保存'); await refresh();
  } catch(e) { toast(e.message,true); }
  finally { b.disabled = false; }
});
$('#auth-form').addEventListener('input', () => { authDirty = true; });
$('#auth-form').addEventListener('submit', async e => {
  e.preventDefault();
  const form = e.currentTarget, button = $('button[type=submit]', form), error = $('#auth-error');
  error.hidden = true;
  const newPassword = form.elements.new_password.value;
  if (newPassword !== form.elements.confirm_password.value) {
    error.textContent = '两次输入的新密码不一致'; error.hidden = false; return;
  }
  button.disabled = true;
  try {
    await api('/auth', 'PUT', {username:form.elements.username.value.trim(),
      current_password:form.elements.current_password.value, new_password:newPassword});
    authDirty = false;
    form.reset();
    toast('管理账号已更新，请用新账号重新登录');
    setTimeout(() => { location.href = '/login'; }, 800);
  } catch (e) {
    error.textContent = e.message; error.hidden = false;
  } finally { button.disabled = false; }
});
$('#pause-scheduler').addEventListener('click', async e => {
  if (!state) return; const b = e.currentTarget; b.disabled = true;
  try { await api('/settings','PUT',{...state.settings,paused:!state.settings.paused}); toast(state.settings.paused?'已恢复自动调度':'已暂停启动新任务，当前任务会继续完成'); await refresh(); }
  catch(e) { toast(e.message,true); }
  finally { b.disabled = false; }
});
window.addEventListener('beforeunload', e => { if (settingsDirty || authDirty) { e.preventDefault(); e.returnValue = ''; } });
$('#manual-inspect-form').addEventListener('submit', async e => {
  e.preventDefault(); const b = $('#inspect-video'); b.disabled = true; b.textContent = '正在解析…';
  const input = e.currentTarget.elements.url;
  const url = input.value.trim();
  $('#manual-error').hidden = true; $('#manual-preview').hidden = true; inspectedVideo = null;
  try {
    const result = await api('/manual/inspect','POST',{url},150000);
    if (input.value.trim() !== url) return;
    inspectedVideo = result;
    $('#manual-title').textContent = result.title;
    const duration = result.duration ? ` · ${Math.floor(result.duration/60)} 分 ${Math.round(result.duration%60)} 秒` : '';
    $('#manual-meta').textContent = `${result.uploader || 'YouTube 视频'}${duration} · ${result.qualities.length} 档画质`;
    $('#manual-quality-notice').textContent = result.quality_notice || '';
    $('#manual-quality-notice').hidden = !result.quality_notice;
    $('#manual-download-form').elements.resolution.innerHTML = result.qualities.map(height => `<option value="${height}">${height}p${height>=2160?' · 4K':height>=1440?' · 2K':height>=1080?' · 全高清':height>=720?' · 高清':''}</option>`).join('');
    $('#manual-preview').hidden = false;
  } catch(error) {
    if (input.value.trim() === url) {
      $('#manual-error').textContent = error.name === 'TimeoutError' ? '解析超时，请检查网络或代理' : error.message;
      $('#manual-error').hidden = false;
    }
  }
  finally { b.disabled = false; b.textContent = '解析视频'; }
});
$('#manual-inspect-form').elements.url.addEventListener('input', () => { inspectedVideo = null; $('#manual-preview').hidden = true; $('#manual-quality-notice').hidden = true; });
$('#manual-download-form').addEventListener('submit', async e => {
  e.preventDefault(); if (!inspectedVideo) return;
  const f = e.currentTarget, b = $('button[type=submit]', f); b.disabled = true;
  try {
    await api('/manual/jobs','POST',{url:inspectedVideo.url,format:f.elements.format.value,resolution:Number(f.elements.resolution.value)});
    toast('视频已加入下载队列'); await refresh(); showView('downloads');
  } catch(error) { toast(error.message,true); }
  finally { b.disabled = false; }
});
$('#clear-jobs').addEventListener('click', () => $('#clear-jobs-dialog').showModal());
$('#clear-jobs-form').addEventListener('submit', async e => {
  e.preventDefault();
  const button = $('button[type=submit]', e.currentTarget); button.disabled = true;
  try {
    const result = await api('/jobs', 'DELETE');
    $('#clear-jobs-dialog').close();
    toast(result.total ? `已清理 ${result.total} 条任务记录，视频文件已保留` : '没有可清理的任务记录');
    await refresh();
  } catch(error) { toast(error.message, true); }
  finally { button.disabled = false; }
});
function batchDate(entry) {
  if (entry.timestamp) return new Date(entry.timestamp * 1000).toLocaleDateString('zh-CN');
  return /^\d{8}$/.test(entry.upload_date || '') ? `${entry.upload_date.slice(0,4)}-${entry.upload_date.slice(4,6)}-${entry.upload_date.slice(6,8)}` : '日期未知';
}
function batchDuration(seconds) {
  if (!Number.isFinite(seconds) || seconds <= 0) return '时长未知';
  const hours = Math.floor(seconds / 3600), minutes = Math.floor(seconds % 3600 / 60), secs = Math.floor(seconds % 60);
  return hours ? `${hours}:${String(minutes).padStart(2,'0')}:${String(secs).padStart(2,'0')}` : `${minutes}:${String(secs).padStart(2,'0')}`;
}
function renderBatchDestination() {
  if (!state) return;
  const name = $('#batch-scan-form').elements.source.value === 'playlist' ? '播放列表名' : '频道名';
  $('#batch-destination').textContent = state.settings.manual_output_dir ? `保存位置：${state.settings.manual_output_dir} / ${name}` : '';
}
function resetBatchScan() {
  batchScanVersion++; batchSession = null; batchSelected.clear(); $('#batch-results').hidden = true;
}
function syncBatchSource() {
  resetBatchScan();
  const form = $('#batch-scan-form'), playlist = form.elements.source.value === 'playlist';
  $('#batch-url-label').textContent = playlist ? '播放列表链接' : '频道链接';
  form.elements.url.placeholder = playlist ? 'https://www.youtube.com/playlist?list=…' : 'https://www.youtube.com/@频道名';
  $('#batch-tab-field').hidden = playlist;
  form.elements.tab.disabled = playlist;
  $('#scan-batch-channel').textContent = playlist ? '读取播放列表' : '扫描频道';
  $('#batch-source-note').textContent = playlist
    ? '支持带 list= 的视频链接。读取完整列表可能需要几分钟，自动跳过不可用的视频。'
    : '每次加载 50 条，最多保留 5000 条。';
  $('#batch-error').hidden = true; renderBatchDestination();
}
function renderBatchVideos() {
  if (!batchSession) return;
  const query = $('#batch-filter').value.trim().toLowerCase();
  const matches = batchSession.entries.filter(entry => entry.title.toLowerCase().includes(query));
  const visible = matches.slice(0, 200);
  $('#batch-channel-name').textContent = batchSession.channel_name;
  const playlist = batchSession.source === 'playlist';
  const tabName = playlist ? '播放列表' : batchSession.tab === 'shorts' ? 'Shorts' : '普通视频';
  const skipped = batchSession.skipped_unavailable ? ` · 跳过 ${batchSession.skipped_unavailable} 条不可用内容` : '';
  $('#batch-summary').textContent = playlist ? `${tabName} · 已完整读取 ${batchSession.loaded} 条视频${skipped} · 结果保留 30 分钟` : `${tabName} · 已加载 ${batchSession.loaded} 条 · 每次继续加载 50 条 · 结果保留 30 分钟`;
  $('#batch-selected-count').textContent = `已选 ${batchSelected.size} 条`;
  $('#enqueue-batch').disabled = !batchSelected.size;
  $('#enqueue-batch-all').hidden = !playlist;
  $('#enqueue-batch').classList.toggle('primary', !playlist);
  $('#enqueue-batch-all').disabled = !batchSession.loaded;
  $('#enqueue-batch-all').textContent = `下载全部 ${batchSession.loaded} 条视频`;
  $('#batch-select-all').textContent = batchSession.loaded > 5000 ? '全选前 5000 条' : playlist ? '全选列表' : '全选已加载';
  $('#batch-load-more').hidden = !batchSession.has_more;
  const displayNote = matches.length > 200 ? `；当前显示前 200 条，请用标题筛选其余 ${matches.length - 200} 条` : '';
  $('#batch-limit-note').textContent = (playlist ? '已完整读取播放列表；全部下载包括未在当前页面显示的视频' : batchSession.loaded >= 5000 ? '已达到单次扫描上限 5000 条' : batchSession.has_more ? '只在需要时继续加载，避免大频道扫描过久' : '已读取到频道列表末尾') + displayNote;
  $('#batch-video-list').innerHTML = visible.length ? visible.map(entry => `<label class="batch-video-row"><input type="checkbox" value="${esc(entry.id)}" ${batchSelected.has(entry.id)?'checked':''}><span class="batch-video-mark">${batchSession.tab==='shorts'?'S':'▷'}</span><span class="batch-video-content"><a href="https://www.youtube.com/${batchSession.tab==='shorts'?'shorts/':'watch?v='}${esc(entry.id)}" target="_blank" rel="noreferrer">${esc(entry.title)}</a><small>${batchDate(entry)} · ${batchDuration(entry.duration)}</small></span></label>`).join('') : `<div class="batch-empty">${query?'没有匹配已加载内容的标题':batchSession.tab==='shorts'?'这一批没有可下载的 Shorts':'这一批没有可下载的普通视频'}</div>`;
}
$('#batch-scan-form').addEventListener('submit', async e => {
  e.preventDefault();
  const button = $('#scan-batch-channel'), error = $('#batch-error');
  button.disabled = true; button.textContent = '正在读取…'; error.hidden = true;
  $('#batch-results').hidden = true; batchSession = null; batchSelected.clear();
  const version = ++batchScanVersion, form = e.currentTarget, playlist = form.elements.source.value === 'playlist';
  try {
    const result = await api('/batch-channel/scan', 'POST', Object.fromEntries(new FormData(form)), playlist ? 920000 : 200000);
    if (version !== batchScanVersion) return;
    batchSession = result;
    $('#batch-filter').value = ''; $('#batch-results').hidden = false; renderBatchVideos();
    toast(`已读取 ${batchSession.loaded} 条${playlist?'播放列表视频':batchSession.tab==='shorts'?' Shorts':'普通视频'}`);
  } catch(errorValue) { if (version === batchScanVersion) { error.textContent = errorValue.name === 'TimeoutError' ? '读取超时，请检查网络或代理' : errorValue.message; error.hidden = false; } }
  finally { button.disabled = false; button.textContent = form.elements.source.value === 'playlist' ? '读取播放列表' : '扫描频道'; }
});
$('#batch-scan-form').elements.url.addEventListener('input', () => {
  const form = $('#batch-scan-form');
  if (/[?&]list=/.test(form.elements.url.value) && form.elements.source.value !== 'playlist') {
    form.elements.source.value = 'playlist'; syncBatchSource();
  } else resetBatchScan();
});
$('.batch-source-picker').addEventListener('change', syncBatchSource);
syncBatchSource();
$('#batch-scan-form').elements.tab.addEventListener('change', () => {
  resetBatchScan();
});
$('#batch-load-more').addEventListener('click', async e => {
  if (!batchSession) return;
  const session = batchSession;
  const button = e.currentTarget; button.disabled = true; button.textContent = '正在继续读取…';
  try {
    const page = await api(`/batch-channel/${session.token}/more`, 'POST', undefined, 200000);
    if (batchSession !== session) return;
    session.entries.push(...page.entries);
    session.loaded = page.loaded;
    session.has_more = page.has_more;
    renderBatchVideos(); toast(page.entries.length ? `又加载了 ${page.entries.length} 条视频` : '没有更多可下载的视频');
  } catch(error) {
    if (batchSession === session) toast(error.name === 'TimeoutError' ? '继续读取超时，请稍后重试' : error.message, true);
  }
  finally { button.disabled = false; button.textContent = '继续加载 50 条'; }
});
$('#batch-video-list').addEventListener('change', e => {
  const checkbox = e.target.closest('input[type=checkbox]'); if (!checkbox) return;
  if (checkbox.checked) batchSelected.add(checkbox.value); else batchSelected.delete(checkbox.value);
  renderBatchVideos();
});
$('#batch-select-all').addEventListener('click', () => {
  if (!batchSession) return;
  batchSession.entries.slice(0, 5000).forEach(entry => batchSelected.add(entry.id)); renderBatchVideos();
});
$('#batch-clear').addEventListener('click', () => { batchSelected.clear(); renderBatchVideos(); });
$('#batch-filter').addEventListener('input', renderBatchVideos);
$('#batch-download-form').elements.format.addEventListener('change', e => {
  $('#batch-download-form').elements.resolution.disabled = ['mp3','m4a'].includes(e.target.value);
});
$('#batch-download-form').addEventListener('submit', async e => {
  e.preventDefault();
  const allVideos = e.submitter?.id === 'enqueue-batch-all';
  if (!batchSession || (allVideos ? batchSession.source !== 'playlist' || !batchSession.loaded : !batchSelected.size)) return;
  const form = e.currentTarget, button = e.submitter || $('#enqueue-batch');
  $('#enqueue-batch').disabled = true; $('#enqueue-batch-all').disabled = true; button.textContent = '正在加入队列…';
  try {
    const selection = allVideos ? {all_videos:true} : {video_ids:[...batchSelected]};
    const result = await api(`/batch-channel/${batchSession.token}/jobs`, 'POST', {...selection,format:form.elements.format.value,resolution:Number(form.elements.resolution.value)}, 60000);
    batchSelected.clear();
    const skipped = result.skipped ? `，${result.skipped} 条已在任务中并跳过` : '';
    toast(`已加入 ${result.added} 个下载任务${skipped}`); await refresh(); showView('downloads');
  } catch(error) { toast(error.message, true); }
  finally { $('#enqueue-batch').textContent = '下载所选视频'; renderBatchVideos(); }
});
window.addEventListener('hashchange', () => { const view = location.hash.slice(1); if (['channels','manual','batch','downloads','settings'].includes(view)) showView(view); });
showView(['channels','manual','batch','downloads','settings'].includes(location.hash.slice(1)) ? location.hash.slice(1) : 'channels');
refresh(); setInterval(refresh, 3000);
