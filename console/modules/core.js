export const byId = id => document.getElementById(id);

export const STATUS_LABELS = {
  queued: '待送达',
  submitting: '发送中',
  cancel_requested: '取消中',
  accepted: '已入队',
  delivered: '已送达',
  unconfirmed: '未确认',
  running: '执行中',
  completed: '已完成',
  failed: '失败',
  interrupted: '中断',
  canceled: '已取消',
};

export const ROLES = {
  captain: 'Captain',
  worker: 'Worker',
  reviewer: 'Reviewer',
  helper: 'Helper',
  'reviewer+helper': 'Reviewer + Helper',
};

export const PRODUCTS = {
  antigravity: 'Antigravity',
  claude: 'Claude Code',
  codex: 'Codex',
  agy_acp: 'AGY ACP',
  agy_cli: 'AGY CLI',
};

export const ROLE_DOCS = [
  ['team_rules', '团队公共协作规则'],
  ['captain', 'Captain'],
  ['worker', 'Worker'],
  ['reviewer', 'Reviewer'],
  ['helper', 'Helper'],
];

export const REV_SOURCE = {
  hub: '管理台',
  external: '外部',
  rollback: '回档',
  initial: '基线',
};

export const THEME_KEY = 'team-hub-theme';
export const LAST_VIEW_KEY = 'team-hub-last-view';

const VALID_TEAM_TABS = new Set(['members', 'docs', 'workspace', 'messages']);
const VALID_GROUP_TABS = new Set(['group-members', 'group-messages']);

export function stripLegacyHash() {
  if (location.hash && location.hash.includes('token=')) {
    history.replaceState(null, '', location.pathname + location.search);
  }
}

export function loadLastView() {
  try {
    const raw = localStorage.getItem(LAST_VIEW_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object') return null;
    const { kind, id, tab } = parsed;
    if ((kind !== 'team' && kind !== 'group') || !Number.isInteger(id) || id <= 0) return null;
    const validTabs = kind === 'group' ? VALID_GROUP_TABS : VALID_TEAM_TABS;
    const safeTab = (typeof tab === 'string' && validTabs.has(tab))
      ? tab
      : (kind === 'group' ? 'group-members' : 'members');
    return { kind, id, tab: safeTab };
  } catch {
    return null;
  }
}

export function saveLastView() {
  try {
    if (session.viewKind === 'group' && Number.isInteger(session.selectedGroupId) && session.selectedGroupId > 0) {
      const tab = VALID_GROUP_TABS.has(session.groupTab) ? session.groupTab : 'group-members';
      localStorage.setItem(LAST_VIEW_KEY, JSON.stringify({ kind: 'group', id: session.selectedGroupId, tab }));
    } else if (session.viewKind === 'team' && Number.isInteger(session.selectedTeamId) && session.selectedTeamId > 0) {
      const tab = VALID_TEAM_TABS.has(session.activeTab) ? session.activeTab : 'members';
      localStorage.setItem(LAST_VIEW_KEY, JSON.stringify({ kind: 'team', id: session.selectedTeamId, tab }));
    }
  } catch {
    // Ignore storage quota / private mode errors.
  }
}

export const session = {
  pollSeq: 0,
  connected: false,
  memoryBearerToken: '',
  snapshot: null,
  initializedView: false,
  viewKind: 'team',        // 'team' | 'group'
  selectedTeamId: null,
  selectedGroupId: null,
  activeTab: 'members',
  groupTab: 'group-members',
  dirtyTabs: new Set(),
  forceWorkspaceReset: true,
};

export function isPeerTeam(team) {
  const mode = team?.mode || 'structured';
  return mode === 'peer' || mode === 'solo';
}

export function applyTheme(theme, persist = true) {
  document.documentElement.dataset.theme = theme;
  const lbl = byId('theme-label');
  if (lbl) lbl.textContent = theme === 'dark' ? '浅色' : '深色';
  if (persist) {
    try { localStorage.setItem(THEME_KEY, theme); } catch {}
  }
}

export function initTheme() {
  let saved = null;
  try { saved = localStorage.getItem(THEME_KEY); } catch {}
  const preferDark = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches;
  applyTheme(saved === 'dark' || saved === 'light' ? saved : (preferDark ? 'dark' : 'light'), false);
}

export function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

export function fmtTime(ts) {
  if (!ts) return '';
  return new Date(ts * 1000).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false });
}

export function shortenPath(p, maxLen = 46) {
  if (!p || p.length <= maxLen) return p || '';
  const sep = p.includes('\\') ? '\\' : '/';
  const parts = p.split(sep).filter(Boolean);
  if (parts.length <= 2) return '…' + p.slice(-(maxLen - 1));
  const head = p.startsWith(sep) ? sep + parts[0] : parts[0];
  const tail = parts.slice(-2).join(sep);
  const combined = `${head}${sep}…${sep}${tail}`;
  return combined.length <= maxLen + 8 ? combined : `…${sep}${tail}`;
}

