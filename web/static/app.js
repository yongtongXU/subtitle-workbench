'use strict';

const byId = id => document.getElementById(id);
const filter = byId('filter');
const statusFilter = byId('status-filter');
const reprocessBulk = byId('reprocess-bulk');
const recursive = byId('recursive');
const selectVisible = byId('select-visible');
const movieDialog = byId('movie-dialog');
const movieTrack = byId('movie-track');
const movieSelect = byId('movie-select');
const translationEngine = byId('translation-engine');
const translateSubtitle = byId('translate-subtitle');
const directoryDialog = byId('directory-dialog');
const subtitleDialog = byId('subtitle-dialog');
const apiDialog = byId('api-dialog');
const apiSettings = byId('api-settings');
const apiStages = ['recognition', 'translation'];
const state = {
  library: '0', sources: [], directory: '', entries: [], libraryReady: false, loading: false, scanning: false, submitting: false,
  selected: new Map(), jobs: [], movie: null, fileLimit: 150, selectionLimit: 12, jobLimit: 20,
  translationEnabled: false,
};
const PAGE_FILES = 150;
const activeStatuses = new Set(['preparing', 'running', 'translating', 'cancelling']);
const pendingStatuses = new Set(['queued', ...activeStatuses]);
const statusNames = {
  queued: '待处理', preparing: '准备中', running: '识别中', translating: '翻译中', cancelling: '正在停止',
  done: '已完成', cancelled: '已停止', failed: '失败', skipped: '已跳过',
};
const audioLabels = {
  zho: '中文', chi: '中文', cmn: '普通话', yue: '粤语', eng: '英语', jpn: '日语', kor: '韩语',
  fra: '法语', fre: '法语', deu: '德语', ger: '德语', spa: '西班牙语', rus: '俄语',
};
let browseRequest = 0;
let detailsRequest = 0;
let jobsRequest = 0;
let busyPaths = new Set();
let directoryRequest = 0;
let directoryChoice;
let subtitleRequest = 0;
let subtitleMovie;
let subtitleLines = [];
let subtitleLimit = 100;
let subtitleTranslationJob;

function make(tag, className = '', text = '') {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text) element.textContent = text;
  return element;
}

function button(className, text, action) {
  const element = make('button', className, text);
  element.type = 'button';
  element.addEventListener('click', action);
  return element;
}

function message(id, text, error = false) {
  const element = byId(id);
  element.textContent = text;
  element.hidden = !text;
  element.classList.toggle('error', error);
}

async function api(path, data) {
  const options = data ? {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
  } : {};
  const response = await fetch(path, options);
  if (!response.headers.get('Content-Type')?.includes('application/json')) {
    throw new Error(`字幕服务返回了意外响应（${response.status}）。`);
  }
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || `请求失败（${response.status}）。`);
  return result;
}

function updateEngines(capabilities) {
  for (const group of ['recognition', 'translation', 'subtitle']) {
    const stage = group === 'subtitle' ? 'translation' : group;
    const engine = byId(`${group}-engine`);
    const model = byId(`${group}-model`);
    const local = capabilities.local_models[stage];
    const online = capabilities.online_models[stage];
    engine.querySelector('[value="local"]').disabled = !local.length;
    const apiOption = engine.querySelector('[value="api"]');
    apiOption.disabled = !online;
    apiOption.textContent = online ? `在线 API · ${online}（发送${stage === 'recognition' ? '音轨' : '字幕'}）` : '在线 API（未配置）';
    if (!engine.value || engine.selectedOptions[0]?.disabled) {
      engine.value = group === 'translation' ? 'off' : local.length ? 'local' : 'api';
    }
    const selected = model.value;
    model.replaceChildren(...local.map(name => new Option(name, name)));
    if (local.includes(selected)) model.value = selected;
  }
  state.translationEnabled = capabilities.translation || capabilities.online_translation;
  renderSelection();
}

function showLocalModel(group, hidden = false) {
  const engine = byId(`${group}-engine`);
  const model = byId(`${group}-model`);
  model.hidden = byId(`${group}-model-label`).hidden = hidden || engine.value !== 'local' || !model.options.length;
  model.disabled = model.hidden || engine.disabled;
}

function subtitleTranslationBusy(busy) {
  translateSubtitle.disabled = byId('subtitle-engine').disabled = busy;
  showLocalModel('subtitle', translateSubtitle.hidden);
}

