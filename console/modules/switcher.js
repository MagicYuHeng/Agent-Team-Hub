import {
  byId,
  currentGroup,
  currentTeam,
  el,
  isPeerTeam,
  session,
  shortenPath,
} from './core.js';

let isOpen = false;
let queryText = '';
let activeIndex = -1;
let visibleItems = [];
let callbacks = {
  onSelect: () => {},
  onCreateTeam: () => {},
  onCreateGroup: () => {},
};

function isEditableOrDialogOpen(target) {
  if (document.querySelector('dialog[open]')) return true;
  if (!target) return false;
  const tag = (target.tagName || '').toLowerCase();
  return tag === 'input' || tag === 'textarea' || tag === 'select' || target.isContentEditable;
}

function buildGroups(snapshot, filterText) {
  const q = (filterText || '').trim().toLowerCase();
  const matches = (...fields) => !q || fields.some(f => String(f || '').toLowerCase().includes(q));

  const groups = (snapshot?.cross_groups || [])
    .filter(g => matches(g.name, g.note, '跨队讨论组', '跨队'))
    .map(g => ({
      kind: 'group',
      id: g.id,
      optId: `sw-opt-group-${g.id}`,
      name: g.name,
      sub: g.note || `${(g.teams || []).length} 个团队 · ${g.selected_count || 0} 位成员`,
      onlineText: `${g.online_count || 0}/${g.selected_count || 0}`,
      pending: g.pending_count || 0,
      hasAlert: false,
      badge: '跨队组',
      badgeClass: 'tag-soft tag-group',
    }));

  const structured = (snapshot?.teams || [])
    .filter(t => !isPeerTeam(t))
    .filter(t => matches(t.name, t.workspace, '分工'))
    .map(t => {
      const members = t.members || [];
      const online = members.filter(m => m.online).length;
      return {
        kind: 'team',
        id: t.id,
        optId: `sw-opt-team-${t.id}`,
        name: t.name,
        sub: t.workspace ? shortenPath(t.workspace, 38) : '未配置工作区',
        onlineText: `${online}/${members.length}`,
        pending: t.pending_count || 0,
        hasAlert: (t.external_alerts || []).length > 0,
        badge: '分工',
        badgeClass: 'tag-soft',
      };
    });

  const peer = (snapshot?.teams || [])
    .filter(t => isPeerTeam(t))
    .filter(t => matches(t.name, '平级', '无分工'))
    .map(t => {
      const members = t.members || [];
      const online = members.filter(m => m.online).length;
      return {
        kind: 'team',
        id: t.id,
        optId: `sw-opt-team-${t.id}`,
        name: t.name,
        sub: '跨项目平级沟通',
        onlineText: `${online}/${members.length}`,
        pending: t.pending_count || 0,
        hasAlert: false,
        badge: '平级',
        badgeClass: 'tag-soft tag-shared',
      };
    });

  const sections = [];
  if (groups.length) sections.push({ id: 'sw-grp-cross', label: '跨队讨论组', items: groups });
  if (structured.length) sections.push({ id: 'sw-grp-structured', label: '业务 Team（分工）', items: structured });
  if (peer.length) sections.push({ id: 'sw-grp-peer', label: '平级 Team（无分工）', items: peer });
  return sections;
}

export function renderSwitcherTrigger() {
  const trigger = byId('switcher-trigger');
  const badgeEl = byId('switcher-trigger-badge');
  const nameEl = byId('switcher-trigger-name');
  if (!trigger || !badgeEl || !nameEl) return;

  const teams = session.snapshot?.teams || [];
  const groups = session.snapshot?.cross_groups || [];
  const hasAny = teams.length > 0 || groups.length > 0;
  trigger.hidden = !hasAny;
  if (!hasAny) return;

  if (session.viewKind === 'group') {
    const grp = currentGroup();
    badgeEl.className = 'tag-soft tag-group';
    badgeEl.textContent = '跨队组';
    nameEl.textContent = grp ? grp.name : '选择讨论组';
    trigger.title = grp ? `跨队讨论组：${grp.name}` : '';
  } else {
    const team = currentTeam();
    const peer = team && isPeerTeam(team);
    badgeEl.className = peer ? 'tag-soft tag-shared' : 'tag-soft';
    badgeEl.textContent = peer ? '平级' : '分工';
    nameEl.textContent = team ? team.name : '选择 Team';
    trigger.title = team ? (team.workspace ? `${team.name} — ${team.workspace}` : team.name) : '';
  }
}

