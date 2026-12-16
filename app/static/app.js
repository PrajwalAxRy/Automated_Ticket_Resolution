/* Operator UI.
 *
 * Talks to FastAPI directly. SSE is NOT proxied -- a dev-server proxy buffers
 * the stream and it looks frozen on stage.
 *
 * State lives in the URL (`?run=<id>`), so a refresh mid-run reconnects and the
 * server replays the full history out of SQLite. That is the whole reliability
 * story and it costs one line here.
 */

const API = location.origin;
const $ = (s) => document.querySelector(s);
const el = (tag, cls, text) => {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
};

let currentRun = null;
let es = null;
let eventCount = 0;
const seen = new Set();

const PHASES = [
  ['ticket_fetch', 'Ticket'], ['intake', 'Intake'], ['fingerprint', 'Fingerprint'],
  ['reproduce', 'Reproduce'], ['analyze', 'Analyze'], ['fix', 'Fix'],
  ['verify', 'Verify'], ['publish', 'Publish'],
];
const phaseStatus = {};

/* ---------- navigation ---------- */

function show(view) {
  document.querySelectorAll('[data-view]').forEach((v) =>
    v.setAttribute('data-active', String(v.dataset.view === view)));
  window.scrollTo(0, 0);
}
document.querySelectorAll('[data-nav]').forEach((b) =>
  b.onclick = () => { if (b.dataset.nav === 'queue') loadRuns(); show(b.dataset.nav); });
$('#btn-back-run').onclick = () => show('run');

/* ---------- readiness ---------- */

async function loadReady() {
  const box = $('#ready');
  box.innerHTML = '';
  let d;
  try { d = await (await fetch(`${API}/api/preflight`)).json(); }
  catch { box.append(item(false, 'server unreachable')); return; }

  const items = [
    [d.ok === true, `disk ${d.free_gib ?? '?'} GiB free`],
    [d.repo_clean === true, 'repo clean'],
    [d.audit_script === true, 'oracle present'],
    [!!d.repo_head, `head ${(d.repo_head || '').slice(0, 7)}`],
    [true, `branch ${d.publish_branch || 'auto-fix'}`],
    // Red here is expected today: the account has no write access upstream, so a
    // run publishes locally and says so rather than pretending a PR exists.
    [d.can_push === true, d.can_push ? 'push + PR enabled' : 'no upstream write access'],
  ];
  items.forEach(([ok, label]) => box.append(item(ok, label)));
  if (d.error) box.append(item(false, d.error));

  function item(ok, label) {
    const w = el('span', 'ready-item');
    const led = el('span', 'led');
    led.setAttribute('data-ok', String(!!ok));
    w.append(led, el('span', 'bx-meta', label));
    return w;
  }
}

/* ---------- queue ---------- */

function verdictChip(v) {
  if (!v) return el('span', 'bx-chip', '—');
  const cls = v === 'FIXABLE' ? 'bx-chip chip-fixable' : 'bx-chip chip-blocked';
  return el('span', cls, v.replace(/_/g, ' '));
}

async function loadRuns() {
  const runs = await (await fetch(`${API}/api/runs`)).json();
  const box = $('#rows');
  box.innerHTML = '';
  $('#rows-empty').classList.toggle('hide', runs.length > 0);

  for (const r of runs) {
    const row = el('div', 'row');
    // A declined ticket is a non-event: it goes grey, not red.
    row.setAttribute('data-discarded', String(r.state === 'BLOCKED'));

    row.append(el('span', 'bx-meta', r.ticket_key || r.run_id));

    const sum = el('div', 'row-summary',
      (r.ticket_text || '').split('\n')[0].slice(0, 110) || '(no text)');
    row.append(sum);

    const sev = el('div');
    if (r.sev_total != null) {
      sev.append(el('span', 'sev', String(r.sev_total)), el('span', 'sev-max', '/10'));
    } else sev.append(el('span', 'sev-max', '—'));
    row.append(sev);

    row.append(verdictChip(r.verdict || r.state));

    const acts = el('div', 'row-actions');
    const open = el('button', 'bx-btn bx-btn-ghost', 'Open');
    open.onclick = () => openRun(r.run_id);
    acts.append(open);
    if (r.state === 'ANALYZED' && r.verdict === 'FIXABLE') {
      // Ghost, not primary. A list of ten rows would otherwise put ten solid
      // accent buttons on screen, and an accent that appears ten times stops
      // meaning "the action" and becomes decoration. The one primary lives on
      // the run screen, where there is exactly one thing to do next.
      const fix = el('button', 'bx-btn bx-btn-ghost', 'Fix');
      fix.onclick = () => { openRun(r.run_id); startFix(r.run_id); };
      acts.append(fix);
    }
    // The insurance policy: replay a stored run through the same code path the
    // live product uses, at 3x, honestly labelled.
    if (['DONE', 'ANALYZED', 'BLOCKED'].includes(r.state)) {
      const rep = el('button', 'bx-btn bx-btn-ghost', 'Replay');
      rep.onclick = async () => {
        const d = await (await fetch(`${API}/api/runs/${r.run_id}/replay?speed=3`,
                                     { method: 'POST' })).json();
        if (d.run_id) openRun(d.run_id);
      };
      acts.append(rep);
    }
    row.append(acts);
    box.append(row);
  }
}

