// Watchdog & Next Steps Sidecar Panel Logic

const SKIP_TAGS = ['[auto-review]', '[watchdog]', '[skip-watchdog]'];

function stripEmojis(str) {
  return stripEmojiChars(str).replace(/\s+/g, ' ').trim();
}

function stripEmojiChars(str) {
  if (!str) return '';
  return String(str).replace(/[\u{1F300}-\u{1F9FF}\u{2600}-\u{26FF}\u{2700}-\u{27BF}\u{1F600}-\u{1F64F}\u{1F680}-\u{1F6FF}\u{1F1E0}-\u{1F1FF}\u{25A0}-\u{25FF}\u{2B50}-\u{2B55}\u{2300}-\u{23FF}]/gu, '');
}

function timeAgo(iso, now = Date.now()) {
  const then = Date.parse(iso);
  if (Number.isNaN(then)) return '';
  const minutes = Math.max(0, Math.round((now - then) / 60000));
  if (minutes < 1) return 'just now';
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  return `${Math.round(hours / 24)}d ago`;
}

function normalizeWsUri(u) {
  let s = String(u || '').trim();
  if (!s) return '';
  if (s.startsWith('file://')) {
    s = s.replace(/^file:\/\/(localhost)?/i, '');
  }
  try {
    s = decodeURIComponent(s);
  } catch {}
  if (/^\/[a-zA-Z]:([\\/]|$)/.test(s)) {
    s = s.slice(1);
  }
  s = s.replace(/[\\/]+$/, '').replace(/\\/g, '/');
  if (/^[a-z]:(\/|$)/.test(s)) {
    s = s[0].toUpperCase() + s.slice(1);
  }
  return s;
}

function pathsOverlap(a, b) {
  const na = normalizeWsUri(a);
  const nb = normalizeWsUri(b);
  if (!na || !nb) return false;
  return na === nb || na.startsWith(`${nb}/`) || nb.startsWith(`${na}/`);
}

function selectActiveRepo(data, { selectedRepoPath = '', explicit = false, workspaceUris = [] } = {}) {
  const repos = data?.activeRepos || [];
  if (repos.length === 0) return null;
  if (explicit && selectedRepoPath) {
    const normSelected = normalizeWsUri(selectedRepoPath);
    const found = repos.find((r) => r.repoPath === selectedRepoPath || normalizeWsUri(r.repoPath) === normSelected);
    if (found) return found;
  }
  if (workspaceUris.length > 0) {
    const normUris = workspaceUris.map(normalizeWsUri).filter(Boolean);
    const matched = repos.find((r) => normUris.some((u) => pathsOverlap(u, r.repoPath)));
    if (matched) return matched;
  }
  return repos[0];
}

function goalText(repo) {
  const goal = repo?.goal;
  if (goal && typeof goal === 'object' && goal.goal) return goal.goal;
  if (typeof goal === 'string' && goal) return goal;
  return repo ? `Develop and maintain ${repo.repoName}` : 'Open a Git repository to set project goals';
}

const sameRepo = (job, repo) => {
  const jp = normalizeWsUri(job?.repo_path || job?.repo || '');
  const rp = normalizeWsUri(repo?.repoPath || repo?.repo || '');
  return Boolean(jp && rp && jp === rp);
};

function jobView(job) {
  const status = (job.status || 'queued').toLowerCase();
  const verdict = (job.verdict || 'PENDING').toUpperCase();
  const isRunning = status === 'running';
  const isQueued = status === 'queued';
  const isInterrupted = status === 'interrupted' || status === 'failed';
  const isFixedOnBranch = verdict === 'FIXED_ON_BRANCH';
  const fixBranch = job.fix_branch || (isFixedOnBranch ? `fix/watchdog-${job.short_sha}` : null);
  const hasFixToApply = Boolean((job.fixes_committed || isFixedOnBranch) && fixBranch && !job.fixes_applied);
  const isApplied = Boolean(job.fixes_applied);
  const isPassed = verdict === 'PASS' && !isApplied && !hasFixToApply && !isRunning && !isQueued && !isInterrupted;
  const hasReport = Boolean(job.report_path && status === 'completed');

  let badge = null;
  if (!(isRunning || isQueued || isInterrupted) && !(isApplied || verdict === 'PASS')) {
    const hasFix = Boolean(job.fixes_committed || isFixedOnBranch);
    if (hasFix && (job.fix_branch || !isApplied)) badge = { kind: 'fix', label: 'Ready' };
    else if (verdict === 'NEEDS_ATTENTION') badge = { kind: 'warn', label: 'Issues' };
    else badge = { kind: 'plain', label: verdict };
  }

  return { status, verdict, isRunning, isQueued, isInterrupted, fixBranch, hasFixToApply, isApplied, isPassed, hasReport, badge };
}

function auditAction(data, repo, comment = '') {
  const latest = repo ? repo.youngestCommit || repo.head : null;
  if (!repo || !latest) {
    return { kind: 'none', disabled: true, tone: 'primary', icon: 'play', label: 'Audit Latest Commit', title: '', latest: null, shortSha: '', isAppliedFix: false, runningJob: null, matchingJob: null };
  }
  const jobs = data?.jobs || [];
  const activeSha = (latest.sha || '').toLowerCase();
  const shortSha = (latest.shortSha || latest.short_sha || activeSha.slice(0, 7)).toLowerCase();
  const subject = latest.subject || '';
  const matchesSha = (sha, short) => (activeSha && sha === activeSha) || (shortSha && short === shortSha);

  const matchingJob = jobs.find((j) => sameRepo(j, repo) && matchesSha((j.sha || '').toLowerCase(), (j.short_sha || '').toLowerCase()));
  const hasSkipTag = Boolean(latest.isAutoReview || SKIP_TAGS.some((tag) => subject.includes(tag)));
  const isAppliedFix = Boolean(jobs.some((j) => sameRepo(j, repo) && matchesSha((j.applied_commit_sha || '').toLowerCase(), (j.applied_short_sha || '').toLowerCase())));
  const isAuditSkipped = hasSkipTag && !isAppliedFix;
  const runningJob = jobs.find((j) => sameRepo(j, repo) && (j.status === 'running' || j.status === 'queued'));

  const base = { latest, shortSha, isAppliedFix, isAuditSkipped, runningJob: runningJob || null, matchingJob: matchingJob || null };
  if (runningJob) {
    const sha = runningJob.short_sha || shortSha;
    if (comment.trim()) {
      return { ...base, kind: 'send-comment', disabled: false, tone: 'accent', icon: 'play', label: 'Send Comment to Auditor', title: `Send your comment to the active audit for commit ${sha}.` };
    }
    return { ...base, kind: 'none', disabled: true, tone: 'primary', icon: 'dots', label: `Auditing ${sha}…`, title: `An audit is currently running for commit ${sha}. Type a comment above to send guidance.` };
  }
  if (matchingJob) {
    if (matchingJob.status === 'interrupted' || matchingJob.status === 'failed') {
      return { ...base, kind: 'continue-audit', disabled: false, tone: 'accent', icon: 'play', label: `Continue Audit (${shortSha})`, title: `The previous audit for ${shortSha} was interrupted. Click to continue audit.` };
    }
    return { ...base, kind: 'none', disabled: true, tone: 'primary', icon: 'check', label: `Commit ${shortSha} Audited`, title: `Commit ${shortSha} has already been audited. Make a new commit to audit again.` };
  }
  if (isAppliedFix) {
    return { ...base, kind: 'none', disabled: true, tone: 'primary', icon: 'check', label: `Commit ${shortSha} Verified (Fix Applied)`, title: `The latest commit is a verified fix applied to ${repo.branch || 'main'}. Make a new commit to audit again.` };
  }
  if (isAuditSkipped) {
    return {
      ...base,
      kind: 'audit',
      disabled: false,
      tone: 'warn',
      icon: 'play',
      label: `Run Review (${shortSha})`,
      title: `Commit has skip tags (${subject}). Click to run review manually.`,
    };
  }
  if (latest.isDocsOnly) {
    return { ...base, kind: 'audit', disabled: false, tone: 'warn', icon: 'warn', label: `Audit Commit ${shortSha} (Docs Only)`, title: `Warning: Commit ${shortSha} only updated documentation/README files. Click to audit anyway.` };
  }
  return { ...base, kind: 'audit', disabled: false, tone: 'primary', icon: 'play', label: `Audit Commit ${shortSha}`, title: `Audit commit ${shortSha}` };
}

function partitionJobs(data) {
  const all = data?.jobs || [];
  return { recent: all.filter((j) => !j.archived), archived: all.filter((j) => Boolean(j.archived)) };
}

function proposalView(p, repo) {
  const files = Array.isArray(p.affectedFiles) ? p.affectedFiles : (Array.isArray(p.affected_files) ? p.affected_files : []);
  const rawGoals = Array.isArray(p.goals) ? p.goals : (Array.isArray(p.objectives) ? p.objectives : []);
  const goals = rawGoals.map(stripEmojis);
  const badge = stripEmojis(p.badge || p.tag || p.category || 'Feature') || 'Feature';
  const difficulty = p.difficulty || p.archetype || 'Medium';
  const estimatedTime = p.estimatedTime || p.estimatedDuration || '';
  const title = stripEmojis(p.title || 'Next Step Plan');
  const subtitle = stripEmojis(p.subtitle || '');
  const summary = stripEmojis(p.summary || '');
  let description = subtitle || summary || '';
  if (subtitle && summary) {
    description = summary.toLowerCase().startsWith(subtitle.toLowerCase())
      ? summary
      : `${subtitle}${/[.!?]$/.test(subtitle) ? ' ' : '. '}${summary}`;
  }
  const id = p.id || 'plan-1';
  const execution = p.execution || (repo?.executions && repo.executions[id]) || null;
  const execStatus = (execution?.status || '').toLowerCase();
  const isExecRunning = execStatus === 'running' || execStatus === 'queued';
  const isExecCompleted = execStatus === 'completed';
  const isExecInterrupted = execStatus === 'interrupted';
  const action = isExecRunning
    ? { kind: 'cancel-execution', label: 'Stop' }
    : isExecInterrupted
      ? { kind: 'execute-plan', label: 'Continue Execution', tone: 'accent' }
      : isExecCompleted
        ? { kind: 'execute-plan', label: 'Execute Again', tone: 'secondary' }
        : { kind: 'execute-plan', label: 'Execute in Agent', tone: 'primary' };

  return {
    id, badge, difficulty, estimatedTime, title, description, goals, files,
    planPath: p.planPath || p.plan_absolute_path || '',
    planFile: p.planFile || p.plan_file || '',
    execSummary: execution?.summary || '',
    startedAt: execution?.startedAt || '',
    isExecRunning, isExecCompleted, isExecInterrupted, action,
  };
}

const sidecar = typeof window !== 'undefined' ? window.sidecar : null;
function getHostMode() {
  return 'antigravity';
}
const hostMode = getHostMode();
if (typeof window !== 'undefined') {
  window.hostMode = hostMode;
}

const $ = (id) => {
  const el = document.getElementById(id);
  if (el) return el;
  if (id === 'ns-goal-text') return document.getElementById('goal-text');
  if (id === 'goal-text') return document.getElementById('ns-goal-text');
  return null;
};