function syncActiveDescendant(scroll = false) {
  const search = byId('switcher-search');
  const list = byId('switcher-list');
  if (!search || !list) return;
  const opts = list.querySelectorAll('[role="option"]');
  for (let i = 0; i < opts.length; i++) {
    const active = i === activeIndex;
    opts[i].classList.toggle('is-active', active);
    if (active && scroll) {
      opts[i].scrollIntoView({ block: 'nearest' });
    }
  }
  const activeItem = visibleItems[activeIndex];
  if (activeItem) {
    search.setAttribute('aria-activedescendant', activeItem.optId);
  } else {
    search.removeAttribute('aria-activedescendant');
  }
}

function renderList(preserveScroll = false) {
  const list = byId('switcher-list');
  if (!list) return;
  const prevScroll = preserveScroll ? list.scrollTop : 0;
  const prevActiveOpt = activeIndex >= 0 ? visibleItems[activeIndex]?.optId : null;

  const sections = buildGroups(session.snapshot, queryText);
  const sig = JSON.stringify({
    sections,
    viewKind: session.viewKind,
    selectedTeamId: session.selectedTeamId,
    selectedGroupId: session.selectedGroupId,
  });
  if (preserveScroll && list.dataset.sig === sig) {
    return;
  }
  list.dataset.sig = sig;
  visibleItems = [];

  if (!sections.length) {
    activeIndex = -1;
    list.replaceChildren(el('div', 'switcher-empty', queryText.trim() ? '没有匹配的 Team 或跨队讨论组' : '暂无 Team 或跨队讨论组'));
    syncActiveDescendant(false);
    return;
  }

  const frag = document.createDocumentFragment();
  for (const sec of sections) {
    const groupWrap = el('div', 'switcher-group');
    groupWrap.setAttribute('role', 'group');
    groupWrap.setAttribute('aria-labelledby', sec.id);
    const heading = el('div', 'switcher-group-title', sec.label);
    heading.id = sec.id;
    groupWrap.append(heading);

    for (const item of sec.items) {
      const idx = visibleItems.length;
      visibleItems.push(item);
      const isSelected = (item.kind === session.viewKind) && (
        item.kind === 'group' ? item.id === session.selectedGroupId : item.id === session.selectedTeamId
      );
      const opt = el('div', isSelected ? 'switcher-option is-selected' : 'switcher-option');
      opt.id = item.optId;
      opt.setAttribute('role', 'option');
      opt.setAttribute('aria-selected', String(isSelected));
      opt.dataset.index = String(idx);

      const left = el('div', 'switcher-opt-main');
      const top = el('div', 'switcher-opt-top');
      top.append(el('span', 'switcher-opt-name', item.name));
      if (item.hasAlert) {
        const alertDot = el('span', 'switcher-alert-dot');
        alertDot.title = '磁盘规范文件有外部改动';
        top.append(alertDot);
      }
      left.append(top);
      if (item.sub) {
        left.append(el('div', 'switcher-opt-sub', item.sub));
      }

      const right = el('div', 'switcher-opt-meta');
      if (item.pending > 0) {
        right.append(el('span', 'tab-dot', String(item.pending)));
      }
      right.append(el('span', 'switcher-opt-count', item.onlineText));

      opt.append(left, right);
      opt.addEventListener('mouseenter', () => {
        activeIndex = idx;
        syncActiveDescendant(false);
      });
      opt.addEventListener('mousedown', e => {
        e.preventDefault();
      });
      opt.addEventListener('click', () => {
        selectItem(item);
      });
      groupWrap.append(opt);
    }
    frag.append(groupWrap);
  }
  list.replaceChildren(frag);
  if (preserveScroll) {
    list.scrollTop = prevScroll;
  }

  if (prevActiveOpt) {
    const found = visibleItems.findIndex(it => it.optId === prevActiveOpt);
    activeIndex = found >= 0 ? found : 0;
  } else {
    const curIdx = visibleItems.findIndex(it =>
      it.kind === session.viewKind && (it.kind === 'group' ? it.id === session.selectedGroupId : it.id === session.selectedTeamId)
    );
    activeIndex = curIdx >= 0 ? curIdx : 0;
  }
  syncActiveDescendant(!preserveScroll);
}

