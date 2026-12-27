// The whole UI: service list, timeline, log view with paging in both directions, live tail.

const PAGE = 300;
const MAX_ROWS = 4000;
const REFRESH_MS = 15_000;
const RANGES = {
  '1h': { ms: 3_600_000, step: 300 },
  '6h': { ms: 21_600_000, step: 300 },
  '24h': { ms: 86_400_000, step: 900 },
  '7d': { ms: 604_800_000, step: 7200 },
  '30d': { ms: 2_592_000_000, step: 28_800 },
};
const LETTERS = { deploy: 'D', restart: 'R', oom: 'M', exit: 'X' };

const $ = (id) => document.getElementById(id);
const state = {
  services: [],
  service: null, // label, "project/" for a whole project, or null for everything
  query: '',
  errorsOnly: false,
  range: '24h',
  view: 'logs',
  live: true,
  older: null, // cursors of the next page in each direction
  newer: null,
  seen: new Set(),
  events: [],
  focus: null,
};
let generation = 0; // goes up with every new view, so that late responses are ignored
let tail = null;
let loading = false;

/* ---------------------------------------------------------------- helpers */

function element(tag, properties = {}, ...children) {
  const node = Object.assign(document.createElement(tag), properties);
  node.append(...children);
  return node;
}

async function api(path, parameters = {}) {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(parameters)) {
    for (const item of Array.isArray(value) ? value : [value]) {
      if (item !== null && item !== undefined && item !== '') query.append(key, item);
    }
  }
  const response = await fetch(`/api/${path}?${query}`);
  const body = await response.json();
  if (!response.ok) throw new Error(body.error);
  return body;
}

const two = (n) => String(n).padStart(2, '0');
const dayOf = (date) => `${date.getFullYear()}-${two(date.getMonth() + 1)}-${two(date.getDate())}`;
const clockOf = (date) => `${two(date.getHours())}:${two(date.getMinutes())}:${two(date.getSeconds())}`;
/** The time of day, with the date unless it is today. */
const rowTime = (date) => (dayOf(date) === dayOf(new Date()) ? '' : `${dayOf(date).slice(5)} `) + clockOf(date);
const shortTime = (iso) => `${dayOf(new Date(iso))} ${clockOf(new Date(iso))}`;

/** Position right before a time, in the server's "nanoseconds.sequence" form. */
function cursorAt(iso) {
  const seconds = Date.parse(`${iso.slice(0, 19)}Z`) / 1000;
  return `${seconds}${iso.slice(20, 29).padEnd(9, '0')}.0`;
}

function ago(iso) {
  const seconds = Math.max(0, (Date.now() - Date.parse(iso)) / 1000);
  for (const [size, unit] of [[86_400, 'd'], [3600, 'h'], [60, 'm']]) {
    if (seconds >= size) return `${Math.floor(seconds / size)}${unit}`;
  }
  return 'now';
}

function bytes(size) {
  const units = ['B', 'kB', 'MB', 'GB', 'TB'];
  let index = 0;
  for (; size >= 1000 && index < units.length - 1; index++) size /= 1000;
  return `${size.toFixed(index > 1 ? 1 : 0)} ${units[index]}`;
}

function notify(message) {
  $('notice').textContent = message ?? '';
  $('notice').hidden = !message;
}

function describe(event) {
  const { kind, container, image, previous_image: previous, exit_code: code } = event;
  if (kind === 'deploy') {
    return previous && previous !== image
      ? `Deploy of ${container}: ${previous} → ${image}`
      : `Deploy of ${container}: container replaced, same image`;
  }
  if (kind === 'exit') return `${container} exited with code ${code ?? 'unknown'}`;
  if (kind === 'oom') return `${container} ran out of memory`;
  return kind === 'restart' ? `Restart of ${container}` : `First start of ${container} (${image})`;
}

const isBad = (event) => event.kind === 'oom' || (event.kind === 'exit' && event.exit_code !== 0);

/* ---------------------------------------------------------------- selection */

/** Values for the API's `service` parameter. */
function scope() {
  if (state.service === null) return [];
  if (!state.service.endsWith('/')) return [state.service];
  return state.services.filter((s) => `${s.project}/` === state.service).map((s) => s.service);
}

function filters() {
  return { service: scope(), q: state.query, level: state.errorsOnly ? 'error' : '' };
}