// Theme Synchronization & Adaptation for Antigravity Host Themes
function isColorLight(colorStr) {
  if (!colorStr) return false;
  colorStr = colorStr.trim().toLowerCase();
  if (colorStr.startsWith('#')) {
    let hex = colorStr.slice(1);
    if (hex.length === 3) {
      hex = hex.split('').map((c) => c + c).join('');
    }
    if (hex.length >= 6) {
      const r = parseInt(hex.slice(0, 2), 16);
      const g = parseInt(hex.slice(2, 4), 16);
      const b = parseInt(hex.slice(4, 6), 16);
      return (0.2126 * r + 0.7152 * g + 0.0722 * b) > 135;
    }
  }
  const srgbMatch = colorStr.match(/color\(\s*srgb\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)/);
  if (srgbMatch) {
    const r = parseFloat(srgbMatch[1]);
    const g = parseFloat(srgbMatch[2]);
    const b = parseFloat(srgbMatch[3]);
    return (0.2126 * r + 0.7152 * g + 0.0722 * b) > 0.53;
  }
  const rgbMatch = colorStr.match(/rgba?\((\d+),\s*(\d+),\s*(\d+)/);
  if (rgbMatch) {
    const r = parseInt(rgbMatch[1], 10);
    const g = parseInt(rgbMatch[2], 10);
    const b = parseInt(rgbMatch[3], 10);
    return (0.2126 * r + 0.7152 * g + 0.0722 * b) > 135;
  }
  return false;
}

function applyThemeFromPayload(payload = {}) {
  const cssVars = payload.cssVariables || {};
  for (const [key, value] of Object.entries(cssVars)) {
    if (key.startsWith('--') && value) {
      document.documentElement.style.setProperty(key, value);
    }
  }

  let isLight = false;
  if (payload.themeType === 'light') {
    isLight = true;
  } else if (payload.themeType === 'dark') {
    isLight = false;
  } else {
    const getCompStyle = typeof window !== 'undefined' && typeof window.getComputedStyle === 'function' ? window.getComputedStyle : null;
    const bgVal = cssVars['--background'] || (getCompStyle ? getCompStyle(document.documentElement).getPropertyValue('--background').trim() : '');
    if (bgVal) {
      isLight = isColorLight(bgVal);
    } else if (typeof window !== 'undefined' && window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches) {
      isLight = true;
    }
  }

  const mode = isLight ? 'light' : 'dark';
  if (typeof document !== 'undefined' && document.documentElement) {
    const rootEl = document.documentElement;
    if (typeof rootEl.getAttribute !== 'function' || rootEl.getAttribute('data-theme') !== mode) {
      if (typeof rootEl.setAttribute === 'function') {
        rootEl.setAttribute('data-theme', mode);
      }
    }
    if (rootEl.classList && typeof rootEl.classList.toggle === 'function') {
      rootEl.classList.toggle('theme-light', isLight);
      rootEl.classList.toggle('theme-dark', !isLight);
    }
    if (rootEl.style && rootEl.style.colorScheme !== mode) {
      rootEl.style.colorScheme = mode;
    }
  }
}

// Initial theme probe, host message listener, and :root style observer (Antigravity preload.js updates :root inline style)
window.addEventListener('message', (event) => {
  if (event.data?.type === 'theme-change') {
    applyThemeFromPayload(event.data.payload);
  }
});

if (typeof MutationObserver !== 'undefined' && typeof document !== 'undefined' && document.documentElement) {
  try {
    new MutationObserver(() => {
      applyThemeFromPayload();
    }).observe(document.documentElement, { attributes: true, attributeFilter: ['style'] });
  } catch {}
}

if (window.matchMedia) {
  try {
    const mql = window.matchMedia('(prefers-color-scheme: light)');
    mql.addEventListener('change', (e) => {
      const inlineBg = document.documentElement?.style?.getPropertyValue?.('--background')?.trim();
      if (!inlineBg) {
        applyThemeFromPayload({ themeType: e.matches ? 'light' : 'dark' });
      } else {
        applyThemeFromPayload();
      }
    });
  } catch {}
}

applyThemeFromPayload();


let workspaceUris = [];
let currentDashboard = null;
let selectedRepoPath = '';
let userExplicitlySelectedRepo = false;
let activeTab = 'audits';
let activeReportText = '';
let activeReportSha = '';
let activePlanModalData = null;
let archivedVisibleLimit = 10;
let isRefreshingProposals = false;
let refreshingRepoPath = '';
let isSynthesisCancelled = false;
let isCancellingSynthesis = false;
let isSyncing = false;
let isStartingAudit = false;
let isExecutingPlan = false;
let isApplyingFix = false;
let isContinuingAudit = false;
let lastFocusedBeforeModal = null;

const ICONS = {
  check: `<svg class="icon-svg" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><polyline points="20 6 9 17 4 12"/></svg>`,
  play: `<svg class="icon-svg" width="11" height="11" viewBox="0 0 24 24" fill="currentColor"><polygon points="5 3 19 12 5 21 5 3"/></svg>`,
  warn: `<svg class="icon-svg" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>`,
  dots: `<span class="loading-dots">…</span>`,
  archive: `<svg class="icon-svg" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="21 8 21 21 3 21 3 8"/><rect x="1" y="3" width="22" height="5"/><line x1="10" y1="12" x2="14" y2="12"/></svg>`,
  unarchive: `<svg class="icon-svg" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="1 4 1 10 7 10"/><path d="M3.51 15a9 9 0 1 0 2.13-9.36L1 10"/></svg>`,
  doc: `<svg class="icon-svg" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="16" y1="13" x2="8" y2="13"/><line x1="16" y1="17" x2="8" y2="17"/></svg>`,
};

async function callApi(path, { method = 'POST', body = {}, timeoutMs = 10000, _retriedAuth = false } = {}) {
  const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
  const timeoutId = controller ? setTimeout(() => controller.abort(), timeoutMs) : null;
  let raceTimeoutId = null;
  try {
    let token = null;
    let urlToken = null;
    try {
      if (typeof window !== 'undefined') {
        urlToken = new URLSearchParams(window.location.search).get('token');
        if (urlToken) {
          token = urlToken;
          try { sessionStorage.setItem('watchdog_panel_token', urlToken); } catch {}
          try { localStorage.setItem('watchdog_panel_token', urlToken); } catch {}
        } else {
          token = sessionStorage.getItem('watchdog_panel_token') || localStorage.getItem('watchdog_panel_token');
        }
      }
    } catch {}

    const currentHost = (typeof hostMode !== 'undefined' ? hostMode : '') || getHostMode();
    const payloadBody = (method !== 'GET' && body && typeof body === 'object' && !Array.isArray(body))
      ? { host: currentHost, ...body }
      : body;
    const bodyStr = method === 'GET' ? undefined : JSON.stringify(payloadBody);

    let effectivePath = path;
    if (token && !effectivePath.includes('token=')) {
      const sep = effectivePath.includes('?') ? '&' : '?';
      effectivePath = `${effectivePath}${sep}token=${encodeURIComponent(token)}`;
    }

    const headers = { 'Content-Type': 'application/json' };
    if (token) headers['x-sidecar-token'] = token;

    const timeoutPromise = new Promise((_, reject) => {
      raceTimeoutId = setTimeout(() => reject(new Error(`Request timeout (${timeoutMs}ms)`)), timeoutMs);
    });
    const fetchPromise = window.sidecar?.fetch
      ? window.sidecar.fetch(effectivePath, {
          method,
          headers,
          body: bodyStr,
          signal: controller?.signal,
        })
      : window.fetch(effectivePath, {
          method,
          headers,
          body: bodyStr,
          signal: controller?.signal,
        });
    const res = await Promise.race([fetchPromise, timeoutPromise]);

    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      if (res.status === 401) {
        let clearedStoredToken = false;
        try {
          if (typeof sessionStorage !== 'undefined' && sessionStorage.getItem('watchdog_panel_token')) {
            sessionStorage.removeItem('watchdog_panel_token');
            clearedStoredToken = true;
          }
          if (typeof localStorage !== 'undefined' && localStorage.getItem('watchdog_panel_token')) {
            localStorage.removeItem('watchdog_panel_token');
            clearedStoredToken = true;
          }
        } catch {}
        if (!_retriedAuth && clearedStoredToken && !urlToken) {
          return callApi(path, { method, body, timeoutMs, _retriedAuth: true });
        }
      }

      // Safe read endpoints auto-retry via GET if POST encountered 401/405/auth mismatch
      const basePath = path.split('?')[0];
      if ((res.status === 401 || res.status === 405) && method !== 'GET') {
        const safeReadEndpoints = ['/api/dashboard', '/api/sync', '/api/git-state', '/api/git_state', '/api/active-workspace'];
        if (safeReadEndpoints.includes(basePath)) {
          let getPath = path;
          if (body && typeof body === 'object') {
            const params = new URLSearchParams();
            if (body.repoPath) params.set('repoPath', String(body.repoPath));
            if (body.repo) params.set('repo', String(body.repo));
            if (Array.isArray(body.workspaceUris) && body.workspaceUris.length > 0) {
              params.set('workspaceUris', JSON.stringify(body.workspaceUris));
            }
            const qs = params.toString();
            if (qs) getPath += `${getPath.includes('?') ? '&' : '?'}${qs}`;
          }
          return callApi(getPath, { method: 'GET', body: {}, timeoutMs, _retriedAuth: true });
        }
      }
      throw new Error(data.error || `${res.status} ${res.statusText}`);
    }
    return data;
  } finally {
    if (timeoutId) clearTimeout(timeoutId);
    if (raceTimeoutId) clearTimeout(raceTimeoutId);
  }
}

let toastTimer;
function toast(message, isError = false) {
  const el = $('toast');
  if (!el) return;
  el.textContent = message;
  el.classList.toggle('error', isError);
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 3600);
}