/* ---------- run ---------- */

function renderRail() {
  const rail = $('#rail');
  rail.innerHTML = '';
  PHASES.forEach(([key, label], i) => {
    const st = phaseStatus[key];
    if (!st && ['fix', 'verify', 'publish', 'ticket_fetch'].includes(key)) return;
    const item = el('div', 'rail-item');
    item.setAttribute('data-status', st || 'pending');
    item.append(el('span', 'rail-num', String(i).padStart(2, '0')), el('span', null, label));
    if (st === 'running') item.append(el('span', 'bx-dot'));  // LIVE
    rail.append(item);
  });
}

function traceRow(ev) {
  const d = ev.data || {};
  let text = '';
  let mono = false;

  switch (ev.type) {
    case 'agent.text': case 'agent.thinking': text = d.text || ''; break;
    case 'tool.use': text = d.tool + '  ' + (d.input?.command || d.input?.file_path || ''); mono = true; break;
    case 'tool.result': text = (d.text || '').slice(0, 600); mono = true; break;
    case 'tool.denied': text = `[${d.rule_id}] ${d.command || ''}`; mono = true; break;
    case 'proc.line': text = d.line || ''; mono = true; break;
    case 'fingerprint':
      text = `${d.gpu_arch} (${d.board}) · ROCm ${d.rocm_version} · Python ${d.python_version}`; mono = true; break;
    case 'divergence':
      text = `${d.field}: ticket claims ${d.claimed} — this machine is ${d.observed}`; break;
    case 'verdict': text = d.reason ? `${d.verdict} — ${d.reason}` : d.verdict; break;
    case 'oracle': text = `${d.when}: exit ${d.exit}, ${d.offenders} offender(s)`; mono = true; break;
    case 'verified': text = `deterministic_pass=${d.deterministic_pass}, ${d.offenders_before} → ${d.offenders_after}`; mono = true; break;
    case 'published': text = `${d.branch} @ ${d.sha}`; mono = true; break;
    case 'commit': text = `${d.sha} ${d.subject}`; mono = true; break;
    case 'worktree.created': text = `${d.branch} @ ${d.head} · ${d.free_gib} GiB free`; mono = true; break;
    case 'artifact': text = `${d.kind}  ${d.name}  ${d.size} bytes`; mono = true; break;
    case 'cost': text = `$${(d.cost_usd ?? 0).toFixed(4)} · ${d.turns} turns`; mono = true; break;
    case 'attempts': text = `oracle invoked ${d.oracle_invocations}×`; mono = true; break;
    case 'tree.snapshot': text = `${d.count} file(s) changed`; mono = true; break;
    case 'run.state': text = d.state; mono = true; break;
    case 'run.done': text = `${d.state}${d.verdict ? ' — ' + d.verdict : ''}`; mono = true; break;
    case 'run.error': text = d.error || d.reason || d.state; mono = true; break;
    case 'approval.required': text = `awaiting approval — ${(d.actions || []).join(', ')}`; break;
    case 'jira.comment': text = `${d.ticket}: ${d.posted ? 'posted' : 'not posted'}`; mono = true; break;
    case 'pr': text = d.url || d.output || ''; mono = true; break;
    // The rail and the state chip already carry these; repeating them in the
    // trace is noise, and a raw JSON dump reads as a bug even when it isn't.
    case 'phase.start': case 'phase.end': case 'run.created': case 'report': return null;
    case 'agent.delta': return null;
    default: text = JSON.stringify(d).slice(0, 400); mono = true;
  }
  if (!text) return null;

  const row = el('div', 'ev');
  row.setAttribute('data-kind', ev.type);
  row.append(el('div', 'ev-kind', ev.type.replace(/^(agent|tool|run)\./, '')));
  row.append(el('div', 'ev-text' + (mono ? ' mono' : ''), text));
  return row;
}