function readHash() {
  const values = new URLSearchParams(location.hash.slice(1));
  state.service = values.get('service') || null;
  state.query = values.get('q') ?? '';
  state.errorsOnly = values.get('level') === 'error';
  state.range = Object.hasOwn(RANGES, values.get('range') ?? '') ? values.get('range') : '24h';
  state.view = values.get('view') === 'errors' ? 'errors' : 'logs';
}

function writeHash() {
  const values = new URLSearchParams();
  if (state.service) values.set('service', state.service);
  if (state.query) values.set('q', state.query);
  if (state.errorsOnly) values.set('level', 'error');
  if (state.range !== '24h') values.set('range', state.range);
  if (state.view !== 'logs') values.set('view', state.view);
  history.replaceState(null, '', `#${values}`);
}

function change(values) {
  Object.assign(state, values);
  writeHash();
  show();
}

/* ---------------------------------------------------------------- service list */

function serviceButton(label, name, details = {}) {
  const button = element('button', { type: 'button' });
  button.setAttribute('aria-current', String(state.service === label));
  const dot = element('span', { className: `dot ${details.running ? 'running' : ''}` });
  button.append(dot, element('span', { className: 'name', textContent: name, title: details.title ?? name }));
  if (details.note) button.append(element('small', { textContent: details.note, className: details.bad ? 'bad' : '' }));
  button.addEventListener('click', () => change({ service: label, view: state.view }));
  return element('li', {}, button);
}

function renderServices() {
  const list = $('services');
  const active = list.contains(document.activeElement) ? [...list.querySelectorAll('button')].indexOf(document.activeElement) : -1;
  const items = [serviceButton(null, 'All services', { running: state.services.some((s) => s.state === 'running') })];
  let project = null;
  for (const service of state.services) {
    if (service.project !== project) {
      project = service.project;
      if (project) {
        const count = state.services.filter((s) => s.project === project).length;
        items.push(element('li', { className: 'project', textContent: project }));
        if (count > 1) items.push(serviceButton(`${project}/`, `All of ${project}`, { running: true }));
      }
    }
    const problem = service.containers.find((c) => c.problem && c.state !== 'removed')?.problem;
    const running = service.state === 'running';
    items.push(
      serviceButton(service.service, service.name, {
        running,
        bad: Boolean(problem),
        note: problem ? 'unreadable' : running ? (service.last_time ? ago(service.last_time) : '') : service.state,
        title: problem ?? service.service,
      }),
    );
  }
  if (!state.services.length) items.push(element('li', { className: 'note', textContent: 'No containers found yet.' }));
  list.replaceChildren(...items);
  if (active >= 0) list.querySelectorAll('button')[active]?.focus();
}

async function refreshStatus() {
  try {
    const [status, { services }] = await Promise.all([api('status'), api('services')]);
    state.services = services;
    renderServices();
    const connected = status.docker === 'connected';
    $('docker').textContent = connected ? 'Docker: connected' : 'Docker: not connected';
    $('storage').textContent =
      `Storage: ${bytes(status.size)} of ${bytes(status.max_size)}, ${Math.round(status.retention_seconds / 86_400)} days`;
    $('version').textContent = `logkeep ${status.version}`;
    notify(connected || status.docker === 'connecting' ? null : `Not collecting: ${status.docker}. Retrying.`);
  } catch (error) {
    notify(`Cannot reach logkeep: ${error.message}`);
  }
}

/* ---------------------------------------------------------------- timeline */

function svg(tag, attributes) {
  const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
  return node;
}

function showTip(x, rows) {
  const tip = $('tip');
  tip.replaceChildren(...rows.map((textContent) => element('div', { textContent })));
  tip.hidden = false;
  const width = $('timeline').clientWidth;
  tip.style.left = `${Math.max(0, Math.min(x + 8, width - tip.offsetWidth))}px`;
}

const hideTip = () => ($('tip').hidden = true);