function escapeHtml(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function parseInlineMd(text) {
  let s = escapeHtml(text);
  const codeSpans = [];
  s = s.replace(/`([^`]+)`/g, (_, code) => {
    const idx = codeSpans.length;
    codeSpans.push(`<code>${code}</code>`);
    return `\uE000CODE${idx}\uE000`;
  });
  const linkSpans = [];
  s = s.replace(/\[([^\]]+)\]\(([^)]+)\)/g, (_, label, rawUrl) => {
    const cleanUrl = String(rawUrl || '').trim();
    let rendered;
    if (/^(https?:\/\/|#|\/(?!\/))/i.test(cleanUrl)) {
      rendered = `<a href="${cleanUrl}" target="_blank" rel="noopener noreferrer">${label}</a>`;
    } else if (/^file:\/\//i.test(cleanUrl)) {
      rendered = `<a href="${cleanUrl}" class="file-link" data-file-url="${cleanUrl}">${label}</a>`;
    } else {
      rendered = `${label} (${cleanUrl})`;
    }
    const idx = linkSpans.length;
    linkSpans.push(rendered);
    return `\uE000LINK${idx}\uE000`;
  });
  s = s.replace(/\*\*(.*?)\*\*/g, '<strong>$1</strong>');
  s = s.replace(/(^|[^*])\*([^*]+)\*(?!\*)/g, '$1<em>$2</em>');
  s = s.replace(/\uE000LINK(\d+)\uE000/g, (_, idx) => linkSpans[Number(idx)] || '');
  return s.replace(/\uE000CODE(\d+)\uE000/g, (_, idx) => codeSpans[Number(idx)] || '');
}

window.handleFileLinkClick = function(event, el) {
  event.preventDefault();
  const url = el?.dataset?.fileUrl || el?.getAttribute('href') || '';
  if (!url) return;
  if (typeof callApi === 'function') {
    callApi('/api/open-file', { body: { uri: url } }).catch(() => {});
  }
};

function renderMarkdown(md) {
  if (!md) return '';
  const lines = md.split('\n');
  let html = '';
  let inCode = false;
  let inList = false;
  let inTable = false;
  let inBlockquote = false;
  const closeBlocks = () => {
    if (inList) { html += '</ul>\n'; inList = false; }
    if (inTable) { html += '</tbody></table>\n'; inTable = false; }
    if (inBlockquote) { html += '</blockquote>\n'; inBlockquote = false; }
  };

  for (let line of lines) {
    if (line.startsWith('```')) {
      closeBlocks();
      if (inCode) {
        html += '</code></pre>\n';
        inCode = false;
      } else {
        const lang = line.slice(3).trim();
        html += `<pre><code class="lang-${escapeHtml(lang)}">`;
        inCode = true;
      }
      continue;
    }
    if (inCode) {
      html += escapeHtml(line) + '\n';
      continue;
    }

    const trimmed = line.trim();

    // Horizontal rule
    if (trimmed === '---' || trimmed === '***' || trimmed === '___') {
      closeBlocks();
      html += '<hr class="md-hr">\n';
      continue;
    }

    // Table rows
    if (trimmed.startsWith('|') && trimmed.endsWith('|') && trimmed.length > 2) {
      if (inList) { html += '</ul>\n'; inList = false; }
      if (inBlockquote) { html += '</blockquote>\n'; inBlockquote = false; }
      if (/^\|[-:\s|]+\|$/.test(trimmed)) {
        continue;
      }
      if (!inTable) {
        html += '<table class="md-table"><tbody>\n';
        inTable = true;
      }
      const cells = trimmed.slice(1, -1).split('|').map((c) => c.trim());
      html += `<tr>${cells.map((c) => `<td>${parseInlineMd(c)}</td>`).join('')}</tr>\n`;
      continue;
    } else if (inTable) {
      html += '</tbody></table>\n';
      inTable = false;
    }

    // Blockquotes & GitHub-style alerts
    if (line.startsWith('> ') || trimmed === '>') {
      if (inList) { html += '</ul>\n'; inList = false; }
      if (!inBlockquote) {
        html += '<blockquote>';
        inBlockquote = true;
      }
      const qContent = line.startsWith('> ') ? line.slice(2) : '';
      const alertMatch = qContent.trim().match(/^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]$/i);
      if (alertMatch) {
        const alertTitle = alertMatch[1].charAt(0).toUpperCase() + alertMatch[1].slice(1).toLowerCase();
        html += `<div class="md-alert-title">${alertTitle}</div>`;
      } else if (qContent.trim()) {
        html += `<p>${parseInlineMd(qContent)}</p>`;
      }
      continue;
    } else if (inBlockquote) {
      html += '</blockquote>\n';
      inBlockquote = false;
    }

    // List items
    if (line.startsWith('- [ ] ') || line.startsWith('- [x] ') || line.startsWith('- ') || line.startsWith('* ')) {
      if (!inList) {
        html += '<ul class="md-list">\n';
        inList = true;
      }
      const isCheck = line.startsWith('- [ ] ') || line.startsWith('- [x] ');
      const checked = line.startsWith('- [x] ');
      const content = isCheck ? line.slice(6) : line.slice(2);
      html += `<li>${isCheck ? `<input type="checkbox" disabled ${checked ? 'checked' : ''} class="md-check"> ` : '<span class="md-bullet">•</span> '} ${parseInlineMd(content)}</li>\n`;
      continue;
    } else if (inList) {
      html += '</ul>\n';
      inList = false;
    }

    if (line.startsWith('# ')) {
      html += `<h1>${parseInlineMd(line.slice(2))}</h1>\n`;
    } else if (line.startsWith('## ')) {
      html += `<h2>${parseInlineMd(line.slice(3))}</h2>\n`;
    } else if (line.startsWith('### ')) {
      html += `<h3>${parseInlineMd(line.slice(4))}</h3>\n`;
    } else if (line.startsWith('#### ')) {
      html += `<h4>${parseInlineMd(line.slice(5))}</h4>\n`;
    } else if (!trimmed) {
      html += '<br>\n';
    } else {
      html += `<p>${parseInlineMd(line)}</p>\n`;
    }
  }
  closeBlocks();
  if (inCode) html += '</code></pre>\n';
  return html;
}

function getActiveRepo(data = currentDashboard) {
  return selectActiveRepo(data, { selectedRepoPath, explicit: userExplicitlySelectedRepo, workspaceUris });
}

function switchTab(tab) {
  activeTab = tab;
  const btnAudits = $('tab-btn-audits');
  const btnNextSteps = $('tab-btn-next-steps');
  const paneAudits = $('tab-pane-audits');
  const paneNextSteps = $('tab-pane-next-steps');

  if (!btnAudits || !btnNextSteps || !paneAudits || !paneNextSteps) return;

  if (tab === 'audits') {
    btnAudits.classList.add('active');
    btnAudits.setAttribute('aria-selected', 'true');
    btnAudits.setAttribute('tabindex', '0');
    btnNextSteps.classList.remove('active');
    btnNextSteps.setAttribute('aria-selected', 'false');
    btnNextSteps.setAttribute('tabindex', '-1');

    paneAudits.classList.add('active');
    paneAudits.removeAttribute('hidden');
    paneAudits.style.setProperty('display', 'flex', 'important');

    paneNextSteps.classList.remove('active');
    paneNextSteps.setAttribute('hidden', '');
    paneNextSteps.style.setProperty('display', 'none', 'important');
  } else {
    btnNextSteps.classList.add('active');
    btnNextSteps.setAttribute('aria-selected', 'true');
    btnNextSteps.setAttribute('tabindex', '0');
    btnAudits.classList.remove('active');
    btnAudits.setAttribute('aria-selected', 'false');
    btnAudits.setAttribute('tabindex', '-1');

    paneNextSteps.classList.add('active');
    paneNextSteps.removeAttribute('hidden');
    paneNextSteps.style.setProperty('display', 'flex', 'important');

    paneAudits.classList.remove('active');
    paneAudits.setAttribute('hidden', '');
    paneAudits.style.setProperty('display', 'none', 'important');

    try {
      const activeRepo = getActiveRepo();
      renderNextSteps(activeRepo || null);
    } catch (err) {
      console.error('Error switching to Next Steps tab:', err);
    }
  }
}
window.switchTab = switchTab;

function renderJobBadge(job) {
  const { badge } = jobView(job);
  if (!badge) return '';
  if (badge.kind === 'fix') return `<span class="tag fix">${badge.label}</span>`;
  if (badge.kind === 'warn') return `<span class="tag warn">${ICONS.warn} ${badge.label}</span>`;
  return `<span class="tag">${escapeHtml(badge.label)}</span>`;
}

function resetRunButton(runBtn, runBtnIcon, runBtnText, { icon = 'play', label = 'Audit Latest Commit', disabled = true, title = '' } = {}) {
  if (!runBtn) return;
  runBtn.classList.remove('warn-btn', 'accent-btn');
  delete runBtn.dataset.action;
  delete runBtn.dataset.jobId;
  delete runBtn.dataset.repo;
  delete runBtn.dataset.sha;
  runBtn.disabled = disabled;
  runBtn.title = title;
  if (runBtnIcon) runBtnIcon.innerHTML = ICONS[icon] || ICONS.play;
  if (runBtnText) runBtnText.textContent = label;
}

function updateAuditActionUI(data, activeRepo) {
  const commitTagBadge = $('commit-tag-badge');
  const runBtn = $('btn-run-audit');
  const runBtnText = $('btn-run-audit-text');
  const runBtnIcon = $('btn-run-audit-icon');
  const commentInput = $('input-audit-comment');
  const latest = activeRepo ? (activeRepo.youngestCommit || activeRepo.head) : null;

  if (!activeRepo || !latest) {
    if (commitTagBadge) commitTagBadge.hidden = true;
    resetRunButton(runBtn, runBtnIcon, runBtnText);
    return;
  }

  const activeSha = (latest.sha || '').toLowerCase();
  const activeShortSha = (latest.shortSha || latest.short_sha || activeSha.slice(0, 7)).toLowerCase();
  const action = auditAction(data, activeRepo, commentInput ? commentInput.value : '');

  if (commitTagBadge) {
    if (action.isAuditSkipped) {
      commitTagBadge.hidden = false;
      commitTagBadge.className = 'applied-badge small-applied-tag warn warn-pill';
      commitTagBadge.textContent = 'Review Skipped';
    } else if (action.isAppliedFix) {
      commitTagBadge.hidden = false;
      commitTagBadge.className = 'applied-badge small-applied-tag';
      commitTagBadge.textContent = 'Applied Fix';
    } else {
      commitTagBadge.hidden = true;
    }
  }

  if (commentInput) {
    commentInput.placeholder = action.runningJob
      ? `Send comment/guidance to in-progress audit (${action.runningJob.short_sha || activeShortSha})…`
      : 'Add a comment or focus note for this audit…';
  }

  if (runBtn) {
    resetRunButton(runBtn, runBtnIcon, runBtnText, {
      icon: action.icon,
      label: action.label,
      disabled: action.disabled,
      title: action.title,
    });
    if (action.tone === 'accent') runBtn.classList.add('accent-btn');
    if (action.tone === 'warn') runBtn.classList.add('warn-btn');
    const actionJob = action.kind === 'send-comment' ? action.runningJob : action.kind === 'continue-audit' ? action.matchingJob : null;
    if (actionJob) {
      runBtn.dataset.action = action.kind;
      runBtn.dataset.jobId = actionJob.id || '';
      runBtn.dataset.repo = actionJob.repo_path || activeRepo.repoPath || '';
      runBtn.dataset.sha = actionJob.sha || (action.kind === 'continue-audit' ? activeSha : '') || '';
    }
  }
}

