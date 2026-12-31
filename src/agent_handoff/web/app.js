'use strict';

const $ = (id) => document.getElementById(id);
function h(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (key === 'className') node.className = value;
    else if (key.startsWith('on')) node.addEventListener(key.slice(2), value);
    else if (key === 'text') node.textContent = value;
    else if (key in node && !key.startsWith('aria-')) node[key] = value;
    else node.setAttribute(key, value);
  }
  for (const child of children.flat()) if (child != null) node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  return node;
}

const stepRoles = ['planner', 'researcher', 'implementer', 'verifier', 'recorder', 'user'];

function liveSteps({ steps = [] }) {
  return steps.filter((step) => !step.voided_at);
}
// Reading window.localStorage itself can throw (blocked site data), so the lookup is guarded too.
function storage(name) { try { return window[name]; } catch { return null; } }
function read(name, key, fallback = '') { try { return storage(name).getItem(key) ?? fallback; } catch { return fallback; } }
function write(name, key, value) { try { storage(name).setItem(key, value); } catch { /* Memory remains authoritative. */ } }
function loadToken(locationHash) {
  const key = 'agent-handoff-token';
  const fragmentToken = new URLSearchParams(locationHash.slice(1)).get('token');
  if (fragmentToken !== null) {
    write('localStorage', key, fragmentToken);
    try { storage('sessionStorage')?.removeItem(key); } catch { /* Storage may be blocked. */ }
    return fragmentToken;
  }
  const savedToken = read('localStorage', key, null);
  if (savedToken !== null) return savedToken;

  const legacyToken = read('sessionStorage', key, null);
  if (legacyToken !== null) write('localStorage', key, legacyToken);
  return legacyToken ?? '';
}
function forgetToken() {
  for (const name of ['localStorage', 'sessionStorage']) {
    try { storage(name)?.removeItem('agent-handoff-token'); } catch { /* Storage may be blocked. */ }
  }
}
let token = loadToken(location.hash);
if (new URLSearchParams(location.hash.slice(1)).has('token')) {
  history.replaceState(null, '', location.pathname + location.search);
}
let signedOut = false;
const standaloneQuota = /^\/quota\/?$/.test(location.pathname);
let currentId = null;
let targets = [];
let openerId = null;
let boardSequence = 0;
let detailSequence = 0;
const drafts = new Map();
const selections = new Map(); // Decision form choices per card, preserved when the card is refreshed.
const pending = new Map();
const columns = [
  ['needs_user', 'Needs you', 'attention'],
  ['in_progress', 'In progress', 'running'],
  ['ready', 'Ready', 'waiting'],
  ['done', 'Done', 'done'],
];
const expandedColumns = new Set();
const hiddenCardToggles = new Map();
const statusIcons = { waiting: '○', running: '▶', attention: '◆', done: '✓', failed: '×', stalled: 'Ⅱ' };
const liveTimers = new Map();
const live = (message, { persistent = false } = {}) => {
  const region = $(currentId ? 'detail-live' : $('sessions').open ? 'sessions-live' : $('quota').open ? 'quota-live' : 'live');
  clearTimeout(liveTimers.get(region));
  liveTimers.delete(region);
  region.classList.toggle('toast', !persistent);
  region.textContent = message;
  if (!persistent) {
    liveTimers.set(region, setTimeout(() => {
      region.textContent = '';
      liveTimers.delete(region);
    }, 3000));
  }
};
function eventId() { return globalThis.crypto?.randomUUID?.() || `${Date.now()}-${Math.random().toString(36).slice(2)}-${Math.random().toString(36).slice(2)}`; }
function actionId(key, payload) {
  const signature = JSON.stringify(payload);
  const previous = pending.get(key);
  if (previous?.signature === signature) return previous.id;
  const id = eventId();
  pending.set(key, { signature, id });
  return id;
}
async function api(path, { quiet = false, ...options } = {}) {
  const drawer = /^\/api\/(?:tasks\/|attempts\/|intents\/|artifacts\/|agents\/|targets$)/.test(path)
    ? drawerRefresh : null;
  if (drawer) drawer.requests++;
  try {
    const headers = { 'X-Agent-Handoff-Token': token, 'X-Agent-Handoff-Client': 'ui' };
    if (options.body) headers['Content-Type'] = 'application/json';
    const response = await fetch(path, { ...options, headers });
    if (response.status === 401) {
      forgetToken();
      token = '';
      signedOut = true;
      $('auth-message').textContent = 'Signed out. Run "agent-handoff serve --print-url" and open the link it prints.';
      $('auth-message').hidden = false;
      throw new Error('Authentication required');
    }
    if (options.download && response.ok) return await response.blob();
    let data;
    try { data = await response.json(); } catch { throw new Error('The server returned an invalid response.'); }
    if (!response.ok || !data.ok) {
      const error = new Error(data.error?.message || `Request failed (${response.status})`);
      error.code = data.error?.code;
      error.data = data.error?.data;
      error.status = response.status;
      throw error;
    }
    return data.result;
  } catch (error) {
    if (!quiet) live(`${options.method === 'POST' ? 'Could not save' : 'Could not load'}: ${error.message}`, { persistent: true });
    throw error;
  } finally {
    if (drawer) drawer.requests--;
  }
}
function savedFilters() {
  return { repo: read('localStorage', 'agent-handoff-repo'), needs: read('localStorage', 'agent-handoff-needs') === 'true', q: read('localStorage', 'agent-handoff-search') };
}
const filters = savedFilters();
$('search').value = filters.q;
function syncNeedsFilter() {
  $('all').setAttribute('aria-pressed', String(!filters.needs));
  $('needs').setAttribute('aria-pressed', String(filters.needs));
}
function setNeedsFilter(needs) {
  if (needs === filters.needs) return;
  filters.needs = needs;
  syncNeedsFilter();
  saveFilters();
  refreshBoard();
}
syncNeedsFilter();
function saveFilters() { for (const [key, value] of Object.entries(filters)) write('localStorage', `agent-handoff-${key === 'q' ? 'search' : key}`, String(value)); }
function syncSelectTitle(select) { select.title = select.selectedOptions[0]?.textContent || ''; }
$('repo').addEventListener('change', (event) => { filters.repo = event.target.value; syncSelectTitle(event.target); saveFilters(); refreshBoard(); });
$('all').addEventListener('click', () => setNeedsFilter(false));
$('needs').addEventListener('click', () => setNeedsFilter(true));
$('search').addEventListener('input', (event) => { filters.q = event.target.value; saveFilters(); refreshBoard(); });
$('clear-filters').addEventListener('click', () => {
  filters.repo = $('repo').value = '';
  filters.q = $('search').value = '';
  filters.needs = false;
  syncSelectTitle($('repo'));
  syncNeedsFilter();
  saveFilters();
  $('board').focus({ preventScroll: true });
  return refreshBoard();
});
document.addEventListener('keydown', (event) => {
  if (event.key !== '/' || event.defaultPrevented || event.ctrlKey || event.metaKey ||
      event.altKey || event.isComposing || $('board-controls').hidden || $('detail').open || $('sessions').open || $('quota').open || $('new-card').open) return;
  if (event.target.isContentEditable || event.target.closest?.('input, textarea, select, [role="textbox"]')) return;
  event.preventDefault();
  $('search').focus();
});
function columnContents(key, cards, nowMs, searching) {
  if (searching || !['ready', 'done'].includes(key)) return { recent: cards };
  // The board returns cards in descending update order.
  const recent = key === 'done' ? cards.slice(0, 5)
    : cards.filter((card) => Date.parse(card.updated_at) >= nowMs - 3 * 86400000);
  const hiddenCount = cards.length - recent.length;
  if (!hiddenCount) return { recent };
  const expanded = expandedColumns.has(key);
  const id = `expand-${key}`;
  const toggle = h('button', { id, type: 'button', className: 'secondary column-toggle',
    'aria-expanded': String(expanded), 'aria-controls': `older-${key}`,
    text: expanded ? 'Show fewer' : key === 'done' ? `Show all (${cards.length})` : `Older (${hiddenCount})`,
    onclick: () => {
      toggle.focus({ preventScroll: true });
      if (expanded) expandedColumns.delete(key);
      else expandedColumns.add(key);
      return refreshBoard();
    } });
  const visible = new Set(recent);
  const older = cards.filter((card) => !visible.has(card));
  if (!expanded) for (const card of older) hiddenCardToggles.set(card.task_id, id);
  return { recent, toggle, older: expanded ? older : [] };
}
async function refreshBoard() {
  if (signedOut || document.visibilityState !== 'visible') return;
  if (deferBoardDuringDrag()) return;
  const sequence = ++boardSequence;
  const query = new URLSearchParams();
  if (filters.repo) query.set('repo', filters.repo);
  if (filters.needs) query.set('needs', '1');
  if (filters.q) query.set('q', filters.q);
  try {
    const data = await api(`/api/board?${query}`);
    if (sequence !== boardSequence || deferBoardDuringDrag()) return;
    const noMatches = Object.values(data.counts).every((count) => count === 0);
    // A filter can hide the open card when its status or reasons change.
    const unfiltered = query.size && (noMatches || (currentId && !boardEntry(data, currentId)))
      ? await api('/api/board') : data;
    if (sequence !== boardSequence || deferBoardDuringDrag()) return;
    const totals = noMatches ? unfiltered.counts : data.counts;
    const emptyBoard = Object.values(totals).every((count) => count === 0);
    const nowMs = Date.now();
    const searching = Boolean(query.get('q')?.trim());
    const active = document.activeElement;
    const focusedCard = active?.dataset?.taskId;
    const scrollX = window.scrollX, scrollY = window.scrollY;
    const repo = $('repo');
    repo.replaceChildren(h('option', { value: '', text: 'All repos' }), ...data.repos.map((item) => h('option', { value: item.repo_id, text: item.display_name })));
    repo.value = filters.repo;
    syncSelectTitle(repo);
    const activeFilters = [
      filters.repo && (repo.title || filters.repo),
      filters.needs && 'Needs me',
      filters.q && `“${filters.q}”`,
    ].filter(Boolean);
    const filteredEmpty = activeFilters.length > 0 && noMatches && !emptyBoard;
    $('filter-notice').hidden = activeFilters.length === 0;
    $('no-filter-matches').hidden = !filteredEmpty;
    const filterText = activeFilters.length ? `Filters: ${activeFilters.join(' · ')}` : '';
    if ($('active-filters').textContent !== filterText) $('active-filters').textContent = filterText;
    $('needs-count').textContent = data.needs_user_total;
    document.title = data.needs_user_total > 0 ? `(${data.needs_user_total}) agent-handoff` : 'agent-handoff';
    hiddenCardToggles.clear();
    const nodes = filteredEmpty || emptyBoard ? [] : columns.map(([key, title, tone]) => {
      const cards = data.columns[key] || [];
      const { recent, toggle, older } = columnContents(key, cards, nowMs, searching);
      const heading = h('h2', { className: 'column-heading' },
        h('span', { className: 'column-dot', 'aria-hidden': 'true' }), title,
        h('span', { className: 'count', text: String(data.counts[key]) }));
      return h('section', { className: `column tone-${tone}`, 'aria-label': title, ...columnDropHandlers(key) }, heading,
        dropNote?.column === key ? dropNote.node : null,
        cards.length ? recent.map((card) => cardButton(card, key, nowMs)) : h('p', { className: 'empty', text: 'Nothing here' }),
        toggle, older ? h('div', { id: `older-${key}`, className: 'column-older', hidden: !older.length },
          older.map((card) => cardButton(card, key, nowMs))) : null);
    });
    const board = $('board');
    board.classList.toggle('board-empty', emptyBoard);
    board.replaceChildren(...(emptyBoard
      ? [h('div', { className: 'board-empty-message' },
        h('input', { id: 'new-card-empty', type: 'button', className: 'primary new-card-trigger', value: 'New card',
          'aria-haspopup': 'dialog', 'aria-controls': 'new-card', onclick: (event) => openNewCard(event) }),
        h('p', { className: 'empty', text: 'No cards yet. Click New card to create one. Or open Sessions to make a card from a terminal.' }))]
      : nodes));
    if (focusedCard) focusBoardCard(focusedCard);
    if (active?.id?.startsWith('expand-')) ($(active.id) || board).focus({ preventScroll: true });
    if (active?.id === 'new-card-empty') $(emptyBoard ? 'new-card-empty' : 'new-card-open').focus({ preventScroll: true });
    window.scrollTo(scrollX, scrollY);
    await refreshOpenDetail(boardEntry(unfiltered, currentId));
  } catch { /* The request reports its own error. */ }
}

// Kanban drag and drop
let dragging = null;
let dragCard = null;
let dropTarget = null;
let leaveTimer;
let refreshAfterDrag = false;
let dropNote = null;

function dropAction(card, from, to) {
  const refuse = (reason) => ({ allowed: false, action: null, reason });
  if (from === to) return refuse('Already in this column');
  if (from === 'ready' && to === 'in_progress') return { allowed: true, action: 'send', reason: '' };
  if (from === 'needs_user' && to === 'done') {
    if (card.step_states?.some((state) => ['running', 'stalled', 'failed'].includes(state))) {
      return refuse('A step is still running or failed');
    }
    return { allowed: true, action: 'finish', reason: '' };
  }
  if (to === 'needs_user') return refuse('This column is set by the board, not by you');
  if (from === 'in_progress' && to === 'ready') {
    return refuse('To stop an agent that has stopped, open the card and use Stop waiting');
  }
  if (from === 'done') return refuse('Add a step to reopen a card');
  return refuse('Not a move the board supports');
}

function deferBoardDuringDrag() {
  if (!dragging) return false;
  refreshAfterDrag = true;
  return true;
}

function clearDropNote() {
  if (!dropNote) return;
  clearTimeout(dropNote.timer);
  dropNote.node.remove();
  dropNote = null;
}

function showDropNote({ section, column, result }) {
  clearDropNote();
  live(result.reason);
  const node = h('p', { className: 'drop-note', text: result.reason });
  section.append(node);
  dropNote = { column, node, timer: setTimeout(clearDropNote, 4000) };
}

function clearDropHighlight(section) {
  section.classList.toggle('drop-ok', false);
  section.classList.toggle('drop-no', false);
}

function startCardDrag(event, card, from, button) {
  event.dataTransfer.setData('text/plain', card.task_id);
  event.dataTransfer.effectAllowed = 'move';
  clearDropNote();
  dragging = card.task_id;
  dragCard = { card, from };
  button.classList.toggle('dragging', true);
}

function endCardDrag(button) {
  dragging = null;
  dragCard = null;
  button.classList.toggle('dragging', false);
  clearTimeout(leaveTimer);
  if (dropTarget) {
    clearDropHighlight(dropTarget.section);
    // A refused native drop does not dispatch a drop event.
    if (!dropTarget.result.allowed) showDropNote(dropTarget);
    dropTarget = null;
  }
  if (refreshAfterDrag) {
    refreshAfterDrag = false;
    refreshBoard();
  }
}

function columnDropHandlers(column) {
  return {
    ondragover(event) {
      if (!dragCard) return;
      clearTimeout(leaveTimer);
      const section = event.currentTarget;
      if (dropTarget && dropTarget.section !== section) clearDropHighlight(dropTarget.section);
      const result = dropAction(dragCard.card, dragCard.from, column);
      dropTarget = { section, column, result };
      section.classList.toggle('drop-ok', result.allowed);
      section.classList.toggle('drop-no', !result.allowed);
      if (result.allowed) event.preventDefault();
      event.dataTransfer.dropEffect = result.allowed ? 'move' : 'none';
    },
    ondragleave(event) {
      const section = event.currentTarget;
      if (event.relatedTarget && section.contains(event.relatedTarget)) return;
      clearDropHighlight(section);
      if (dropTarget?.section === section) {
        // Native dragleave on a refused release can arrive just before dragend.
        clearTimeout(leaveTimer);
        leaveTimer = setTimeout(() => { dropTarget = null; }, 0);
      }
    },
    ondrop(event) {
      if (!dragCard) return;
      event.preventDefault();
      clearTimeout(leaveTimer);
      if (dropTarget) clearDropHighlight(dropTarget.section);
      dropTarget = null;
      const { card, from } = dragCard;
      const result = dropAction(card, from, column);
      if (result.allowed) return openDetail(card.task_id, card.title, null, result.action);
      showDropNote({ section: event.currentTarget, column, result });
    },
  };
}

function mountCardMove(data, { nextActionInfo, progress, chooseStep, cardOptions }, drawer) {
  const { task } = data;
  const run = (action) => {
    if (action === 'send') {
      if (nextActionInfo.kind === 'send') chooseStep(nextActionInfo.stepId);
      else live(`The next action is unavailable for sending. ${nextActionInfo.text}`);
    } else if (action === 'finish') {
      showFinishMove(task.task_id, progress, drawer);
    }
  };
  const stepStates = progress.map(({ running, attempt }) => {
    // Match the board summary's treatment of active attempts with outstanding mail.
    if (running && attempt?.messages?.some(({ type }) => type === 'question')) return 'attention';
    if (attempt?.stalled) return 'stalled';
    if (running && attempt?.messages?.some(({ type }) => type === 'escalation')) return 'attention';
    if (running) return 'running';
    return failedAttempt(attempt) ? 'failed' : null;
  });
  const allowed = new Map();
  for (const [key, title] of columns) {
    const result = dropAction({ step_states: stepStates }, task.status, key);
    if (result.allowed) allowed.set(key, { title, action: result.action });
  }
  if (allowed.size) {
    const select = h('select', { id: 'move-card', 'aria-label': 'Move card',
      onchange: () => { move.disabled = !allowed.has(select.value); } },
      h('option', { value: '', text: 'Move to...' }),
      [...allowed].map(([value, { title }]) => h('option', { value, text: title })));
    const move = h('button', { id: 'move-card-submit', type: 'button', className: 'secondary', text: 'Move',
      onclick: () => run(allowed.get(select.value)?.action) });
    if (allowed.has(drawer.moveSelect?.value)) select.value = drawer.moveSelect.value;
    move.disabled = !allowed.has(select.value);
    drawer.moveSelect = select;
    cardOptions.append(h('div', { className: 'move-card-control' }, select, move));
  }
  const action = drawer.moveAction;
  drawer.moveAction = null;
  run(action);
}