export function toast(text, type = 'ok') {
  const node = el('div', `toast toast-${type}`, text);
  byId('toast-root').append(node);
  setTimeout(() => node.remove(), 3400);
}

export function flashButtonDone(btn, doneText = '✓ 已保存') {
  const orig = btn.textContent;
  btn.textContent = doneText;
  setTimeout(() => { if (btn.textContent === doneText) btn.textContent = orig; }, 1400);
}

export function setSelectOptions(select, entries, currentValue) {
  const sig = JSON.stringify(entries);
  if (select.dataset.sig !== sig) {
    select.dataset.sig = sig;
    select.replaceChildren(...entries.map(([value, label]) => {
      const opt = el('option', '', label);
      opt.value = value;
      return opt;
    }));
  }
  if (currentValue !== undefined && select.value !== String(currentValue)) {
    select.value = String(currentValue);
  }
}

export function moveIndicator(container, activeEl, indicator) {
  if (!container || !activeEl || !indicator || activeEl.hidden) {
    if (indicator) indicator.style.width = '0px';
    return;
  }
  const cRect = container.getBoundingClientRect();
  const aRect = activeEl.getBoundingClientRect();
  indicator.style.width = `${aRect.width}px`;
  indicator.style.transform = `translateX(${aRect.left - cRect.left + container.scrollLeft}px)`;
}

export function syncIndicators() {
  const mainActive = document.querySelector('#main-tabs button[aria-selected="true"]');
  moveIndicator(byId('main-tabs'), mainActive, byId('main-tab-indicator'));
  const groupActive = document.querySelector('#group-tabs button[aria-selected="true"]');
  moveIndicator(byId('group-tabs'), groupActive, byId('group-tab-indicator'));
  const inspActive = document.querySelector('#inspector-tabs button[aria-selected="true"]');
  moveIndicator(byId('inspector-tabs'), inspActive, byId('inspector-indicator'));
}

export async function api(path, body) {
  const headers = { 'X-Team-Hub-Console': '1' };
  if (session.memoryBearerToken) {
    headers.Authorization = `Bearer ${session.memoryBearerToken}`;
  }
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  const res = await fetch(path, {
    method: body === undefined ? 'GET' : 'POST',
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const err = new Error(data.error || `请求失败（${res.status}）`);
    err.status = res.status;
    err.unauthorized = res.status === 401;
    throw err;
  }
  return data;
}

export function setConnection(up, detail = '', unauthenticated = false) {
  session.connected = up;
  const badge = byId('connection');
  if (badge) {
    badge.dataset.state = up ? 'up' : (unauthenticated ? 'locked' : 'down');
    badge.textContent = up ? '已连接' : (unauthenticated ? '需要令牌' : '连接中断');
    badge.title = detail || '';
  }
  const banner = byId('offline-banner');
  if (banner) {
    banner.hidden = up;
    const msg = byId('offline-banner-text');
    if (msg && !up) {
      msg.textContent = unauthenticated
        ? '当前 Hub 启用了仅令牌模式（--bearer-only），请临时输入 TEAM_HUB_TOKEN（仅驻留当前页面内存，不落盘）'
        : (detail || '连不上本机 Hub，请确认服务已启动');
    }
    const bearerForm = byId('bearer-fallback-form');
    if (bearerForm) bearerForm.hidden = !unauthenticated;
    const retryBtn = byId('offline-retry-btn');
    if (retryBtn) retryBtn.hidden = unauthenticated;
  }
}

export function currentTeam() {
  if (session.viewKind !== 'team') return null;
  return session.snapshot?.teams?.find(t => t.id === session.selectedTeamId) || null;
}

export function currentGroup() {
  if (session.viewKind !== 'group') return null;
  return session.snapshot?.cross_groups?.find(g => g.id === session.selectedGroupId) || null;
}

export function isPendingStatus(s) {
  return s === 'queued' || s === 'submitting' || s === 'cancel_requested';
}

export function isIssueStatus(s) {
  return s === 'unconfirmed' || s === 'failed' || s === 'canceled' || s === 'interrupted';
}

export function formatCommitSummary(commits) {
  return Object.entries(commits || {}).map(([k, v]) =>
    `${k}: ${v.status === 'committed' ? v.commit : v.reason || v.status}`).join(' · ');
}

export function handleError(err, inlineEl = null) {
  if (inlineEl) {
    inlineEl.textContent = err.message || '操作失败';
  } else {
    toast(err.message || '操作失败', 'err');
  }
}