function renderDashboard(data) {
  currentDashboard = data;

  const repos = data.activeRepos || [];
  const repoSelect = $('select-repo');
  const activeRepo = getActiveRepo(data);
  selectedRepoPath = activeRepo?.repoPath || '';

  if (repoSelect) {
    if (repos.length > 1) {
      repoSelect.hidden = false;
      repoSelect.innerHTML = repos.map((r) => {
        return `<option value="${escapeHtml(r.repoPath)}" ${r.repoPath === selectedRepoPath ? 'selected' : ''}>${escapeHtml(r.repoName)}</option>`;
      }).join('');
    } else {
      repoSelect.hidden = true;
    }
  }

  const repoNameEl = $('repo-name');
  const repoBranchEl = $('repo-branch');
  const commitShaEl = $('commit-sha');
  const commitSubjectEl = $('commit-subject');
  const commitTimeEl = $('commit-time');

  if (activeRepo) {
    if (repoNameEl) repoNameEl.textContent = activeRepo.repoName;
    if (repoBranchEl) repoBranchEl.textContent = activeRepo.branch || 'HEAD';
    const latest = activeRepo.youngestCommit || activeRepo.head;

    if (latest) {
      const activeSha = (latest.sha || '').toLowerCase();
      const activeShortSha = (latest.shortSha || latest.short_sha || activeSha.slice(0, 7)).toLowerCase();
      const subject = latest.subject || '';
      if (commitShaEl) commitShaEl.textContent = activeShortSha;
      if (commitSubjectEl) commitSubjectEl.textContent = subject || '(no message)';
      if (commitTimeEl) commitTimeEl.textContent = latest.relativeTime || latest.relative_time || '';
    } else {
      if (commitShaEl) commitShaEl.textContent = '–';
      if (commitSubjectEl) commitSubjectEl.textContent = 'No commits found in project';
      if (commitTimeEl) commitTimeEl.textContent = '';
    }
  } else {
    if (repoNameEl) repoNameEl.textContent = 'No repository detected';
    if (repoBranchEl) repoBranchEl.textContent = '–';
    if (commitShaEl) commitShaEl.textContent = '–';
    if (commitSubjectEl) {
      commitSubjectEl.textContent = data.error ? `Unable to scan repository: ${data.error}` : 'Open a Git workspace to begin';
      commitSubjectEl.title = data.error ? String(data.error) : '';
    }
    if (commitTimeEl) commitTimeEl.textContent = '';
  }

  updateAuditActionUI(data, activeRepo);

  // Audits Partition
  const filteredJobs = (data.jobs || []).filter((j) => (!activeRepo ? true : sameRepo(j, activeRepo)));
  const { recent: recentJobs, archived: archivedJobs } = partitionJobs({ ...data, jobs: filteredJobs });

  const auditsTabBadge = $('tab-badge-audits');
  if (auditsTabBadge) {
    auditsTabBadge.textContent = String(recentJobs.length);
    auditsTabBadge.hidden = recentJobs.length === 0;
  }
  const auditsCountEl = $('audits-count');
  if (auditsCountEl) auditsCountEl.textContent = recentJobs.length;
  const archivedCountEl = $('archived-count');
  if (archivedCountEl) archivedCountEl.textContent = archivedJobs.length;

  const archiveDetails = $('archive-details');
  if (archiveDetails) {
    archiveDetails.hidden = archivedJobs.length === 0;
  }

  const currentBranch = activeRepo?.branch || 'main';

  function renderCard(job, isArchived) {
    const { isRunning, isQueued, isInterrupted, hasFixToApply, isApplied, isPassed, hasReport } = jobView(job);

    return `
      <div class="job-item">
        <div class="job-top">
          <div class="job-meta">
            <span class="job-sha">${escapeHtml(job.short_sha)}</span>
            <span class="job-msg" title="${escapeHtml(job.commit_msg || '')}">${escapeHtml(job.commit_msg || '')}</span>
          </div>
          ${renderJobBadge(job)}
        </div>
        ${job.summary ? `<p class="job-summary">${escapeHtml(job.summary)}</p>` : ''}
        ${job.user_comment ? `<p class="job-comment"><span class="comment-tag">Note:</span>${escapeHtml(job.user_comment)}</p>` : ''}
        <div class="job-actions">
          ${isRunning ? `<span class="applied-badge running"><span class="dot"></span>Auditing…</span>` : ''}
          ${isQueued ? `<span class="applied-badge running"><span class="dot"></span>Queued</span>` : ''}
          ${isInterrupted ? `<span class="applied-badge warn"><span class="dot"></span>Interrupted</span>` : ''}
          ${isApplied ? `<span class="applied-badge">${ICONS.check} Applied to ${escapeHtml(currentBranch)}</span>` : ''}
          ${isPassed ? `<span class="applied-badge">${ICONS.check} Passed</span>` : ''}
          ${isInterrupted ? `<button type="button" class="btn small-btn accent-btn" data-action="continue-audit" data-job-id="${escapeHtml(job.id)}" data-repo="${escapeHtml(job.repo_path)}" data-sha="${escapeHtml(job.sha)}">${ICONS.play} Continue Audit</button>` : ''}
          ${hasFixToApply ? `<button type="button" class="btn small-btn accent-btn" data-action="apply-fix" data-repo="${escapeHtml(job.repo_path)}" data-sha="${escapeHtml(job.sha)}" title="Merge the bug fix commit into your active branch">Apply Fix to ${escapeHtml(currentBranch)}</button>` : ''}
          ${hasReport && job.report_path ? `<button type="button" class="icon-btn job-report-btn" data-action="view-report" data-report="${escapeHtml(job.report_path)}" data-sha="${escapeHtml(job.short_sha)}" title="View Report" aria-label="View Report">${ICONS.doc}</button>` : ''}
          ${isArchived
            ? `<button type="button" class="icon-btn job-archive-btn" data-action="unarchive" data-job-id="${escapeHtml(job.id)}" title="Restore audit from archive" aria-label="Restore audit from archive">${ICONS.unarchive}</button>`
            : `<button type="button" class="icon-btn job-archive-btn" data-action="archive" data-job-id="${escapeHtml(job.id)}" title="Archive audit" aria-label="Archive audit">${ICONS.archive}</button>`
          }
        </div>
      </div>
    `;
  }

  const listEl = $('jobs-list');
  if (listEl) {
    if (recentJobs.length === 0) {
      listEl.innerHTML = `
        <div class="empty-state">
          <p class="muted">No recent audits.</p>
          <span class="small muted">Click above to audit the latest commit.</span>
        </div>
      `;
    } else {
      listEl.innerHTML = recentJobs.map((j) => renderCard(j, false)).join('');
    }
  }

  const archivedListEl = $('archived-jobs-list');
  if (archivedListEl) {
    if (archivedJobs.length === 0) {
      archivedListEl.innerHTML = '';
    } else {
      const visibleArchived = archivedJobs.slice(0, archivedVisibleLimit);
      let html = visibleArchived.map((j) => renderCard(j, true)).join('');
      if (archivedJobs.length > archivedVisibleLimit) {
        html += `
          <div class="load-more-row">
            <button type="button" id="btn-load-more-archived" class="btn small-btn secondary load-more-btn">
              Load More
            </button>
          </div>
        `;
      }
      archivedListEl.innerHTML = html;
    }
  }

  // Render Next Steps
  if (activeRepo) {
    renderNextSteps(activeRepo);
  } else {
    renderNextSteps(null);
  }
}

function renderSynthesisLoadingHtml() {
  return `
    <div class="proposals-loading-state">
      <div class="loading-label-group">
        <span class="loading-label-title">Agent analyzing codebase &amp; goals…</span>
        <span class="loading-label-sub muted small" id="ns-loading-sub">Synthesizing 4 pragmatic implementation plans</span>
      </div>
      <div class="proposals-progress-container">
        <div class="proposals-progress-bar" id="ns-progress-bar" style="width: 15%;"></div>
      </div>
      <div class="proposals-loading-actions">
        <button id="btn-cancel-synthesis-card" type="button" class="btn small-btn secondary btn-cancel-action" data-action="cancel-synthesis">
          <svg class="icon-svg" width="10" height="10" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><rect x="4" y="4" width="16" height="16" rx="2"/></svg>
          <span>Stop Refresh</span>
        </button>
      </div>
    </div>
  `;
}

function renderNextSteps(activeRepo) {
  if (
    isRefreshingProposals &&
    activeRepo?.repoPath &&
    refreshingRepoPath &&
    normalizeWsUri(activeRepo.repoPath) === normalizeWsUri(refreshingRepoPath)
  ) {
    return;
  }

  const tabBadge = $('tab-badge-proposals');
  const goalTextEl = $('goal-text') || $('ns-goal-text');
  const proposalsList = $('proposals-list');
  const cancelHeaderBtn = $('btn-cancel-synthesis-header');
  const btnEditGoal = $('btn-edit-goal');
  const btnRefreshGoal = $('btn-refresh-goal');
  const btnRefreshProposals = $('btn-refresh-proposals');

  if (!activeRepo) {
    if (tabBadge) {
      tabBadge.textContent = '0';
      tabBadge.hidden = true;
    }
    if (goalTextEl) {
      goalTextEl.textContent = 'Open a Git repository to set project goals';
    }
    if (btnEditGoal) btnEditGoal.disabled = true;
    if (btnRefreshGoal) btnRefreshGoal.disabled = true;
    if (btnRefreshProposals) btnRefreshProposals.disabled = true;
    if (cancelHeaderBtn) cancelHeaderBtn.hidden = true;
    if (proposalsList) {
      proposalsList.innerHTML = `
        <div class="empty-state">
          <p class="muted">No repository detected.</p>
          <span class="small muted">Open a Git workspace in your editor to view and synthesize next steps.</span>
        </div>
      `;
    }
    return;
  }

  if (btnEditGoal) btnEditGoal.disabled = isRefreshingGoal;
  if (btnRefreshGoal) {
    btnRefreshGoal.disabled = isRefreshingGoal;
    const svg = btnRefreshGoal.querySelector('svg');
    if (isRefreshingGoal) {
      btnRefreshGoal.classList.add('spinning');
      if (svg) svg.classList.add('spinning');
    } else {
      btnRefreshGoal.classList.remove('spinning');
      if (svg) svg.classList.remove('spinning');
    }
  }
  if (btnRefreshProposals) btnRefreshProposals.disabled = false;

  try {
    // 1. Goal Banner
    if (goalTextEl && !isRefreshingGoal) {
      goalTextEl.textContent = goalText(activeRepo);
    }

    // 2. Proposal count badge on tab
    const proposals = Array.isArray(activeRepo.proposals) ? activeRepo.proposals : [];
    if (tabBadge) {
      tabBadge.textContent = String(proposals.length);
      tabBadge.hidden = proposals.length === 0;
    }

    // 3. Proposals List
    const proposalsList = $('proposals-list');
    const cancelHeaderBtn = $('btn-cancel-synthesis-header');
    if (proposalsList) {
      if (activeRepo.synthesizing) {
        if (cancelHeaderBtn) cancelHeaderBtn.hidden = false;
        const existingLoading = proposalsList.querySelector('.proposals-loading-state');
        if (!existingLoading) {
          proposalsList.innerHTML = renderSynthesisLoadingHtml();
        }
        if (!isRefreshingProposals) {
          setTimeout(() => refreshProposals(true), 50);
        }
        return;
      }
      if (cancelHeaderBtn && !isRefreshingProposals) {
        cancelHeaderBtn.hidden = true;
      }
      if (proposals.length === 0) {
        proposalsList.innerHTML = `
          <div class="empty-state">
            <p class="muted">No proposals generated yet.</p>
            <button id="btn-synthesize-now" type="button" class="btn small-btn primary-btn" style="margin-top:8px;">Synthesize 4 Next Steps</button>
          </div>
        `;
        const synthBtn = $('btn-synthesize-now');
        if (synthBtn) {
          synthBtn.addEventListener('click', () => refreshProposals(false));
        }
      } else {
        proposalsList.innerHTML = proposals.map((p) => {
          const view = proposalView(p, activeRepo);
          const { badge, difficulty, title, description, planPath, planFile, isExecRunning, isExecCompleted, isExecInterrupted, execSummary } = view;
          const planId = view.id;
          const goalsHtml = view.goals.map((g) => `<div class="proposal-goal-item"><span class="check">${ICONS.check}</span><span>${escapeHtml(g)}</span></div>`).join('');
          const startedTime = view.startedAt ? timeAgo(view.startedAt) : '';

          return `
            <div class="proposal-card" data-proposal-id="${escapeHtml(planId)}">
              <div class="proposal-meta-row">
                <div class="proposal-meta-left">
                  <span class="muted small">${escapeHtml(badge)}</span>
                  <span class="muted small">${escapeHtml(difficulty)}</span>
                </div>
                ${startedTime ? `<span class="muted small">${escapeHtml(startedTime)}</span>` : ''}
              </div>

              <h3>${escapeHtml(title)}</h3>
              ${description ? `<p class="proposal-description">${escapeHtml(description)}</p>` : ''}

              ${goalsHtml ? `<div class="proposal-goals">${goalsHtml}</div>` : ''}

              ${execSummary ? `<p class="job-summary proposal-execution-summary">${escapeHtml(execSummary)}</p>` : ''}

              <div class="proposal-actions">
                ${isExecRunning ? `<span class="applied-badge running"><span class="dot"></span>Executing…</span>` : ''}
                ${isExecCompleted ? `<span class="applied-badge">${ICONS.check} Executed</span>` : ''}
                ${isExecInterrupted ? `<span class="applied-badge warn"><span class="dot"></span>Interrupted</span>` : ''}

                ${isExecRunning ? `
                  <button type="button" class="btn-cancel-mini" data-action="cancel-execution" data-plan-id="${escapeHtml(planId)}" title="Stop ongoing execution">
                    <svg class="icon-svg" width="10" height="10" viewBox="0 0 24 24" fill="currentColor"><rect x="4" y="4" width="16" height="16" rx="2"/></svg>
                    <span>Stop</span>
                  </button>
                ` : isExecInterrupted ? `
                  <button type="button" class="btn small-btn accent-btn" data-action="execute-plan" data-plan-id="${escapeHtml(planId)}" data-title="${escapeHtml(title)}">
                    ${ICONS.play} Continue Execution
                  </button>
                ` : isExecCompleted ? `
                  <button type="button" class="btn small-btn secondary" data-action="execute-plan" data-plan-id="${escapeHtml(planId)}" data-title="${escapeHtml(title)}">
                    Execute Again
                  </button>
                ` : `
                  <button type="button" class="btn small-btn primary-btn" data-action="execute-plan" data-plan-id="${escapeHtml(planId)}" data-title="${escapeHtml(title)}">
                    Execute in Agent
                  </button>
                `}

                <button type="button" class="icon-btn proposal-plan-btn" data-action="view-plan" data-plan-path="${escapeHtml(planPath)}" data-plan-file="${escapeHtml(planFile)}" data-plan-id="${escapeHtml(planId)}" data-title="${escapeHtml(title)}" data-badge="${escapeHtml(badge)}" title="Review Plan" aria-label="Review Plan">
                  ${ICONS.doc}
                </button>
              </div>
            </div>
          `;
        }).join('');
      }
    }
  } catch (err) {
    console.error('renderNextSteps error:', err);
  }
}