async function openApiSettings() {
  apiSettings.hidden = true;
  message('api-settings-message', '正在读取设置…');
  apiDialog.showModal();
  try {
    const result = await api('/api/online-settings');
    if (!apiDialog.open) return;
    if (!result.editable) {
      message('api-settings-message', '请通过服务端的本机地址或 SSH 隧道保存 API Key。此页面可以使用已经配置的在线服务。');
      return;
    }
    for (const stage of apiStages) {
      const fields = byId(`api-${stage}`).elements;
      const profile = result.profiles[stage];
      fields.base_url.value = profile.base_url || '';
      fields.model.value = profile.model || '';
      fields.api_key.value = '';
      fields.api_key.placeholder = profile.has_key ? '已保存，留空沿用' : '输入 API Key';
    }
    message('api-settings-message', '');
    apiSettings.hidden = false;
  } catch (error) {
    if (apiDialog.open) message('api-settings-message', error.message, true);
  }
}

apiSettings.addEventListener('submit', async event => {
  event.preventDefault();
  const save = byId('save-api-settings');
  if (save.disabled) return;
  const data = Object.fromEntries(apiStages.map(stage => {
    const fields = byId(`api-${stage}`).elements;
    return [stage, { base_url: fields.base_url.value, model: fields.model.value, api_key: fields.api_key.value }];
  }));
  save.disabled = true;
  try {
    updateEngines(await api('/api/online-settings', data));
    apiDialog.close();
  } catch (error) {
    if (apiDialog.open) message('api-settings-message', error.message, true);
  } finally {
    save.disabled = false;
  }
});
apiDialog.addEventListener('close', () => {
  for (const stage of apiStages) byId(`api-${stage}`).elements.api_key.value = '';
});
byId('open-api-settings').addEventListener('click', openApiSettings);

function connection(status, label) {
  byId('connection').dataset.state = status;
  byId('connection-label').textContent = label;
}

function timecode(seconds) {
  const rounded = Math.max(0, Math.floor(seconds));
  return [Math.floor(rounded / 3600), Math.floor(rounded / 60) % 60, rounded % 60]
    .map(value => String(value).padStart(2, '0')).join(':');
}

function parentPath(path) {
  return path.split('/').slice(0, -1).join(' / ');
}

function libraryLabel(library) {
  const name = state.sources.find(source => source.id === library)?.name;
  return name?.split('/').filter(Boolean).pop() || '媒体根目录';
}

function mediaKey(item) {
  return JSON.stringify([item.library || '0', item.path]);
}

function locationLabel(item) {
  const prefix = item.library === '0' ? '' : libraryLabel(item.library);
  return [prefix, parentPath(item.path)].filter(Boolean).join(' / ');
}

function mediaQuery(item) {
  return new URLSearchParams({ library: item.library || '0', path: item.path || '' });
}

function renderBreadcrumbs(parts) {
  const nav = byId('breadcrumbs');
  nav.replaceChildren();
  for (const [index, part] of [libraryLabel(state.library), ...parts].entries()) {
    if (index) nav.append(make('span', '', '/'));
    const node = button('', part, () => browse(parts.slice(0, index).join('/'), { reset: true }));
    if (index === parts.length) node.setAttribute('aria-current', 'page');
    nav.append(node);
  }
}

function available(item, includeExisting = reprocessBulk.checked) {
  return item.type === 'video' && (includeExisting || !item.has_srt) && !busyPaths.has(mediaKey(item));
}

function matchingFiles(entries, query = filter.value, status = statusFilter.value) {
  const text = query.trim().normalize('NFC').toLocaleLowerCase();
  return entries.filter(item => {
    if (text && !item.path.normalize('NFC').toLocaleLowerCase().includes(text)) return false;
    if (item.type === 'directory') return true;
    switch (status) {
      case 'none': return !item.has_preview;
      case 'any': return item.has_preview;
      case 'needs-zh': return item.has_preview && !item.has_zh;
      case 'zh': return item.has_zh;
      case 'busy': return busyPaths.has(mediaKey(item));
      default: return true;
    }
  });
}

function updateSelection() {
  const files = matchingFiles(state.entries).filter(item => available(item));
  const selected = files.filter(item => state.selected.has(mediaKey(item))).length;
  selectVisible.checked = selected > 0 && selected === files.length;
  selectVisible.indeterminate = selected > 0 && selected < files.length;
  selectVisible.disabled = !files.length || !state.libraryReady || state.loading || state.submitting;
  byId('select-folder').disabled = !state.libraryReady || state.loading || state.scanning || state.submitting;
  reprocessBulk.disabled = state.scanning || state.submitting;
  byId('select-folder').textContent = state.scanning ? '正在查看子文件夹…'
    : filter.value.trim() || statusFilter.value !== 'all' ? '跨子目录选中筛选结果' : '选中整个目录';
  renderSelection();
}