function selectItem(item) {
  if (!item) return;
  closeSwitcher(true);
  callbacks.onSelect(item.kind, item.id);
}

export function isSwitcherOpen() {
  return isOpen;
}

export function openSwitcher() {
  const popover = byId('switcher-popover');
  const trigger = byId('switcher-trigger');
  const search = byId('switcher-search');
  if (!popover || !trigger || !search) return;
  isOpen = true;
  queryText = '';
  search.value = '';
  popover.hidden = false;
  trigger.setAttribute('aria-expanded', 'true');
  search.setAttribute('aria-expanded', 'true');
  renderList(false);
  search.focus();
}

export function closeSwitcher(restoreFocus = false) {
  const popover = byId('switcher-popover');
  const trigger = byId('switcher-trigger');
  const search = byId('switcher-search');
  if (!popover || !trigger || !search) return;
  if (!isOpen) return;
  isOpen = false;
  if (restoreFocus && popover.contains(document.activeElement)) {
    trigger.focus();
  }
  popover.hidden = true;
  trigger.setAttribute('aria-expanded', 'false');
  search.setAttribute('aria-expanded', 'false');
  if (restoreFocus && document.activeElement !== trigger) trigger.focus();
}

export function updateSwitcherData() {
  renderSwitcherTrigger();
  if (isOpen) {
    renderList(true);
  }
}

export function initSwitcherEvents({ onSelect, onCreateTeam, onCreateGroup }) {
  callbacks = { onSelect, onCreateTeam, onCreateGroup };

  const trigger = byId('switcher-trigger');
  const popover = byId('switcher-popover');
  const search = byId('switcher-search');

  trigger.addEventListener('click', () => {
    if (isOpen) closeSwitcher(false);
    else openSwitcher();
  });

  search.addEventListener('input', () => {
    queryText = search.value;
    activeIndex = 0;
    renderList(false);
  });

  search.addEventListener('keydown', event => {
    if (event.isComposing) return;
    if (event.key === 'ArrowDown') {
      event.preventDefault();
      if (visibleItems.length) {
        activeIndex = (activeIndex + 1) % visibleItems.length;
        syncActiveDescendant(true);
      }
    } else if (event.key === 'ArrowUp') {
      event.preventDefault();
      if (visibleItems.length) {
        activeIndex = (activeIndex - 1 + visibleItems.length) % visibleItems.length;
        syncActiveDescendant(true);
      }
    } else if (event.key === 'Enter') {
      event.preventDefault();
      if (visibleItems[activeIndex]) selectItem(visibleItems[activeIndex]);
    } else if (event.key === 'Escape') {
      event.preventDefault();
      closeSwitcher(true);
    }
  });

  popover.addEventListener('focusout', event => {
    if (!isOpen) return;
    const nextTarget = event.relatedTarget;
    if (nextTarget && (popover.contains(nextTarget) || trigger.contains(nextTarget))) return;
    closeSwitcher(false);
  });

  byId('switcher-new-team').addEventListener('click', () => {
    closeSwitcher(false);
    callbacks.onCreateTeam();
  });
  byId('switcher-new-group').addEventListener('click', () => {
    closeSwitcher(false);
    callbacks.onCreateGroup();
  });

  document.addEventListener('mousedown', event => {
    if (!isOpen) return;
    if (!popover.contains(event.target) && !trigger.contains(event.target)) {
      closeSwitcher(false);
    }
  });

  document.addEventListener('keydown', event => {
    if (event.isComposing) return;
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
      if (document.querySelector('dialog[open]')) return;
      event.preventDefault();
      if (isOpen) closeSwitcher(true);
      else openSwitcher();
    } else if (event.key === '/' && !event.ctrlKey && !event.metaKey && !event.altKey) {
      if (isOpen || isEditableOrDialogOpen(event.target)) return;
      event.preventDefault();
      openSwitcher();
    } else if (event.key === 'Escape' && isOpen) {
      event.preventDefault();
      closeSwitcher(true);
    }
  });
}