window.cancelNextStepsRefresh = async function() {
  if (isCancellingSynthesis) return;
  const activeRepo = getActiveRepo();
  if (!activeRepo) return;

  isCancellingSynthesis = true;
  isSynthesisCancelled = true;
  toast('Cancelling next steps refresh…');

  const cancelHeaderBtn = $('btn-cancel-synthesis-header');
  if (cancelHeaderBtn) cancelHeaderBtn.hidden = true;

  try {
    const res = await callApi('/api/next-steps/cancel', { body: { repo: activeRepo.repoPath } });
    if (res && res.ok) {
      if (Array.isArray(res.proposals)) {
        activeRepo.proposals = res.proposals;
      }
      activeRepo.synthesizing = false;
      const msg = res.notifiedChat ? 'Synthesis cancelled (chat notified)' : 'Synthesis cancelled';
      toast(msg);
    } else {
      toast(res?.error || 'Failed to cancel synthesis', true);
    }
  } catch (err) {
    toast(`Cancel error: ${err.message}`, true);
  } finally {
    isCancellingSynthesis = false;
    isRefreshingProposals = false;
    if (cancelHeaderBtn) cancelHeaderBtn.hidden = true;
    const refreshBtn = $('btn-refresh-proposals');
    if (refreshBtn) {
      refreshBtn.disabled = false;
      refreshBtn.classList.remove('spinning');
    }
    renderNextSteps(activeRepo);
  }
};

async function refreshProposals(skipDispatch = false) {
  const activeRepo = getActiveRepo();
  if (!activeRepo) {
    toast('No repository detected.', true);
    return;
  }
  if (isRefreshingProposals) {
    return;
  }
  const refreshBtn = $('btn-refresh-proposals');
  const cancelHeaderBtn = $('btn-cancel-synthesis-header');
  const proposalsList = $('proposals-list');
  try {
    isRefreshingProposals = true;
    refreshingRepoPath = activeRepo.repoPath || '';
    isSynthesisCancelled = false;
    activeRepo.synthesizing = true;
    if (cancelHeaderBtn) {
      cancelHeaderBtn.hidden = false;
    }
    if (refreshBtn) {
      refreshBtn.disabled = true;
      refreshBtn.classList.add('spinning');
    }
    if (proposalsList && !proposalsList.querySelector('.proposals-loading-state')) {
      proposalsList.innerHTML = renderSynthesisLoadingHtml();
    }

    if (!skipDispatch) {
      toast('Evaluating codebase and synthesizing plans…');
      const res = await callApi('/api/next-steps/refresh', { body: { repo: activeRepo.repoPath } });
      if (isSynthesisCancelled) return;
      if (!res.ok) {
        activeRepo.synthesizing = false;
        toast(res.error || 'Failed to dispatch synthesis agent', true);
        return;
      }
      if (res.status === 'ready' && Array.isArray(res.proposals) && res.proposals.length > 0) {
        const progressBar = $('ns-progress-bar');
        const progressSub = $('ns-loading-sub');
        if (progressBar) progressBar.style.width = '100%';
        if (progressSub) progressSub.textContent = 'Proposals ready!';
        await new Promise((r) => setTimeout(r, 200));
        activeRepo.proposals = res.proposals;
        activeRepo.synthesizing = false;
        toast('Synthesized 4 next steps');
        return;
      }
    } else {
      toast('Agent synthesis currently in progress…');
    }

    // Background agent is synthesizing, poll for completion every 2s (up to 15m)
    const pollInterval = 2000;
    const maxPolls = 450;
    let finished = false;

    for (let i = 0; i < maxPolls; i++) {
      if (isSynthesisCancelled) break;
      const viewingSameRepo = !refreshingRepoPath || normalizeWsUri(getActiveRepo()?.repoPath) === normalizeWsUri(refreshingRepoPath);
      const progressBar = viewingSameRepo ? $('ns-progress-bar') : null;
      const progressSub = viewingSameRepo ? $('ns-loading-sub') : null;

      let pct = 15;
      if (i < 15) {
        pct = Math.round(15 + (i / 15) * 25);
        if (progressSub) progressSub.textContent = 'Inspecting specifications & history…';
      } else if (i < 45) {
        pct = Math.round(40 + ((i - 15) / 30) * 28);
        if (progressSub) progressSub.textContent = 'Evaluating codebase architecture & entry points…';
      } else if (i < 100) {
        pct = Math.round(68 + ((i - 45) / 55) * 20);
        if (progressSub) progressSub.textContent = 'Formulating 4 implementation plans…';
      } else if (i < 180) {
        pct = Math.round(88 + ((i - 100) / 80) * 6);
        if (progressSub) progressSub.textContent = 'Authoring plan specifications & task breakdowns…';
      } else {
        pct = Math.min(96, Math.round(94 + (1 - Math.exp(-(i - 180) / 60)) * 2));
        if (progressSub) progressSub.textContent = 'Finalizing proposal deliverables & verification plans…';
      }

      if (progressBar) {
        progressBar.style.width = `${pct}%`;
      }

      await new Promise((r) => setTimeout(r, pollInterval));
      if (isSynthesisCancelled) break;

      try {
        const check = await callApi('/api/next-steps', { body: { repo: activeRepo.repoPath } });
        if (isSynthesisCancelled) break;

        if (check && check.ok) {
          if (check.synthesizing === false) {
            if (Array.isArray(check.proposals) && check.proposals.length > 0) {
              if (progressBar) progressBar.style.width = '100%';
              if (progressSub) progressSub.textContent = 'Proposals ready!';
              await new Promise((r) => setTimeout(r, 250));
              activeRepo.proposals = check.proposals;
              activeRepo.synthesizing = false;
              finished = true;
              toast('Synthesized 4 next steps');
              break;
            } else if (check.status === 'failed' || check.status === 'error') {
              activeRepo.synthesizing = false;
              toast(check.error || 'Synthesis ended without generating proposals.', true);
              break;
            } else {
              activeRepo.synthesizing = false;
              break;
            }
          } else {
            activeRepo.synthesizing = true;
          }
        }
      } catch (pollErr) {
        console.warn('Synthesis poll error:', pollErr);
      }
    }

    if (!finished && !isSynthesisCancelled) {
      if (activeRepo.synthesizing) {
        activeRepo.synthesizing = false;
        toast('Synthesis timed out after 15 minutes.', true);
      }
    }
  } catch (err) {
    if (!isSynthesisCancelled) {
      activeRepo.synthesizing = false;
      toast(`Synthesis error: ${err.message}`, true);
    }
  } finally {
    const finishedRepoPath = refreshingRepoPath;
    if (isSynthesisCancelled) {
      activeRepo.synthesizing = false;
    }
    isRefreshingProposals = false;
    refreshingRepoPath = '';
    if (cancelHeaderBtn) {
      cancelHeaderBtn.hidden = true;
    }
    if (refreshBtn) {
      refreshBtn.disabled = false;
      refreshBtn.classList.remove('spinning');
    }
    const targetRepo = getActiveRepo();
    if (targetRepo && (!finishedRepoPath || normalizeWsUri(targetRepo.repoPath) === normalizeWsUri(finishedRepoPath))) {
      targetRepo.proposals = activeRepo.proposals;
      targetRepo.synthesizing = activeRepo.synthesizing;
      renderNextSteps(targetRepo);
    } else {
      renderNextSteps(targetRepo || activeRepo);
    }
  }
}