function showFinishMove(taskId, progress, drawer) {
  if (drawer.movePanel) {
    drawer.movePanel.focus();
    return;
  }
  const finishable = progress.filter(({ step, done }) => step.role === 'user' && !done).map(({ step }) => step);
  const unfinishedAgent = progress.find(({ step, done }) => step.role !== 'user' && !done);
  let refusal = '';
  if (unfinishedAgent) {
    const { running, attempt, step } = unfinishedAgent;
    refusal = running || attempt?.stalled || failedAttempt(attempt)
      ? 'A step is still running or failed' : `Step ${step.position} must be done first`;
  } else if (!finishable.length) {
    refusal = 'No user step to finish';
  }
  const confirmationText = (start) => `Mark ${finishable.slice(start).map(({ position }) => `step ${position}`).join(', ')} done?`;
  const message = h('p', { id: 'finish-move-text', text: refusal || confirmationText(0) });
  const panel = h('section', { className: 'finish-move', tabIndex: -1, 'aria-labelledby': 'finish-move-text' },
    message);
  drawer.movePanel = panel;
  $('detail-content').prepend(panel);
  if (!refusal) {
    drawer.editors.add(panel);
    let completed = 0;
    const dismiss = () => {
      drawer.movePanel = null;
      drawer.editors.delete(panel);
      panel.remove();
      if (drawer === drawerRefresh) {
        const move = $('move-card');
        if (move) focusDrawerField('move-card');
        else $('card-options-summary').focus({ preventScroll: true });
      }
    };
    const cancel = h('button', { type: 'button', className: 'secondary', text: 'Cancel', onclick: async () => {
      dismiss();
      if (completed) {
        if (drawer === drawerRefresh) await loadDetail(taskId);
        refreshBoard();
      }
    } });
    const confirm = h('button', { type: 'button', className: 'primary', text: 'Confirm', onclick: async () => {
      if (confirm.disabled || drawer !== drawerRefresh || drawer.movePanel !== panel) return;
      confirm.disabled = cancel.disabled = true;
      try {
        for (; completed < finishable.length; completed++) {
          await postUserStepDone(taskId, finishable[completed].step_id);
        }
        dismiss();
        if (drawer === drawerRefresh) {
          live('Steps marked done');
          await loadDetail(taskId);
        }
        refreshBoard();
      } catch {
        message.textContent = confirmationText(completed);
        confirm.disabled = cancel.disabled = false;
      }
    } });
    panel.append(h('div', { className: 'actions' }, confirm, cancel));
  }
  panel.scrollIntoView({ block: 'start' });
  panel.focus({ preventScroll: true });
}
// End Kanban drag and drop

function findCard(id) { return [...$('board').querySelectorAll('button[data-task-id]')].find((button) => button.dataset.taskId === id); }
function focusBoardCard(id) {
  const toggle = hiddenCardToggles.get(id);
  (findCard(id) || (toggle && $(toggle)) || $('board')).focus({ preventScroll: true });
}
function reasonStatus(reason) {
  if (/usage limit/i.test(reason)) return ['stalled', 'Usage limit'];
  if (/sign in/i.test(reason)) return ['stalled', 'Sign-in required'];
  if (/stopped without finishing/i.test(reason)) return ['stalled', 'Agent stopped'];
  if (/agent question/i.test(reason)) return ['attention', 'Question'];
  if (/agent paused/i.test(reason)) return ['attention', 'Agent paused'];
  if (/agent has not started/i.test(reason)) return ['attention', 'Agent not started'];
  if (/used all its \d+ messages/i.test(reason)) return ['attention', 'More messages?'];
  if (/agent escalation/i.test(reason)) return ['attention', 'Escalation'];
  if (/: failed$|: cancelled$/i.test(reason)) return ['failed', /failed$/i.test(reason) ? 'Attempt failed' : 'Attempt cancelled'];
  if (/: a decision is needed$/i.test(reason)) return ['attention', 'Decision needed'];
  if (/^verdict(?::| has no per-criterion lines$)/i.test(reason)) return ['attention', 'Verdict review'];
  return ['attention', ''];
}
function taskStatus(state, reasons = [], activeLabel) {
  if (state === 'done') return ['done', 'Done'];
  if (state === 'in_progress') {
    const tone = !activeLabel || activeLabel === 'Running' || activeLabel === 'Sending' ? 'running' : 'waiting';
    return [tone, activeLabel || 'In progress'];
  }
  if (state === 'needs_user') {
    const [tone, summary] = reasonStatus(reasons[0] || '');
    return [tone, summary ? `Waiting for you · ${summary.toLowerCase()}` : 'Waiting for you'];
  }
  return ['waiting', 'Ready'];
}
function attemptStatus(attempt) {
  if (!attempt) return ['waiting', 'Waiting to start'];
  if (attempt.result_accepted) return ['done', 'Failed, result accepted'];
  if (attempt.state === 'queued' && attempt.held) return ['waiting', holdLabel(attempt.held)];
  if (attempt.messages?.some((msg) => isBlockedStart(attempt, msg))) return ['attention', BLOCKED_START_LABEL];
  if (attempt.messages?.length) {
    if (attempt.messages.some((msg) => msg.type === 'question')) return ['attention', 'Question'];
    if (!attempt.stalled) return ['attention', attempt.messages.every(isPause) ? 'Agent paused' : 'Escalation'];
  }
  if (attempt.stalled) return ['stalled', 'Stalled'];
  if (attempt.peer?.status === 'waiting') return ['waiting', `Waiting for step ${attempt.peer.position}`];
  const tones = { running: 'running', claimed: 'running', unknown_sent: 'attention', succeeded: 'done', failed: 'failed', cancelled: 'failed' };
  return [tones[attempt.state] || 'waiting', attempt.label];
}
function holdLabel({ reason, until }) {
  if (reason === 'quota_low') {
    const reset = new Date(until || NaN);
    if (Number.isNaN(reset.getTime())) return 'Waiting: Codex quota is below the reserve';
    const now = new Date();
    const time = reset.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
    const day = reset.toDateString() === now.toDateString() ? '' : reset.toLocaleDateString(undefined, {
      month: 'short', day: 'numeric', year: reset.getFullYear() === now.getFullYear() ? undefined : 'numeric',
    });
    return `Waiting: Codex quota resets ${day ? day + ' ' : ''}${time}`;
  }
  const labels = {
    busy: 'Waiting: another Codex task is running',
    previous_failed: 'Waiting: the last Codex task failed; lift the pause to continue',
    quota_unknown: 'Waiting: quota could not be read',
    paused: 'Waiting: Codex is paused',
  };
  return labels[reason] || 'Queued';
}
// The host sends this subject when a worker ended its turn with the task still open: a pause, not an error.
const PAUSED_SUBJECT = 'Worker stopped without reporting';
function isPause(message) {
  return message?.type === 'escalation' && (message.subject || '').trim() === PAUSED_SUBJECT;
}
// The agent shows a prompt of its own before it can take the brief. Only its terminal can answer that, not a reply here.
const BLOCKED_START_SUBJECT = 'Worker needs a person before it can start';
const BLOCKED_START_LABEL = 'Needs you in its terminal';
function isBlockedStart(attempt, message) {
  return attempt?.state === 'unknown_sent' && message?.type === 'escalation'
    && (message.subject || '').trim() === BLOCKED_START_SUBJECT;
}
function statusIcon(tone, className = 'status-icon') {
  return h('span', { className: `${className} tone-${tone}`, 'aria-hidden': 'true', text: statusIcons[tone] });
}
function statusLabel([tone, label], className = 'status-line') {
  const text = document.createTextNode('');
  text.textContent = label ?? '';
  return h('span', { className: `${className} tone-${tone}` }, statusIcon(tone), text);
}
function reasonList(reasons) {
  return h('ul', { className: 'reasons', role: 'list' }, reasons.map((reason) =>
    h('li', { className: 'reason', role: 'listitem' }, statusIcon(reasonStatus(reason)[0]),
      h('span', { text: reason.replace(/^step /, 'Step ') }))));
}
function repoChip(name) {
  return name ? h('span', { className: 'repo-chip', title: name, text: name }) : null;
}
// Relative time
function relativeTime(iso, nowMs) {
  if (typeof iso !== 'string' ||
      !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]00:00)$/.test(iso) ||
      !Number.isFinite(nowMs)) return '';
  const timestamp = Date.parse(iso);
  if (!Number.isFinite(timestamp)) return '';
  const date = new Date(timestamp).toISOString().slice(0, 10);
  if (date !== iso.slice(0, 10)) return '';
  const minutes = Math.floor((nowMs - timestamp) / 60000);
  if (minutes < 1) return 'just now';
  if (minutes < 60) return `${minutes} min ago`;
  if (minutes < 1440) return `${Math.floor(minutes / 60)} h ago`;
  if (minutes < 10080) return `${Math.floor(minutes / 1440)} d ago`;
  return date;
}
// End relative time
function cardButton(card, column, nowMs) {
  const reasons = card.reasons || [];
  const status = reasons.length
    ? [reasonStatus(reasons[0])[0], reasons[0].replace(/^step /, 'Step ')]
    : taskStatus(column, reasons, card.active_label);
  const states = card.step_states || [];
  const time = relativeTime(card.updated_at, nowMs);
  const button = h('button', { type: 'button', className: `card tone-${status[0]}`, title: card.title,
    'aria-haspopup': 'dialog', 'aria-controls': 'detail', 'aria-expanded': String(currentId === card.task_id),
    ondragstart: (event) => startCardDrag(event, card, column, button),
    ondragend: () => endCardDrag(button),
    onclick: () => openDetail(card.task_id, card.title) },
    h('strong', { className: 'card-title', text: card.title }),
    h('span', { className: 'card-meta' },
      h('span', { className: 'id-chip', text: card.task_id }), repoChip(card.repo_name),
      card.agent ? h('span', { className: 'agent-chip', title: card.agent },
        h('span', { 'aria-hidden': 'true', text: '●' }), card.agent) : null,
      time ? h('time', { className: 'card-time', dateTime: card.updated_at, title: card.updated_at, text: time }) : null),
    h('span', { className: 'step-progress' },
      states.length ? h('span', { className: 'step-bar', role: 'img', 'aria-label': `Steps: ${states.join(', ')}` },
        states.map((state) => h('span', { className: `step-segment tone-${state}` }))) : null,
      h('span', { className: 'step-count', text: `${card.steps_done}/${card.steps_total} steps` })),
    card.closure ? h('span', { className: 'note', text: card.closure.note }) : null,
    h('span', { className: 'card-status' }, statusLabel(status),
      reasons.length > 1 ? h('span', { className: 'badge more-reasons' },
        h('span', { 'aria-hidden': 'true', text: `+${reasons.length - 1}` }),
        h('span', { className: 'sr-only', text: `${reasons.length - 1} more ${reasons.length === 2 ? 'reason' : 'reasons'}` })) : null));
  button.dataset.taskId = card.task_id;
  button.draggable = !card.closure;
  return button;
}
// Open drawer refresh
let drawerRefresh = null;

function boardEntry(data, id) {
  return id ? Object.values(data.columns).flat().find((card) => card.task_id === id) : undefined;
}

function drawerBusy(drawer) {
  if (drawer.loading || drawer.requests || drawer.editors.size) return true;
  const active = document.activeElement;
  if (!active) return false;
  if (active.id === 'move-card') return true;
  if (!$('detail-content').contains(active)) return false;
  const tag = active.tagName.toLowerCase();
  return tag === 'textarea' || tag === 'select' || (tag === 'input' && active.type === 'text');
}

async function refreshOpenDetail(card) {
  const drawer = drawerRefresh;
  if (!drawer || drawer.id !== currentId) return;
  if (card) {
    const fingerprint = JSON.stringify([card.status, card.reasons, card.step_states, card.active_label, card.peer_activity, card.revision, card.updated_at, card.held, card.closure]);
    if (drawer.fingerprint !== null && drawer.fingerprint !== fingerprint) drawer.due = true;
    drawer.fingerprint = fingerprint;
  }
  if (drawer.due && !drawerBusy(drawer)) {
    drawer.due = false;
    await loadDetail(drawer.id, '', drawer);
  }
}
// End Open drawer refresh

async function openDetail(id, title, returnFocus = null, moveAction = null) {
  if (currentId && currentId !== id) findCard(currentId)?.setAttribute('aria-expanded', 'false');
  openerId = returnFocus || id;
  currentId = id;
  drawerRefresh = {
    id, fingerprint: null, due: false, loading: false, requests: 0, editors: new Set(), moveAction,
    review: { entries: new Map() }, folds: new Map(), addStep: {}, rename: {}, replies: new Map(), comment: {},
  };
  if (!returnFocus) findCard(id)?.setAttribute('aria-expanded', 'true');
  $('detail-title').textContent = title;
  $('detail-title').title = title;
  $('detail-meta').replaceChildren();
  $('detail-live').textContent = '';
  $('decision-jump').hidden = true;
  $('detail-content').replaceChildren(h('div', { className: 'loading-skeleton', role: 'status' },
    h('span', { className: 'sr-only', text: 'Loading task…' }),
    h('span', { className: 'skeleton-line', 'aria-hidden': 'true' }),
    h('span', { className: 'skeleton-line', 'aria-hidden': 'true' }),
    h('span', { className: 'skeleton-line', 'aria-hidden': 'true' })));
  $('detail-content').scrollTop = 0;
  if ($('detail').open) $('detail-close').focus();
  else $('detail').showModal();
  await loadDetail(id);
}
async function loadDetail(id, banner = '', background = null, afterAcceptance = false) {
  if (!id || currentId !== id) return;
  const sequence = ++detailSequence;
  const drawer = drawerRefresh;
  if (drawer) drawer.loading = true;
  try {
    const [data, targetData] = await Promise.all([api(`/api/tasks/${encodeURIComponent(id)}`), api('/api/targets')]);
    if (currentId !== id || sequence !== detailSequence) return;
    if (drawer && afterAcceptance && !reviewVerdicts(data).length) {
      const query = new URLSearchParams();
      if (filters.repo) query.set('repo', filters.repo);
      const board = await api(`/api/board?${query}`).catch(() => null);
      if (currentId !== id || sequence !== detailSequence) return;
      drawer.review.next = board?.columns.needs_user?.find((card) => card.task_id !== id);
    }
    if (drawer) drawer.loading = false;
    if (background && drawerBusy(background)) {
      background.due = true;
      return;
    }
    targets = targetData.targets || [];
    const activeSteps = liveSteps(data);
    if (drawer && activeSteps.some((step) =>
      step.intent?.attempts?.at(-1)?.checks?.some((check) => check.status === 'pending'))) drawer.due = true;
    drawer?.editors.clear();
    if (drawer) drawer.movePanel = null;
    renderDetail(data, targetData, banner, activeSteps, drawer?.review, drawer);
  } catch {
    if (currentId !== id || sequence !== detailSequence) return;
    if (background) {
      background.due = true;
    } else if ($('decision-jump').hidden) {
      $('detail-content').replaceChildren(h('div', { className: 'actions' },
        h('button', { type: 'button', className: 'secondary', text: 'Retry', onclick: () => {
          $('detail-live').textContent = '';
          loadDetail(id);
        } })));
    }
  } finally {
    if (drawer && sequence === detailSequence) drawer.loading = false;
  }
}
function closeDetail() {
  currentId = null;
  drawerRefresh = null;
  $('detail').close();
  const card = typeof openerId === 'string' ? findCard(openerId) : null;
  card?.setAttribute('aria-expanded', 'false');
  if (card) card.focus({ preventScroll: true });
  else if (typeof openerId === 'string') focusBoardCard(openerId);
  else (openerId || $('board')).focus({ preventScroll: true });
}
$('detail-close').addEventListener('click', closeDetail);
$('detail').addEventListener('cancel', (event) => { event.preventDefault(); closeDetail(); });
function onBackdrop(event) {
  const drawer = event.currentTarget;
  if (event.target !== drawer) return false;
  const bounds = drawer.getBoundingClientRect();
  return event.clientX < bounds.left || event.clientX >= bounds.right ||
    event.clientY < bounds.top || event.clientY >= bounds.bottom;
}
let backdropPress = false;
$('detail').addEventListener('pointerdown', (event) => { backdropPress = onBackdrop(event); });
$('detail').addEventListener('click', (event) => {
  if (backdropPress && onBackdrop(event)) closeDetail();
  backdropPress = false;
});
$('decision-jump').addEventListener('click', () => {
  focusDrawerField('decision-text', 'decision');
});
function drawerDisclosure(folds, id, title, content, keepOpen = () => false) {
  const disclosure = h('details', { id, className: 'drawer-disclosure' },
    h('summary', { id: `${id}-summary`, text: title, onclick: (event) => {
      if (disclosure.open && keepOpen()) event.preventDefault();
    } }), content);
  disclosure.open = Boolean(keepOpen() || folds?.get(id)?.open);
  // Keep unsent text and validation messages visible when a disclosure is toggled.
  disclosure.addEventListener('toggle', () => { if (!disclosure.open && keepOpen()) disclosure.open = true; });
  folds?.set(id, disclosure);
  return disclosure;
}