function renderFiles() {
  const list = byId('files');
  const visible = matchingFiles(state.entries);
  const fragment = document.createDocumentFragment();
  const shown = visible.slice(0, state.fileLimit);
  for (const item of shown) {
    const folder = item.type === 'directory';
    const key = mediaKey(item);
    const row = make('li', 'file');
    const cell = make('span');
    if (!folder) {
      const checkbox = make('input');
      checkbox.type = 'checkbox';
      checkbox.checked = state.selected.has(key);
      checkbox.disabled = (!checkbox.checked && !available(item)) || state.submitting;
      checkbox.setAttribute('aria-label', `选择 ${item.name}`);
      row.classList.toggle('is-selected', checkbox.checked);
      checkbox.addEventListener('change', () => {
        if (checkbox.checked) addSelection([item]);
        else state.selected.delete(key);
        row.classList.toggle('is-selected', checkbox.checked);
        updateSelection();
      });
      cell.append(checkbox);
    }
    const open = button('file-main', '', () => folder ? browse(item.path, { reset: true }) : openMovie(item));
    const icon = make('span', `icon ${folder ? 'folder' : 'video'}`);
    icon.setAttribute('aria-hidden', 'true');
    const label = make('span', 'file-text');
    label.append(make('span', 'file-title', item.name));
    if (recursive.checked && parentPath(item.path)) label.append(make('span', 'file-path', parentPath(item.path)));
    open.append(icon, label);
    const waiting = busyPaths.has(key);
    const actions = make('div', 'file-actions');
    if (item.has_preview) {
      const preview = button('file-status preview', '查看字幕', () => openSubtitle(item));
      preview.setAttribute('aria-label', `查看字幕 · ${item.name}`);
      actions.append(preview);
    }
    if (item.has_preview) {
      const retry = button('text-button', '重新识别', () => openMovie(item, { reprocess: true }));
      retry.setAttribute('aria-label', `重新识别 · ${item.name}`);
      retry.disabled = waiting || state.submitting;
      actions.append(retry);
    }
    if (waiting || !item.has_preview) {
      const status = waiting ? '已入队' : folder ? '文件夹' : '待识别';
      actions.append(make('span', `file-status${waiting ? ' waiting' : ''}`, status));
    }
    row.append(cell, open, actions);
    fragment.append(row);
  }
  list.replaceChildren(fragment);
  if (state.libraryReady) {
    const filtering = filter.value.trim() || statusFilter.value !== 'all';
    const empty = filtering ? '没有符合条件的影片。' : '这个目录没有可显示的影片或子文件夹。';
    message('files-message', visible.length ? '' : empty);
  }
  const count = byId('file-count');
  count.textContent = state.libraryReady ? (shown.length < visible.length ? `已显示 ${shown.length} / ${visible.length} 项` : `${visible.length} 项`) : '';
  byId('more-files').hidden = shown.length >= visible.length;
  updateSelection();
}

async function readDirectory(path, includeChildren, library = state.library) {
  const query = mediaQuery({ path, library });
  query.set('recursive', Number(includeChildren));
  const directory = await api(`/api/browse?${query}`);
  for (const item of directory.entries) item.library = library;
  return directory;
}

async function browse(path, { reset = false, library = state.library } = {}) {
  const request = ++browseRequest;
  state.library = library;
  state.directory = path;
  state.loading = true;
  state.libraryReady = false;
  state.entries = [];
  state.fileLimit = PAGE_FILES;
  if (reset) {
    filter.value = '';
    recursive.checked = false;
  }
  message('files-message', recursive.checked ? '正在查看子文件夹…' : '正在读取目录…');
  renderFiles();
  try {
    const data = await readDirectory(path, recursive.checked, library);
    if (request !== browseRequest) return;
    state.directory = data.parts.join('/');
    state.entries = data.entries;
    state.libraryReady = true;
    renderBreadcrumbs(data.parts);
    connection('ready', '媒体目录可访问');
    try {
      sessionStorage.setItem('subtitle-workbench-library', JSON.stringify({library, path: state.directory}));
    } catch (_) {
      // Browsing works even when storage is disabled by the browser.
    }
    if (data.skipped_dirs) message('batch-message', `${data.skipped_dirs} 个子文件夹无法读取。`, true);
  } catch (error) {
    if (request !== browseRequest) return;
    message('files-message', error.message, true);
    connection('error', '媒体目录无法访问');
  } finally {
    if (request === browseRequest) {
      state.loading = false;
      renderFiles();
    }
  }
}