const divergences = [];
let lastVerdict = null;

function renderPanels() {
  const box = $('#panels');
  box.innerHTML = '';

  if (divergences.length) {
    const card = el('div', 'bx-card');
    const bar = el('div', 'bx-card-bar');
    bar.append(el('span', 'bx-meta', 'Divergence'),
               el('span', 'bx-meta', `${divergences.length} contradiction(s)`));
    card.append(bar);
    const body = el('div', 'bx-card-body');
    body.append(el('p', 'bx-sm',
      'A join between the claims extracted from the ticket before any evidence existed, '
      + 'and the environment measured on this machine. No model was asked to notice the '
      + 'discrepancy, so it cannot be hallucinated.'));

    // THE SIGNATURE — the assay. Claim struck and desaturated on the left, the
    // measured value inked in the accent on the right, an operator between them.
    const assay = el('div', 'assay');
    const head = el('div', 'assay-labels');
    head.append(el('span', 'bx-meta', 'Field'), el('span', 'bx-meta', 'Claimed'),
                el('span', null, ''), el('span', 'bx-meta', 'Observed'));
    body.append(head);

    divergences.forEach((d) => {
      const row = el('div', 'assay-row');
      row.append(el('div', 'assay-field', d.field));
      row.append(el('div', 'assay-claim', String(d.claimed)));
      row.append(el('div', 'assay-op', '≠'));
      row.append(el('div', 'assay-obs', String(d.observed)));
      if (d.quote) row.append(el('div', 'assay-quote', `“${d.quote}”`));
      assay.append(row);
    });
    body.append(assay);
    card.append(body);
    box.append(card);
  }

  if (lastVerdict) {
    const d = lastVerdict;
    const card = el('div', 'bx-card');
    const bar = el('div', 'bx-card-bar');
    bar.append(el('span', 'bx-meta', 'Verdict'), verdictChip(d.verdict));
    card.append(bar);
    const body = el('div', 'bx-card-body', '');
    body.append(el('p', 'bx-sm', d.reason || ''));
    if (d.root_cause) {
      body.append(el('div', 'bx-meta', 'Root cause'), el('p', 'bx-sm', d.root_cause));
    }
    if (d.severity) {
      const s = d.severity;
      const stats = el('div', 'stats');
      [['total', `${s.total}/10`], ['reproducibility', s.reproducibility],
       ['blast radius', s.blast_radius], ['ai fixable', s.ai_fixable ? 'yes' : 'no']]
        .forEach(([k, v]) => {
          const st = el('div', 'stat');
          st.append(el('div', 'stat-v', String(v)), el('div', 'stat-k', k));
          stats.append(st);
        });
      body.append(stats);
    }
    card.append(body);
    box.append(card);
  }
}

function setState(s) {
  $('#run-state').textContent = s;
  const live = ['RUNNING', 'PUBLISHING'].includes(s);
  $('#live-wrap').classList.toggle('hide', !live);
  $('#btn-cancel').classList.toggle('hide', !live);
  $('#btn-fix').classList.toggle('hide', s !== 'ANALYZED');
}

async function openRun(runId) {
  currentRun = runId;
  history.replaceState({}, '', `?run=${runId}`);
  eventCount = 0; seen.clear(); divergences.length = 0; lastVerdict = null;
  Object.keys(phaseStatus).forEach((k) => delete phaseStatus[k]);
  $('#trace').innerHTML = ''; $('#panels').innerHTML = '';
  $('#run-id-label').textContent = runId;
  show('run');

  const info = await (await fetch(`${API}/api/runs/${runId}`)).json();
  $('#run-title').textContent =
    (info.run.ticket_text || '').split('\n')[0].slice(0, 90) || info.run.ticket_key || runId;
  $('#run-sub').textContent =
    `${info.run.intake_kind} · ${info.run.model_dir || 'model dir tbd'} · ${info.run.make_target || 'target tbd'}`;
  // A replay is honestly labelled, and labelled in grey: it is a recording, not
  // a live result, and it must never borrow the accent.
  $('#replay-chip').classList.toggle('hide', info.run.mode !== 'replay');
  setState(info.run.state);
  renderTotals(info.totals);
  renderRail();

  connect(runId);
}