async function drawTimeline() {
  const mine = generation;
  const { ms, step } = RANGES[state.range];
  const stepMs = step * 1000;
  const end = (Math.floor(Date.now() / stepMs) + 1) * stepMs;
  const start = end - ms;
  const since = new Date(start).toISOString();
  const [{ bars }, { events }] = await Promise.all([
    api('volume', { service: scope(), since, step }),
    api('events', { service: scope(), since, limit: 1000 }),
  ]);
  if (mine !== generation) return;
  state.events = events;

  const count = Math.round(ms / stepMs);
  const height = 72;
  const peak = Math.max(1, ...bars.map((bar) => bar.lines));
  const total = bars.reduce((sum, bar) => sum + bar.lines, 0);
  const failed = bars.reduce((sum, bar) => sum + bar.errors, 0);
  const width = $('chart').clientWidth || 800;
  const slot = width / count;
  const chart = svg('svg', { viewBox: `0 0 ${width} ${height}`, preserveAspectRatio: 'none', role: 'img' });
  chart.setAttribute('aria-label', `${total} lines and ${failed} errors in ${count} intervals`);
  const byTime = new Map(bars.map((bar) => [Date.parse(bar.time), bar]));
  const gap = slot > 5 ? 2 : 0.5;
  for (let i = 0; i < count; i++) {
    const time = start + i * stepMs;
    const bar = byTime.get(time) ?? { lines: 0, errors: 0 };
    const x = i * slot;
    const hit = svg('rect', { class: 'hit', x, y: 0, width: slot, height });
    hit.addEventListener('mousemove', () =>
      showTip(x + slot, [`${shortTime(time)}, ${step / 60} min`, `${bar.lines} lines, ${bar.errors} errors`]),
    );
    hit.addEventListener('mouseleave', hideTip);
    hit.addEventListener('click', () => jump(new Date(time).toISOString()));
    chart.append(hit);
    if (!bar.lines) continue;
    const errors = bar.errors ? Math.max(2, (bar.errors / peak) * (height - 4)) : 0;
    const plain = bar.lines > bar.errors ? Math.max(1.5, ((bar.lines - bar.errors) / peak) * (height - 4)) : 0;
    const box = { x: x + gap / 2, width: Math.max(slot - gap, 1) };
    if (errors) chart.append(svg('rect', { class: 'errors', ...box, y: height - errors, height: errors }));
    const lift = errors ? errors + 2 : 0;
    if (plain) chart.append(svg('rect', { class: 'lines', ...box, y: Math.max(0, height - lift - plain), height: plain, rx: Math.min(2, box.width / 3) }));
  }

  // Markers closer together than a badge share one.
  const groups = [];
  for (const event of events) {
    if (event.kind === 'start' || (event.kind === 'exit' && event.exit_code === 0)) continue;
    const x = ((Date.parse(event.time) - start) / ms) * width;
    const last = groups.at(-1);
    if (last && x - last.x < 20) last.events.push(event);
    else groups.push({ x, events: [event] });
  }
  const order = ['oom', 'deploy', 'restart', 'exit'];
  const markers = groups.flatMap(({ x, events: members }) => {
    const main = order.find((kind) => members.some((event) => event.kind === kind));
    const more = members.length > 1 ? `+${members.length - 1}` : '';
    const at = Math.min(Math.max(x, 12), width - 12);
    const badge = element('button', { type: 'button', className: `badge ${main}`, textContent: LETTERS[main] + more });
    const rows = members.slice(-8).map((event) => `${clockOf(new Date(event.time))} ${describe(event)}`);
    badge.setAttribute('aria-label', rows.join('; '));
    const rule = element('span', { className: `rule ${main}` });
    badge.style.left = `${at}px`;
    rule.style.left = `${x}px`;
    const open = () => showTip(at, [dayOf(new Date(members[0].time)), ...rows]);
    badge.addEventListener('mouseenter', open);
    badge.addEventListener('focus', open);
    badge.addEventListener('mouseleave', hideTip);
    badge.addEventListener('blur', hideTip);
    badge.addEventListener('click', () => jump(members.find((event) => event.kind === main).time));
    return [rule, badge];
  });
  $('chart').replaceChildren(chart, ...markers);
  $('peak').textContent = total ? `${total.toLocaleString('en')} lines, at most ${peak.toLocaleString('en')} per ${step >= 3600 ? `${step / 3600} h` : `${step / 60} min`}` : 'No lines in this range';
  const labels = [0, 0.25, 0.5, 0.75, 1].map((part) => {
    const date = new Date(start + part * ms);
    const text = ms > 86_400_000 ? dayOf(date).slice(5) : clockOf(date).slice(0, 5);
    return element('span', { textContent: text });
  });
  $('axis').replaceChildren(...labels);
}