function renderSelection() {
  const selected = [...state.selected.values()];
  const count = selected.length;
  byId('selection-count').textContent = count;
  byId('selection-message').hidden = count > 0;
  byId('clear-selection').disabled = !count || state.submitting;
  const list = byId('selection-list');
  const fragment = document.createDocumentFragment();
  for (const item of selected.slice(0, state.selectionLimit)) {
    const li = make('li');
    const title = make('div', 'selected-text');
    title.append(make('span', 'selected-name', item.name));
    if (item.reprocess) title.append(make('span', 'file-path', '重新识别 · 旧版会备份'));
    if (locationLabel(item)) title.append(make('span', 'file-path', locationLabel(item)));
    const remove = button('text-button subtle', '移除', () => {
      state.selected.delete(mediaKey(item));
      renderFiles();
    });
    remove.disabled = state.submitting;
    remove.setAttribute('aria-label', `移除 ${item.name}`);
    li.append(title, remove);
    fragment.append(li);
  }
  list.replaceChildren(fragment);
  byId('more-selected').hidden = count <= state.selectionLimit;
  const start = byId('start');
  start.disabled = !count || state.submitting;
  translationEngine.disabled = state.submitting;
  byId('recognition-engine').disabled = state.submitting;
  showLocalModel('recognition');
  showLocalModel('translation');
  byId('translation-hint').hidden = translationEngine.value === 'off';
  start.textContent = state.submitting ? '正在提交…' : count ? `加入识别队列 · ${count} 部` : '加入识别队列';
}

function addSelection(entries, includeExisting = reprocessBulk.checked) {
  const before = state.selected.size;
  for (const item of entries) {
    const key = mediaKey(item);
    if (available(item, includeExisting) && !state.selected.has(key)) {
      state.selected.set(key, { ...item, reprocess: item.has_srt });
    }
  }
  return state.selected.size - before;
}

async function selectFolder() {
  const path = state.directory;
  const library = state.library;
  const query = filter.value;
  const status = statusFilter.value;
  const includeExisting = reprocessBulk.checked;
  state.scanning = true;
  updateSelection();
  message('batch-message', '正在查找此目录及子文件夹里的影片…');
  try {
    const result = await readDirectory(path, true, library);
    const matching = matchingFiles(result.entries, query, status);
    const added = addSelection(matching, includeExisting);
    const existing = includeExisting ? 0 : matching.filter(item => item.has_srt).length;
    const skipped = result.skipped_dirs ? `，${result.skipped_dirs} 个子文件夹无法读取` : '';
    const withSubs = existing ? `，跳过 ${existing} 部已有字幕` : '';
    message('batch-message', `新选中 ${added} 部影片${withSubs}${skipped}。`);
  } catch (error) {
    message('batch-message', error.message, true);
  } finally {
    state.scanning = false;
    renderFiles();
  }
}

function trackLabel(audio) {
  const original = audio.language === 'und' ? '' : audioLabels[audio.language] || audio.language;
  return [`音轨 ${audio.index + 1}`, original, audio.title, audio.channels ? `${audio.channels} 声道` : '', audio.default ? '默认' : '']
    .filter(Boolean).join(' · ');
}

async function openMovie(item, { reprocess = false } = {}) {
  const request = ++detailsRequest;
  state.movie = item;
  byId('movie-title').textContent = item.name;
  byId('movie-path').textContent = parentPath(item.path);
  movieTrack.disabled = movieSelect.disabled = true;
  movieSelect.textContent = '加入待提交';
  movieTrack.replaceChildren(new Option('正在读取音轨…', ''));
  message('movie-message', '');
  movieDialog.showModal();
  try {
    const details = await api(`/api/media?${mediaQuery(item)}`);
    if (request !== detailsRequest || !movieDialog.open) return;
    movieTrack.replaceChildren(new Option('自动选取影片默认音轨', ''));
    for (const audio of details.tracks) movieTrack.add(new Option(trackLabel(audio), String(audio.index)));
    const selected = state.selected.get(mediaKey(item));
    movieTrack.value = selected?.track ?? '';
    state.movie = { ...item, reprocess: reprocess || details.has_srt };
    const waiting = busyPaths.has(mediaKey(item));
    movieTrack.disabled = movieSelect.disabled = !details.tracks.length || waiting || state.submitting;
    movieSelect.textContent = state.movie.reprocess ? '加入待提交 · 重新识别' : selected ? '保存音轨' : '加入待提交';
    if (!details.tracks.length) message('movie-message', '这部影片没有可识别的音轨。', true);
    else if (waiting) message('movie-message', '这部影片已在识别队列中。');
    else if (state.movie.reprocess) message('movie-message', '识别成功后会备份已有的同名字幕。若同时选择翻译，中文字幕也会重新生成。');
  } catch (error) {
    if (request === detailsRequest && movieDialog.open) message('movie-message', error.message, true);
  }
}