function renderDetail(data, targetData, banner, activeSteps = liveSteps(data), reviewState = { entries: new Map() }, drawer) {
  const { task, steps, artifacts, comments } = data;
  const panel = $('detail-content');
  const active = document.activeElement;
  $('detail-title').textContent = task.title;
  $('detail-title').title = task.title;
  $('detail-meta').replaceChildren(h('span', { className: 'id-chip', text: task.task_id }),
    statusLabel(taskStatus(task.status), 'status-badge'));
  const repo = repoChip(task.repo_name);
  if (repo) $('detail-meta').append(repo);
  const verdicts = reviewVerdicts(data);
  const verdictReasons = new Set(verdicts.map((artifact) => artifact.verdict_reason));
  const otherReasons = (task.reasons || []).filter((reason) => !verdictReasons.has(reason));
  let selectStep;
  let hasDecisionDraft = () => false;
  const decision = renderDecision(data, targetData, (select, hasDraft) => {
    selectStep = select;
    hasDecisionDraft = hasDraft || hasDecisionDraft;
  }, activeSteps);
  const chooseStep = (stepId) => {
    selectStep(stepId);
    focusDrawerField('decision-text', 'decision');
  };
  const progress = activeSteps.map(stepProgress);
  const nextActionInfo = nextAction(data, progress);
  const next = !task.closure && (!verdicts.length || otherReasons.length)
    ? renderNextAction(nextActionInfo, activeSteps, chooseStep, otherReasons) : null;
  const closure = task.closure ? h('p', { className: 'note', text: `Closed: ${task.closure.note}` }) : null;
  const review = verdicts.length ? renderReviewBlock(verdicts, activeSteps, chooseStep, reviewState) : null;
  const nextCard = !review && reviewState.next;
  const nextReview = nextCard ? h('button', { id: 'next-review-card', type: 'button', className: 'secondary',
    text: `Next card to review: ${nextCard.task_id}`, onclick: () => openDetail(nextCard.task_id, nextCard.title) }) : null;
  const progressById = new Map(progress.map((item) => [item.step.step_id, item]));
  const due = progress.find(({ done }) => !done);
  const partner = peerToSend(progress);
  const { resultsByStep, unlinked } = stepResults(activeSteps, artifacts);
  const openSteps = openFinishedSteps.get(task.task_id) || new Set();
  openFinishedSteps.set(task.task_id, openSteps);
  const stepSection = h('section', {}, h('h3', { text: 'Steps' }),
    data.peer_overlaps?.length ? renderPeerOverlaps(data.peer_overlaps, steps) : null, steps.length
    ? h('ol', { className: 'timeline', role: 'list' }, steps.map((step) => {
      const item = progressById.get(step.step_id);
      if (!item) return renderStep(step);
      const { attempt, done } = item;
      const label = task.closure ? null : renderStepSendLabel(step, due, partner);
      const fold = done && attempt?.state === 'succeeded' && !attempt.messages?.length
        && !attempt.stalled && attempt.primary_action !== 'reconcile';
      return renderStep(step, label ? () => chooseStep(step.step_id) : null, label,
        resultsByStep.get(step.step_id), fold ? openSteps : null, data, drawer?.replies,
        next && nextActionInfo.stepId === step.step_id ? nextActionInfo.kind : null);
    })) : h('p', { className: 'empty', text: 'No steps yet' }),
    task.closure ? null : drawerDisclosure(drawer?.folds, 'add-step', 'Add step', renderAddStep(task.task_id, data.checks, drawer?.addStep),
      () => !activeSteps.length || drawer?.addStep.hasDraft?.()));
  const peerThread = data.peer_messages?.length ? drawerDisclosure(drawer?.folds, 'peer-messages',
    `Messages between steps (${data.peer_messages.length})`, renderPeerMessages(data.peer_messages, steps)) : null;
  const stepAttempts = (step) => [...(step.earlier_attempts || []), ...(step.intent?.attempts || [])];
  const historyGroups = steps.filter((step) => stepAttempts(step).length).map((step) =>
    h('div', { className: 'history-group' }, h('h4', { text: step.title }),
      stepAttempts(step).map((attempt, index) => h('p', { className: 'history-row' },
        h('span', { className: 'meta', text: `Attempt ${index + 1} · ${attempt.attempt_id}` }),
        statusLabel(attemptStatus(attempt), 'status-badge')))));
  const history = drawerDisclosure(drawer?.folds, 'attempt-history', 'Attempt history',
    historyGroups.length ? historyGroups : h('p', { className: 'empty', text: 'No attempts yet' }));
  const artifactSection = unlinked.length ? h('section', {}, h('h3', { text: resultsByStep.size ? 'Other files' : 'Files' }),
    unlinked.map((artifact) => renderArtifact(artifact, data))) : null;
  const hasComment = () => Boolean(drawer?.comment.input?.value);
  const hasRename = () => Boolean(drawer?.rename.input);
  const comment = drawerDisclosure(drawer?.folds, 'comment', 'Comment', renderComments(task.task_id, comments, drawer?.comment),
    hasComment);
  const cardOptions = drawerDisclosure(drawer?.folds, 'card-options', 'Card options', renderRename(task, drawer?.rename),
    hasRename);
  const more = drawerDisclosure(drawer?.folds, 'more',
    comments?.length ? `More · ${comments.length} comment${comments.length === 1 ? '' : 's'}` : 'More',
    [comment, cardOptions, history], () => hasComment() || hasRename());
  const focusOptions = () => $(more.open ? 'card-options-summary' : 'more-summary').focus({ preventScroll: true });
  const decisionFold = task.closure ? null
    : drawerDisclosure(drawer?.folds, 'decision-fold', 'Decision', decision, hasDecisionDraft);
  const restoreFocus = panel.contains(active);
  panel.replaceChildren(...[review, nextReview, next, banner ? h('p', { className: 'alert', role: 'alert', text: banner }) : null,
    closure, stepSection, artifactSection, peerThread, decisionFold, more].filter(Boolean));
  const decisionJump = $('decision-jump');
  decisionJump.hidden = Boolean(task.closure);
  const moveAction = drawer?.moveAction;
  if (drawer && !task.closure) mountCardMove(data, { nextActionInfo, progress, chooseStep, cardOptions }, drawer);
  if (!moveAction && (restoreFocus || (active === document.body && $('detail').open))) {
    const replacement = active.id && $(active.id);
    if (replacement && !replacement.disabled && !replacement.hidden) replacement.focus({ preventScroll: true });
    else if (active.id?.startsWith('move-card')) focusOptions();
    else if (nextReview) nextReview.focus();
    else if (task.closure) focusOptions();
    else decisionJump.focus({ preventScroll: true });
  }
}

function renderRename(task, state = {}) {
  const container = h('div', { className: 'drawer-rename' });
  const showEditor = (value, focus) => {
    const title = h('input', { id: 'rename-card-title', type: 'text', value, required: true });
    state.input = title;
    const field = titleField(title, 'rename-card-title-error');
    const { form } = drawerMutationForm([h('label', { className: 'field' }, 'Card title', title), field[1]],
      () => {
        const value = enteredTitle(field);
        if (!value) return;
        if (value === task.title) return 'unchanged';
        return postDrawerChange(task.task_id, 'rename', { title: value }, 'Card renamed', () => {
          state.input = null;
        });
      },
      () => { state.input = null; container.replaceChildren(rename); rename.focus(); });
    container.replaceChildren(form);
    if (focus) title.focus();
  };
  const rename = h('button', { id: 'rename-card', type: 'button', className: 'secondary', text: 'Rename',
    onclick: () => showEditor(task.title, true) });
  if (state.input) showEditor(state.input.value, false);
  else container.append(rename);
  return container;
}
// Next action derivation
function stepProgress(step) {
  const attempt = step.intent?.attempts?.at(-1);
  const checks = attempt?.checks || [];
  // A step marked done by hand counts whatever its role (the coordinator did it without sending it).
  const done = Boolean(step.done) || step.role !== 'user' && (Boolean(attempt?.result_accepted)
      || (attempt?.state === 'succeeded' && !checks.some((check) => ['failed', 'pending'].includes(check.status))));
  const running = ['queued', 'claimed', 'accepted', 'running'].includes(attempt?.state)
    || (attempt?.state === 'succeeded' && checks.some((check) => check.status === 'pending'));
  const message = attempt?.messages?.find((item) => item.type === 'question' || item.type === 'escalation');
  return { step, attempt, done, running, message };
}

// A paired step nobody was sent, while its partner is already at work and may be waiting for it.
function peerToSend(steps) {
  return steps.find(({ step, attempt, done }) => step.peer_step_id && !attempt && !done
    && steps.some((other) => other.step.step_id === step.peer_step_id && other.running));
}
function failedAttempt(attempt) {
  return !attempt?.result_accepted && ['failed', 'cancelled'].includes(attempt?.state);
}

function nextAction(data, steps = liveSteps(data).map(stepProgress)) {
  const result = (text, kind = null, step = null, messageId = null) =>
    ({ text, kind, stepId: step?.step_id ?? null, messageId });
  if (!steps.length) return result('Add a step to start', 'add');
  const partner = peerToSend(steps);
  if (partner && steps.every(({ message }) => !message || isPause(message))) {
    return result(`Send step ${partner.step.position} too: the step it works with has started`, 'send', partner.step);
  }
  const asking = steps.find(({ message }) => message);
  if (asking && isBlockedStart(asking.attempt, asking.message)) {
    return result(`Step ${asking.step.position}: answer the agent in its Orca terminal`, 'show', asking.step);
  }
  if (asking) return result(`Step ${asking.step.position}: ${isPause(asking.message) ? 'the agent paused, reply to continue' : 'the agent is asking you'}`, 'answer', asking.step, asking.message.message_id);
  const stopped = steps.find(({ attempt }) => attempt?.stalled || attempt?.primary_action === 'reconcile');
  if (stopped) return result(`Step ${stopped.step.position}: ${stopped.attempt.stalled ? 'the agent stopped' : 'check before sending again'}`, 'show', stopped.step);
  const talkative = steps.find(({ step, running }) => running && step.peer_usage?.wants_more);
  if (talkative) return result(`Step ${talkative.step.position} wants to send more messages`, 'show', talkative.step);
  const failed = steps.find(({ step, attempt }) => step.role !== 'user' && failedAttempt(attempt));
  if (failed) return result(`Step ${failed.step.position} failed`, 'retry', failed.step);
  const failedCheck = steps.find(({ attempt }) => attempt?.state === 'succeeded'
    && attempt.checks?.some((check) => check.status === 'failed'));
  if (failedCheck) return result(`Step ${failedCheck.step.position}: check failed`, 'show', failedCheck.step);
  const due = steps.find(({ done }) => !done);
  if (due?.step.role === 'user') return result(`Step ${due.step.position} is yours: ${due.step.title}`, 'done', due.step);
  const active = steps.find(({ running, attempt }) => running && attempt.peer?.status !== 'waiting')
    || steps.find(({ running }) => running);
  if (active) {
    const { step, attempt } = active;
    if (attempt.peer?.status === 'waiting') {
      return result(`Step ${step.position} is waiting for step ${attempt.peer.position}`, null, step);
    }
    const queued = attempt.state === 'queued';
    if (queued && attempt.held) {
      const label = holdLabel(attempt.held);
      return result(`Step ${step.position} is ${label[0].toLowerCase() + label.slice(1)}`, null, step);
    }
    const ref = attempt.target?.session_ref || '';
    const agent = attempt.target?.expect?.agent || attempt.model_choice?.profile
      || (ref.startsWith('pool:') ? `${ref.slice(5)} pool` : ref.split('@')[0]) || 'agent';
    return result(`Step ${step.position} is ${queued ? 'queued' : 'running'} (${agent})`, null, step);
  }
  return due ? result(`Next: step ${due.step.position}, ${due.step.title}`, 'send', due.step) : result('All steps done');
}
// End Next action derivation

// Step results and finished step disclosures
const openFinishedSteps = new Map();
function stepResults(steps, artifacts) {
  const stepByArtifact = new Map(), stepByAttempt = new Map();
  for (const step of steps) {
    for (const attempt of [...(step.earlier_attempts || []), ...(step.intent?.attempts || [])]) {
      stepByAttempt.set(attempt.attempt_id, step.step_id);
      const id = attempt.worktree?.diff_artifact_id;
      if (id) stepByArtifact.set(id, step.step_id);
    }
  }
  const resultsByStep = new Map();
  const unlinked = [];
  for (const artifact of artifacts) {
    const stepId = stepByAttempt.get(artifact.attempt_id) || stepByArtifact.get(artifact.artifact_id);
    if (!stepId) unlinked.push(artifact);
    else {
      if (!resultsByStep.has(stepId)) resultsByStep.set(stepId, []);
      resultsByStep.get(stepId).push(artifact);
    }
  }
  return { resultsByStep, unlinked };
}
// End step results and finished step disclosures

// Drawer action shortcuts
function focusDrawerField(fieldId, sectionId = fieldId) {
  const field = $(fieldId);
  for (let fold = field?.closest?.('details'); fold; fold = fold.parentElement?.closest('details')) {
    fold.open = true;
  }
  $(sectionId)?.scrollIntoView({ block: 'start' });
  field?.focus({ preventScroll: true });
}

function renderNextAction(action, steps, chooseStep, reasons = []) {
  // The step's own reason says more than the general line, so it takes its place instead of repeating it below.
  const position = steps.find((step) => step.step_id === action.stepId)?.position;
  const own = action.kind === 'send' ? undefined : reasons.find((reason) => reason.startsWith(`step ${position}: `));
  const others = reasons.filter((reason) => reason !== own);
  const text = own && action.kind !== 'done' ? own.replace(/^step /, 'Step ') : action.text;
  const labels = {
    answer: 'Answer', show: 'Show', retry: 'Send again', done: 'Mark done', add: 'Add step',
    send: `Send step ${steps.find((step) => step.step_id === action.stepId)?.position}`,
  };
  const handlers = {
    answer: () => focusDrawerField(`reply-${action.messageId}`),
    show: () => $(`step-${action.stepId}`)?.scrollIntoView({ block: 'start' }),
    // Same as the step's own Send again: resend the last instructions when the board allows it.
    retry: () => {
      const step = steps.find((item) => item.step_id === action.stepId);
      if (step?.intent?.attempts?.at(-1)?.can_resend) resend(step.intent.intent_key, false, button);
      else chooseStep(action.stepId);
    },
    done: () => completeUserStep(action.stepId, $(`mark-done-${action.stepId}`)),
    send: () => chooseStep(action.stepId),
    add: () => focusDrawerField('add-step-title'),
  };
  const button = action.kind ? h('button', { id: 'drawer-next-action', type: 'button', className: 'secondary',
    text: labels[action.kind], onclick: handlers[action.kind] }) : null;
  return h('div', { className: `drawer-next${reasons.length ? ' attention-summary' : ''}` }, h('div', {},
    h('span', { className: 'drawer-next-label', text: 'Next' }), h('p', { text })), button,
  others.length ? reasonList(others) : null);
}

function reviewVerdicts(data) {
  return (data.artifacts || []).filter((artifact) =>
    artifact.kind === 'verdict' && !artifact.accepted && artifact.verdict_reason);
}

function renderReviewBlock(verdicts, steps, chooseStep, state) {
  const implementer = steps.filter((step) => step.role === 'implementer').at(-1);
  return h('section', { className: 'attention-summary verdict-review' },
    h('h3', {}, statusIcon('attention'), 'Review verdicts'),
    verdicts.map((artifact) => {
      const id = artifact.artifact_id;
      const base = `/api/artifacts/${encodeURIComponent(id)}/versions/${encodeURIComponent(artifact.latest_version)}`;
      let entry = state.entries.get(id);
      if (entry?.base !== base) {
        entry = { base, note: entry?.note || '' };
        state.entries.set(id, entry);
        entry.request = api(`${base}/preview`, { quiet: true })
          .then((data) => { entry.preview = data; }, (error) => {
            entry.error = error?.message || 'Could not load preview.';
          });
      }
      const status = h('p', { className: 'note', role: 'status', text: 'Loading preview…' });
      const content = h('div');
      const accept = h('button', { id: `review-accept-${id}`, type: 'submit', text: 'Accept', disabled: true });
      const download = artifact.actions.includes('download') ? artifactDownload(artifact, base, true) : null;
      const showPreview = () => {
        if (entry.error) {
          status.textContent = entry.error;
          if (download) download.hidden = false;
        } else {
          renderTextPreview(entry.preview, status, content);
          accept.disabled = false;
        }
      };
      if (entry.preview || entry.error) showPreview();
      else entry.request.then(showPreview);
      const note = h('textarea', { id: `review-note-${id}`, rows: 2, value: entry.note,
        'aria-label': `Optional note for ${artifact.name}`, placeholder: 'Optional note',
        oninput: () => { entry.note = note.value; } });
      const sendBack = implementer ? h('button', { id: `review-send-back-${id}`, type: 'button', className: 'secondary',
        text: 'Send back', onclick: () => chooseStep(implementer.step_id) }) : null;
      return h('div', { id: `review-${id}`, className: 'review-verdict' },
        h('h4', { text: artifact.name }), h('p', { text: artifact.verdict_reason }), status, content,
        h('form', { className: 'verdict-accept-form', onsubmit: (event) => {
          event.preventDefault();
          return acceptVerdict(base, note, accept);
        } }, note, h('div', { className: 'actions' }, accept, sendBack, download)));
    }));
}

function renderStepSendLabel(step, due, partner) {
  if (step.role === 'user') return null;
  if (partner?.step === step) return `Send step ${step.position}`;
  if (failedAttempt(step.intent?.attempts?.at(-1))) return 'Change instructions';
  if (due?.step === step && !due.running && !['succeeded', 'unknown_sent'].includes(due.attempt?.state)
    && due.attempt?.primary_action !== 'reconcile') {
    return `Send step ${step.position}`;
  }
  return null;
}
// End Drawer action shortcuts

const PEER_OVERLAP_LIMIT = 5;
function overlapPositions(entry, steps = []) {
  if (Array.isArray(entry.positions) && entry.positions.length >= 2) return entry.positions;
  return (entry.step_ids || []).map((id) => steps.find((step) => step.step_id === id)?.position ?? '?');
}
function renderPeerOverlaps(overlaps, steps = []) {
  const entries = (overlaps || []).filter((entry) => entry && (entry.unreadable || entry.files?.length));
  if (!entries.length) return null;
  return h('div', { className: 'peer-overlaps' }, entries.map((entry) => {
    const [first, second] = overlapPositions(entry, steps);
    if (entry.unreadable) {
      return h('div', { className: 'alert peer-overlap' },
        h('p', {}, h('strong', { text: `Could not compare the changes of steps ${first} and ${second}.` })),
        h('p', { className: 'note', text: 'Check both diffs by hand before applying the second one.' }));
    }
    const files = entry.files;
    const shown = files.slice(0, PEER_OVERLAP_LIMIT);
    const remaining = files.length - shown.length;
    const heading = files.length === 1
      ? `Steps ${first} and ${second} changed the same file.`
      : `Steps ${first} and ${second} changed the same ${files.length} files.`;
    const guidance = files.length === 1
      ? 'Join the two diffs by hand for this file before applying the second one.'
      : 'Join the two diffs by hand for these files before applying the second one.';
    return h('div', { className: 'alert peer-overlap' },
      h('p', {}, h('strong', { text: heading })),
      h('ul', { className: 'peer-overlap-files' }, shown.map((file) => h('li', { text: file }))),
      remaining > 0 ? h('p', { className: 'note', text: `And ${remaining} more file${remaining === 1 ? '' : 's'}.` }) : null,
      h('p', { className: 'note', text: guidance }));
  }));
}