/* ---------------------------------------------------------------- log view */

/** The words to highlight, as the server reads the search text. */
function highlighter() {
  const terms = [];
  for (const match of state.query.matchAll(/(-?)(?:"([^"]*)"?|(\S+))/g)) {
    const term = match[2] ?? match[3];
    if (term && !match[1]) terms.push(term.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'));
  }
  return terms.length ? new RegExp(terms.join('|'), 'gi') : null;
}

function lineRow(line, pattern) {
  const date = new Date(line.time);
  const row = element('div', { className: `line ${line.level}` });
  const at = element('button', {
    type: 'button',
    className: 'at',
    textContent: `${rowTime(date)}.${line.time.slice(20, 23)}`,
    title: `${line.time}\n${line.container}, ${line.stream}\nShow this line in context`,
  });
  at.addEventListener('click', () => jump(line.time, line.service, line.cursor));
  row.append(at);
  if (state.service === null || state.service.endsWith('/')) {
    row.append(element('span', { className: 'from', textContent: line.service, title: line.container }));
  }
  const text = element('span', { className: 'text' });
  let done = 0;
  if (pattern) {
    for (const match of line.text.matchAll(pattern)) {
      text.append(line.text.slice(done, match.index), element('mark', { textContent: match[0] }));
      done = match.index + match[0].length;
    }
  }
  text.append(line.text.slice(done));
  row.append(text);
  if (line.cursor === state.focus) row.classList.add('focus');
  return row;
}

function markerRow(event) {
  const kind = event.kind === 'deploy' ? 'deploy' : isBad(event) ? 'bad' : '';
  const text = `${rowTime(new Date(event.time))}  ${describe(event)}`;
  return element('div', { className: `marker ${kind}` }, element('span', { textContent: text }));
}

const rowKey = (item) => item.cursor ?? `event-${item.id}`;

/** Insert lines and events at their place in time. */
function insert(items) {
  const container = $('lines');
  const pattern = highlighter();
  const fresh = items.filter((item) => !state.seen.has(rowKey(item)));
  // Mostly appended or prepended in order, so walking from the nearer end is short.
  let next = null;
  for (const item of fresh.sort((a, b) => (a.time < b.time ? 1 : a.time > b.time ? -1 : 0))) {
    state.seen.add(rowKey(item));
    const row = item.cursor ? lineRow(item, pattern) : markerRow(item);
    row.dataset.time = item.time;
    row.dataset.key = rowKey(item);
    if (next === null) {
      const first = container.firstElementChild;
      if (first && item.time < first.dataset.time) next = first;
      else {
        let last = container.lastElementChild;
        while (last && last.dataset.time > item.time) last = last.previousElementSibling;
        next = last ? last.nextElementSibling : container.firstElementChild;
      }
    } else {
      while (next.previousElementSibling && next.previousElementSibling.dataset.time > item.time) {
        next = next.previousElementSibling;
      }
    }
    container.insertBefore(row, next);
    next = row;
  }
}

/** Markers that lie within the loaded lines. */
function insertEvents() {
  const rows = [...$('lines').querySelectorAll('.line')];
  const from = state.older ? rows[0]?.dataset.time ?? '~' : '';
  const to = state.newer ? rows.at(-1)?.dataset.time ?? '' : '~';
  insert(state.events.filter((event) => event.time >= from && event.time <= to));
}

/** Keep the page light: drop rows from the end that is out of view. */
function trim(fromTop) {
  const container = $('lines');
  let removed = false;
  while (container.childElementCount > MAX_ROWS) {
    const row = fromTop ? container.firstElementChild : container.lastElementChild;
    state.seen.delete(row.dataset.key);
    row.remove();
    removed = true;
  }
  if (!removed) return;
  const lines = [...container.querySelectorAll('.line')];
  if (fromTop) state.older = lines[0].dataset.key;
  else state.newer = lines.at(-1).dataset.key;
}

const scroller = $('scroll');
const atEnd = () => scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 40;

function updateEndButton(unseen = false) {
  const away = state.newer !== null || !atEnd();
  $('to-end').hidden = !away;
  if (unseen && away) $('to-end').textContent = 'New lines below';
  else if (!away) $('to-end').textContent = 'Go to latest';
}

function setNote(text) {
  document.querySelector('#scroll > .note')?.remove();
  if (text) scroller.prepend(element('p', { className: 'note', textContent: text }));
}

function emptyText() {
  if (!state.services.length) return 'No logs yet. logkeep shows every container on this Docker host as soon as it writes a line.';
  if (state.query || state.errorsOnly) return `Nothing matches in the last ${$('range').selectedOptions[0].text}.`;
  return `No lines in the last ${$('range').selectedOptions[0].text}.`;
}

function rangeStart() {
  return new Date(Date.now() - RANGES[state.range].ms).toISOString();
}

/** Empty the view. The old cursors must go too, or scrolling would load pages of the old view. */
function reset() {
  stopTail();
  state.seen.clear();
  state.older = null;
  state.newer = null;
  $('lines').replaceChildren();
}

/** Load the latest page and start following. */
async function loadLatest() {
  const mine = ++generation;
  reset();
  state.focus = null;
  const waiting = startTail(mine);
  await drawTimeline();
  // Search can return an empty page that says where to continue.
  let page = { lines: [], next: null };
  let before = null;
  setNote('Loading…');
  do {
    page = await api('logs', { ...filters(), since: rangeStart(), before, limit: PAGE });
    if (mine !== generation) return;
    before = page.next;
  } while (!page.lines.length && page.next);
  state.older = page.next;
  state.newer = null;
  insert(page.lines);
  insertEvents();
  waiting.ready();
  setNote($('lines').querySelector('.line') ? null : emptyText());
  scroller.scrollTop = scroller.scrollHeight;
  updateEndButton();
}

/** Show the lines around a time, without filters. */
async function jump(time, service = state.service, focus = null) {
  Object.assign(state, { service, query: '', errorsOnly: false, view: 'logs' });
  const age = Date.now() - Date.parse(time);
  if (age > RANGES[state.range].ms) {
    state.range = Object.keys(RANGES).find((key) => RANGES[key].ms >= age) ?? '30d';
  }
  setLive(false);
  writeHash();
  renderControls();
  const mine = ++generation;
  reset();
  state.focus = focus;
  try {
    await drawTimeline();
    const at = cursorAt(time);
    const [older, newer] = await Promise.all([
      api('logs', { service: scope(), before: at, limit: 100 }),
      api('logs', { service: scope(), after: at, limit: PAGE }),
    ]);
    if (mine !== generation) return;
    state.older = older.next;
    state.newer = newer.next;
    insert([...older.lines, ...newer.lines]);
    insertEvents();
    setNote($('lines').querySelector('.line') ? null : emptyText());
    const target = [...$('lines').children].find((row) => (focus ? row.dataset.key === focus : row.dataset.time >= time));
    if (target) scroller.scrollTop = target.offsetTop - scroller.offsetTop - scroller.clientHeight / 3;
    updateEndButton();
  } catch (error) {
    notify(error.message);
  }
}

async function loadMore(direction) {
  const cursor = direction === 'older' ? state.older : state.newer;
  if (loading || !cursor) return;
  loading = true;
  const mine = generation;
  try {
    const parameters = direction === 'older' ? { before: cursor, since: rangeStart() } : { after: cursor };
    const page = await api('logs', { ...filters(), ...parameters, limit: PAGE });
    if (mine !== generation) return;
    const height = scroller.scrollHeight;
    const top = scroller.scrollTop;
    state[direction] = page.next;
    insert(page.lines);
    insertEvents();
    if (direction === 'older') {
      scroller.scrollTop = top + scroller.scrollHeight - height;
      trim(false);
    } else {
      const before = scroller.scrollHeight;
      trim(true);
      scroller.scrollTop = top - (before - scroller.scrollHeight);
    }
    updateEndButton();
  } catch (error) {
    notify(error.message);
  } finally {
    loading = false;
  }
}

/* ---------------------------------------------------------------- live tail */

function setLive(live) {
  state.live = live;
  $('live').setAttribute('aria-pressed', String(live));
}

function stopTail() {
  tail?.close();
  tail = null;
}

/** Open the tail first and hold its lines until the first page is there, so none are missed. */
function startTail(mine) {
  if (!state.live) return { ready() {} };
  const query = new URLSearchParams();
  for (const label of scope()) query.append('service', label);
  if (state.query) query.set('q', state.query);
  if (state.errorsOnly) query.set('level', 'error');
  let held = [];
  const receive = (items) => {
    if (mine !== generation) return;
    if (held) {
      held.push(...items);
      return;
    }
    if (state.newer) return; // rows at the end were dropped; paging brings these lines
    const follow = atEnd();
    insert(items);
    if (items.length) setNote(null);
    if (follow) {
      trim(true);
      scroller.scrollTop = scroller.scrollHeight;
    }
    updateEndButton(!follow);
  };
  tail = new EventSource(`/api/tail?${query}`);
  tail.addEventListener('lines', (message) => receive(JSON.parse(message.data)));
  tail.addEventListener('marker', (message) => {
    const event = JSON.parse(message.data);
    state.events.push(event);
    receive([event]);
    drawTimeline().catch(() => {});
    refreshStatus();
  });
  tail.addEventListener('dropped', (message) => {
    notify(`${JSON.parse(message.data).count} lines were too fast for the live view. They are stored; reload to see them.`);
  });
  return {
    ready() {
      const items = held;
      held = null;
      receive(items);
    },
  };
}

/* ---------------------------------------------------------------- distinct errors */

async function loadErrors() {
  const mine = ++generation;
  stopTail();
  const { errors } = await api('errors', { service: scope(), limit: 500 });
  if (mine !== generation) return;
  const rows = errors.map((group) => {
    const open = element('button', { type: 'button', textContent: group.sample });
    open.addEventListener('click', () => jump(group.first_time, group.service));
    return element(
      'tr',
      {},
      element('td', { textContent: shortTime(group.first_time) }),
      element('td', { textContent: shortTime(group.last_time) }),
      element('td', { className: 'num', textContent: group.count.toLocaleString('en') }),
      element('td', { textContent: group.service }),
      element('td', {}, open),
    );
  });
  if (!rows.length) rows.push(element('tr', {}, element('td', { colSpan: 5, textContent: 'No errors recorded.' })));
  $('error-rows').replaceChildren(...rows);
}

/* ---------------------------------------------------------------- page */

function renderControls() {
  $('query').value = state.query;
  $('errors-only').checked = state.errorsOnly;
  $('range').value = state.range;
  $('title').textContent = state.service === null ? 'All services' : state.service.replace(/\/$/, '');
  for (const view of ['logs', 'errors']) {
    $(view).hidden = state.view !== view;
    $(`tab-${view}`).setAttribute('aria-selected', String(state.view === view));
  }
  renderServices();
}

async function show() {
  renderControls();
  try {
    await (state.view === 'errors' ? loadErrors() : loadLatest());
  } catch (error) {
    setNote(null);
    notify(error.message);
  }
}

$('search').addEventListener('submit', (event) => {
  event.preventDefault();
  change({ query: $('query').value.trim(), view: 'logs' });
});
// The clear button of a search field sends "search" without a form submission.
$('query').addEventListener('search', () => $('query').value === '' && state.query && change({ query: '' }));
$('errors-only').addEventListener('change', (event) => change({ errorsOnly: event.target.checked, view: 'logs' }));
$('range').addEventListener('change', (event) => change({ range: event.target.value }));
$('live').addEventListener('click', () => {
  setLive(!state.live);
  if (state.live) change({ view: 'logs' });
  else stopTail();
});
$('to-end').addEventListener('click', () => {
  if (state.newer !== null || !state.live) {
    setLive(true);
    show();
  } else scroller.scrollTop = scroller.scrollHeight;
});
for (const view of ['logs', 'errors']) {
  $(`tab-${view}`).addEventListener('click', () => change({ view }));
}
scroller.addEventListener('scroll', () => {
  if (scroller.scrollTop < 300) loadMore('older');
  if (atEnd()) loadMore('newer');
  updateEndButton();
});
document.addEventListener('keydown', (event) => {
  if (event.key === '/' && !event.target.closest('input, select')) {
    event.preventDefault();
    $('query').focus();
  }
});
addEventListener('hashchange', () => {
  readHash();
  show();
});
let resizing;
addEventListener('resize', () => {
  clearTimeout(resizing);
  resizing = setTimeout(() => state.view === 'logs' && drawTimeline().catch(() => {}), 200);
});
setInterval(() => {
  if (document.hidden) return;
  refreshStatus();
  if (state.view === 'logs') drawTimeline().catch(() => {});
}, REFRESH_MS);

readHash();
setLive(true);
await refreshStatus();
await show();