async function chooseFolder(library, path) {
  const request = ++directoryRequest;
  directoryChoice = { library, path };
  byId('directory-use').disabled = true;
  byId('directory-up').disabled = !path;
  byId('directory-list').replaceChildren();
  const source = state.sources.find(item => item.id === library);
  byId('directory-path').textContent = [source?.name, path].filter(Boolean).join('/');
  message('directory-message', '正在读取文件夹…');
  try {
    const data = await api(`/api/folders?${mediaQuery({ library, path })}`);
    if (request !== directoryRequest || !directoryDialog.open) return;
    directoryChoice.path = data.parts.join('/');
    const list = byId('directory-list');
    for (const folder of data.folders) {
      const li = make('li');
      const child = [directoryChoice.path, folder].filter(Boolean).join('/');
      const open = button('file-main', '', () => chooseFolder(library, child));
      open.append(make('span', 'icon folder'), make('span', '', folder));
      li.append(open);
      list.append(li);
    }
    byId('directory-use').disabled = false;
    message('directory-message', data.folders.length ? '' : '这个目录没有子文件夹。');
  } catch (error) {
    if (request === directoryRequest && directoryDialog.open) message('directory-message', error.message, true);
  }
}

async function openDirectoryPicker() {
  const source = byId('directory-source');
  byId('directory-use').disabled = byId('directory-up').disabled = source.disabled = true;
  byId('directory-list').replaceChildren();
  message('directory-message', '正在读取媒体位置…');
  directoryDialog.showModal();
  try {
    state.sources = await api('/api/libraries');
    if (!directoryDialog.open) return;
    source.replaceChildren(...state.sources.map(item => new Option(item.name, item.id)));
    source.value = state.library;
    source.disabled = false;
    await chooseFolder(state.library, state.directory);
  } catch (error) {
    message('directory-message', error.message, true);
  }
}

function parseSubtitle(content) {
  const timestamp = /^(\d+:\d{2}:\d{2}[,.]\d{3})\s*-->\s*(\d+:\d{2}:\d{2}[,.]\d{3})/;
  return content.replace(/\r\n?/g, '\n').trim().split(/\n\s*\n/).flatMap(block => {
    const lines = block.split('\n');
    const index = lines.findIndex(line => timestamp.test(line.trim()));
    if (index === -1) return [];
    const [, start, end] = lines[index].trim().match(timestamp);
    return [{ start, end, text: lines.slice(index + 1).join('\n') }];
  });
}

function renderSubtitle() {
  const filter = byId('subtitle-filter').value.trim().toLocaleLowerCase();
  const rows = subtitleLines.filter(line => `${line.start} ${line.end} ${line.text}`.toLocaleLowerCase().includes(filter));
  const list = byId('cue-list');
  list.replaceChildren();
  for (const line of rows.slice(0, subtitleLimit)) {
    const item = make('li', 'cue');
    item.append(make('span', 'cue-time', `${line.start} – ${line.end}`), make('span', 'cue-text', line.text));
    list.append(item);
  }
  byId('subtitle-more').hidden = rows.length <= subtitleLimit;
  message('subtitle-message', rows.length ? `${rows.length} 条字幕` : '没有匹配的字幕。');
}