function nullNode() { return document.createTextNode(''); }
function renderStep(step, chooseStep, sendLabel, results = [], openSteps = null, cardData, replies, nextKind = null) {
  const id = `step-${step.step_id}`;
  const number = h('span', { className: 'step-number', text: `${step.position}.` });
  if (step.voided_at) {
    return h('li', { id, className: 'step step-voided' },
      h('span', { className: 'timeline-node', 'aria-hidden': 'true', text: '–' }),
      h('div', { className: 'step-content' },
        h('h4', { className: 'step-heading' }, number, h('span', { className: 'step-voided-title', text: step.title }),
          h('span', { className: 'badge', text: 'Voided' })),
        step.void_reason ? h('p', { className: 'note', text: step.void_reason }) : null));
  }
  const attempts = step.intent?.attempts || [];
  const latest = attempts[attempts.length - 1];
  const status = step.role === 'user' ? (step.done ? ['done', 'Done'] : ['attention', 'Waiting for you']) : attemptStatus(latest);
  const peer = step.peer_step_id && cardData?.steps?.find((item) => item.step_id === step.peer_step_id);
  const heading = openSteps ? null : h('h4', { className: 'step-heading' }, number, step.title);
  const children = [heading, h('div', { className: 'step-meta' }, h('span', { className: 'badge', text: step.role }),
    openSteps ? null : statusLabel(status, 'status-badge'),
    peer ? h('span', { className: 'badge', text: `Works with step ${peer.position}` }) : null)];
  if (step.acceptance?.length) children.push(h('ul', { className: 'acceptance' },
    step.acceptance.map((item, index) => {
      const check = latest?.checks?.[index];
      const row = h('li');
      const showCheck = (result) => {
        const state = acceptanceLine(item, result);
        const canAct = state.status === 'failed' && item.check === 'machine' && item.run?.length
          && latest.state === 'succeeded';
        row.className = `acceptance-item acceptance-${state.status}`;
        row.replaceChildren(...[
          h('span', { className: 'acceptance-text', text: item.text }),
          h('span', { className: 'acceptance-state', text: state.detail }),
          canAct ? checkActions(latest.attempt_id, index, showCheck) : null,
          result?.runs_in === 'checkout' ? h('span', { className: 'note', text: 'Runs in your checkout' }) : null,
          failedCheckOutput(result),
        ].filter(Boolean));
      };
      showCheck(check);
      return row;
    })));
  if (step.role === 'user') {
    if (step.done) {
      const details = [];
      if (step.done.decision_revision != null) details.push(`Decision revision ${step.done.decision_revision}`);
      if (step.done.note) details.push(step.done.note);
      if (details.length) children.push(h('p', { className: 'note user-step-done-note', text: details.join(' · ') }));
    } else {
      const button = h('button', { id: `mark-done-${step.step_id}`, type: 'button', className: 'secondary', text: 'Mark done',
        onclick: () => completeUserStep(step.step_id, button) });
      children.push(h('div', { className: 'actions' }, button));
    }
  }
  if (latest) {
    const event = latest.events?.[latest.events.length - 1];
    const evidence = event?.evidence || {};
    if (latest.state === 'failed') {
      const detail = [evidence.code, evidence.reason].filter(Boolean).join(': ')
        || (evidence.note ? String(evidence.note) : 'Failed without an agent report');
      children.push(h('p', { text: detail }));
    }
    if (latest.result_accepted) {
      const { note, at } = latest.result_accepted;
      children.push(h('p', { id: `accepted-result-${step.step_id}`, className: 'note', tabIndex: -1 },
        'Accepted by you · ', h('time', { dateTime: at, title: at, text: relativeTime(at, Date.now()) || at }),
        note ? ` · ${note}` : null));
    }
    if ((latest.state === 'failed' || latest.state === 'unknown_sent') && evidence.terminal_tail) {
      children.push(h('details', { className: 'check-output' },
        h('summary', { text: 'Terminal output' }),
        h('pre', { className: 'note', text: String(evidence.terminal_tail) })));
    }
    if (latest.primary_action === 'reconcile') {
      const check = h('input', { type: 'checkbox' });
      const send = h('button', { type: 'button', className: 'secondary', text: 'Send anyway', disabled: true, onclick: () => resend(step.intent.intent_key, true, send) });
      check.addEventListener('change', () => { send.disabled = !check.checked; });
      children.push(h('p', { text: 'Check the target before sending again' }), h('label', { className: 'checkbox' }, check, 'I understand it may be sent twice'), send);
    }
    if (latest.stalled) children.push(renderStalled(latest));
    if (peer && step.peer_usage?.wants_more && ['claimed', 'accepted', 'running', 'unknown_sent'].includes(latest.state)) {
      children.push(renderPeerLimit(step, peer, cardData.task.task_id));
    }
    if (latest.state === 'queued') children.push(confirmAttemptAction(
      'Withdraw', 'Withdraw this attempt?', (button) => abandonAttempt(latest.attempt_id, button)));
    if (latest.messages?.length) children.push(renderMessages(latest, replies));
    const agent = latest.target?.expect?.agent;
    const choice = modelChoiceText(latest);
    if (agent || choice) children.push(h('div', { className: 'step-meta' },
      agent ? h('span', { className: 'badge', text: agent }) : null,
      choice ? h('span', { className: 'note', text: choice }) : null));
    if (latest.session) children.push(renderSession(latest));
    if (latest.worktree) children.push(renderWorktree(latest));
  }
  // The Next line already offers the same button for this step.
  if (nextKind === 'send') sendLabel = null;
  const resendButton = latest?.can_resend && !cardData?.task?.closure && nextKind !== 'retry'
    ? h('button', { type: 'button', text: 'Send again', onclick: () => resend(step.intent.intent_key, false, resendButton) })
    : null;
  const accept = latest?.can_accept_result ? acceptResultControls(latest.attempt_id, step.step_id) : null;
  if (resendButton || sendLabel || accept) children.push(h('div', { className: 'actions' }, resendButton, accept,
    sendLabel ? h('button', { type: 'button', className: 'secondary', text: sendLabel, onclick: chooseStep }) : null));
  const files = results.map((artifact) => renderArtifact(artifact, cardData));
  const content = h('div', { className: 'step-content' }, children);
  const body = openSteps ? h('details', { className: 'step-disclosure' },
    h('summary', { id: `step-summary-${step.step_id}` }, number, ' ', step.title, ' ', statusLabel(latest?.result_accepted ? status : ['done', 'Done'], 'status-badge')),
    content) : content;
  if (openSteps) {
    body.open = openSteps.has(step.step_id);
    body.addEventListener('toggle', () => {
      if (body.open) openSteps.add(step.step_id);
      else openSteps.delete(step.step_id);
    });
  }
  return h('li', { id, className: 'step' }, statusIcon(status[0], 'timeline-node'),
    h('div', { className: `step-content${step.edit ? ' step-editable' : ''}` }, body, files,
      step.edit ? renderStepEdit(step, cardData?.task?.task_id || currentId, cardData?.steps) : null));
}
async function postUserStepDone(taskId, stepId) {
  const key = `step-done:${taskId}:${stepId}`;
  const payload = {};
  await api(`/api/tasks/${encodeURIComponent(taskId)}/steps/${encodeURIComponent(stepId)}/done`,
    { method: 'POST', body: JSON.stringify({ ...payload, event_id: actionId(key, payload) }) });
  pending.delete(key);
}

async function completeUserStep(stepId, button) {
  if (button.disabled) return;
  const taskId = currentId;
  button.disabled = true;
  try {
    await postUserStepDone(taskId, stepId);
    live('Step marked done');
    await loadDetail(taskId);
    refreshBoard();
  } catch {
    button.disabled = false;
  }
}

// Peer steps
const PEER_EXTRA = 5;
function peerCandidates(step, steps = []) {
  const free = (item) => item.edit?.full && !item.voided_at && !item.peer_step_id && !['verifier', 'user'].includes(item.role);
  return free(step) ? steps.filter((item) => item.step_id !== step.step_id && free(item)) : [];
}
function peerMessageStatus({ state, reason }, to) {
  if (state === 'sent') return ['done', 'Sent'];
  if (state === 'unknown_sent') return ['attention', 'Not sure it arrived'];
  if (state === 'undeliverable') {
    return ['failed', reason === 'peer_finished' ? `Not sent: step ${to} had already ended` : 'Not sent: refused'];
  }
  return ['waiting', state === 'sending' ? 'Sending' : 'Waiting to be sent'];
}
function renderPeerMessages(messages, steps) {
  const position = (id) => steps.find((step) => step.step_id === id)?.position ?? '?';
  return h('ol', { className: 'peer-messages', role: 'list' }, messages.map((message) => {
    const to = position(message.to_step_id);
    return h('li', { className: 'peer-message' },
      h('div', { className: 'message-header' },
        h('strong', { text: `Step ${position(message.from_step_id)} to step ${to}` }),
        h('time', { className: 'meta', dateTime: message.created_at, title: message.created_at,
          text: relativeTime(message.created_at, Date.now()) || message.created_at }),
        statusLabel(peerMessageStatus(message, to), 'status-line')),
      h('p', { className: 'message-body', text: message.body }));
  }));
}
function renderPeerLimit(step, peer, taskId) {
  const allow = h('button', { type: 'button', className: 'secondary', text: `Allow ${PEER_EXTRA} more`, onclick: async () => {
    if (allow.disabled) return;
    allow.disabled = true;
    await postDrawerChange(taskId, `steps/${encodeURIComponent(step.step_id)}/peer-allow`, { extra: PEER_EXTRA },
      `Step ${step.position} may send ${PEER_EXTRA} more messages`);
    allow.disabled = false;
  } });
  return h('div', { className: 'alert peer-limit' },
    h('p', {}, h('strong', { text: `The agent used all ${step.peer_usage.limit} messages to step ${peer.position} and wanted to send another.` })),
    h('p', { className: 'note', text: 'If it has paused, also reply to it: it is not told that it may send more.' }),
    h('div', { className: 'actions' }, allow));
}
// End Peer steps

function renderStepEdit(step, taskId, steps) {
  const edit = step.edit;
  const path = `steps/${encodeURIComponent(step.step_id)}`;
  const id = `step-actions-${step.step_id}`;
  const toggle = h('button', { id: `edit-${step.step_id}`, type: 'button', className: 'secondary step-edit-toggle',
    text: 'Edit', 'aria-label': `Edit step ${step.position}`, 'aria-expanded': 'false', 'aria-controls': id,
    onclick: () => {
      options.hidden = !options.hidden;
      toggle.setAttribute('aria-expanded', String(!options.hidden));
      if (!options.hidden) options.scrollIntoView?.({ block: 'nearest' });
    } });
  const editor = h('div');
  const showForm = (fields, submit, opener, focus, confirm = false) => {
    const { form, cancel } = drawerMutationForm(fields, submit, () => {
      editor.replaceChildren();
      toggle.hidden = false;
      options.hidden = false;
      opener.focus();
    }, confirm);
    options.hidden = true;
    toggle.hidden = true;
    editor.replaceChildren(form);
    (focus || cancel).focus();
  };
  const editDetails = h('button', { type: 'button', className: 'secondary', text: 'Edit details', onclick: () => {
    const title = h('input', { type: 'text', value: step.title, required: true });
    const role = edit.full ? h('select', {}, stepRoles.map((value) => h('option', { value, text: value }))) : null;
    if (role) role.value = step.role;
    const field = titleField(title, `edit-title-error-${step.step_id}`);
    showForm([h('label', { className: 'field' }, 'Step title', title), field[1],
      role ? h('label', { className: 'field' }, 'Role', role) : null], () => {
      const value = enteredTitle(field);
      if (!value) return;
      const payload = {};
      if (value !== step.title) payload.title = value;
      if (role && role.value !== step.role) payload.role = role.value;
      if (!Object.keys(payload).length) return 'unchanged';
      return postDrawerChange(taskId, `${path}/update`, payload, 'Step updated');
    }, editDetails, title);
  } });
  const move = (direction) => h('button', { type: 'button', className: 'secondary', text: `Move ${direction}`,
    'aria-label': `Move step ${step.position} ${direction}`, onclick: async () => {
      if (options.disabled) return;
      options.disabled = true;
      try {
        await postDrawerChange(taskId, `${path}/move`, { direction }, 'Step moved');
      } finally {
        options.disabled = false;
      }
    } });
  const remove = edit.remove ? h('button', { type: 'button', className: 'danger', text: 'Remove', onclick: () => {
    const reason = edit.remove === 'void' ? h('input', { type: 'text', maxLength: 200 }) : null;
    showForm([
      h('p', { className: 'note', text: reason
        ? 'This step stays in the history and stops counting toward progress.' : 'This step is permanently erased.' }),
      reason ? h('label', { className: 'field' }, 'Reason (optional)', reason) : null,
    ], () => {
      const value = reason?.value.trim();
      return postDrawerChange(taskId, `${path}/remove`, value ? { reason: value } : {},
        reason ? 'Step voided' : 'Step removed');
    }, remove, reason, true);
  } }) : null;
  const others = peerCandidates(step, steps);
  const pair = others.length ? h('button', { type: 'button', className: 'secondary', text: 'Pair with a step', onclick: () => {
    const other = h('select', {}, others.map((item) => h('option', { value: item.step_id, text: `${item.position}. ${item.title}` })));
    other.value = others[0].step_id;
    showForm([h('p', { className: 'note', text: 'Both steps run at the same time and their agents can message each other. Pair before sending.' }),
      h('label', { className: 'field' }, 'Other step', other)],
    () => postDrawerChange(taskId, `${path}/peer`, { with: other.value }, 'Steps paired'), pair, other);
  } }) : null;
  const unpair = step.peer_step_id && edit.full && steps?.find((item) => item.step_id === step.peer_step_id)?.edit?.full
    ? h('button', { type: 'button', className: 'secondary', text: 'Undo pair',
      onclick: () => postDrawerChange(taskId, `${path}/peer`, { with: null }, 'Pair undone') }) : null;
  const options = h('fieldset', { id, className: 'actions drawer-mutation-fields', hidden: true },
    editDetails, pair, unpair, edit.up ? move('up') : null, edit.down ? move('down') : null, remove);
  return h('div', { className: 'step-edit' }, toggle, options, editor);
}

function titleField(input, errorId) {
  input.setAttribute('aria-describedby', errorId);
  return [input, h('p', { id: errorId, className: 'field-error', role: 'alert' })];
}
function enteredTitle(field) {
  const value = field[0].value.trim();
  setFieldError(field, value ? '' : 'Enter a title.');
  return value;
}
// `submit` returns 'unchanged' when there is nothing to save: the form then closes as Cancel would.
function drawerMutationForm(fields, submit, close, confirm = false) {
  const editors = drawerRefresh?.editors;
  const run = async () => {
    if (group.disabled) return;
    group.disabled = true;
    let outcome;
    try {
      outcome = await submit();
      if (outcome) editors?.delete(form);
    } finally {
      group.disabled = false;
    }
    if (outcome === 'unchanged') close();
  };
  const save = confirm ? h('button', { type: 'button', className: 'danger', text: 'Confirm remove', onclick: run })
    : h('button', { type: 'submit', className: 'primary', text: 'Save' });
  const cancel = h('button', { type: 'button', className: 'secondary', text: 'Cancel', onclick: () => {
    editors?.delete(form);
    close();
  } });
  const group = h('fieldset', { className: 'drawer-mutation-fields' }, fields,
    h('div', { className: 'actions' }, save, cancel));
  const form = h('form', { className: 'drawer-mutation', onsubmit: (event) => {
    event.preventDefault();
    if (!confirm) return run();
  } }, group);
  editors?.add(form);
  return { form, cancel };
}

async function postDrawerChange(taskId, path, payload, message, saved) {
  const url = `/api/tasks/${encodeURIComponent(taskId)}/${path}`;
  try {
    await api(url, { method: 'POST', quiet: true, body: JSON.stringify({ ...payload, event_id: actionId(url, payload) }) });
  } catch (error) {
    live(`Could not save: ${error.message}`, { persistent: true });
    return;
  }
  pending.delete(url);
  saved?.();
  live(message);
  await loadDetail(taskId);
  refreshBoard();
  return true;
}
function acceptResultControls(attemptId, stepId) {
  const slot = h('div', { hidden: true });
  const opener = h('button', { type: 'button', text: 'Accept result', 'aria-expanded': 'false', onclick: () => {
    const editors = drawerRefresh?.editors;
    const note = h('textarea', { rows: 2, 'aria-label': 'Optional note', placeholder: 'Optional note' });
    const confirm = h('button', { type: 'submit', className: 'primary', text: 'Confirm' });
    const cancel = h('button', { type: 'button', className: 'secondary', text: 'Cancel', onclick: () => {
      editors?.delete(form);
      slot.replaceChildren();
      slot.hidden = true;
      opener.hidden = false;
      opener.setAttribute('aria-expanded', 'false');
      opener.focus();
    } });
    const form = h('form', { className: 'verdict-accept-form', onsubmit: async (event) => {
      event.preventDefault();
      if (confirm.disabled) return;
      const taskId = currentId;
      const url = `/api/attempts/${encodeURIComponent(attemptId)}/accept-result`;
      const payload = { note: note.value.trim() };
      confirm.disabled = cancel.disabled = true;
      try {
        await api(url, { method: 'POST', body: JSON.stringify({ ...payload, event_id: actionId(url, payload) }) });
        pending.delete(url);
        editors?.delete(form);
        live('Result accepted');
        if (currentId === taskId) {
          await loadDetail(taskId);
          $(`accepted-result-${stepId}`)?.focus();
        }
        refreshBoard();
      } catch {
        confirm.disabled = cancel.disabled = false;
      }
    } }, h('p', { className: 'note',
      text: 'The step will count as done. The working copy will be removed after its changes are saved unless it needs to stay open.' }),
    note, h('div', { className: 'actions' }, confirm, cancel));
    editors?.add(form);
    slot.replaceChildren(form);
    opener.hidden = true;
    opener.setAttribute('aria-expanded', 'true');
    slot.hidden = false;
    note.focus();
  } });
  return h('div', {}, opener, slot);
}