let isRefreshingGoal = false;
async function refreshProjectGoal() {
  if (isRefreshingGoal) return;
  isRefreshingGoal = true;

  const refreshBtn = $('btn-refresh-goal');
  const goalTextEl = $('goal-text') || $('ns-goal-text');
  const originalGoalText = goalTextEl ? goalTextEl.textContent : '';
  const svg = refreshBtn ? refreshBtn.querySelector('svg') : null;

  // Immediate tactile UI feedback
  if (refreshBtn) {
    refreshBtn.disabled = true;
    refreshBtn.classList.add('spinning');
  }
  if (svg) {
    svg.classList.add('spinning');
  }
  if (goalTextEl) {
    goalTextEl.textContent = 'Reviewing codebase & refreshing goal…';
    goalTextEl.classList.add('goal-loading');
  }
  toast('Reviewing codebase & updating project goal…');

  let activeRepo = getActiveRepo();
  if (!activeRepo) {
    if (!currentDashboard) {
      try {
        await syncGit({ silent: true });
        activeRepo = getActiveRepo();
      } catch {}
    }
  }
  if (!activeRepo) {
    if (refreshBtn) {
      refreshBtn.disabled = false;
      refreshBtn.classList.remove('spinning');
    }
    if (svg) {
      svg.classList.remove('spinning');
    }
    if (goalTextEl) {
      goalTextEl.classList.remove('goal-loading');
      goalTextEl.textContent = originalGoalText || 'Open a Git repository to set project goals';
    }
    isRefreshingGoal = false;
    toast('No Git repository detected.', true);
    return;
  }

  try {
    const res = await callApi('/api/next-steps/goal', {
      body: { repo: activeRepo.repoPath, refresh: true },
      timeoutMs: 30000,
    });
    if (res && res.ok && res.goal) {
      activeRepo.goal = res.goal;
      const text =
        (typeof res.goal === 'object' ? res.goal.goal : res.goal) ||
        `Develop and maintain ${activeRepo.repoName}`;
      if (goalTextEl) {
        goalTextEl.classList.remove('goal-loading');
        goalTextEl.textContent = text;
      }
      const gInput = $('input-goal');
      if (gInput) {
        gInput.value = text;
      }
      // If edit form was open, switch back to view mode
      const gForm = $('ns-goal-edit-form');
      const gView = $('ns-goal-view');
      if (gForm && !gForm.hidden) {
        gForm.hidden = true;
        if (gView) gView.hidden = false;
      }
      toast('Project goal updated from codebase');
    } else {
      if (goalTextEl && originalGoalText) {
        goalTextEl.classList.remove('goal-loading');
        goalTextEl.textContent = originalGoalText;
      }
      toast(res?.error || 'Could not refresh project goal.', true);
    }
  } catch (err) {
    if (goalTextEl && originalGoalText) {
      goalTextEl.classList.remove('goal-loading');
      goalTextEl.textContent = originalGoalText;
    }
    toast(`Failed to refresh goal: ${err.message}`, true);
  } finally {
    isRefreshingGoal = false;
    if (refreshBtn) {
      refreshBtn.disabled = false;
      refreshBtn.classList.remove('spinning');
    }
    if (svg) {
      svg.classList.remove('spinning');
    }
    if (goalTextEl) {
      goalTextEl.classList.remove('goal-loading');
    }
    renderNextSteps(activeRepo);
  }
}
window.refreshProjectGoal = refreshProjectGoal;

async function openPlanModal(planPath, planFile, planId, title, badge) {
  const activeRepo = getActiveRepo();
  if (!activeRepo) return;

  try {
    toast('Loading plan…');
    const res = await callApi('/api/next-steps/plan', {
      body: { repo: activeRepo.repoPath, planPath, planFile },
    });
    if (!res.ok || !res.content) {
      toast(res.error || 'Could not load plan markdown', true);
      return;
    }

    activePlanModalData = {
      planId,
      title: title || 'Implementation Plan',
      badge: badge || 'Feature',
      content: res.content,
      repoPath: activeRepo.repoPath,
    };

    $('modal-plan-title').textContent = title || 'Implementation Plan';
    $('modal-category-badge').textContent = stripEmojis(badge) || 'Feature';
    $('modal-plan-content').innerHTML = renderMarkdown(stripEmojiChars(res.content));

    const proposal = (activeRepo.proposals || []).find((p) => p.id === planId);
    const execution = proposal?.execution || (activeRepo.executions && activeRepo.executions[planId]) || null;
    const execStatus = (execution?.status || '').toLowerCase();
    const modalExecBtn = $('modal-btn-execute');
    if (modalExecBtn) {
      if (execStatus === 'running' || execStatus === 'queued') {
        modalExecBtn.disabled = true;
        modalExecBtn.textContent = 'Executing in Agent…';
        modalExecBtn.className = 'btn small-btn secondary';
      } else if (execStatus === 'completed') {
        modalExecBtn.disabled = false;
        modalExecBtn.textContent = 'Execute Again';
        modalExecBtn.className = 'btn small-btn secondary';
      } else if (execStatus === 'interrupted') {
        modalExecBtn.disabled = false;
        modalExecBtn.innerHTML = `${ICONS.play} Continue Execution`;
        modalExecBtn.className = 'btn small-btn accent-btn';
      } else {
        modalExecBtn.disabled = false;
        modalExecBtn.textContent = 'Execute in Agent';
        modalExecBtn.className = 'btn small-btn primary-btn';
      }
    }

    lastFocusedBeforeModal = typeof document !== 'undefined' ? document.activeElement : null;
    const modal = $('plan-modal');
    if (modal) {
      modal.hidden = false;
      const focusTarget = $('modal-btn-close') || modal.querySelector?.('button');
      if (focusTarget && typeof focusTarget.focus === 'function') {
        focusTarget.focus();
      }
    }
  } catch (err) {
    toast(`Error loading plan: ${err.message}`, true);
  }
}

function closePlanModal() {
  const modal = $('plan-modal');
  if (modal) modal.hidden = true;
  activePlanModalData = null;
  if (lastFocusedBeforeModal && typeof lastFocusedBeforeModal.focus === 'function') {
    try { lastFocusedBeforeModal.focus(); } catch {}
  }
  lastFocusedBeforeModal = null;
}

function resetRepoTransientUI() {
  const reportCard = $('report-card');
  if (reportCard) reportCard.hidden = true;
  activeReportText = '';
  activeReportSha = '';
  const gForm = $('ns-goal-edit-form');
  const gView = $('ns-goal-view');
  if (gForm) gForm.hidden = true;
  if (gView) gView.hidden = false;
  closePlanModal();
}