async function loadSubtitle(file = '') {
  const request = ++subtitleRequest;
  const query = mediaQuery(subtitleMovie);
  if (file) query.set('file', file);
  byId('subtitle-search').hidden = byId('subtitle-raw').hidden = byId('subtitle-more').hidden = true;
  byId('cue-list').replaceChildren();
  byId('subtitle-engine-label').hidden = translateSubtitle.hidden = true;
  showLocalModel('subtitle', true);
  message('subtitle-message', '正在读取字幕…');
  try {
    const result = await api(`/api/subtitle?${query}`);
    if (request !== subtitleRequest || !subtitleDialog.open) return;
    const select = byId('subtitle-file');
    select.replaceChildren(...result.options.map(name => new Option(name, name)));
    select.value = result.name;
    byId('subtitle-options').hidden = result.options.length < 2;
    byId('subtitle-path').textContent = [locationLabel(subtitleMovie), result.name].filter(Boolean).join(' / ');
    subtitleLines = parseSubtitle(result.content);
    translateSubtitle.hidden = !state.translationEnabled || !subtitleLines.length || result.is_zh;
    byId('subtitle-engine-label').hidden = translateSubtitle.hidden;
    subtitleTranslationBusy(Boolean(subtitleTranslationJob));
    translateSubtitle.dataset.repair = String(result.has_zh);
    translateSubtitle.textContent = result.has_zh ? '补译遗漏并备份旧版' : '翻译此日文字幕为中文';
    subtitleLimit = 100;
    if (subtitleLines.length) {
      byId('subtitle-search').hidden = false;
      renderSubtitle();
    } else {
      const raw = byId('subtitle-raw');
      raw.textContent = result.content;
      raw.hidden = false;
      message('subtitle-message', result.content.trim() ? '显示字幕原文。' : '这份字幕文件没有内容。');
    }
  } catch (error) {
    if (request === subtitleRequest && subtitleDialog.open) message('subtitle-message', error.message, true);
  }
}

function openSubtitle(item) {
  subtitleMovie = item;
  subtitleTranslationJob = undefined;
  byId('subtitle-path').textContent = locationLabel(item);
  byId('subtitle-filter').value = '';
  byId('subtitle-options').hidden = true;
  message('subtitle-translation-status', '');
  subtitleDialog.showModal();
  loadSubtitle();
}

async function queueSubtitleTranslation() {
  if (!subtitleMovie || !state.translationEnabled || subtitleTranslationJob) return;
  const movie = subtitleMovie;
  subtitleTranslationBusy(true);
  message('subtitle-translation-status', '正在提交翻译…');
  try {
    const job = await api('/api/translate', {
      path: movie.path, library: movie.library, subtitle: byId('subtitle-file').value,
      repair: translateSubtitle.dataset.repair === 'true',
      translation_engine: byId('subtitle-engine').value,
      translation_model: byId('subtitle-model').value,
    });
    if (subtitleMovie === movie && subtitleDialog.open) {
      subtitleTranslationJob = job.id;
      message('subtitle-translation-status', '已加入翻译队列。');
    }
    await refreshJobs();
  } catch (error) {
    if (subtitleMovie === movie && subtitleDialog.open) {
      subtitleTranslationBusy(false);
      message('subtitle-translation-status', error.message, true);
    }
  }
}

function renderJobs() {
  const list = byId('jobs');
  const fragment = document.createDocumentFragment();
  let waiting = 0;
  let active = 0;
  for (const job of state.jobs) {
    if (job.status === 'queued') waiting++;
    if (activeStatuses.has(job.status)) active++;
  }
  byId('queue-summary').textContent = active || waiting ? `${active} 处理中 · ${waiting} 待处理` : '空闲';
  message('queue-message', state.jobs.length ? '' : '提交影片后，可在这里查看识别进度。');
  const focusId = document.activeElement?.dataset.job;
  let focus;
  for (const job of state.jobs.slice(0, state.jobLimit)) {
    const row = make('li', 'job');
    row.dataset.status = job.status;
    const top = make('div', 'job-main');
    let status = statusNames[job.status];
    if (job.status === 'queued') {
      if (job.translate_only) status = '待翻译';
      else if (job.reprocess) status = '待重新识别';
    } else if (job.status === 'running' && job.reprocess) {
      status = '重新识别中';
    }
    top.append(make('span', 'job-name', job.path.split('/').pop()), make('span', 'job-status', status));
    row.append(top);
    const directory = locationLabel(job);
    if (directory) row.append(make('p', 'job-path', directory));
    if (activeStatuses.has(job.status)) {
      const bar = make('progress');
      bar.setAttribute('aria-label', job.status === 'translating' ? '翻译进度' : '识别进度');
      if (job.status === 'translating' && job.total_cues) {
        bar.max = job.total_cues;
        bar.value = job.translated;
      } else if (job.status !== 'translating' && job.duration && job.processed > 0) {
        bar.max = job.duration;
        bar.value = Math.min(job.processed, job.duration);
      }
      row.append(bar);
    }
    const foot = make('div', 'job-foot');
    const timing = job.status === 'running' && job.processed ? ` ${timecode(job.processed)}${job.duration ? ` / ${timecode(job.duration)}` : ''}` : '';
    const translated = job.status === 'translating' && job.total_cues ? ` ${job.translated} / ${job.total_cues} 条` : '';
    const outputs = job.translation_ready ? [job.subtitle, job.translation_subtitle].join(' · ') : job.subtitle;
    const models = [];
    if (job.recognition_model) models.push(`${job.recognition_engine === 'api' ? '在线' : '本地'}识别 · ${job.recognition_model}`);
    if (job.translation_model) models.push(`${job.translation_engine === 'api' ? '在线' : '本地'}翻译 · ${job.translation_model}`);
    const detail = job.status === 'done' ? outputs : job.message + timing + translated;
    for (const model of models) row.append(make('p', 'job-path', model));
    for (const backup of job.backups || []) row.append(make('p', 'job-path', `旧版备份 · ${backup}`));
    foot.append(make('p', 'job-message', detail));
    if (job.original_ready || job.status === 'done' || job.status === 'skipped') {
      foot.append(button('text-button', '查看字幕', () => openSubtitle(job)));
    }
    if (pendingStatuses.has(job.status)) {
      const cancel = button('text-button', job.status === 'queued' ? '移出队列' : '停止', async () => {
        cancel.disabled = true;
        try {
          await api('/api/cancel', { id: job.id });
          await refreshJobs();
        } catch (error) {
          cancel.disabled = false;
          message('queue-message', error.message, true);
        }
      });
      cancel.dataset.job = job.id;
      cancel.setAttribute('aria-label', `${cancel.textContent} ${job.path.split('/').pop()}`);
      cancel.disabled = job.status === 'cancelling';
      if (focusId === job.id) focus = cancel;
      foot.append(cancel);
    }
    row.append(foot);
    fragment.append(row);
  }
  list.replaceChildren(fragment);
  focus?.focus({ preventScroll: true });
  byId('more-jobs').hidden = state.jobs.length <= state.jobLimit;
}