function renderTotals(t) {
  const box = $('#totals');
  box.innerHTML = '';
  if (!t) return;
  const fmt = [
    [t.cost_usd != null ? `$${t.cost_usd.toFixed(2)}` : '—', 'cost'],
    [t.elapsed_s != null ? `${Math.round(t.elapsed_s)}s` : '—', 'elapsed'],
    [t.turns ?? '—', 'agent turns'],
    [t.events ?? '—', 'events'],
  ];
  fmt.forEach(([v, k]) => {
    const s = el('div', 'stat');
    s.append(el('div', 'stat-v', String(v)), el('div', 'stat-k', k));
    box.append(s);
  });
}

function connect(runId) {
  if (es) es.close();
  // A fresh EventSource sends no Last-Event-ID, so the server replays the full
  // history from SQLite and then continues live. Refresh-survival, for free.
  es = new EventSource(`${API}/api/runs/${runId}/events`);
  const kinds = ['run.created', 'run.state', 'run.done', 'run.error', 'phase.start', 'phase.end',
    'agent.text', 'agent.thinking', 'tool.use', 'tool.result', 'tool.denied', 'proc.line',
    'fingerprint', 'divergence', 'verdict', 'artifact', 'cost', 'oracle', 'verified',
    'published', 'commit', 'report', 'approval.required', 'worktree.created', 'attempts',
    'tree.snapshot', 'jira.comment', 'json.repaired'];
  kinds.forEach((k) => es.addEventListener(k, (e) => handle(JSON.parse(e.data))));
  es.onerror = () => { /* the browser reconnects on its own */ };
}

function handle(ev) {
  if (ev.seq != null) { if (seen.has(ev.seq)) return; seen.add(ev.seq); }
  const d = ev.data || {};

  if (ev.type === 'phase.start') { phaseStatus[ev.phase] = 'running'; renderRail(); }
  if (ev.type === 'phase.end') { phaseStatus[ev.phase] = d.status === 'ok' ? 'ok' : 'failed'; renderRail(); }
  if (ev.type === 'run.state') setState(d.state);
  if (ev.type === 'divergence') { divergences.push(d); renderPanels(); }
  if (ev.type === 'verdict') { lastVerdict = d; renderPanels(); }
  if (ev.type === 'run.done' || ev.type === 'run.error') {
    setState(d.state || 'DONE');
    if (es) es.close();
    loadReport();
    refreshTotals();
  }
  if (ev.type === 'approval.required') { loadReport(); show('report'); }

  const row = traceRow(ev);
  if (row) {
    const body = $('#trace');
    const atBottom = body.scrollHeight - body.scrollTop - body.clientHeight < 60;
    body.append(row);
    eventCount++;
    $('#trace-count').textContent = `${eventCount} events`;
    if (atBottom) body.scrollTop = body.scrollHeight;
  }
}

async function refreshTotals() {
  if (!currentRun) return;
  try {
    const info = await (await fetch(`${API}/api/runs/${currentRun}`)).json();
    renderTotals(info.totals);
  } catch { /* readout is best-effort */ }
}

/* ---------- report ---------- */

