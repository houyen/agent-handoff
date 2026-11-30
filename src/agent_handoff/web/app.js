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
// Reading window.localStorage itself can throw (blocked site data), so the lookup is guarded too.
function storage(name) { try { return window[name]; } catch { return null; } }
function read(name, key, fallback = '') { try { return storage(name).getItem(key) ?? fallback; } catch { return fallback; } }
function write(name, key, value) { try { storage(name).setItem(key, value); } catch { /* Memory remains authoritative. */ } }
let token = read('sessionStorage', 'agent-handoff-token');
const fragment = new URLSearchParams(location.hash.slice(1));
if (fragment.has('token')) {
  token = fragment.get('token');
  write('sessionStorage', 'agent-handoff-token', token);
  history.replaceState(null, '', location.pathname + location.search);
}
let signedOut = false;
let currentId = null;
let detailData = null;
let targets = [];
let openerId = null;
let boardSequence = 0;
const drafts = new Map();
const selections = new Map(); // step and target chosen per card, so a refresh after a conflict keeps them
const pending = new Map();
const columns = [['ready', 'Ready'], ['in_progress', 'In progress'], ['needs_user', 'Needs you'], ['done', 'Done']];
const live = (message) => { $('live').textContent = message; };
function eventId() { return globalThis.crypto?.randomUUID?.() || `${Date.now()}-${Math.random().toString(36).slice(2)}-${Math.random().toString(36).slice(2)}`; }
function actionId(key, payload) {
  const signature = JSON.stringify(payload);
  const previous = pending.get(key);
  if (previous?.signature === signature) return previous.id;
  const id = eventId();
  pending.set(key, { signature, id });
  return id;
}
async function api(path, options = {}) {
  try {
    const headers = { 'X-Agent-Handoff-Token': token };
    if (options.body) headers['Content-Type'] = 'application/json';
    const response = await fetch(path, { ...options, headers });
    if (response.status === 401) {
      signedOut = true;
      $('auth-message').textContent = 'Open the link printed by `agent-handoff serve` to sign in.';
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
    live(`Could not save: ${error.message}`);
    throw error;
  }
}
function savedFilters() {
  return { repo: read('localStorage', 'agent-handoff-repo'), needs: read('localStorage', 'agent-handoff-needs') === 'true', q: read('localStorage', 'agent-handoff-search') };
}
const filters = savedFilters();
$('search').value = filters.q;
$('needs').setAttribute('aria-pressed', String(filters.needs));
function saveFilters() { for (const [key, value] of Object.entries(filters)) write('localStorage', `agent-handoff-${key === 'q' ? 'search' : key}`, String(value)); }
$('repo').addEventListener('change', (event) => { filters.repo = event.target.value; saveFilters(); refreshBoard(); });
$('needs').addEventListener('click', () => { filters.needs = !filters.needs; $('needs').setAttribute('aria-pressed', String(filters.needs)); saveFilters(); refreshBoard(); });
$('search').addEventListener('input', (event) => { filters.q = event.target.value; saveFilters(); refreshBoard(); });
async function refreshBoard() {
  if (signedOut || document.visibilityState !== 'visible') return;
  const sequence = ++boardSequence;
  const query = new URLSearchParams();
  if (filters.repo) query.set('repo', filters.repo);
  if (filters.needs) query.set('needs', '1');
  if (filters.q) query.set('q', filters.q);
  try {
    const data = await api(`/api/board?${query}`);
    if (sequence !== boardSequence) return;
    const active = document.activeElement;
    const focusedCard = active?.dataset?.taskId;
    const scrollX = window.scrollX, scrollY = window.scrollY;
    const repo = $('repo');
    repo.replaceChildren(h('option', { value: '', text: 'All repos' }), ...data.repos.map((item) => h('option', { value: item.repo_id, text: item.display_name })));
    repo.value = filters.repo;
    $('needs-count').textContent = data.counts.needs_user;
    const nodes = columns.map(([key, title]) => {
      const cards = data.columns[key] || [];
      return h('section', { className: 'column', 'aria-label': title }, h('h2', {}, title, h('span', { text: String(data.counts[key]) })),
        cards.length ? cards.map((card) => cardButton(card, key)) : h('p', { className: 'empty', text: 'No cards yet.' }));
    });
    $('board').replaceChildren(...nodes);
    if (focusedCard) findCard(focusedCard)?.focus({ preventScroll: true });
    window.scrollTo(scrollX, scrollY);
  } catch { /* The request reports its own error. */ }
}
function findCard(id) { return [...$('board').querySelectorAll('button[data-task-id]')].find((button) => button.dataset.taskId === id); }
function cardButton(card, column) {
  const button = h('button', { type: 'button', className: 'card', onclick: () => openDetail(card.task_id) },
    h('strong', { text: card.title }), h('span', { className: 'meta', text: card.repo_name }),
    h('span', { className: 'meta', text: `${card.steps_done}/${card.steps_total} steps` }),
    card.active_label ? h('span', { text: card.active_label }) : null,
    column === 'needs_user' && card.reasons?.length ? h('ul', {}, card.reasons.map((reason) => h('li', { text: reason }))) : null);
  button.dataset.taskId = card.task_id;
  return button;
}
async function openDetail(id) {
  openerId = id;
  currentId = id;
  $('detail').hidden = false;
  await loadDetail(id);
}
async function loadDetail(id, banner = '') {
  try {
    const [data, targetData] = await Promise.all([api(`/api/tasks/${encodeURIComponent(id)}`), api('/api/targets')]);
    if (currentId !== id) return;
    detailData = data;
    targets = targetData.targets || [];
    renderDetail(data, targetData, banner);
  } catch { /* Keep any current draft and panel visible. */ }
}
function closeDetail() {
  currentId = null;
  $('detail').hidden = true;
  $('detail').replaceChildren();
  findCard(openerId)?.focus({ preventScroll: true });
}
document.addEventListener('keydown', (event) => { if (event.key === 'Escape' && currentId) closeDetail(); });
function renderDetail(data, targetData, banner) {
  const { task, steps, artifacts, comments } = data;
  const panel = $('detail');
  const title = h('h2', { id: 'detail-title', text: task.title });
  panel.setAttribute('aria-labelledby', 'detail-title');
  const header = h('div', { className: 'detail-header' }, h('div', {}, title, h('p', { className: 'meta', text: `${task.repo_name} · ${task.status}` }),
    task.reasons?.length ? h('ul', { className: 'reasons' }, task.reasons.map((reason) => h('li', { text: reason }))) : null), h('button', { type: 'button', text: 'Close', onclick: closeDetail }));
  const stepSection = h('section', {}, h('h3', { text: 'Steps' }), steps.map(renderStep));
  const history = h('section', {}, h('h3', { text: 'Attempt history' }), steps.map((step) => h('div', {}, h('strong', { text: step.title }),
    (step.intent?.attempts || []).map((attempt) => h('p', { text: `Attempt ${attempt.number}: ${attempt.label}` })) )));
  const artifactSection = h('section', {}, h('h3', { text: 'Artifacts' }), artifacts.map(renderArtifact));
  const decision = renderDecision(data, targetData);
  const commentSection = renderComments(task.task_id, comments);
  panel.replaceChildren(header, banner ? h('p', { className: 'alert', role: 'alert', text: banner }) : nullNode(), stepSection, history, artifactSection, decision, commentSection);
}
function nullNode() { return document.createTextNode(''); }
function renderStep(step) {
  const attempts = step.intent?.attempts || [];
  const latest = attempts[attempts.length - 1];
  const children = [h('h4', { text: `${step.position}. ${step.title}` }), h('p', { className: 'meta', text: step.role }),
    h('ul', {}, (step.acceptance || []).map((item) => h('li', { text: `${item.check ? '✓ ' : ''}${item.text}` })))];
  if (latest) {
    children.push(h('p', { text: `${latest.state}: ${latest.label}` }));
    const event = latest.events?.[latest.events.length - 1];
    if (latest.state === 'failed' && event?.evidence) {
      const evidence = event.evidence;
      children.push(h('p', { text: [evidence.code, evidence.reason].filter(Boolean).join(': ') }));
    }
    if (latest.primary_action === 'reconcile') {
      const check = h('input', { type: 'checkbox' });
      const send = h('button', { type: 'button', text: 'Send anyway', disabled: true, onclick: () => resend(step.intent.intent_key, true, send) });
      check.addEventListener('change', () => { send.disabled = !check.checked; });
      children.push(h('p', { text: 'Check the target before sending again' }), h('label', { className: 'checkbox' }, check, 'I understand it may be sent twice'), send);
    }
    if (latest.stalled) children.push(renderStalled(latest));
    const choice = modelChoiceText(latest);
    if (choice) children.push(h('p', { className: 'note', text: choice }));
    if (latest.session) children.push(renderSession(latest));
    if (latest.worktree) children.push(renderWorktree(latest));
    if (latest.can_resend) children.push(h('button', { type: 'button', text: 'Send again', onclick: (event) => resend(step.intent.intent_key, false, event.currentTarget) }));
  }
  return h('div', { className: 'step' }, children);
}
function renderStalled(attempt) {
  const minutes = Math.max(1, Math.round(Number(attempt.stalled.idle_seconds || 0) / 60));
  const button = h('button', { type: 'button', text: 'Stop waiting and cancel this attempt', onclick: () => abandonAttempt(attempt.attempt_id, button) });
  if (attempt.stalled.cause === 'quota') {
    return h('div', { className: 'alert', role: 'alert' },
      h('p', { text: `The agent hit a usage limit and has been idle for ${minutes} min.` }),
      attempt.stalled.excerpt ? h('p', { className: 'note', text: attempt.stalled.excerpt }) : null,
      h('p', { className: 'note', text: 'That model is paused. Cancel and send again: if the profile lists a fallback model, the next send uses it. Otherwise lift the pause under Target, or run: agent unblock --name <profile>' }),
      h('div', { className: 'actions' }, button));
  }
  if (attempt.stalled.cause === 'auth') {
    return h('div', { className: 'alert', role: 'alert' },
      h('p', { text: `The agent needs to sign in again and has been idle for ${minutes} min.` }),
      attempt.stalled.excerpt ? h('p', { className: 'note', text: attempt.stalled.excerpt }) : null,
      h('p', { className: 'note', text: 'This agent profile is paused. After you sign in, lift the pause under Target, or run: agent unblock --name <profile>' }),
      h('div', { className: 'actions' }, button));
  }
  return h('div', { className: 'alert', role: 'alert' },
    h('p', { text: `The agent looks stopped: the host has seen it idle for ${minutes} min and this step is not finished.` }),
    h('p', { className: 'note', text: 'It may have hit an error or a usage limit. Cancelling lets you send the step again.' }),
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
  if (session.keep_open_requested) return h('p', { className: 'note', text: 'This agent session will stay open.' });
  // Only a read-only role's session is ever closed by the board. A writing role's stays open for you.
  if (session.closes_after_result === false) return h('p', { className: 'note', text: 'This agent session stays open so you can continue it.' });
  if (session.can_keep_open === false) return null; // for example a cancelled attempt: its worker is stopped
  const button = h('button', { type: 'button', text: 'Keep session open', onclick: () => keepOpen(attempt.attempt_id, button) });
  // An older server does not say whether the policy applies, so the page then claims nothing about it.
  return h('div', { className: 'actions' }, button, session.closes_after_result === true
    ? h('span', { className: 'note', text: 'This read-only session will be closed once its result is saved.' }) : null);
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
  const leftOut = Array.isArray(worktree.left_out) ? worktree.left_out : [];
  if (leftOut.length && worktree.state !== 'removed') {
    const shown = leftOut.slice(0, 5).map(String).join(', ');
    lines.push(`Not copied because they look like secrets: ${shown}${leftOut.length > 5 ? ` and ${leftOut.length - 5} more` : ''}`);
  }
  const block = h('div', { className: 'worktree' }, lines.map((line) => h('p', { className: 'note', text: line })));
  if (worktree.can_remove === true) {
    const button = h('button', { type: 'button', text: 'Remove working copy', onclick: () => removeWorktree(attempt.attempt_id, button) });
    block.append(h('div', { className: 'actions' }, button));
  }
  return block;
}
async function removeWorktree(attemptId, button) {
  button.disabled = true;
  try {
    await api(`/api/attempts/${encodeURIComponent(attemptId)}/worktree/remove`, { method: 'POST', body: JSON.stringify({}) });
    await loadDetail(currentId); live('Working copy removed');
  } catch (error) {
    // The working copy changed or can no longer be removed: show the server's reason with the real state.
    if (error.code === 'worktree_changed' || error.code === 'worktree_not_removable') await loadDetail(currentId, error.message);
    else button.disabled = false;
  }
}
async function resend(intent, confirmUnknown, button) {
  const payload = { confirm_unknown: confirmUnknown };
  const key = `resend:${intent}:${confirmUnknown}`;
  button.disabled = true;
  try {
    await api(`/api/intents/${encodeURIComponent(intent)}/resend`, { method: 'POST', body: JSON.stringify({ ...payload, event_id: actionId(key, payload) }) });
    pending.delete(key); live('Sent'); await loadDetail(currentId); refreshBoard();
  } catch { button.disabled = false; }
}
function renderArtifact(artifact) {
  const base = `/api/artifacts/${encodeURIComponent(artifact.artifact_id)}/versions/${encodeURIComponent(artifact.latest_version)}`;
  const result = h('div', { className: 'artifact' }, h('h4', { text: artifact.name }), h('p', { className: 'meta', text: `${artifact.kind} · v${artifact.latest_version}` }));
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
  if (artifact.actions.includes('download')) actions.append(h('button', { type: 'button', text: 'Download', onclick: async () => {
    try {
      const blob = await api(`${base}/content`, { download: true });
      const url = URL.createObjectURL(blob);
      const link = h('a', { href: url, download: artifact.name });
      document.body.append(link); link.click(); link.remove(); setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch { /* The request reports its own error. */ }
  } }));
  if (artifact.actions.includes('view_cells')) actions.append(h('button', { type: 'button', text: 'View cells', onclick: () => live('Cell viewing is not available in this interface.') }));
  result.append(actions, preview);
  return result;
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
  ['head', 'Own worktree from HEAD (committed code only)'],
  ['working_tree', 'Own worktree from the working tree (includes uncommitted edits)'],
  ['none', 'Shared checkout (the agent edits your files directly)'],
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
function modelChoiceText(attempt) { return attempt.model_choice ? `Model: ${attempt.model_choice.reason}` : null; }
function defaultIsolation(role) { return role === 'implementer' ? 'head' : 'none'; }
function dispatchTarget(selected, isolation, tier) {
  if (selected.kind === 'profile') {
    const target = { adapter: selected.adapter, session_ref: selected.session_ref, isolation };
    if (selected.tiers && tier) target.tier = tier;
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
function renderPaused(items) {
  const paused = pausedTargets(items);
  if (!paused.length) return null;
  return h('div', { className: 'worktree' }, paused.map((item) => {
    const button = h('button', { type: 'button', text: `Lift pause on ${item.name}`, onclick: () => unblockProfile(item.name, button) });
    return h('div', { className: 'actions' }, h('span', { className: 'note', text: `${item.name}: ${item.note || 'paused'}` }), button);
  }));
}
function renderDecision(data, targetData) {
  const id = data.task.task_id;
  const draftKey = `agent-handoff-draft:${id}`;
  const textarea = h('textarea', { id: 'decision-text', value: drafts.get(id) ?? read('sessionStorage', draftKey) });
  const step = h('select', { id: 'decision-step' }, h('option', { value: '', text: 'Choose a step' }), data.steps.map((item) => h('option', { value: item.step_id, text: `${item.position}. ${item.title}` })));
  const target = h('select', { id: 'decision-target' }, h('option', { value: '', text: 'Choose a target' }), targets.map((item, index) => h('option', { value: String(index), text: targetOptionText(item), disabled: targetUnavailable(item) })));
  const isolation = h('select', { id: 'decision-isolation' }, ISOLATION_MODES.map(([value, text]) => h('option', { value, text })));
  const isolationRow = h('div', { hidden: true }, h('label', { htmlFor: 'decision-isolation', text: 'Worktree' }), isolation);
  const tier = h('select', { id: 'decision-tier' }, TIER_CHOICES.map(([value, text]) => h('option', { value, text })));
  const tierRow = h('div', { hidden: true }, h('label', { htmlFor: 'decision-tier', text: 'Model' }), tier);
  const quotaBox = h('div', {});
  const syncIsolation = () => {
    const chosen = targets[Number(target.value)];
    isolationRow.hidden = chosen?.kind !== 'profile';
    tierRow.hidden = !(chosen?.kind === 'profile' && chosen.tiers);
    quotaBox.replaceChildren(...quotaLines(chosen || {}).map((line) => h('p', { className: 'note', text: line })));
  };
  const save = h('button', { type: 'button', text: 'Save only' });
  const send = h('button', { type: 'button', className: 'primary', text: 'Save and send', disabled: true });
  const update = () => { send.disabled = !textarea.value.trim() || !step.value || target.value === '' || !targetData.available; save.disabled = !textarea.value.trim(); };
  textarea.addEventListener('input', () => { drafts.set(id, textarea.value); write('sessionStorage', draftKey, textarea.value); update(); });
  const saved = selections.get(id) || {};
  if (saved.step) step.value = saved.step;
  const savedTarget = targets.findIndex((item) => item.session_ref === saved.target);
  if (savedTarget >= 0) target.value = String(savedTarget);
  const defaultFor = () => defaultIsolation(data.steps.find((item) => item.step_id === step.value)?.role);
  isolation.value = defaultFor();
  step.addEventListener('change', () => { selections.set(id, { ...selections.get(id), step: step.value }); isolation.value = defaultFor(); update(); });
  target.addEventListener('change', () => { selections.set(id, { ...selections.get(id), target: targets[Number(target.value)]?.session_ref }); syncIsolation(); update(); });
  syncIsolation();
  update();
  save.addEventListener('click', () => submitDecision(false, data, textarea, step, target, isolation, tier, save, send));
  send.addEventListener('click', () => submitDecision(true, data, textarea, step, target, isolation, tier, save, send));
  return h('section', {}, h('h3', { text: 'Decision' }), h('p', { className: 'note', text: 'Comments and Save only never start an agent. Only Save and send does.' }),
    h('label', { htmlFor: 'decision-text', text: 'Decision text' }), textarea, h('label', { htmlFor: 'decision-step', text: 'Step' }), step,
    h('label', { htmlFor: 'decision-target', text: 'Target' }), target, renderPaused(targets), isolationRow, tierRow, quotaBox, !targetData.available ? h('p', { className: 'note', text: targetData.note }) : null,
    h('div', { className: 'actions' }, save, send));
}
async function submitDecision(dispatch, data, textarea, step, target, isolation, tier, save, send) {
  const payload = { text: textarea.value, expected_revision: data.task.revision, viewed_artifacts: data.artifacts.map((item) => ({ artifact_id: item.artifact_id, version: item.latest_version })) };
  if (dispatch) { const selected = targets[Number(target.value)]; payload.step_id = step.value; payload.target = dispatchTarget(selected, isolation.value, tier.value); }
  const key = `decision:${data.task.task_id}:${dispatch}`;
  save.disabled = send.disabled = true;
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
    } else { save.disabled = false; send.disabled = !textarea.value.trim() || !step.value || target.value === ''; }
  }
}
function renderComments(id, comments) {
  const textarea = h('textarea', { id: 'comment-text' });
  const button = h('button', { type: 'button', text: 'Add comment', onclick: async () => {
    if (!textarea.value.trim()) return;
    const payload = { body: textarea.value }, key = `comment:${id}`;
    button.disabled = true;
    try {
      await api(`/api/tasks/${encodeURIComponent(id)}/comments`, { method: 'POST', body: JSON.stringify({ ...payload, event_id: actionId(key, payload) }) });
      pending.delete(key); live('Comment saved'); await loadDetail(id); refreshBoard();
    } catch { button.disabled = false; }
  } });
  return h('section', {}, h('h3', { text: 'Comments' }), h('p', { className: 'note', text: 'Comments are only saved. They never start an agent.' }),
    comments.map((comment) => h('div', { className: 'comment' }, h('strong', { text: comment.author }), ' ', comment.author_kind === 'agent' ? h('span', { className: 'badge', text: 'agent' }) : null,
      h('p', { className: 'meta', text: comment.created_at }), h('p', { text: comment.body }))), h('label', { htmlFor: 'comment-text', text: 'Comment' }), textarea, button);
}
document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') refreshBoard(); });
refreshBoard();
setInterval(() => { if (!signedOut && document.visibilityState === 'visible') refreshBoard(); }, 5000);