async function refreshJobs() {
  const request = ++jobsRequest;
  try {
    const jobs = await api('/api/jobs');
    if (request !== jobsRequest) return;
    if (JSON.stringify(jobs) === JSON.stringify(state.jobs)) {
      if (byId('queue-message').classList.contains('error')) renderJobs();
      await updateTranslationPreview(jobs);
      return;
    }
    const previouslyBusy = busyPaths;
    busyPaths = new Set(jobs.filter(job => pendingStatuses.has(job.status)).map(mediaKey));
    state.jobs = jobs;
    renderJobs();
    const completed = new Set(jobs.filter(job => !job.translate_only && (job.original_ready || job.status === 'skipped')).map(mediaKey));
    const translations = new Set(jobs.filter(job => job.translation_ready).map(mediaKey));
    let changed = false;
    for (const item of state.entries) {
      const key = mediaKey(item);
      if (completed.has(key) && !item.has_srt) {
        item.has_srt = true;
        item.has_preview = true;
        changed = true;
      }
      if (translations.has(key) && !item.has_zh) {
        item.has_zh = true;
        item.has_preview = true;
        changed = true;
      }
      if (busyPaths.has(key) !== previouslyBusy.has(key)) changed = true;
    }
    if (changed) renderFiles();
    await updateTranslationPreview(jobs);
  } catch (error) {
    if (request === jobsRequest) message('queue-message', `无法加载队列。 ${error.message}`, true);
  }
}

async function updateTranslationPreview(jobs) {
  if (!subtitleDialog.open || !subtitleTranslationJob) return;
  const job = jobs.find(item => item.id === subtitleTranslationJob);
  if (job && pendingStatuses.has(job.status)) return;
  subtitleTranslationJob = undefined;
  if (job?.translation_ready) {
    message('subtitle-translation-status', job.repair_translation ? '中文字幕已检查并补译遗漏。' : '简体中文字幕已生成。');
    await loadSubtitle(job.translation_subtitle);
  } else {
    subtitleTranslationBusy(false);
    message('subtitle-translation-status', job?.message || '翻译任务已移出队列。', job?.status === 'failed');
  }
}