function miniMarkdown(md) {
  // Deliberately small: headings, bold, code, quotes, tables, lists. The report
  // is generated by our own template, so the input shape is known.
  // `>` must be escaped too. Without it the blockquote test below (`^&gt; `)
  // never matched and every quoted line rendered with a literal ">" in front.
  const esc = (s) => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  const lines = esc(md).split('\n');
  let out = '', inTable = false;
  // Consecutive quote lines become ONE blockquote; emitting a box per line
  // turned a three-line callout into three stacked boxes.
  let quote = [];
  const flushQuote = () => {
    if (quote.length) { out += `<blockquote>${quote.join(' ')}</blockquote>`; quote = []; }
  };
  for (const raw of lines) {
    const l = raw.trimEnd();
    if (/^\|/.test(l)) {
      if (/^\|[\s|:-]+\|$/.test(l)) continue;
      const cells = l.split('|').slice(1, -1);
      if (!inTable) { out += '<table><tr>' + cells.map((c) => `<th>${inline(c)}</th>`).join('') + '</tr>'; inTable = true; }
      else out += '<tr>' + cells.map((c) => `<td>${inline(c)}</td>`).join('') + '</tr>';
      continue;
    }
    if (inTable) { out += '</table>'; inTable = false; }
    // Quote lines may be indented (the report indents continuation lines), so
    // detect on the trimmed line, not the raw one.
    const t = l.trimStart();
    if (/^&gt; /.test(t)) { quote.push(inline(t.slice(5))); continue; }
    flushQuote();
    if (/^# /.test(t)) out += `<h1>${inline(t.slice(2))}</h1>`;
    else if (/^## /.test(t)) out += `<h2>${inline(t.slice(3))}</h2>`;
    else if (/^- /.test(t)) out += `<p>• ${inline(t.slice(2))}</p>`;
    else if (t) out += `<p>${inline(l)}</p>`;
  }
  flushQuote();
  if (inTable) out += '</table>';
  return out;

  function inline(s) {
    // Code spans are lifted out first and restored last. Otherwise the italic
    // rule below chews through snake_case: `audit_makefile_venv_deps.sh` came
    // out as "auditmakefilevenv_deps.sh" in italics, which reads as corruption.
    // The sentinel is NUL rather than something printable, because a placeholder
    // like " 0 " would collide with any sentence containing a bare number.
    const codes = [];
    s = s.replace(/`([^`]+)`/g, (_m, c) => "\u0000" + (codes.push(c) - 1) + "\u0000");
    s = s.replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>');
    // Italics only where an underscore sits on a word boundary.
    s = s.replace(/(^|\s)_([^_]+)_(?=\s|$|[.,;:)])/g, '$1<em>$2</em>');
    return s.replace(/\u0000(\d+)\u0000/g, (_m, i) => `<code>${codes[i]}</code>`);
  }

}

async function loadReport() {
  if (!currentRun) return;
  try {
    const r = await (await fetch(`${API}/api/runs/${currentRun}/report`)).json();
    $('#report-md').innerHTML = miniMarkdown(r.markdown || '');
    $('#jira-draft').value = r.jira_comment || '';
    $('#report-run-label').textContent = currentRun;
  } catch { /* report is best-effort */ }
}

/* ---------- actions ---------- */

$('#btn-analyze').onclick = async () => {
  const raw = $('#ticket-text').value.trim();
  if (!raw) return;
  const isUrl = /^https?:\/\//i.test(raw);
  const btn = $('#btn-analyze');
  btn.disabled = true;
  try {
    const r = await (await fetch(`${API}/api/runs`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        kind: isUrl ? 'jira' : 'text',
        url: isUrl ? raw : '',
        text: isUrl ? '' : raw,
        model_dir: $('#model-dir').value,
        make_target: $('#make-target').value,
      }),
    })).json();
    if (r.run_id) openRun(r.run_id);
  } finally { btn.disabled = false; }
};

async function startFix(runId) {
  const res = await fetch(`${API}/api/runs/${runId}/fix`, { method: 'POST' });
  if (!res.ok) { alert((await res.json()).detail || 'cannot start fix'); return; }
  connect(runId);
}
$('#btn-fix').onclick = () => startFix(currentRun);
$('#btn-report').onclick = () => { loadReport(); show('report'); };

$('#btn-cancel').onclick = () => currentRun &&
  fetch(`${API}/api/runs/${currentRun}/cancel`, { method: 'POST' });

$('#btn-approve').onclick = async () => {
  if (!currentRun) return;
  const btn = $('#btn-approve');
  btn.disabled = true;
  await fetch(`${API}/api/runs/${currentRun}/approve`, { method: 'POST' });
  show('run');
};

$('#btn-reset').onclick = async () => {
  const res = await fetch(`${API}/api/reset-repo`, { method: 'POST' });
  const d = await res.json();
  alert(res.ok ? `Removed ${(d.removed || []).length} worktree(s).` : (d.detail || 'busy'));
  loadReady();
};

$('#btn-sample').onclick = () => {
  $('#ticket-text').value =
    "Running `make benchmark-cpu-fp32` in models/example-model fails immediately on our "
    + "gfx1151 (GPK) box with ROCm 7.2. It should produce a benchmark result in runs/. "
    + "The GPU equivalent works fine. Build failures are seen right after checkout.";
  $('#model-dir').value = 'models/example-model';
  $('#make-target').value = 'benchmark-cpu-fp32';
};

/* ---------- boot ---------- */

loadReady();
setInterval(loadReady, 20000);
const initial = new URLSearchParams(location.search).get('run');
if (initial) openRun(initial); else loadRuns();