function renderStalled(attempt) {
  const minutes = Math.max(1, Math.round(Number(attempt.stalled.idle_seconds || 0) / 60));
  const button = h('button', { type: 'button', className: 'danger', text: 'Stop waiting and cancel this attempt', onclick: () => abandonAttempt(attempt.attempt_id, button) });
  let summary, explanation;
  if (attempt.stalled.cause === 'quota') {
    summary = `The agent hit a usage limit and has been idle for ${minutes} min.`;
    explanation = 'That model is paused. Cancel and send again: if the profile lists a fallback model, the next send uses it. Otherwise lift the pause under Target, or run: agent unblock --name <profile>';
  } else if (attempt.stalled.cause === 'auth') {
    summary = `The agent needs to sign in again and has been idle for ${minutes} min.`;
    explanation = 'This agent profile is paused. After you sign in, lift the pause under Target, or run: agent unblock --name <profile>';
  } else if (attempt.stalled.cause === 'model') {
    summary = `The agent does not know the model it was started with and has been idle for ${minutes} min.`;
    explanation = 'That model is paused. Change the model in the agent profile, then lift the pause under Target, or run: agent unblock --name <profile>';
  } else {
    summary = `The agent looks stopped: the host has seen it idle for ${minutes} min and this step is not finished.`;
    explanation = 'It may have hit an error or a usage limit. Cancelling lets you send the step again.';
  }
  return h('div', { className: 'alert stalled-alert', role: 'alert' },
    h('p', {}, h('strong', { text: summary })),
    h('details', { className: 'stalled-details' },
      h('summary', { text: 'Why and what to do' }),
      attempt.stalled.excerpt ? h('p', { className: 'note', text: attempt.stalled.excerpt }) : null,
      h('p', { className: 'note', text: explanation })),
    h('div', { className: 'actions' }, button));
}
async function abandonAttempt(attemptId, button) {
  button.disabled = true;
  try {
    await api(`/api/attempts/${encodeURIComponent(attemptId)}/abandon`, { method: 'POST', body: JSON.stringify({}) });
    live('Attempt cancelled'); await loadDetail(currentId); refreshBoard();
  } catch (error) {
    // The agent may have come back to life or finished meanwhile: show the real state with the server's reason.
    if (error.code === 'not_stalled') await loadDetail(currentId, error.message);
    else button.disabled = false;
  }
}
function renderSession(attempt) {
  const session = attempt.session;
  if (session.reusable) return h('p', { className: 'note', text: 'This agent terminal is shared and stays open.' });
  if (session.released) return h('p', { className: 'note', text: 'The agent session was closed after its result was stored.' });
  const close = ['succeeded', 'failed'].includes(attempt.state) ? closeSessionControls(attempt.attempt_id) : null;
  if (session.keep_open_requested) {
    const undo = h('button', { type: 'button', className: 'secondary', text: 'Let it close again',
      onclick: () => updateAttemptControl(attempt.attempt_id, 'keep-open/undo', undo, 'Keep-open request undone') });
    return h('div', { className: 'session-controls' }, h('p', { className: 'note', text: 'This agent session will stay open.' }),
      h('div', { className: 'actions' }, undo, close));
  }
  // Only a read-only role's session is ever closed by the board. A writing role's stays open for you.
  if (session.closes_after_result === false) {
    const note = h('p', { className: 'note', text: 'This agent session stays open so you can continue it.' });
    return close ? h('div', { className: 'session-controls' }, note, close) : note;
  }
  if (session.can_keep_open === false) return close;
  const button = h('button', { type: 'button', text: 'Keep session open', onclick: () => keepOpen(attempt.attempt_id, button) });
  // An older server does not say whether the policy applies, so the page then claims nothing about it.
  return h('div', { className: 'actions' }, button, session.closes_after_result === true
    ? h('span', { className: 'note', text: 'This read-only session will be closed once its result is saved.' }) : null, close);
}
async function keepOpen(attemptId, button) {
  button.disabled = true;
  try {
    await api(`/api/attempts/${encodeURIComponent(attemptId)}/keep-open`, { method: 'POST', body: JSON.stringify({}) });
    live('Session will stay open'); await loadDetail(currentId);
  } catch (error) {
    button.disabled = false;
    // The session may have closed while the panel was open: show the real state instead of a stale button.
    if (error.code === 'session_released') await loadDetail(currentId, 'That session was already closed.');
    if (error.code === 'not_supervised') await loadDetail(currentId, error.message);
  }
}
function renderWorktree(attempt) {
  const worktree = attempt.worktree;
  const name = String(worktree.name ?? '');
  const lines = [];
  if (worktree.state === 'created') lines.push(`Working copy in use: ${name}`);
  else if (worktree.state === 'captured') lines.push(`Changes saved to the card. Working copy: ${name}`);
  else if (worktree.state === 'kept') lines.push(`Working copy kept: ${name}`);
  else if (worktree.state === 'needs_attention') {
    lines.push(`Working copy needs your attention: ${name}`);
    if (worktree.note) lines.push(String(worktree.note));
  } else if (worktree.state === 'removed') lines.push('Working copy removed after its changes were saved.');
  if (worktree.base === 'working_tree' && worktree.state !== 'removed') lines.push("Started from the repository's uncommitted working state.");
  if (worktree.diff_base_commit) lines.push(`Diff inputs were applied on top of commit ${worktree.diff_base_commit}.`);
  const untracked = worktree.untracked;
  if (untracked?.count) {
    const shown = untracked.paths.map((path) => JSON.stringify(path)).join(', ');
    const remaining = untracked.count - untracked.paths.length;
    lines.push(`Included ${untracked.count} file(s) that were untracked in the source checkout. ${shown}${remaining > 0 ? ` and ${remaining} more` : ''}`);
  }
  const leftOut = Array.isArray(worktree.left_out) ? worktree.left_out : [];
  if (leftOut.length && worktree.state !== 'removed') {
    const shown = leftOut.slice(0, 5).map(String).join(', ');
    lines.push(`Not copied because they look like secrets: ${shown}${leftOut.length > 5 ? ` and ${leftOut.length - 5} more` : ''}`);
  }
  const block = h('div', { className: 'worktree' }, lines.map((line) => h('p', { className: 'note', text: line })));
  const actions = [];
  if (worktree.can_remove === true) {
    const button = h('button', { type: 'button', className: 'danger', text: 'Remove working copy', onclick: () => removeWorktree(attempt.attempt_id, button) });
    actions.push(button);
  }
  const kept = worktree.state === 'kept';
  if (kept) block.append(h('p', { className: 'note', text: 'Kept: the board will not remove it.' }));
  if (kept || ['captured', 'needs_attention'].includes(worktree.state)) {
    const button = h('button', { type: 'button', className: 'secondary', text: kept ? 'Stop keeping it' : 'Keep this working copy',
      onclick: () => updateAttemptControl(attempt.attempt_id, kept ? 'worktree/unkeep' : 'worktree/keep', button,
        kept ? 'Working copy is no longer kept' : 'Working copy kept') });
    actions.push(button);
  }
  if (actions.length) block.append(h('div', { className: 'actions' }, actions));
  return block;
}
async function removeWorktree(attemptId, button) {
  return submitWorktreeRemove(attemptId, button, {});
}
async function submitWorktreeRemove(attemptId, button, payload) {
  button.disabled = true;
  try {
    await api(`/api/attempts/${encodeURIComponent(attemptId)}/worktree/remove`, {
      method: 'POST', quiet: true, body: JSON.stringify(payload),
    });
    await loadDetail(currentId); live('Working copy removed');
  } catch (error) {
    if (error.code === 'worktree_ignored_files' && !payload.discard_ignored) {
      button.disabled = false;
      showIgnoredFilesChoice(attemptId, button, error.message);
      return;
    }
    live(`Could not remove the working copy: ${error.message}`, { persistent: true });
    // The working copy changed or can no longer be removed: show the server's reason with the real state.
    if (error.code === 'worktree_changed' || error.code === 'worktree_not_removable') await loadDetail(currentId, error.message);
    else button.disabled = false;
  }
}
function showIgnoredFilesChoice(attemptId, button, message) {
  const host = button.parentNode;
  if (!host) return;
  if (button._ignoredNotice && button._ignoredNotice.parentNode === host) {
    host.removeChild(button._ignoredNotice);
  }
  const discard = h('button', {
    type: 'button',
    className: 'danger',
    text: 'Remove and discard these files',
    onclick: () => submitWorktreeRemove(attemptId, discard, { discard_ignored: true }),
  });
  const notice = h('div', { className: 'worktree-ignored' },
    h('p', { className: 'note', role: 'alert', text: message }),
    discard);
  button._ignoredNotice = notice;
  host.append(notice);
}

// Round 3 attempt controls and check output
function failedCheckOutput(check) {
  if (!['failed', 'accepted'].includes(check?.status) || !check.tail) return null;
  return h('details', { className: 'check-output' },
    h('summary', { text: 'Output' }), h('pre', { className: 'note', text: check.tail }));
}
function checkActions(attemptId, index, showCheck) {
  const base = `/api/attempts/${encodeURIComponent(attemptId)}/checks/${index}`;
  async function post(action, payload, buttons) {
    if (buttons.some((button) => button.disabled)) return;
    const key = `check-${action}:${base}`;
    const drawer = drawerRefresh;
    buttons.forEach((button) => { button.disabled = true; });
    try {
      const result = await api(`${base}/${action}`, {
        method: 'POST', body: JSON.stringify({ ...payload, event_id: actionId(key, payload) }),
      });
      pending.delete(key);
      if (drawer && drawer === drawerRefresh) {
        showCheck(result);
        drawer.due = true;
        live(action === 'rerun' ? 'Checking again' : 'Check accepted');
      }
      refreshBoard();
    } catch {
      buttons.forEach((button) => { button.disabled = false; });
    }
  }
  const rerun = h('button', { type: 'button', className: 'secondary', text: 'Run again',
    onclick: () => post('rerun', {}, [rerun, review]) });
  const review = h('button', { type: 'button', className: 'secondary', text: 'Accept', onclick: () => {
    actions.hidden = true;
    form.hidden = false;
    note.focus();
  } });
  const actions = h('div', { className: 'actions' }, rerun, review);
  const note = h('input', { type: 'text', value: '', 'aria-label': 'Optional note', placeholder: 'Optional note' });
  const accept = h('button', { type: 'submit', text: 'Accept' });
  const cancel = h('button', { type: 'button', className: 'secondary', text: 'Cancel', onclick: () => {
    form.hidden = true;
    actions.hidden = false;
    note.value = '';
    review.focus();
  } });
  const form = h('form', { className: 'check-accept-form', onsubmit: (event) => {
    event.preventDefault();
    return post('accept', { note: note.value.trim() }, [accept, cancel]);
  } }, note, h('div', { className: 'actions' }, accept, cancel));
  form.hidden = true;
  return h('div', { className: 'check-actions' }, actions, form);
}
function confirmAttemptAction(label, question, submit) {
  const opener = h('button', { type: 'button', className: 'danger', text: label, onclick: () => {
    opener.hidden = true;
    confirmation.hidden = false;
    no.focus();
  } });
  const yes = h('button', { type: 'button', className: 'danger', text: 'Yes', onclick: async () => {
    no.disabled = true;
    await submit(yes);
    no.disabled = false;
  } });
  const no = h('button', { type: 'button', className: 'secondary', text: 'No', onclick: () => {
    confirmation.hidden = true;
    opener.hidden = false;
    opener.focus();
  } });
  const confirmation = h('div', { className: 'actions', role: 'group', 'aria-label': question },
    h('span', { className: 'note', text: question }), yes, no);
  confirmation.hidden = true;
  return h('div', {}, opener, confirmation);
}
function closeSessionControls(attemptId) {
  return confirmAttemptAction('Close session', 'Close it?',
    (button) => updateAttemptControl(attemptId, 'close-session', button, 'Session closed'));
}
async function updateAttemptControl(attemptId, action, button, message) {
  if (button.disabled) return;
  const taskId = currentId;
  button.disabled = true;
  try {
    await api(`/api/attempts/${encodeURIComponent(attemptId)}/${action}`, { method: 'POST', body: JSON.stringify({}) });
    live(message);
    if (currentId === taskId) await loadDetail(taskId);
  } catch (error) {
    if (currentId === taskId && error.code === 'session_released') {
      await loadDetail(taskId, 'That session was already closed.');
    } else if (currentId === taskId && error.code === 'not_supervised') {
      await loadDetail(taskId, error.message);
    }
  } finally {
    button.disabled = false;
  }
}
// End Round 3 attempt controls and check output

// Mailbox messages
function renderMessages(attempt, replies = new Map()) {
  const items = (attempt.messages || []).map((msg) => {
    const isEscalation = msg.type === 'escalation';
    const paused = isPause(msg);
    const blocked = isBlockedStart(attempt, msg);
    const label = blocked ? BLOCKED_START_LABEL : paused ? 'Agent paused' : isEscalation ? 'Escalation' : 'Question';
    const textarea = h('textarea', {
      id: `reply-${msg.message_id}`,
      className: 'message-reply-input',
      rows: 3,
      value: replies.get(msg.message_id) || '',
      placeholder: isEscalation ? 'Reply to resume or guide the agent…' : 'Write your answer to the agent…',
    });
    const send = h('button', {
      type: 'button',
      className: 'primary',
      text: 'Send reply',
      disabled: !textarea.value.trim(),
      onclick: () => replyToMessage(attempt.attempt_id, msg.message_id, textarea, send, replies),
    });
    textarea.addEventListener('input', () => {
      replies.set(msg.message_id, textarea.value);
      send.disabled = !textarea.value.trim();
    });
    return h('div', { className: `message-card message-${isEscalation ? 'escalation' : 'question'}` },
      h('div', { className: 'message-header' },
        h('span', { className: 'badge message-badge', text: label }),
        msg.subject ? h('strong', { className: 'message-subject', text: paused ? 'The agent ended its turn, no result yet' : msg.subject }) : null,
        msg.created_at ? h('span', { className: 'meta', text: msg.created_at }) : null),
      msg.body ? h('p', { className: 'message-body', text: msg.body }) : null,
      blocked ? null : h('div', { className: 'message-reply' },
        textarea,
        h('div', { className: 'actions' }, send)));
  });
  return h('div', { className: 'alert mailbox-messages', role: 'region', 'aria-label': 'Agent messages' }, items);
}
async function replyToMessage(attemptId, messageId, textarea, button, replies) {
  const body = textarea.value.trim();
  if (!body || button.disabled) return;
  const taskId = currentId;
  const payload = { message_id: messageId, body };
  const key = `reply:${attemptId}:${messageId}`;
  button.disabled = true;
  try {
    await api(`/api/attempts/${encodeURIComponent(attemptId)}/reply`, {
      method: 'POST',
      body: JSON.stringify({ ...payload, event_id: actionId(key, payload) }),
    });
    pending.delete(key);
    replies?.delete(messageId);
    live('Reply sent');
    if (currentId === taskId) await loadDetail(taskId);
    refreshBoard();
  } catch (error) {
    if (currentId === taskId && error?.code === 'already_replied') {
      await loadDetail(taskId, error.message);
      refreshBoard();
    } else {
      button.disabled = !textarea.value.trim();
    }
  }
}
// End Mailbox messages

async function resend(intent, confirmUnknown, button) {
  const payload = { confirm_unknown: confirmUnknown };
  const key = `resend:${intent}:${confirmUnknown}`;
  button.disabled = true;
  try {
    await api(`/api/intents/${encodeURIComponent(intent)}/resend`, { method: 'POST', body: JSON.stringify({ ...payload, event_id: actionId(key, payload) }) });
    pending.delete(key); live('Sent'); await loadDetail(currentId); refreshBoard();
  } catch { button.disabled = false; }
}
function renderArtifact(artifact, cardData) {
  const artifactId = encodeURIComponent(artifact.artifact_id);
  const base = `/api/artifacts/${artifactId}/versions/${encodeURIComponent(artifact.latest_version)}`;
  const meta = `${artifact.kind} · v${artifact.latest_version}${artifact.attempt_id ? ` · ${artifact.attempt_id}` : ''}`;
  const result = h('div', { id: `artifact-${artifact.artifact_id}`, className: 'artifact' }, h('h4', { text: artifact.name }), h('p', { className: 'meta', text: meta }));
  const actions = h('div', { className: 'actions' });
  const preview = h('div');
  if (artifact.actions.includes('open_csv')) actions.append(h('button', { type: 'button', text: 'Open CSV', onclick: async () => {
    try {
      const data = await api(`${base}/preview?rows=50`);
      const table = h('table', {}, h('thead', {}, h('tr', {}, data.columns.map((column) => h('th', { scope: 'col', text: column })))),
        h('tbody', {}, data.rows.slice(0, 50).map((row) => h('tr', {}, row.map((cell) => h('td', { text: String(cell ?? '') }))))));
      preview.replaceChildren(h('div', { className: 'table-wrap' }, table), data.truncated ? h('p', { className: 'note', text: 'Preview truncated.' }) : nullNode());
    } catch { /* The request reports its own error. */ }
  } }));
  else if (artifact.actions.includes('open_text')) actions.append(textPreviewButton(artifactId, base, preview));
  const acceptance = artifact.kind === 'verdict' ? renderVerdictAcceptance(artifact, base, actions) : null;
  if (artifact.actions.includes('download')) actions.append(artifactDownload(artifact, base));
  if (artifact.actions.includes('view_cells')) actions.append(h('button', { type: 'button', text: 'View cells', onclick: () => live('Cell viewing is not available in this interface.') }));
  if (canApplyArtifact(artifact, cardData)) actions.append(applyArtifactButton(base));
  result.append(actions);
  if (acceptance) result.append(acceptance);
  result.append(preview);
  return result;
}
function renderVerdictAcceptance(artifact, base, actions) {
  if (artifact.accepted) {
    const at = artifact.accepted.at;
    const label = artifact.accepted_label ?? 'Accepted by you';
    actions.append(h('span', { className: 'meta' }, `${label} · `,
      h('time', { dateTime: at, title: at, text: relativeTime(at, Date.now()) || at })));
    return null;
  }
  if (!artifact.verdict_reason) return null;
  const slot = h('div', { hidden: true });
  const button = h('button', { id: `accept-verdict-${artifact.artifact_id}`, type: 'button', text: 'Accept verdict',
    onclick: () => {
      const note = h('textarea', { rows: 2, 'aria-label': 'Optional note', placeholder: 'Optional note' });
      const accept = h('button', { type: 'submit', text: 'Accept' });
      const cancel = h('button', { type: 'button', className: 'secondary', text: 'Cancel', onclick: () => {
        slot.replaceChildren();
        slot.hidden = true;
        button.hidden = false;
        button.focus();
      } });
      slot.replaceChildren(h('form', { className: 'verdict-accept-form', onsubmit: async (event) => {
        event.preventDefault();
        await acceptVerdict(base, note, accept, cancel);
      } }, note, h('div', { className: 'actions' }, accept, cancel)));
      button.hidden = true;
      slot.hidden = false;
      note.focus();
    } });
  actions.append(button);
  return slot;
}