byId('refresh').addEventListener('click', () => { browse(state.directory); refreshJobs(); });
byId('choose-directory').addEventListener('click', openDirectoryPicker);
byId('directory-source').addEventListener('change', event => chooseFolder(event.target.value, ''));
byId('directory-up').addEventListener('click', () => chooseFolder(directoryChoice.library, directoryChoice.path.split('/').slice(0, -1).join('/')));
byId('directory-form').addEventListener('submit', event => {
  if (event.submitter === byId('directory-use') && !byId('directory-use').disabled) {
    browse(directoryChoice.path, { reset: true, library: directoryChoice.library });
  }
});
byId('subtitle-filter').addEventListener('input', () => { subtitleLimit = 100; renderSubtitle(); });
byId('subtitle-file').addEventListener('change', event => { byId('subtitle-filter').value = ''; loadSubtitle(event.target.value); });
translateSubtitle.addEventListener('click', queueSubtitleTranslation);
byId('recognition-engine').addEventListener('change', () => showLocalModel('recognition'));
byId('subtitle-engine').addEventListener('change', () => showLocalModel('subtitle'));
translationEngine.addEventListener('change', () => {
  if (translationEngine.value !== 'off') byId('language').value = 'Japanese';
  showLocalModel('translation');
  byId('translation-hint').hidden = translationEngine.value === 'off';
});
byId('language').addEventListener('change', event => {
  if (event.target.value !== 'Japanese') {
    translationEngine.value = 'off';
    showLocalModel('translation');
    byId('translation-hint').hidden = true;
  }
});
byId('subtitle-more').addEventListener('click', () => { subtitleLimit += 100; renderSubtitle(); });
byId('select-folder').addEventListener('click', selectFolder);
byId('clear-selection').addEventListener('click', () => {
  state.selected.clear();
  state.selectionLimit = 12;
  message('batch-message', '');
  renderFiles();
});
byId('more-files').addEventListener('click', () => { state.fileLimit += PAGE_FILES; renderFiles(); });
byId('more-selected').addEventListener('click', () => { state.selectionLimit += 20; renderSelection(); });
byId('more-jobs').addEventListener('click', () => { state.jobLimit += 20; renderJobs(); });
filter.addEventListener('input', () => { state.fileLimit = PAGE_FILES; renderFiles(); });
statusFilter.addEventListener('change', () => { state.fileLimit = PAGE_FILES; renderFiles(); });
reprocessBulk.addEventListener('change', renderFiles);
recursive.addEventListener('change', () => browse(state.directory));
selectVisible.addEventListener('change', () => {
  const eligible = matchingFiles(state.entries).filter(item => available(item));
  if (selectVisible.checked) addSelection(eligible);
  else for (const item of eligible) state.selected.delete(mediaKey(item));
  renderFiles();
});
byId('movie-form').addEventListener('submit', event => {
  if (event.submitter !== movieSelect) return;
  if (state.movie && !movieSelect.disabled && !busyPaths.has(mediaKey(state.movie))) {
    state.selected.set(mediaKey(state.movie), { ...state.movie, track: movieTrack.value === '' ? undefined : Number(movieTrack.value) });
    renderFiles();
  }
});

byId('batch-form').addEventListener('submit', async event => {
  event.preventDefault();
  if (state.submitting || !state.selected.size) return;
  const items = [...state.selected.values()].map(item => ({
    library: item.library, path: item.path, track: item.track, reprocess: item.reprocess,
  }));
  state.submitting = true;
  renderFiles();
  try {
    const result = await api('/api/batch', {
      items, language: byId('language').value, translate: translationEngine.value !== 'off',
      recognition_engine: byId('recognition-engine').value, recognition_model: byId('recognition-model').value,
      translation_engine: translationEngine.value, translation_model: byId('translation-model').value,
    });
    for (const item of items) state.selected.delete(mediaKey(item));
    state.selectionLimit = 12;
    const outcomes = [`已加入 ${result.added} 部`];
    if (result.existing) outcomes.push(`${result.existing} 部已有字幕`);
    if (result.duplicate) outcomes.push(`${result.duplicate} 部已在队列或输出同名`);
    if (result.unavailable) outcomes.push(`${result.unavailable} 部影片无法读取`);
    message('batch-message', outcomes.join(' · '));
    await refreshJobs();
  } catch (error) {
    message('batch-message', error.message, true);
  } finally {
    state.submitting = false;
    renderFiles();
  }
});

renderBreadcrumbs([]);
if (window.location.protocol === 'file:') {
  connection('error', '服务未启动');
  message('files-message', '请启动字幕服务，再通过服务地址打开网页。');
} else {
  api('/api/capabilities').then(updateEngines).catch(() => {});
  (async function restoreDirectory() {
    let location;
    try {
      state.sources = await api('/api/libraries');
      location = JSON.parse(sessionStorage.getItem('subtitle-workbench-library') || sessionStorage.getItem('orin-library'));
    } catch (_) {
      // The default media location also works without a saved selection.
    }
    if (location && state.sources.some(item => item.id === location.library)) {
      browse(location.path, { library: location.library });
    } else {
      browse('');
    }
  })();
  (async function poll() {
    await refreshJobs();
    window.setTimeout(poll, state.jobs.some(job => pendingStatuses.has(job.status)) ? 1400 : 4000);
  })();
}