async function executePlan(planId) {
  if (isExecutingPlan) return;
  const activeRepo = getActiveRepo();
  if (!activeRepo) {
    toast('No repository detected.', true);
    return;
  }

  isExecutingPlan = true;
  const cleanPlanId = String(planId || '').trim().replace(/^#/, '');
  const modalBtn = $('modal-btn-execute');
  const cardBtns = Array.from(document.querySelectorAll('button[data-action="execute-plan"]')).filter(
    (b) => b.dataset.planId === planId || b.dataset.planId === cleanPlanId || b.dataset.planId === `#${cleanPlanId}`
  );
  const disabledBtns = [];
  if (modalBtn && !modalBtn.disabled) {
    modalBtn.disabled = true;
    disabledBtns.push(modalBtn);
  }
  for (const b of cardBtns) {
    if (!b.disabled) {
      b.disabled = true;
      disabledBtns.push(b);
    }
  }

  try {
    toast('Dispatching agent execution…');
    const res = await callApi('/api/next-steps/execute', {
      body: { repo: activeRepo.repoPath, planId },
    });

    if (res?.alreadyRunning) {
      toast(res.error || 'Plan is already executing in an active agent conversation.', true);
      closePlanModal();
      await syncGit({ silent: true });
      return;
    }

    if (!res.ok) {
      toast(res.error || 'Execution dispatch failed', true);
      return;
    }

    closePlanModal();

    let conversationId = res.conversationId || null;

    if (res.dispatched || (res.conversationId && res.conversationId !== 'foreground-agent')) {
      toast(`Agent conversation started for "${stripEmojis(res.title)}"`);
    } else if (sidecar?.agent?.startConversation && res.prompt) {
      const convRes = await sidecar.agent.startConversation(res.prompt);
      const spawnedConvId =
        convRes?.conversationId ||
        convRes?.response?.conversationId ||
        convRes?.response?.newConversation?.conversationId ||
        null;
      if (spawnedConvId) {
        conversationId = spawnedConvId;
        await callApi('/api/next-steps/mark-running', {
          body: { repo: activeRepo.repoPath, planId, conversationId: spawnedConvId },
        });
        toast(`Launched agent conversation for "${stripEmojis(res.title)}"`);
      } else if (navigator?.clipboard?.writeText && res.prompt) {
        await navigator.clipboard.writeText(res.prompt);
        toast(`Copied execution prompt for "${stripEmojis(res.title)}" to clipboard`);
      } else {
        toast(`Ready to execute "${stripEmojis(res.title)}"`);
      }
    } else if (navigator?.clipboard?.writeText && res.prompt) {
      await navigator.clipboard.writeText(res.prompt);
      toast(`Copied execution prompt for "${stripEmojis(res.title)}" to clipboard`);
    } else {
      toast(`Ready to execute "${stripEmojis(res.title)}"`);
    }

    await syncGit({ silent: true });
  } catch (err) {
    toast(`Execution error: ${err.message}`, true);
  } finally {
    for (const b of disabledBtns) {
      b.disabled = false;
    }
    isExecutingPlan = false;
  }
}

async function cancelPlanExecution(planId) {
  const activeRepo = getActiveRepo();
  if (!activeRepo) return;

  try {
    toast('Stopping agent execution…');
    const res = await callApi('/api/next-steps/cancel-execution', {
      body: { repo: activeRepo.repoPath, planId },
    });
    if (res.ok) {
      toast('Execution stopped.');
    }
    await syncGit({ silent: true });
  } catch (err) {
    toast(`Failed to stop execution: ${err.message}`, true);
  }
}

async function copyPlanContent() {
  if (!activePlanModalData?.content) return;
  try {
    if (navigator?.clipboard?.writeText) {
      await navigator.clipboard.writeText(activePlanModalData.content);
      toast('Copied implementation plan to clipboard');
    }
  } catch (err) {
    toast(`Failed to copy: ${err.message}`, true);
  }
}

async function syncGit({ silent = false } = {}) {
  if (isSyncing) return;
  isSyncing = true;
  const syncBtn = $('btn-sync');
  try {
    if (syncBtn && !silent) {
      syncBtn.disabled = true;
      syncBtn.classList.add('spinning');
    }
    let data;
    const body = {
      workspaceUris,
      repoPath: selectedRepoPath || undefined,
    };
    const fallbackChain = silent ? ['/api/dashboard', '/api/git-state'] : ['/api/sync', '/api/dashboard', '/api/git-state'];
    let lastErr = null;
    for (const endpoint of fallbackChain) {
      try {
        data = await callApi(endpoint, { body, timeoutMs: 30000 });
        lastErr = null;
        break;
      } catch (err) {
        lastErr = err;
      }
    }
    if (!data) {
      data = currentDashboard
        ? { ...currentDashboard, error: lastErr?.message }
        : { activeRepos: [], jobs: [], error: lastErr?.message };
    }
    if (data) {
      if ((!data.activeRepos || data.activeRepos.length === 0) && currentDashboard?.activeRepos?.length > 0) {
        data.activeRepos = currentDashboard.activeRepos;
      }
      renderDashboard(data);
    }
    if (!silent) {
      const repo = getActiveRepo(data);
      const latest = repo?.youngestCommit || repo?.head;
      if (latest) {
        toast(`Synced ${repo.repoName} @ ${latest.shortSha} (${latest.relativeTime})`);
      } else {
        toast('Synced Git status');
      }
    }
  } catch (err) {
    if (!silent) toast(`Sync failed: ${err.message}`, true);
    if (!currentDashboard) {
      renderDashboard({ activeRepos: [], jobs: [], error: err.message });
    }
  } finally {
    isSyncing = false;
    if (syncBtn && !silent) {
      syncBtn.disabled = false;
      syncBtn.classList.remove('spinning');
    }
  }
}

async function runAudit() {
  if (isStartingAudit) return;
  isStartingAudit = true;
  try {
    const runBtn = $('btn-run-audit');
    if (runBtn && runBtn.dataset.action === 'continue-audit') {
      const jobId = runBtn.dataset.jobId;
      const repo = runBtn.dataset.repo;
      const sha = runBtn.dataset.sha;
      await continueAudit(jobId, repo, sha);
      return;
    }

    const activeRepo = getActiveRepo();
    if (!activeRepo) {
      toast('No Git repository detected.', true);
      return;
    }

    const commentInput = $('input-audit-comment');
    const comment = commentInput ? commentInput.value.trim() : '';

    // Prevent double auditing: check if an audit is already running for this repo
    const activeRunningJob = (currentDashboard?.jobs || []).find(
      (j) => sameRepo(j, activeRepo) && (j.status === 'running' || j.status === 'queued')
    );

    if (activeRunningJob || runBtn?.dataset.action === 'send-comment') {
      if (comment) {
        await sendCommentToAuditor(activeRepo.repoPath, comment, activeRunningJob?.id || runBtn?.dataset.jobId);
        if (commentInput) commentInput.value = '';
        return;
      }
      toast(`An audit for ${activeRunningJob?.short_sha || 'commit'} is already in progress. Type a comment above to send guidance.`, true);
      return;
    }

    const action = auditAction(currentDashboard, activeRepo, comment);
    if (action.isAppliedFix) {
      toast('The latest commit is an applied fix and cannot be re-audited. Make a new commit first.', true);
      return;
    }
    const latest = activeRepo?.youngestCommit || activeRepo?.head || action?.latest;
    const sha = latest?.sha || 'YOUNGEST';
    const repoPath = activeRepo.repoPath;

    toast('Preparing isolated worktree & dispatching Watchdog…');
    const res = await callApi('/api/trigger', { body: { repoPath, sha, comment } });
    if (res.alreadyRunning) {
      if (res.commentSent) {
        toast(`Comment forwarded to in-progress audit for ${res.shortSha || 'commit'}!`);
      } else {
        toast(`An audit for commit ${res.shortSha || 'commit'} is already in progress. Double auditing prevented.`, true);
      }
      if (commentInput) commentInput.value = '';
      await syncGit({ silent: true });
      return;
    }
    if (!res.ok || !res.job) {
      toast(res.reason || res.error || 'Could not queue review.', true);
      return;
    }

    const prompt = res.job.prompt;
    let startedViaSidecar = false;
    if (sidecar?.agent?.startConversation && prompt) {
      try {
        const convRes = await sidecar.agent.startConversation(prompt);
        startedViaSidecar = true;
        const conversationId =
          convRes?.conversationId ||
          convRes?.response?.conversationId ||
          convRes?.response?.newConversation?.conversationId ||
          null;
        try {
          await callApi('/api/mark-running', { body: { jobId: res.job.id, conversationId } });
        } catch (markErr) {
          console.warn('mark-running failed after startConversation:', markErr);
        }
        toast(`Launched Watchdog for ${res.job.repo_name} @ ${res.job.short_sha}`);
      } catch (agentErr) {
        console.warn('sidecar.agent.startConversation failed, falling back to /api/dispatch:', agentErr);
      }
    }
    if (!startedViaSidecar) {
      try {
        const disp = await callApi('/api/dispatch', { body: { jobId: res.job.id } });
        if (disp.ok) {
          toast(`Dispatched Watchdog for ${res.job.repo_name} @ ${res.job.short_sha}`);
        } else {
          toast(`Queued Watchdog for ${res.job.short_sha}`);
        }
      } catch {
        toast(`Queued Watchdog for ${res.job.short_sha}`);
      }
    }
    if (commentInput) commentInput.value = '';
    await syncGit({ silent: true });
  } catch (err) {
    toast(`Failed to start audit: ${err.message}`, true);
  } finally {
    isStartingAudit = false;
  }
}

async function sendCommentToAuditor(repoPath, comment, jobId) {
  try {
    toast('Sending comment to in-progress audit…');
    const res = await callApi('/api/send-comment', { body: { repoPath, comment, jobId } });
    if (!res.ok) {
      toast(res.error || 'Could not send comment.', true);
      return;
    }
    toast(`Comment sent to in-progress audit for ${res.short_sha || 'commit'}!`);
    await syncGit({ silent: true });
  } catch (err) {
    toast(`Failed to send comment: ${err.message}`, true);
  }
}

async function continueAudit(jobId, repoPath, sha, triggerBtn = null) {
  if (isContinuingAudit) return;
  isContinuingAudit = true;
  const wasDisabled = Boolean(triggerBtn?.disabled);
  if (triggerBtn) triggerBtn.disabled = true;
  try {
    toast('Resuming Watchdog audit…');
    const res = await callApi('/api/continue-audit', { body: { jobId, repoPath, sha } });
    if (!res.ok) {
      if (sidecar?.agent?.startConversation) {
        const prompt = `Continue Watchdog review for repository ${repoPath || 'current'} on commit ${sha || 'HEAD'}.\nInspect existing worktree/diff, verify changes, write the report under .antigravity/audits/, and finalize with watchdog_ctl.py complete.`;
        try {
          const convRes = await sidecar.agent.startConversation(prompt);
          const convId =
            convRes?.conversationId ||
            convRes?.response?.conversationId ||
            convRes?.response?.newConversation?.conversationId ||
            null;
          if (jobId) {
            try {
              await callApi('/api/mark-running', { body: { jobId, conversationId: convId } });
            } catch {}
          }
          toast(`Launched Watchdog continuation for ${(sha || '').slice(0, 7) || 'commit'}`);
          await syncGit({ silent: true });
          return;
        } catch {}
      }
      toast(res.error || 'Could not continue audit.', true);
      return;
    }
    if (res.completed) {
      toast(`Audit for ${res.shortSha || 'commit'} already completed!`);
    } else {
      toast(`Resumed Watchdog audit for ${res.shortSha || 'commit'}`);
    }
    await syncGit({ silent: true });
  } catch (err) {
    toast(`Failed to continue audit: ${err.message}`, true);
  } finally {
    isContinuingAudit = false;
    if (triggerBtn && !wasDisabled) triggerBtn.disabled = false;
  }
}

async function applyFix(repoPath, sha, triggerBtn = null) {
  if (isApplyingFix) return;
  isApplyingFix = true;
  const wasDisabled = Boolean(triggerBtn?.disabled);
  if (triggerBtn) triggerBtn.disabled = true;
  const activeRepo = getActiveRepo();
  const branch = activeRepo?.branch || 'current branch';
  try {
    toast(`Applying fix to ${branch}…`);
    const res = await callApi('/api/apply-fix', { body: { repoPath, sha, mode: 'cherry-pick' } });
    if (!res.ok) {
      toast(res.error || 'Could not apply fix.', true);
      return;
    }
    toast(res.message || `Successfully applied fix to ${res.branch}!`);
    await syncGit({ silent: true });
  } catch (err) {
    toast(`Failed to apply fix: ${err.message}`, true);
  } finally {
    isApplyingFix = false;
    if (triggerBtn && !wasDisabled) triggerBtn.disabled = false;
  }
}

async function openReport(reportPath, shortSha) {
  try {
    const res = await callApi('/api/report', { body: { reportPath } });
    if (!res.exists) {
      toast(`Report not found (${reportPath}). If an audit is running, check back shortly.`, true);
      return;
    }
    activeReportText = res.content;
    activeReportSha = shortSha;
    const rTitle = $('report-title');
    const rContent = $('report-content');
    const rCard = $('report-card');
    if (rTitle) rTitle.textContent = `Report — ${shortSha}`;
    if (rContent) rContent.innerHTML = renderMarkdown(stripEmojiChars(res.content));
    if (rCard) {
      rCard.hidden = false;
      rCard.scrollIntoView({ behavior: 'smooth' });
    }
  } catch (err) {
    toast(`Could not load report: ${err.message}`, true);
  }
}

async function sendReportToChat() {
  if (!activeReportText) return;
  const msg = `Here is the Watchdog audit report for commit \`${activeReportSha}\`:\n\n${activeReportText}\n\nPlease review the findings and let's address any identified issues.`;
  try {
    if (sidecar?.conversationId && sidecar?.agent?.sendMessage) {
      await sidecar.agent.sendMessage(msg);
      toast('Sent findings to active chat');
    } else if (sidecar?.agent?.startConversation) {
      await sidecar.agent.startConversation(msg);
      toast('Started new conversation with report');
    } else if (navigator?.clipboard?.writeText) {
      await navigator.clipboard.writeText(msg);
      toast('Copied report prompt to clipboard!');
    } else {
      toast('No active conversation bridge available.', true);
    }
  } catch (err) {
    toast(`Failed to send to chat: ${err.message}`, true);
  }
}

async function toggleArchiveJob(jobId, archived) {
  try {
    const res = await callApi('/api/archive-job', { body: { jobId, archived } });
    if (!res.ok) {
      toast(res.error || 'Could not update archive status.', true);
      return;
    }
    if (currentDashboard?.jobs) {
      for (const j of currentDashboard.jobs) {
        if (j.id === jobId) {
          j.archived = archived;
          break;
        }
      }
      renderDashboard(currentDashboard);
    }
    toast(archived ? 'Moved audit to archive' : 'Restored audit from archive');
  } catch (err) {
    toast(`Failed to update archive: ${err.message}`, true);
  }
}

async function init() {
  // Tabs click & keyboard arrow navigation
  const btnAudits = $('tab-btn-audits');
  const btnNextSteps = $('tab-btn-next-steps');
  if (btnAudits) btnAudits.addEventListener('click', () => switchTab('audits'));
  if (btnNextSteps) btnNextSteps.addEventListener('click', () => switchTab('next-steps'));
  const tabSwitcher = document.querySelector?.('.tab-switcher');
  if (tabSwitcher && typeof tabSwitcher.addEventListener === 'function') {
    tabSwitcher.addEventListener('keydown', (e) => {
      if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(e.key)) return;
      e.preventDefault();
      const targetTab = (e.key === 'Home' || (e.key === 'ArrowLeft' && activeTab === 'next-steps') || (e.key === 'ArrowRight' && activeTab === 'next-steps'))
        ? 'audits'
        : 'next-steps';
      switchTab(targetTab);
      const focusBtn = targetTab === 'audits' ? $('tab-btn-audits') : $('tab-btn-next-steps');
      if (focusBtn && typeof focusBtn.focus === 'function') focusBtn.focus();
    });
  }

  // Delegated file-link navigation (replaces inline onclick handlers)
  document.addEventListener('click', (e) => {
    const fileLink = e.target?.closest?.('a.file-link');
    if (fileLink) {
      window.handleFileLinkClick?.(e, fileLink);
    }
  });

  // Header actions
  const btnSync = $('btn-sync');
  if (btnSync) btnSync.addEventListener('click', () => syncGit({ silent: false }));
  const btnRunAudit = $('btn-run-audit');
  if (btnRunAudit) btnRunAudit.addEventListener('click', runAudit);

  // Goal actions
  const btnEditGoal = $('btn-edit-goal');
  if (btnEditGoal) {
    btnEditGoal.addEventListener('click', () => {
      const activeRepo = getActiveRepo();
      if (!activeRepo) return;
      const gInput = $('input-goal');
      if (gInput) gInput.value = (typeof activeRepo.goal === 'object' ? activeRepo.goal?.goal : activeRepo.goal) || '';
      const gView = $('ns-goal-view');
      const gForm = $('ns-goal-edit-form');
      if (gView) gView.hidden = true;
      if (gForm) gForm.hidden = false;
    });
  }

  const btnCancelGoal = $('btn-cancel-goal');
  if (btnCancelGoal) {
    btnCancelGoal.addEventListener('click', () => {
      const gForm = $('ns-goal-edit-form');
      const gView = $('ns-goal-view');
      if (gForm) gForm.hidden = true;
      if (gView) gView.hidden = false;
    });
  }

  const goalForm = $('ns-goal-edit-form');
  if (goalForm) {
    goalForm.addEventListener('submit', async (e) => {
      e.preventDefault();
      const activeRepo = getActiveRepo();
      if (!activeRepo) return;
      const gInput = $('input-goal');
      const newGoal = gInput ? gInput.value.trim() : '';
      if (!newGoal) return;
      try {
        const res = await callApi('/api/next-steps/goal', {
          body: { repo: activeRepo.repoPath, goal: newGoal },
        });
        if (res.ok) {
          activeRepo.goal = res.goal;
          renderNextSteps(activeRepo);
          const gForm = $('ns-goal-edit-form');
          const gView = $('ns-goal-view');
          if (gForm) gForm.hidden = true;
          if (gView) gView.hidden = false;
          toast('Project goal updated');
        }
      } catch (err) {
        toast(`Goal update failed: ${err.message}`, true);
      }
    });
  }

  const btnClearGoal = $('btn-clear-goal');
  if (btnClearGoal) {
    btnClearGoal.addEventListener('click', async () => {
      const activeRepo = getActiveRepo();
      if (!activeRepo) return;
      try {
        const res = await callApi('/api/next-steps/goal', {
          body: { repo: activeRepo.repoPath, clear: true },
        });
        if (res.ok) {
          activeRepo.goal = res.goal;
          renderNextSteps(activeRepo);
          const gForm = $('ns-goal-edit-form');
          const gView = $('ns-goal-view');
          if (gForm) gForm.hidden = true;
          if (gView) gView.hidden = false;
          toast('Reset goal to auto-discovered');
        }
      } catch (err) {
        toast(`Reset failed: ${err.message}`, true);
      }
    });
  }

  // Goal refresh
  const btnRefreshGoal = $('btn-refresh-goal');
  if (btnRefreshGoal) {
    btnRefreshGoal.onclick = (e) => {
      e?.preventDefault?.();
      refreshProjectGoal();
    };
  }

  // Next Steps refresh & cancel
  const btnRefreshProposals = $('btn-refresh-proposals');
  if (btnRefreshProposals) btnRefreshProposals.addEventListener('click', () => refreshProposals(false));
  const btnCancelSynthHeader = $('btn-cancel-synthesis-header');
  if (btnCancelSynthHeader) btnCancelSynthHeader.addEventListener('click', () => window.cancelNextStepsRefresh?.());

  // Proposal cards actions delegation
  const propList = $('proposals-list');
  if (propList) {
    propList.addEventListener('click', (e) => {
      const btn = e.target.closest('button[data-action]');
      if (!btn) return;
      const action = btn.dataset.action;
      if (action === 'view-plan') {
        openPlanModal(
          btn.dataset.planPath,
          btn.dataset.planFile,
          btn.dataset.planId,
          btn.dataset.title,
          btn.dataset.badge
        );
      } else if (action === 'execute-plan') {
        executePlan(btn.dataset.planId);
      } else if (action === 'cancel-execution') {
        cancelPlanExecution(btn.dataset.planId);
      } else if (action === 'cancel-synthesis') {
        window.cancelNextStepsRefresh?.();
      }
    });
  }

  // Modal actions
  const modalClose = $('modal-btn-close');
  if (modalClose) modalClose.addEventListener('click', closePlanModal);
  const modalCopy = $('modal-btn-copy');
  if (modalCopy) modalCopy.addEventListener('click', copyPlanContent);
  const modalExecute = $('modal-btn-execute');
  if (modalExecute) {
    modalExecute.addEventListener('click', () => {
      if (activePlanModalData?.planId) {
        executePlan(activePlanModalData.planId);
      }
    });
  }

  // Backdrop click dismissal
  const planModal = $('plan-modal');
  if (planModal) {
    planModal.addEventListener('click', (e) => {
      if (e.target === planModal) closePlanModal();
    });
  }

  // Global Escape dismissal and modal Tab focus trap
  document.addEventListener('keydown', (e) => {
    const modal = $('plan-modal');
    if (modal && !modal.hidden && e.key === 'Tab') {
      const focusable = Array.from(modal.querySelectorAll('button:not([disabled]), a[href], input:not([disabled]), textarea:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])'));
      if (focusable.length > 0) {
        const first = focusable[0];
        const last = focusable[focusable.length - 1];
        if (e.shiftKey && document.activeElement === first) {
          e.preventDefault();
          last.focus();
        } else if (!e.shiftKey && document.activeElement === last) {
          e.preventDefault();
          first.focus();
        }
      }
      return;
    }
    if (e.key === 'Escape') {
      if (modal && !modal.hidden) {
        closePlanModal();
        return;
      }
      const reportCard = $('report-card');
      if (reportCard && !reportCard.hidden) {
        reportCard.hidden = true;
      }
    }
  });

  // Audit comment key listener
  const commentInput = $('input-audit-comment');
  if (commentInput) {
    commentInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        runAudit();
      }
    });
    commentInput.addEventListener('input', () => {
      if (currentDashboard) updateAuditActionUI(currentDashboard, getActiveRepo(currentDashboard));
    });
  }

  const repoSelect = $('select-repo');
  if (repoSelect) {
    repoSelect.addEventListener('change', (e) => {
      userExplicitlySelectedRepo = true;
      selectedRepoPath = e.target.value;
      archivedVisibleLimit = 10;
      resetRepoTransientUI();
      if (currentDashboard) renderDashboard(currentDashboard);
    });
  }

  const handleJobAction = (e) => {
    const btn = e.target.closest('button[data-action]');
    if (!btn) return;
    const action = btn.dataset.action;
    if (action === 'continue-audit') {
      continueAudit(btn.dataset.jobId, btn.dataset.repo, btn.dataset.sha, btn);
    } else if (action === 'apply-fix') {
      applyFix(btn.dataset.repo, btn.dataset.sha, btn);
    } else if (action === 'view-report') {
      openReport(btn.dataset.report, btn.dataset.sha);
    } else if (action === 'archive') {
      toggleArchiveJob(btn.dataset.jobId, true);
    } else if (action === 'unarchive') {
      toggleArchiveJob(btn.dataset.jobId, false);
    }
  };

  const jobsList = $('jobs-list');
  if (jobsList) jobsList.addEventListener('click', handleJobAction);
  const archivedListEl = $('archived-jobs-list');
  if (archivedListEl) {
    archivedListEl.addEventListener('click', (e) => {
      const loadMoreBtn = e.target.closest('#btn-load-more-archived');
      if (loadMoreBtn) {
        archivedVisibleLimit += 10;
        if (currentDashboard) renderDashboard(currentDashboard);
        return;
      }
      handleJobAction(e);
    });
  }

  const btnCloseReport = $('btn-close-report');
  if (btnCloseReport) {
    btnCloseReport.addEventListener('click', () => {
      const rCard = $('report-card');
      if (rCard) rCard.hidden = true;
    });
  }

  const btnSendChat = $('btn-send-report-chat');
  if (btnSendChat) btnSendChat.addEventListener('click', sendReportToChat);

  // Initialize workspace URIs & listeners
  const urlParams = new URLSearchParams(window.location.search);
  const urlParamRepo = urlParams.get('repo') || urlParams.get('workspace');
  if (urlParamRepo) {
    workspaceUris = [urlParamRepo];
    selectedRepoPath = urlParamRepo;
    userExplicitlySelectedRepo = true;
  }

  if (sidecar?.getWorkspaceUris) {
    try {
      const urisPromise = sidecar.getWorkspaceUris();
      const timeoutPromise = new Promise((_, reject) =>
        setTimeout(() => reject(new Error('getWorkspaceUris timeout')), 4000)
      );
      const uris = await Promise.race([urisPromise, timeoutPromise]);
      if (uris && uris.length > 0) {
        workspaceUris = uris;
      }
    } catch {
      if (!urlParamRepo) workspaceUris = [];
    }
    if (workspaceUris.length === 0 && sidecar?.conversationId && sidecar?.agent?.getConversationMetadata) {
      try {
        const metaRes = await sidecar.agent.getConversationMetadata(sidecar.conversationId);
        const meta =
          metaRes?.response?.conversationMetadata?.metadata ||
          metaRes?.response?.conversation_metadata?.metadata ||
          metaRes?.payload?.conversationMetadata?.metadata;
        const metaUris = Array.isArray(meta?.workspaceUris)
          ? meta.workspaceUris
          : Array.isArray(meta?.workspace_uris)
            ? meta.workspace_uris
            : Array.isArray(meta?.workspaces)
              ? meta.workspaces.map((w) => w?.workspaceFolderAbsoluteUri).filter(Boolean)
              : [];
        if (metaUris.length > 0) {
          workspaceUris = metaUris;
        }
      } catch {}
    }
  }
  if (workspaceUris.length === 0 && !urlParamRepo) {
    try {
      const activeRes = await callApi('/api/active-workspace', { method: 'GET', timeoutMs: 3000 }).catch(() => null);
      if (activeRes?.workspaceUris && activeRes.workspaceUris.length > 0) {
        workspaceUris = activeRes.workspaceUris;
      }
    } catch {}
  }
  if (sidecar?.onWorkspaceChange) {
    sidecar.onWorkspaceChange((uris) => {
      workspaceUris = uris || [];
      selectedRepoPath = '';
      userExplicitlySelectedRepo = false;
      resetRepoTransientUI();
      syncGit({ silent: true });
    });
  }

  const isPanelHidden = () => Boolean(
    document.hidden ||
    (typeof window.innerWidth === 'number' && typeof window.innerHeight === 'number' && (window.innerWidth === 0 || window.innerHeight === 0))
  );

  let wasPanelHidden = isPanelHidden();
  let pollTimeout = null;
  function scheduleNextPoll() {
    clearTimeout(pollTimeout);
    const hasRunningJob = Boolean(
      currentDashboard?.jobs?.some((j) => j.status === 'running' || j.status === 'queued')
    );
    const hasRunningExecution = Boolean(
      currentDashboard?.activeRepos?.some((r) =>
        Object.values(r.executions || {}).some((e) => e && (e.status === 'running' || e.status === 'queued'))
      )
    );
    const delay = (hasRunningJob || hasRunningExecution) ? 2500 : 8000;
    pollTimeout = setTimeout(async () => {
      try {
        if (!isPanelHidden()) {
          await syncGit({ silent: true });
        }
      } finally {
        scheduleNextPoll();
      }
    }, delay);
  }

  try {
    await syncGit({ silent: true });
  } catch (err) {
    console.error('Initial syncGit error:', err);
  } finally {
    scheduleNextPoll();
  }

  document.addEventListener('visibilitychange', () => {
    wasPanelHidden = isPanelHidden();
    if (!wasPanelHidden) {
      syncGit({ silent: true });
      scheduleNextPoll();
    }
  });

  if (typeof window.addEventListener === 'function') {
    window.addEventListener('resize', () => {
      const nowHidden = isPanelHidden();
      if (wasPanelHidden && !nowHidden) {
        syncGit({ silent: true });
        scheduleNextPoll();
      }
      wasPanelHidden = nowHidden;
    });
  }
}

// Run init when DOM is loaded
if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', init);
} else {
  init();
}