const acceptingVerdicts = new Set();
async function acceptVerdict(base, note, accept, cancel = null) {
  if (accept.disabled || acceptingVerdicts.has(base)) return;
  const taskId = currentId;
  const payload = { note: note.value.trim() };
  const key = `accept:${base}`;
  acceptingVerdicts.add(base);
  accept.disabled = true;
  if (cancel) cancel.disabled = true;
  try {
    await api(`${base}/accept`, {
      method: 'POST', body: JSON.stringify({ ...payload, event_id: actionId(key, payload) }),
    });
    pending.delete(key);
    live('Verdict accepted');
    if (currentId === taskId) await loadDetail(taskId, '', null, true);
    refreshBoard();
  } catch {
    accept.disabled = false;
    if (cancel) cancel.disabled = false;
  } finally {
    acceptingVerdicts.delete(base);
  }
}

function artifactDownload(artifact, base, hidden = false) {
  return h('button', { type: 'button', text: 'Download', hidden, onclick: async () => {
    try {
      const blob = await api(`${base}/content`, { download: true });
      const url = URL.createObjectURL(blob);
      const link = h('a', { href: url, download: artifact.name });
      document.body.append(link); link.click(); link.remove(); setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch { /* The request reports its own error. */ }
  } });
}
// Apply a board diff after a newer verdict
function artifactVersionTime(artifact) {
  return Date.parse(artifact.versions?.find((version) => version.version === artifact.latest_version)?.created_at);
}
function canApplyArtifact(artifact, cardData) {
  if (artifact.kind !== 'diff' || artifact.created_by !== 'board' || !cardData) return false;
  if (cardData.artifacts.some((item) => item.kind === 'verdict' && item.verdict_reason_count > 0)) return false;
  const diffTime = artifactVersionTime(artifact);
  return cardData.artifacts.some((item) => item.kind === 'verdict' && artifactVersionTime(item) > diffTime);
}
function applyArtifactButton(base) {
  const path = `${base}/apply`;
  const key = `apply:${base}`;
  const button = h('button', { type: 'button', text: 'Apply to my checkout', onclick: async () => {
    if (button.disabled) return;
    button.disabled = true;
    try {
      const { files, message } = await api(path, { method: 'POST', quiet: true, body: JSON.stringify({ event_id: actionId(key, {}) }) });
      pending.delete(key);
      live(`Applied ${files.length} file(s). ${message}`);
    } catch (error) {
      live(error.message, { persistent: true });
      button.disabled = false;
    }
  } });
  return button;
}
// End Apply a board diff after a newer verdict
// Text preview size
function textPreviewSize(shownBytes, sizeBytes) {
  return `Showing the first ${Math.round(shownBytes / 1024)} KB of ${Math.round(sizeBytes / 1024)} KB. Download to read the rest.`;
}
// End text preview size

function renderTextPreview(data, status, content) {
  content.append(h('pre', { className: 'artifact-text-preview', tabindex: 0, role: 'region',
    'aria-label': 'Artifact text', text: data.text }));
  status.textContent = data.truncated ? textPreviewSize(data.shown_bytes, data.size_bytes) : '';
}

const openTextPreviews = new Set();
function textPreviewButton(artifactId, base, panel) {
  const panelId = `artifact-preview-${artifactId}`;
  panel.setAttribute('id', panelId);
  const status = h('p', { className: 'note', role: 'status' });
  const content = h('div');
  panel.append(status, content);
  let request = 0;
  const button = h('button', {
    id: `${panelId}-button`, type: 'button', className: 'secondary', text: 'Preview',
    'aria-expanded': 'false', 'aria-controls': panelId,
    onclick: () => setExpanded(!openTextPreviews.has(artifactId)),
  });
  async function setExpanded(expanded) {
    const currentRequest = ++request;
    if (expanded) openTextPreviews.add(artifactId);
    else openTextPreviews.delete(artifactId);
    button.textContent = expanded ? 'Hide preview' : 'Preview';
    button.setAttribute('aria-expanded', String(expanded));
    status.textContent = expanded ? 'Loading preview…' : '';
    content.textContent = '';
    if (!expanded) return;
    try {
      const data = await api(`${base}/preview`, { quiet: true });
      if (currentRequest !== request) return;
      renderTextPreview(data, status, content);
    } catch (error) {
      if (currentRequest === request) status.textContent = error?.message || 'Could not load preview.';
    }
  }
  if (openTextPreviews.has(artifactId)) setExpanded(true);
  return button;
}
// A target is a live terminal or an agent profile. A profile that cannot be used stays listed, with the reason.
function targetUnavailable(item) { return item.kind === 'profile' && item.usable === false; }
function targetOptionText(item) {
  if (item.kind !== 'profile') return `${item.label} · ${item.agent} · ${item.worktree_label}`;
  if (item.usable === false) return `${item.label} (unavailable: ${item.note})`;
  return item.note ? `${item.label} (${item.note})` : item.label;
}
// Profiles with a pause in force, so the card can offer to lift it once the user has dealt with the cause.
function pausedTargets(items) { return items.filter((item) => item.kind === 'profile' && item.paused); }
// The browser names a worktree mode, never a path: the server picks the checkout and builds the target string.
const ISOLATION_MODES = [
  ['head', 'Own copy of the last commit'],
  ['working_tree', 'Own copy including uncommitted edits'],
  ['head_with_diffs', 'Own copy of the last commit plus the checked diffs'],
  ['none', 'Edit my folder directly'],
];
// What the user can ask of a profile that lists models by tier. Auto follows the step's role and the quota left.
const TIER_CHOICES = [
  ['auto', 'Auto (by task and quota left)'],
  ['strong', 'Strongest'],
  ['balanced', 'Balanced'],
  ['fast', 'Fastest and cheapest'],
];
function quotaLines(item) {
  if (item.kind !== 'profile' || !item.tiers) return [];
  const groups = Array.isArray(item.quota) ? item.quota : [];
  if (!groups.length) return ['Quota not readable: the first listed model of each tier is used'];
  return groups.map((group) => `${group.name}: week ${group.weekly}% · 5h ${group.five_hour}%`);
}
// One line per acceptance criterion: what it says, and whether the program has checked it.
function acceptanceLine(item, check) {
  const status = check?.status || (item.check === 'human' ? 'human' : item.run ? 'waiting' : 'unchecked');
  const labels = {
    passed: '✓ Passed', failed: '× Failed', pending: '… Checking', waiting: '… Runs after the attempt succeeds',
    accepted: '✓ Accepted', skipped: 'Skipped after result acceptance', approved: '✓ Approved by a person',
    human: 'A person judges this', unchecked: 'Not checked by the program',
  };
  let detail = labels[status] || '';
  if (status === 'failed' && check) detail += check.timed_out ? ' (timed out)' : ` (exit ${check.exit})`;
  if (status === 'accepted') detail += ` (failed, exit ${check.exit})`;
  return { status, detail };
}
function modelChoiceText(attempt) {
  if (attempt.model_choice) return `Model: ${attempt.model_choice.reason}`;
  return attempt.actual_model ? `Ran on ${attempt.actual_model}` : null;
}
// What a send can be limited to: any listed model, one family (the first word of the id), or one model.
function modelLockChoices(item) {
  const models = item?.tiers && Array.isArray(item.models) ? item.models : [];
  const families = [...new Set(models.map((id) => id.split('-')[0]))].filter((family) => !models.includes(family));
  return [['', 'Any listed model'], ...families.map((family) => [family, `Only ${family}`]), ...models.map((id) => [id, `Only ${id}`])];
}
function defaultIsolation(role, hasBoardDiff) {
  if (role === 'verifier' && hasBoardDiff) return 'head_with_diffs';
  return role === 'implementer' ? 'head' : 'none';
}
function dispatchTarget(selected, isolation, tier, model) {
  if (selected.kind === 'profile') {
    const target = { adapter: selected.adapter, session_ref: selected.session_ref, isolation };
    if (selected.tiers && tier) target.tier = tier;
    if (selected.tiers && model) target.model = model;
    return target;
  }
  return { adapter: selected.adapter, session_ref: selected.session_ref, expect: selected.expect };
}
async function unblockProfile(name, button) {
  button.disabled = true;
  try {
    await api(`/api/agents/${encodeURIComponent(name)}/unblock`, { method: 'POST', body: JSON.stringify({}) });
    live('Agent unblocked'); await loadDetail(currentId);
  } catch (error) { button.disabled = false; }
}
function renderPaused(items, chosen) {
  if (chosen?.kind !== 'profile') return null;
  const names = chosen.session_ref.startsWith('pool:') ? (chosen.members || []) : [chosen.session_ref];
  const paused = pausedTargets(items).filter((item) => names.includes(item.session_ref));
  if (!paused.length) return null;
  return h('div', { className: 'worktree' }, paused.map((item) => {
    const button = h('button', { type: 'button', text: `Lift pause on ${item.name}`, onclick: () => unblockProfile(item.name, button) });
    return h('div', { className: 'actions' }, h('span', { className: 'note', text: `${item.name}: ${item.note || 'paused'}` }), button);
  }));
}
// Decision options summary
function decisionOptionsText(chosen, isolation, tier, inputCount, model) {
  const worktrees = {
    head: 'own copy of last commit',
    working_tree: 'own copy with uncommitted edits',
    head_with_diffs: 'own copy plus diffs',
    none: 'edits your folder',
  };
  const models = { auto: 'Auto', strong: 'Strongest', balanced: 'Balanced', fast: 'Fastest' };
  const label = chosen?.session_ref?.startsWith('pool:') ? `${chosen.session_ref.slice(5)} pool` : chosen?.label;
  return [
    label || 'No target',
    isolation ? worktrees[isolation] : null,
    tier ? `model ${models[tier]}${model ? `, only ${model}` : ''}` : null,
    inputCount ? `${inputCount} files` : 'no files',
  ].filter(Boolean).join(' · ');
}
// End Decision options summary

// Decision target groups
// A terminal that names its repository is listed only on that repository's cards; one that does not stays listed.
function targetListed(item, repoId) {
  if (!item) return false;
  return item.kind === 'profile' || !item.repo_id || !repoId || item.repo_id === repoId;
}

function decisionTargetGroups(items, role, repoId) {
  const entries = items.map((item, index) => ({ item, index }));
  const profiles = entries.filter(({ item }) => item.kind === 'profile');
  const terminals = entries.filter(({ item }) => item.kind !== 'profile' && targetListed(item, repoId));
  const isPool = ({ item }) => (item.session_ref || '').startsWith('pool:');
  const suggested = profiles.filter(({ item }) => (item.suggested_for || []).includes(role))
    .sort((a, b) => isPool(b) - isPool(a));
  const group = (label, list) => list.length ? h('optgroup', { label }, list.map(({ item, index }) =>
    h('option', { value: String(index), text: targetOptionText(item), disabled: targetUnavailable(item) }))) : null;
  return [
    group('Suggested for this step', suggested),
    group('Agent profiles', profiles.filter((entry) => !suggested.includes(entry))),
    group('Open terminals', terminals),
  ].filter(Boolean);
}
// End Decision target groups

// Step instruction templates
function instructionTemplate(step) {
  if (!step) return '';
  const { role, title } = step;
  const instructions = {
    implementer: `Do: ${title}.\nOnly change: <files or folders>.\nCheck: run the tests before you finish.\nFinish this turn with a short note; do not ask questions.`,
    verifier: `Verify: ${title} against the attached diff.\nCheck scope, behaviour and tests; do not edit files.\nWrite a verdict table (criterion | pass/fail/inconclusive | evidence) and attach it as kind verdict.`,
    researcher: `Research: ${title}. Attach your findings and sources as a research note.`,
    planner: `Plan: ${title}. Attach the implementation steps and their checks as a plan.`,
    recorder: `Record: ${title}. Attach the outcome and the evidence for it.`,
  };
  return instructions[role] || '';
}
// End Step instruction templates

function renderDecision(data, targetData, registerStepSelection = () => {}, steps = liveSteps(data)) {
  const id = data.task.task_id;
  const draftKey = `agent-handoff-draft:${id}`;
  const textarea = h('textarea', { id: 'decision-text', value: drafts.get(id) ?? read('sessionStorage', draftKey) });
  const step = h('select', { id: 'decision-step' }, h('option', { value: '', text: 'Choose a step' }), steps.map((item) => h('option', { value: item.step_id, text: `${item.position}. ${item.title}` })));
  const target = h('select', { id: 'decision-target' });
  const selectedTarget = () => target.value === '' ? undefined : targets[Number(target.value)];
  const isolation = h('select', { id: 'decision-isolation' }, ISOLATION_MODES.map(([value, text]) => h('option', { value, text })));
  const isolationRow = h('div', { hidden: true }, h('label', { htmlFor: 'decision-isolation', text: 'Worktree' }), isolation);
  const tier = h('select', { id: 'decision-tier' }, TIER_CHOICES.map(([value, text]) => h('option', { value, text })));
  const model = h('select', { id: 'decision-model' });
  const selects = [step, target, isolation, tier, model];
  const remember = (fields) => selections.set(id, { ...selections.get(id), ...fields });
  const tierRow = h('div', { hidden: true }, h('label', { htmlFor: 'decision-tier', text: 'Model' }), tier);
  const modelRow = h('div', { hidden: true }, h('label', { htmlFor: 'decision-model', text: 'Limit to' }), model);
  const pauseBox = h('div');
  const quotaBox = h('div', {});
  const syncIsolation = () => {
    const chosen = selectedTarget();
    isolationRow.hidden = chosen?.kind !== 'profile';
    tierRow.hidden = !(chosen?.kind === 'profile' && chosen.tiers);
    modelRow.hidden = tierRow.hidden;
    const locks = modelLockChoices(chosen);
    const wanted = selections.get(id)?.model || '';
    model.replaceChildren(...locks.map(([value, text]) => h('option', { value, text })));
    model.value = locks.some(([value]) => value === wanted) ? wanted : '';
    quotaBox.replaceChildren(...quotaLines(chosen || {}).map((line) => h('p', { className: 'note', text: line })));
  };
  const syncPaused = () => {
    const paused = renderPaused(targets, selectedTarget());
    pauseBox.replaceChildren(...(paused ? [paused] : []));
  };
  const inputBoxes = [];
  const artifacts = data.artifacts || [];
  const hasBoardDiff = artifacts.some((artifact) => artifact.kind === 'diff' && artifact.created_by === 'board');
  const inputsRow = artifacts.length
    ? h('fieldset', { className: 'decision-inputs' },
      h('legend', { text: 'Inputs for this send' }),
      artifacts.map((artifact) => {
        const box = h('input', { type: 'checkbox' });
        box.addEventListener('change', () => {
          const current = selections.get(id) || {};
          selections.set(id, { ...current, inputs: { ...(current.inputs || {}), [artifact.artifact_id]: box.checked } });
          syncOptions();
          update();
        });
        inputBoxes.push({ artifact, box });
        return h('label', { className: 'checkbox decision-input-item' }, box,
          h('span', { text: `${artifact.name} · ${artifact.kind} · v${artifact.latest_version}` }));
      }))
    : null;
  const optionsText = h('span', { className: 'decision-options-text' });
  const options = h('details', { className: 'decision-options' },
    h('summary', {}, h('span', { text: 'Options' }), ' · ', optionsText),
    h('div', { className: 'decision-option-fields' }, isolationRow, tierRow, modelRow, inputsRow, pauseBox, quotaBox));
  options.open = Boolean(selections.get(id)?.optionsOpen);
  options.addEventListener('toggle', () => remember({ optionsOpen: options.open }));
  const syncOptions = () => {
    optionsText.textContent = decisionOptionsText(selectedTarget(),
      isolationRow.hidden ? null : isolation.value, tierRow.hidden ? null : tier.value,
      inputBoxes.filter(({ box }) => box.checked).length, tierRow.hidden ? '' : model.value);
  };
  const save = h('button', { type: 'button', text: 'Save only' });
  const send = h('button', { type: 'button', className: 'primary', text: 'Save and send', disabled: true });
  const userStepNote = h('p', { className: 'note', hidden: true, text: 'Save only records this decision and marks the user step done.' });
  const diffNote = h('p', { className: 'note', role: 'status', hidden: true, text: 'Check at least one diff under Options' });
  const selectedStep = () => steps.find((item) => item.step_id === step.value);
  const selectedRole = () => selectedStep()?.role;
  const syncTargets = (value) => {
    target.replaceChildren(h('option', { value: '', text: 'Choose a target' }), ...decisionTargetGroups(targets, selectedRole(), data.task.repo_id));
    target.value = value !== '' && targetListed(targets[Number(value)], data.task.repo_id) ? value : '';
    syncSelectTitle(target);
  };
  let submitting = false;
  const update = () => {
    const isUserStep = selectedRole() === 'user';
    const chosen = selectedTarget();
    const diffRequired = (!chosen || chosen.kind === 'profile') && isolation.value === 'head_with_diffs'
      && !inputBoxes.some(({ artifact, box }) => artifact.kind === 'diff' && box.checked);
    userStepNote.hidden = !isUserStep;
    diffNote.hidden = !diffRequired;
    send.disabled = submitting || isUserStep || diffRequired || !textarea.value.trim() || !step.value ||
      !chosen || targetUnavailable(chosen) || !targetData.available;
    save.disabled = submitting || !textarea.value.trim();
  };
  const storeDraft = () => { drafts.set(id, textarea.value); write('sessionStorage', draftKey, textarea.value); };
  textarea.addEventListener('input', () => { storeDraft(); update(); });
  const saved = selections.get(id) || {};
  if (steps.some((item) => item.step_id === saved.step)) step.value = saved.step;
  const savedTarget = targets.findIndex((item) => item.session_ref === saved.target);
  syncTargets(savedTarget >= 0 ? String(savedTarget) : '');
  const defaultFor = () => defaultIsolation(selectedRole(), hasBoardDiff);
  isolation.value = ISOLATION_MODES.some(([value]) => value === saved.isolation) ? saved.isolation : defaultFor();
  tier.value = TIER_CHOICES.some(([value]) => value === saved.tier) ? saved.tier : 'auto';
  const syncInputs = () => {
    const role = selectedRole();
    const overrides = selections.get(id)?.inputs || {};
    for (const entry of inputBoxes) {
      entry.box.checked = Object.prototype.hasOwnProperty.call(overrides, entry.artifact.artifact_id)
        ? Boolean(overrides[entry.artifact.artifact_id])
        : defaultInputChecked(entry.artifact, role, hasBoardDiff);
    }
  };
  // Apply the same defaults for the step picker and the drawer shortcuts.
  const syncStep = () => {
    // Text that is still some step's template was never edited, so it follows the chosen step.
    const untouched = !textarea.value || steps.some((item) => instructionTemplate(item) === textarea.value);
    if (untouched && step.value !== (selections.get(id)?.step || '')) {
      textarea.value = instructionTemplate(selectedStep());
      storeDraft();
    }
    isolation.value = defaultFor();
    remember({ step: step.value, isolation: isolation.value });
    syncTargets(target.value);
    syncSelectTitle(step);
    syncSelectTitle(isolation);
    syncInputs();
    syncOptions();
    update();
  };
  step.addEventListener('change', syncStep);
  registerStepSelection((stepId) => {
    step.value = stepId;
    syncStep();
  }, () => Boolean(textarea.value));
  target.addEventListener('change', () => {
    remember({ target: selectedTarget()?.session_ref });
    syncSelectTitle(target);
    syncIsolation();
    syncPaused();
    syncOptions();
    update();
  });
  isolation.addEventListener('change', () => {
    remember({ isolation: isolation.value });
    syncSelectTitle(isolation);
    syncOptions();
    update();
  });
  tier.addEventListener('change', () => {
    remember({ tier: tier.value });
    syncSelectTitle(tier);
    syncOptions();
  });
  model.addEventListener('change', () => {
    remember({ model: model.value });
    syncSelectTitle(model);
    syncOptions();
  });
  syncIsolation();
  syncPaused();
  syncInputs();
  syncOptions();
  selects.forEach(syncSelectTitle);
  update();
  const submit = async (dispatch) => {
    if ((dispatch ? send : save).disabled) return;
    submitting = true;
    update();
    try {
      await submitDecision(dispatch, data, textarea, step, target, isolation, tier, inputBoxes, selectedRole(), model);
    } finally {
      submitting = false;
      update();
    }
  };
  save.addEventListener('click', () => submit(false));
  send.addEventListener('click', () => submit(true));
  return h('section', { id: 'decision', className: 'decision' },
    h('div', { className: 'composer' },
      h('div', { className: 'field' }, h('label', { htmlFor: 'decision-text', text: 'Decision text' }), textarea),
      h('div', { className: 'decision-fields' },
        h('div', { className: 'field' }, h('label', { htmlFor: 'decision-step', text: 'Step' }), step),
        h('div', { className: 'field' }, h('label', { htmlFor: 'decision-target', text: 'Target' }), target)),
      options, diffNote, userStepNote, !targetData.available && targetData.note ? h('p', { className: 'note', text: targetData.note }) : null,
      h('div', { className: 'composer-footer' }, h('p', { className: 'note', text: 'Only Save and send starts an agent.' }),
        h('div', { className: 'actions' }, save, send))));
}
async function submitDecision(dispatch, data, textarea, step, target, isolation, tier, inputBoxes = [], role, model) {
  const isUserStep = role === 'user';
  if (dispatch && isUserStep) return;
  const payload = { text: textarea.value, expected_revision: data.task.revision, viewed_artifacts: data.artifacts.map((item) => ({ artifact_id: item.artifact_id, version: item.latest_version })) };
  if (dispatch) {
    const selected = targets[Number(target.value)];
    payload.step_id = step.value;
    payload.target = dispatchTarget(selected, isolation.value, tier.value, model?.value);
    payload.inputs = inputBoxes.filter((entry) => entry.box.checked).map((entry) => ({ artifact_id: entry.artifact.artifact_id, version: entry.artifact.latest_version }));
  } else if (isUserStep && step.value) {
    payload.step_id = step.value;
  }
  const key = `decision:${data.task.task_id}:${dispatch}`;
  try {
    await api(`/api/tasks/${encodeURIComponent(data.task.task_id)}/${dispatch ? 'dispatch' : 'decisions'}`, { method: 'POST', body: JSON.stringify({ ...payload, event_id: actionId(key, payload) }) });
    pending.delete(key); drafts.set(data.task.task_id, ''); write('sessionStorage', `agent-handoff-draft:${data.task.task_id}`, '');
    live(dispatch ? 'Sent' : 'Decision saved'); await loadDetail(data.task.task_id); refreshBoard();
  } catch (error) {
    if (error.status === 409 && (error.code === 'input_changed' || error.code === 'revision_conflict')) {
      let message = 'The card was changed by someone else';
      if (error.code === 'input_changed') {
        const change = error.data?.changed?.[0];
        const name = data.artifacts.find((item) => item.artifact_id === change?.artifact_id)?.name || change?.artifact_id || 'Artifact';
        message = `An artifact changed while you were editing: ${name} v${change?.viewed_version} -> v${change?.current_version}`;
      }
      await loadDetail(data.task.task_id, message);
    }
  }
}
function defaultInputChecked(artifact, role, hasBoardDiff) {
  if (artifact.kind === 'diff') return role === 'verifier' && (!hasBoardDiff || artifact.created_by === 'board');
  return artifact.kind === 'plan' || artifact.kind === 'research_note' || artifact.kind === 'data_file';
}
function renderComments(id, comments, state = {}) {
  const textarea = h('textarea', { id: 'comment-text', value: state.input?.value || '' });
  state.input = textarea;
  const button = h('button', { type: 'button', text: 'Add comment', onclick: async () => {
    if (button.disabled || !textarea.value.trim()) return;
    const payload = { body: textarea.value }, key = `comment:${id}`;
    button.disabled = true;
    try {
      await api(`/api/tasks/${encodeURIComponent(id)}/comments`, { method: 'POST', body: JSON.stringify({ ...payload, event_id: actionId(key, payload) }) });
      pending.delete(key);
      if (textarea.value === payload.body) textarea.value = '';
      live('Comment saved'); await loadDetail(id); refreshBoard();
    } catch { button.disabled = false; }
  } });
  return h('section', {},
    comments.map((comment) => h('div', { className: 'comment' }, h('strong', { text: comment.author }), ' ', comment.author_kind === 'agent' ? h('span', { className: 'badge', text: 'agent' }) : null,
      h('p', { className: 'meta', text: comment.created_at }), h('p', { className: 'comment-body', text: comment.body }))),
    h('div', { className: 'field' }, h('label', { htmlFor: 'comment-text', text: 'Comment' }), textarea),
    h('div', { className: 'actions' }, button));
}

// Sessions drawer
let sessionsSequence = 0;
async function openSessions() {
  $('sessions-live').textContent = '';
  const panel = $('sessions-content');
  panel.replaceChildren(h('div', { className: 'loading-skeleton', role: 'status' },
    h('span', { className: 'sr-only', text: 'Loading sessions…' }),
    Array.from({ length: 3 }, () => h('span', { className: 'skeleton-line', 'aria-hidden': 'true' }))));
  panel.scrollTop = 0;
  $('sessions').showModal();
  await loadSessions();
}
function closeSessions() {
  ++sessionsSequence;
  $('sessions').close();
  const trigger = $('sessions-open');
  (trigger.hidden ? $('new-card-open') : trigger).focus({ preventScroll: true });
}
async function loadSessions(focusHandle) {
  const sequence = ++sessionsSequence;
  const panel = $('sessions-content');
  try {
    const data = await api('/api/sessions');
    if (sequence !== sessionsSequence || !$('sessions').open) return;
    updateSessionsAvailability(data.available);
    if (!data.available) return;
    const restoreFocus = focusHandle && (document.activeElement === document.body || panel.contains(document.activeElement));
    panel.replaceChildren(...renderSessions(data));
    if (restoreFocus) {
      const button = [...panel.querySelectorAll('button[data-session-handle]')].find((item) => item.dataset.sessionHandle === focusHandle);
      (button || $('sessions-close')).focus({ preventScroll: true });
    }
  } catch {
    if (sequence === sessionsSequence && $('sessions').open) {
      panel.replaceChildren(h('button', { className: 'secondary', type: 'button', text: 'Retry', onclick: () => {
        $('sessions-live').textContent = '';
        $('sessions-close').focus();
        loadSessions();
      } }));
    }
  }
}
function renderSessions({ available, note, sessions }) {
  if (!available) return [h('p', { className: 'note', text: note || 'Orca is not reachable' })];
  if (!sessions.length) return [h('p', { className: 'empty', text: 'No agent terminals are open.' })];
  const groups = [
    ['Without a card', sessions.filter((session) => !session.task_id)],
    ['With a card', sessions.filter((session) => session.task_id)],
  ];
  return groups.filter(([, rows]) => rows.length).map(([heading, rows]) => h('section', {},
    h('h3', { className: 'sessions-group-title', text: heading }),
    h('ul', { className: 'sessions-list', role: 'list' }, rows.map(renderSessionRow))));
}
function updateSessionsAvailability(available) {
  $('sessions-open').hidden = !available;
  if (!available && $('sessions').open) {
    closeSessions();
    $('sessions-content').replaceChildren();
    $('sessions-live').textContent = '';
  }
}
let sessionsPollPending = false;
async function refreshSessionsAvailability() {
  if (sessionsPollPending) return;
  sessionsPollPending = true;
  const sequence = sessionsSequence;
  try {
    const data = await api('/api/sessions', { quiet: true });
    if (sequence === sessionsSequence) updateSessionsAvailability(data.available);
  } catch {
    // The next board poll retries.
  } finally {
    sessionsPollPending = false;
  }
}
function renderSessionRow(session) {
  const title = session.title || 'Untitled session';
  const context = [session.worktree_label, session.branch].filter(Boolean).join(' · ');
  const button = session.task_id
    ? h('button', { type: 'button', className: 'secondary', text: session.task_id, 'aria-label': `Open card ${session.task_id} for ${title}`, onclick: () => {
      closeSessions();
      openDetail(session.task_id, title, $('sessions-open'));
    } })
    : h('button', { type: 'button', className: 'secondary', text: 'Create card', 'aria-label': `Create card for ${title}`,
      onclick: () => createSessionCard(session.handle, button) });
  button.dataset.sessionHandle = session.handle;
  return h('li', { className: 'session-row' },
    h('div', { className: 'session-description' },
      h('div', { className: 'step-meta' }, h('span', { className: 'agent-chip', text: session.agent || 'Agent' }), h('strong', { text: title })),
      context ? h('p', { className: 'note', text: context }) : null), button);
}
async function createSessionCard(handle, button) {
  if (button.disabled) return;
  const key = `session-card:${handle}`;
  const payload = { handle };
  button.disabled = true;
  try {
    await api('/api/sessions/card', { method: 'POST', body: JSON.stringify({ ...payload, event_id: actionId(key, payload) }) });
    pending.delete(key);
    await Promise.all([$('sessions').open && loadSessions(handle), refreshBoard()]);
  } catch { /* The request reports its own error. */ }
  finally { button.disabled = false; }
}
$('sessions-open').addEventListener('click', openSessions);
$('sessions-close').addEventListener('click', closeSessions);
$('sessions').addEventListener('cancel', (event) => { event.preventDefault(); closeSessions(); });
let sessionsBackdropPress = false;
$('sessions').addEventListener('pointerdown', (event) => { sessionsBackdropPress = onBackdrop(event); });
$('sessions').addEventListener('click', (event) => {
  if (sessionsBackdropPress && onBackdrop(event)) closeSessions();
  sessionsBackdropPress = false;
});
// End Sessions drawer

// Quota drawer and standalone page
function isQuotaPath(pathname) {
  return /^\/quota\/?$/.test(String(pathname || ''));
}
function quotaTone(remaining, reserve = 10) {
  if (!Number.isFinite(remaining)) return 'waiting';
  if (remaining <= reserve) return 'failed';
  if (remaining <= 25) return 'attention';
  return 'done';
}
function resetCountdown(iso, nowMs, started = true) {
  if (!started || !iso) return 'Window not started';
  const targetMs = Date.parse(iso);
  if (!Number.isFinite(targetMs) || !Number.isFinite(nowMs)) return '';
  const diffMs = targetMs - nowMs;
  if (diffMs <= 0) return 'Resetting soon';
  const totalMinutes = Math.ceil(diffMs / 60000);
  if (totalMinutes < 60) return `Resets in ${totalMinutes}m`;
  if (totalMinutes < 1440) {
    const hours = Math.floor(totalMinutes / 60);
    const minutes = totalMinutes % 60;
    return minutes ? `Resets in ${hours}h ${minutes}m` : `Resets in ${hours}h`;
  }
  const days = Math.floor(totalMinutes / 1440);
  const hours = Math.floor((totalMinutes % 1440) / 60);
  return hours ? `Resets in ${days}d ${hours}h` : `Resets in ${days}d`;
}
function renderQuotaWindow(label, bucket, reserve, groupName, nowMs) {
  if (!bucket) {
    return h('p', { className: 'note quota-window', text: `${label} · No data` });
  }
  const remaining = Number.isFinite(bucket?.remaining) ? bucket.remaining : 0;
  const started = Boolean(bucket?.started && bucket?.resets_at);
  const tone = quotaTone(remaining, reserve);
  const resetText = !started && bucket.remaining < 100
    ? 'Reset time unavailable'
    : resetCountdown(bucket.resets_at, nowMs, started);
  const resetNode = started
    ? h('time', { className: 'quota-reset', dateTime: bucket.resets_at, title: bucket.resets_at, text: resetText })
    : h('span', { className: 'quota-reset', text: resetText });
  return h('div', { className: 'quota-window' },
    h('div', { className: 'quota-window-header' },
      h('span', { className: 'quota-window-label', text: label }),
      h('span', { className: 'quota-window-values' },
        h('strong', { className: `quota-percent tone-${tone}`, text: `${remaining}%` }),
        resetNode)),
    h('progress', {
      className: `quota-meter tone-${tone}`,
      max: 100,
      value: remaining,
      'aria-label': `${groupName} ${label} remaining quota`,
    }));
}
function renderQuotaGroup(group, account, nowMs) {
  const reserveFiveHour = Number.isFinite(account.reserve_five_hour) ? account.reserve_five_hour : 10;
  const reserveWeekly = Number.isFinite(account.reserve_weekly) ? account.reserve_weekly : 10;
  const headroom = Number.isFinite(group.headroom) ? group.headroom : 0;
  const headTone = quotaTone(headroom, Math.max(reserveFiveHour, reserveWeekly));
  const models = Array.isArray(group.models) && group.models.length ? group.models.join(' · ') : '';
  return h('section', { className: 'quota-group' },
    h('div', { className: 'quota-group-header' },
      h('h4', { text: group.name }),
      account.observation_only ? null
        : h('span', { className: `status-badge tone-${headTone}`, text: `Available ${headroom}%` })),
    renderQuotaWindow('5-hour window', group.five_hour, reserveFiveHour, group.name, nowMs),
    renderQuotaWindow('Weekly window', group.weekly, reserveWeekly, group.name, nowMs),
    models ? h('p', { className: 'note quota-models', text: models }) : null);
}
async function unblockQuotaAccount(name, model, button, onDone) {
  if (button.disabled) return;
  button.disabled = true;
  const body = model && model !== '*' ? { model } : {};
  try {
    await api(`/api/agents/${encodeURIComponent(name)}/unblock`, { method: 'POST', body: JSON.stringify(body) });
    live(`Lifted pause on ${name}`);
    await onDone();
  } catch {
    button.disabled = false;
  }
}
function renderQuotaAccount(account, nowMs, onRefresh) {
  const paused = Array.isArray(account.paused) ? account.paused : [];
  const state = !account.usable
    ? ['failed', !account.enabled ? 'Disabled' : 'Unavailable']
    : paused.length ? ['attention', 'Model paused'] : ['done', 'Ready'];
  const readAge = account.read_at ? relativeTime(account.read_at, nowMs) : '';
  const readNode = account.read_at
    ? h('time', {
      className: 'card-time',
      dateTime: account.read_at,
      title: account.read_at,
      text: readAge ? `Read ${readAge}` : account.read_at,
    })
    : null;
  const profiles = Array.isArray(account.profiles) ? account.profiles : [account.name];
  const multiProfile = profiles.length > 1;
  const pools = Array.isArray(account.pools) ? account.pools : (account.pool ? [account.pool] : []);
  const pauseSection = paused.length
    ? h('div', { className: 'quota-pause-box' },
      paused.map((item) => {
        const profileName = item.profile || account.name;
        const untilText = item.until ? resetCountdown(item.until, nowMs, true) : 'Until lifted';
        const targetLabel = item.label || item.target;
        const headline = multiProfile ? `${profileName}: ${targetLabel}` : targetLabel;
        const detail = [headline, item.cause, untilText].filter(Boolean).join(' · ');
        const button = h('button', {
          type: 'button',
          className: 'secondary',
          text: 'Lift pause',
          'aria-label': `Lift pause on ${profileName} ${targetLabel}`,
          onclick: () => unblockQuotaAccount(profileName, item.target, button, onRefresh),
        });
        return h('div', { className: 'quota-pause-row' },
          h('span', { className: 'note', text: detail }),
          button);
      }),
      account.status_note ? h('p', { className: 'note', text: account.status_note }) : null)
    : null;
  const unusableAlert = !account.usable && !paused.length && account.status_note
    ? h('p', { className: 'alert', text: account.status_note })
    : null;
  const groups = Array.isArray(account.groups) ? account.groups : [];
  const body = groups.length
    ? groups.map((group) => renderQuotaGroup(group, account, nowMs))
    : [h('p', {
      className: 'note quota-empty-note',
      text: account.error
        ? `Quota could not be read (${account.error}). Use Refresh to try again.`
        : 'No quota reading yet. Use Refresh to read this account.',
    })];
  return h('article', { className: 'quota-card' },
    h('header', { className: 'quota-card-header' },
      h('div', { className: 'quota-card-title-row' },
        h('h3', { text: account.name }),
        readNode),
      h('div', { className: 'step-meta' },
        account.account && account.account !== account.name ? h('span', { className: 'repo-chip', text: account.account }) : null,
        ...pools.map((pool) => h('span', { className: 'id-chip', text: `pool:${pool}` })),
        account.command && account.command !== account.name ? h('span', { className: 'agent-chip', text: account.command }) : null,
        account.observation_only ? null : statusLabel(state, 'status-badge'))),
    pauseSection,
    unusableAlert,
    ...body);
}
function renderQuotaView(data, { standalone = false, onRefresh = () => {} } = {}) {
  if (!data?.available) {
    return [h('p', { className: 'note', text: data?.note || 'No quota reader is configured.' })];
  }
  const accounts = Array.isArray(data.accounts) ? data.accounts : [];
  if (!accounts.length) {
    return [h('p', { className: 'empty', text: 'No Antigravity accounts are configured in agents.json.' })];
  }
  const parsedNow = Date.parse(data.checked_at);
  const nowMs = Number.isFinite(parsedNow) ? parsedNow : Date.now();
  const countLabel = `${accounts.length} ${accounts.length === 1 ? 'account' : 'accounts'}`;
  const summary = h('p', {
    className: 'note quota-summary',
    text: `${countLabel} · Cached for 10 min; Refresh reads live usage with zero model tokens.`,
  });
  const grid = h('div', { className: standalone ? 'quota-grid quota-grid-standalone' : 'quota-grid' },
    accounts.map((account) => renderQuotaAccount(account, nowMs, onRefresh)));
  return [summary, grid];
}
function quotaSkeleton() {
  return h('div', { className: 'loading-skeleton', role: 'status' },
    h('span', { className: 'sr-only', text: 'Loading quota…' }),
    Array.from({ length: 4 }, () => h('span', { className: 'skeleton-line', 'aria-hidden': 'true' })));
}
let quotaSequence = 0;
async function openQuota() {
  $('quota-live').textContent = '';
  const panel = $('quota-content');
  panel.replaceChildren(quotaSkeleton());
  panel.scrollTop = 0;
  $('quota').showModal();
  await loadQuota();
}
function closeQuota() {
  ++quotaSequence;
  $('quota').close();
  $('quota-open').focus({ preventScroll: true });
}
async function loadQuota({ fresh = false } = {}) {
  const sequence = ++quotaSequence;
  const panel = $('quota-content');
  const refreshButton = $('quota-refresh');
  if (fresh) {
    refreshButton.disabled = true;
    refreshButton.textContent = 'Refreshing…';
  }
  try {
    const data = await api(fresh ? '/api/quota?fresh=1' : '/api/quota');
    if (sequence !== quotaSequence || !$('quota').open) return;
    panel.replaceChildren(...renderQuotaView(data, {
      standalone: false,
      onRefresh: async () => {
        await loadQuota();
        if (currentId) await loadDetail(currentId);
        await refreshBoard();
      },
    }));
    if (fresh) live('Quota updated');
  } catch {
    if (sequence === quotaSequence && $('quota').open) {
      panel.replaceChildren(h('button', { className: 'secondary', type: 'button', text: 'Retry', onclick: () => {
        $('quota-live').textContent = '';
        $('quota-close').focus();
        loadQuota({ fresh });
      } }));
    }
  } finally {
    if (fresh) {
      refreshButton.disabled = false;
      refreshButton.textContent = 'Refresh';
    }
  }
}
async function loadStandaloneQuota({ fresh = false } = {}) {
  if (signedOut) return;
  const sequence = ++quotaSequence;
  const container = $('board');
  const refreshButton = $('quota-standalone-refresh');
  if (fresh) {
    refreshButton.disabled = true;
    refreshButton.textContent = 'Refreshing…';
  } else if (!container.children.length) {
    container.replaceChildren(quotaSkeleton());
  }
  try {
    const data = await api(fresh ? '/api/quota?fresh=1' : '/api/quota');
    if (sequence !== quotaSequence) return;
    container.replaceChildren(...renderQuotaView(data, {
      standalone: true,
      onRefresh: () => loadStandaloneQuota(),
    }));
    if (fresh) live('Quota updated');
  } catch {
    if (sequence === quotaSequence) {
      container.replaceChildren(h('button', { className: 'secondary', type: 'button', text: 'Retry', onclick: () => {
        $('live').textContent = '';
        loadStandaloneQuota({ fresh });
      } }));
    }
  } finally {
    if (fresh) {
      refreshButton.disabled = false;
      refreshButton.textContent = 'Refresh';
    }
  }
}
function initStandaloneQuota() {
  document.title = 'Quota · agent-handoff';
  $('brand-title').textContent = 'agent-handoff · Quota';
  $('board-controls').hidden = true;
  $('quota-standalone-controls').hidden = false;
  const container = $('board');
  container.className = 'quota-standalone-main';
  container.setAttribute('aria-label', 'Account quota');
  loadStandaloneQuota();
}
$('quota-open').addEventListener('click', openQuota);
$('quota-close').addEventListener('click', closeQuota);
$('quota-refresh').addEventListener('click', () => loadQuota({ fresh: true }));
$('quota-standalone-refresh').addEventListener('click', () => loadStandaloneQuota({ fresh: true }));
$('quota').addEventListener('cancel', (event) => { event.preventDefault(); closeQuota(); });
let quotaBackdropPress = false;
$('quota').addEventListener('pointerdown', (event) => { quotaBackdropPress = onBackdrop(event); });
$('quota').addEventListener('click', (event) => {
  if (quotaBackdropPress && onBackdrop(event)) closeQuota();
  quotaBackdropPress = false;
});
// End Quota drawer and standalone page

// Card form helpers
function acceptanceCriteria(value) {
  return value.split(/\r\n|\n|\r/).map((line) => line.trim()).filter(Boolean)
    .map((text) => ({ text, check: 'human' }));
}
function setFieldError([control, message], text) {
  message.textContent = text;
  control.setAttribute('aria-invalid', String(Boolean(text)));
  if (text) control.focus();
}
function formErrorField(error, rules, fallback) {
  const hint = error.data?.field || error.message;
  return rules.find(([pattern]) => pattern.test(hint))?.[1] || fallback;
}
function machineAcceptance({ key, label }) {
  return { text: label, check: 'machine', command: key };
}
function postStep(taskPath, key, payload) {
  return api(`${taskPath}/steps`, { method: 'POST', quiet: true,
    body: JSON.stringify({ ...payload, event_id: actionId(key, payload) }) });
}
// End card form helpers

// New card drawer
const CARD_TEMPLATES = {
  'build-verify': ['implementer', 'verifier'],
  'research-build-verify': ['researcher', 'implementer', 'verifier'],
};
async function addTemplateSteps(id, roles) {
  const path = `/api/tasks/${encodeURIComponent(id)}`;
  const { checks = [] } = await api(path, { quiet: true });
  const steps = {
    researcher: { title: 'Research', acceptance: [] },
    implementer: { title: 'Build', acceptance: checks.map(machineAcceptance) },
    verifier: { title: 'Verify', acceptance: [{ text: 'Verdict attached', check: 'human' }] },
  };
  for (const role of roles) await postStep(path, `template-step:${id}:${role}`, { ...steps[role], role });
  for (const role of roles) pending.delete(`template-step:${id}:${role}`);
}
let newCardOpener;
let newCardSequence = 0;
function openNewCard(event) {
  const repo = $('new-card-repo');
  const selected = repo.value || $('repo').value;
  repo.replaceChildren(h('option', { value: '', text: 'Select a repository' }),
    ...Array.from($('repo').children).slice(1).map((option) =>
      h('option', { value: option.value, text: option.textContent })));
  repo.value = selected || '';
  newCardOpener = event.currentTarget.id;
  $('new-card').showModal();
  $('new-card-title').focus();
}
function closeNewCard() {
  ++newCardSequence;
  $('new-card').close();
  ($(newCardOpener) || $('new-card-open')).focus({ preventScroll: true });
}
async function submitNewCard(event) {
  event.preventDefault();
  const button = $('new-card-submit');
  if (button.disabled) return;
  const title = $('new-card-title'), repo = $('new-card-repo'), folder = $('new-card-folder');
  const titleField = [title, $('new-card-title-error')];
  const repoField = [repo, $('new-card-repo-error')];
  const folderField = [folder, $('new-card-folder-error')];
  const formError = $('new-card-error');
  for (const field of [titleField, repoField, folderField]) setFieldError(field, '');
  formError.textContent = '';
  const name = title.value.trim(), path = folder.value.trim();
  if (!name || Array.from(name).length > 200) {
    setFieldError(titleField, 'Enter a title between 1 and 200 characters.');
    return;
  }
  if (!path && !repo.value) {
    setFieldError(repoField, 'Choose a repository or enter a folder.');
    return;
  }
  const repositoryField = path ? folderField : repoField;
  const payload = path ? { title: name, repo_path: path } : { title: name, repo_id: repo.value };
  const template = $('new-card-template');
  const roles = CARD_TEMPLATES[template.value];
  const key = 'new-card';
  const sequence = newCardSequence;
  let card;
  button.disabled = template.disabled = title.disabled = repo.disabled = folder.disabled = true;
  try {
    card = await api('/api/tasks', { method: 'POST', quiet: true,
      body: JSON.stringify({ ...payload, event_id: actionId(key, payload) }) });
    if (roles) await addTemplateSteps(card.task_id, roles);
    pending.delete(key);
    title.value = folder.value = '';
    template.value = 'empty';
    const stillOpen = sequence === newCardSequence;
    if (stillOpen) closeNewCard();
    const closedSequence = newCardSequence;
    await refreshBoard();
    if (stillOpen && closedSequence === newCardSequence && !$('new-card').open && !$('sessions').open && !$('quota').open && !$('detail').open) {
      await openDetail(card.task_id, card.title, findCard(card.task_id) ? null : $('new-card-open'));
    }
  } catch (error) {
    title.disabled = repo.disabled = folder.disabled = false;
    if (card) {
      formError.textContent = `Card ${card.task_id} was created. Could not add the template steps: ${error.message}`;
      refreshBoard();
    } else if (error.code === 'invalid_input') {
      const field = formErrorField(error, [[/title/i, titleField]], repositoryField);
      if (sequence === newCardSequence) setFieldError(field, error.message);
      else field[1].textContent = error.message;
    } else {
      formError.textContent = error.message;
    }
  } finally {
    button.disabled = template.disabled = title.disabled = repo.disabled = folder.disabled = false;
  }
}
$('new-card-open').addEventListener('click', openNewCard);
$('new-card-close').addEventListener('click', closeNewCard);
$('new-card-form').addEventListener('submit', submitNewCard);
$('new-card').addEventListener('cancel', (event) => { event.preventDefault(); closeNewCard(); });
let newCardBackdropPress = false;
$('new-card').addEventListener('pointerdown', (event) => { newCardBackdropPress = onBackdrop(event); });
$('new-card').addEventListener('click', (event) => {
  if (newCardBackdropPress && onBackdrop(event)) closeNewCard();
  newCardBackdropPress = false;
});
// End New card drawer

// Add step form
function renderAddStep(id, checks = [], state = {}) {
  const saved = state.read?.();
  const defaultRole = stepRoles[0];
  const title = h('input', { id: 'add-step-title', required: true, 'aria-describedby': 'add-step-title-error' });
  const role = h('select', { id: 'add-step-role', 'aria-describedby': 'add-step-role-error' },
    stepRoles.map((value) =>
      h('option', { value, text: value })));
  const criteria = h('textarea', { id: 'add-step-acceptance', 'aria-describedby': 'add-step-acceptance-error' });
  const checkboxes = checks.map((check) => ({ check, box: h('input', { type: 'checkbox' }) }));
  const errorMessage = (id) => h('p', { id, className: 'field-error', role: 'alert' });
  const titleError = errorMessage('add-step-title-error');
  const roleError = errorMessage('add-step-role-error');
  const criteriaError = errorMessage('add-step-acceptance-error');
  const formError = errorMessage('add-step-error');
  const titleField = [title, titleError], roleField = [role, roleError], criteriaField = [criteria, criteriaError];
  const fields = [titleField, roleField, criteriaField];
  const errors = [...fields.map(([, message]) => message), formError];
  role.value = defaultRole;
  if (saved) {
    [title.value, role.value, criteria.value] = saved.values;
    for (const { check, box } of checkboxes) box.checked = saved.checked.has(check.key);
    fields.forEach(([control, message], index) => {
      message.textContent = saved.errors[index];
      control.setAttribute('aria-invalid', String(Boolean(message.textContent)));
    });
    formError.textContent = saved.errors.at(-1);
  }
  title.addEventListener('invalid', () => setFieldError(titleField, 'Enter a step title.'));
  state.read = () => ({
    values: [title.value, role.value, criteria.value],
    checked: new Set(checkboxes.filter(({ box }) => box.checked).map(({ check }) => check.key)),
    errors: errors.map((message) => message.textContent),
  });
  state.hasDraft = () => Boolean(title.value || criteria.value || role.value !== defaultRole ||
    checkboxes.some(({ box }) => box.checked) || errors.some((message) => message.textContent));
  const button = h('button', { id: 'add-step-submit', className: 'primary', type: 'submit', text: 'Add step' });
  return h('form', { className: 'card-form add-step-form', 'aria-labelledby': 'add-step-summary', onsubmit: async (event) => {
    event.preventDefault();
    if (button.disabled) return;
    for (const field of fields) setFieldError(field, '');
    formError.textContent = '';
    const name = title.value.trim();
    if (!name) {
      setFieldError(titleField, 'Enter a step title.');
      return;
    }
    const acceptance = [
      ...acceptanceCriteria(criteria.value),
      ...checkboxes.filter(({ box }) => box.checked).map(({ check }) => machineAcceptance(check)),
    ];
    if (acceptance.length > 10) {
      setFieldError(criteriaField, 'Enter at most 10 acceptance criteria.');
      return;
    }
    const payload = { title: name, role: role.value, acceptance };
    const key = `add-step:${id}`;
    button.disabled = true;
    try {
      await postStep(`/api/tasks/${encodeURIComponent(id)}`, key, payload);
      pending.delete(key);
      title.value = criteria.value = '';
      role.value = defaultRole;
      for (const { box } of checkboxes) box.checked = false;
      if (currentId === id) await loadDetail(id);
      await refreshBoard();
    } catch (error) {
      if (error.code === 'invalid_input') {
        const field = formErrorField(error, [[/acceptance|criteria/i, criteriaField], [/role/i, roleField]], titleField);
        setFieldError(field, error.message);
      } else {
        formError.textContent = error.message;
      }
    } finally {
      button.disabled = false;
    }
  } },
  h('div', { className: 'field' }, h('label', { htmlFor: 'add-step-title', text: 'Title' }), title, titleError),
  h('div', { className: 'field' }, h('label', { htmlFor: 'add-step-role', text: 'Role' }), role, roleError),
  h('div', { className: 'field' }, h('label', { htmlFor: 'add-step-acceptance', text: 'Acceptance criteria, one per line' }),
    criteria, checkboxes.length ? h('div', { className: 'approved-checks' },
      checkboxes.map(({ check, box }) => h('label', { className: 'checkbox' }, box, `Run: ${check.label}`))) : null,
    criteriaError),
  formError, h('p', { className: 'note', text: 'Adding a step does not start an agent.' }),
  h('div', { className: 'actions' }, button));
}
// End Add step form

// Quick send from the board toolbar
function setQuickSendOpen(open) {
  $('quick-send').hidden = !open;
  $('quick-send-toggle').setAttribute('aria-expanded', String(open));
  $(open && !$('quick-send-text').disabled ? 'quick-send-text' : 'quick-send-toggle').focus();
}
$('quick-send-toggle').addEventListener('click', () => setQuickSendOpen($('quick-send').hidden));
$('quick-send-toggle').addEventListener('keydown', onQuickSendEscape);
$('quick-send').addEventListener('keydown', onQuickSendEscape);
function onQuickSendEscape(event) {
  if (event.key !== 'Escape' || event.isComposing || $('quick-send').hidden) return;
  event.preventDefault();
  setQuickSendOpen(false);
}
async function submitQuickSend(event) {
  event.preventDefault();
  const input = $('quick-send-text');
  const button = $('quick-send-submit');
  if (button.disabled || !input.value.trim()) return;
  const repo = $('repo');
  const repoId = repo.value;
  if (!repoId) {
    repo.focus();
    live('Pick a repository first');
    return;
  }
  const text = input.value;
  const title = Array.from(text.trim()).slice(0, 80).join('');
  const key = 'quick-send';
  let card;
  input.disabled = button.disabled = true;
  try {
    const targetData = await api('/api/targets', { quiet: true });
    const pool = targetData.targets?.find((item) => item.session_ref === 'pool:antigravity');
    if (!targetData.available || !pool || pool.usable === false) {
      const reason = !targetData.available ? targetData.note : pool?.note;
      live(`The antigravity pool is unavailable${reason ? `: ${reason}` : '.'}`, { persistent: true });
      return;
    }
    card = await api('/api/tasks', { method: 'POST', quiet: true,
      body: JSON.stringify({ title, repo_id: repoId, event_id: actionId(key, { repoId, text }) }) });
    const path = `/api/tasks/${encodeURIComponent(card.task_id)}`;
    const { checks = [] } = await api(path, { quiet: true });
    const stepKey = `${key}:step:${card.task_id}`;
    const sendKey = `${key}:dispatch:${card.task_id}`;
    const step = await postStep(path, stepKey, { title: 'Do it', role: 'implementer', acceptance: checks.map(machineAcceptance) });
    const payload = { step_id: step.step_id, text, target: dispatchTarget(pool, 'head', 'auto') };
    await api(`${path}/dispatch`, { method: 'POST', quiet: true,
      body: JSON.stringify({ ...payload, event_id: actionId(sendKey, payload) }) });
    for (const used of [key, stepKey, sendKey]) pending.delete(used);
    input.value = '';
    await refreshBoard();
    await openDetail(card.task_id, card.title || title,
      findCard(card.task_id) ? null : $('quick-send').hidden ? $('quick-send-toggle') : input);
    live(`Sent to ${card.task_id}`);
  } catch (error) {
    live(card ? `Card ${card.task_id} was created. Could not send: ${error.message}`
      : `Could not send: ${error.message}`, { persistent: true });
    if (card) refreshBoard();
  } finally {
    input.disabled = button.disabled = false;
  }
}
$('quick-send').addEventListener('submit', submitQuickSend);
// End Quick send from the board toolbar

function pollBoard() {
  if (signedOut || document.visibilityState !== 'visible') return;
  refreshBoard();
  refreshSessionsAvailability();
}
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState !== 'visible') return;
  if (standaloneQuota) loadStandaloneQuota();
  else pollBoard();
});
if (standaloneQuota) {
  initStandaloneQuota();
} else {
  pollBoard();
  setInterval(pollBoard, 5000);
}
