import {
  api,
  applyTheme,
  byId,
  currentGroup,
  currentTeam,
  el,
  handleError,
  initTheme,
  isPeerTeam,
  loadLastView,
  saveLastView,
  session,
  setConnection,
  stripLegacyHash,
  syncIndicators,
  toast,
} from './modules/core.js';
import {
  initMembersEvents,
  renderMembers,
  renderSummary,
  updateBindingLiveHint,
} from './modules/members.js';
import {
  initMessagesEvents,
  renderMessages,
  resetMessageMemberFilter,
} from './modules/messages.js';
import {
  initWorkspaceEvents,
  renderWorkspace,
  resetGitIdentityDirty,
} from './modules/workspace.js';
import {
  hasAgentsOverview,
  initDocsStudioEvents,
  loadDocsStudio,
  renderLeftRail,
  resetDocsOverview,
  selectAlertDoc,
  setActiveDocWorktree,
} from './modules/docs_studio.js';
import {
  initSwitcherEvents,
  updateSwitcherData,
} from './modules/switcher.js';
import {
  initCrossGroupsEvents,
  openCreateGroupDialog,
  renderGroupMembers,
  renderGroupMessages,
  renderGroupSummary,
} from './modules/cross_groups.js';

let newTeamMode = 'structured';

stripLegacyHash();
initTheme();

function switchTab(name, persist = true) {
  const team = currentTeam();
  const target = (team && isPeerTeam(team) && (name === 'docs' || name === 'workspace')) ? 'members' : name;
  session.activeTab = target;
  for (const btn of document.querySelectorAll('#main-tabs [role="tab"]')) {
    btn.setAttribute('aria-selected', String(btn.dataset.tab === target));
  }
  for (const panel of document.querySelectorAll('#workspace-shell .tab-panel')) {
    panel.hidden = panel.id !== `panel-${target}`;
  }
  if (persist) saveLastView();
  if (team) {
    renderVisibleTeamTab(team, false);
  }
  requestAnimationFrame(syncIndicators);
}

function switchGroupTab(name, persist = true) {
  const target = name === 'group-messages' ? 'group-messages' : 'group-members';
  session.groupTab = target;
  for (const btn of document.querySelectorAll('#group-tabs [role="tab"]')) {
    btn.setAttribute('aria-selected', String(btn.dataset.groupTab === target));
  }
  for (const panel of document.querySelectorAll('#group-shell .tab-panel')) {
    panel.hidden = panel.id !== `panel-${target}`;
  }
  if (persist) saveLastView();
  const grp = currentGroup();
  if (grp) {
    if (target === 'group-members') renderGroupMembers(grp);
    else renderGroupMessages(grp);
  }
  requestAnimationFrame(syncIndicators);
}

function renderVisibleTeamTab(team, forceInputs) {
  const tab = session.activeTab;
  if (tab === 'members') {
    renderMembers(team);
    session.dirtyTabs.delete('members');
  } else if (tab === 'workspace' && !isPeerTeam(team)) {
    const shouldForce = Boolean(forceInputs || session.forceWorkspaceReset);
    renderWorkspace(team, shouldForce);
    if (shouldForce) session.forceWorkspaceReset = false;
    session.dirtyTabs.delete('workspace');
  } else if (tab === 'messages') {
    renderMessages(team);
    session.dirtyTabs.delete('messages');
  } else if (tab === 'docs' && !isPeerTeam(team)) {
    if (forceInputs || session.dirtyTabs.has('docs') || !hasAgentsOverview()) {
      setActiveDocWorktree('');
      loadDocsStudio();
    } else {
      renderLeftRail(team);
    }
    session.dirtyTabs.delete('docs');
  }
}

function selectView(kind, id, desiredTab = null) {
  const changed = session.viewKind !== kind || (kind === 'group' ? session.selectedGroupId !== id : session.selectedTeamId !== id);
  session.viewKind = kind;
  if (kind === 'group') {
    session.selectedGroupId = id;
    if (desiredTab) session.groupTab = desiredTab;
  } else {
    session.selectedTeamId = id;
    if (desiredTab) session.activeTab = desiredTab;
  }
  if (changed) {
    resetMessageMemberFilter();
    resetDocsOverview();
    resetGitIdentityDirty();
    session.forceWorkspaceReset = true;
    session.dirtyTabs = new Set(['members', 'docs', 'workspace', 'messages', 'group-members', 'group-messages']);
  }
  saveLastView();
  if (session.snapshot) render(session.snapshot, true);
}

function resolveInitialOrValidSelection(teams, groups) {
  if (!session.initializedView) {
    session.initializedView = true;
    const saved = loadLastView();
    if (saved) {
      if (saved.kind === 'group' && groups.some(g => g.id === saved.id)) {
        session.viewKind = 'group';
        session.selectedGroupId = saved.id;
        session.groupTab = saved.tab;
        return;
      }
      if (saved.kind === 'team' && teams.some(t => t.id === saved.id)) {
        session.viewKind = 'team';
        session.selectedTeamId = saved.id;
        session.activeTab = saved.tab;
        return;
      }
    }
  }

  if (session.viewKind === 'group') {
    if (groups.some(g => g.id === session.selectedGroupId)) return;
    if (groups.length) {
      session.selectedGroupId = groups[0].id;
      return;
    }
    if (teams.length) {
      session.viewKind = 'team';
      session.selectedTeamId = teams[0].id;
      return;
    }
    session.selectedGroupId = null;
    session.selectedTeamId = null;
    return;
  }

  if (teams.some(t => t.id === session.selectedTeamId)) return;
  if (teams.length) {
    session.selectedTeamId = teams[0].id;
    return;
  }
  if (groups.length) {
    session.viewKind = 'group';
    session.selectedGroupId = groups[0].id;
    return;
  }
  session.selectedTeamId = null;
  session.selectedGroupId = null;
}

function renderExternalAlerts(alerts) {
  const bar = byId('external-alert-bar');
  const wrap = byId('external-alert-content');
  const sig = JSON.stringify(alerts || []);
  if (bar.dataset.sig === sig) return;
  bar.dataset.sig = sig;
  if (!alerts || !alerts.length) {
    bar.hidden = true;
    wrap.replaceChildren();
    return;
  }
  bar.hidden = false;
  const items = el('div', 'alert-bar-items');
  items.append(el('strong', '', '外部改动：'));
  for (const a of alerts) {
    let label;
    if (a.doc_key === 'agents_shared') {
      if (a.broken_count > 0) {
        label = `${a.team_name} · ★ 主项目共享规范（${a.broken_count} 棵成员异常）`;
      } else if (a.version_count >= 2) {
        label = `${a.team_name} · ★ 主项目共享规范（存在 ${a.version_count} 个不同版本 · ${a.shared_count} 棵树）`;
      } else {
        label = `${a.team_name} · ★ 主项目共享规范（外部修改 · ${a.shared_count} 棵树）`;
      }
    } else if (a.doc_key === 'agents') {
      label = `${a.team_name} · ${a.target || '总工作区'}`;
    } else {
      label = `${a.team_name} · ${a.doc_label}`;
    }
    const btn = el('button', 'alert-jump', `${label} →`);
    btn.type = 'button';
    btn.addEventListener('click', () => {
      selectAlertDoc(a.doc_key, a.target || '');
      selectView('team', a.team_id, 'docs');
      loadDocsStudio();
    });
    items.append(btn);
  }
  wrap.replaceChildren(items);
}

function render(data, forceInputs = false) {
  session.snapshot = data;
  renderExternalAlerts(data.alerts || []);

  const teams = data.teams || [];
  const groups = data.cross_groups || [];
  const prevKind = session.viewKind;
  const prevId = prevKind === 'group' ? session.selectedGroupId : session.selectedTeamId;

  resolveInitialOrValidSelection(teams, groups);

  const curId = session.viewKind === 'group' ? session.selectedGroupId : session.selectedTeamId;
  const selectionChanged = prevKind !== session.viewKind || prevId !== curId;
  if (selectionChanged) {
    saveLastView();
    resetGitIdentityDirty();
    session.forceWorkspaceReset = true;
    session.dirtyTabs = new Set(['members', 'docs', 'workspace', 'messages', 'group-members', 'group-messages']);
  }

  const hasAny = teams.length > 0 || groups.length > 0;
  byId('empty-state').hidden = hasAny;
  byId('workspace-shell').hidden = !hasAny || session.viewKind !== 'team';
  byId('group-shell').hidden = !hasAny || session.viewKind !== 'group';
  byId('header-metrics').hidden = !hasAny;

  updateSwitcherData();
  updateBindingLiveHint(data);

  if (!hasAny) return;

  if (session.viewKind === 'group') {
    const grp = currentGroup();
    if (!grp) return;
    renderGroupSummary(grp);
    switchGroupTab(session.groupTab, false);
    return;
  }

  const team = currentTeam();
  if (!team) return;
  renderSummary(team);
  if (isPeerTeam(team) && (session.activeTab === 'docs' || session.activeTab === 'workspace')) {
    session.activeTab = 'members';
    saveLastView();
  }
  for (const btn of document.querySelectorAll('#main-tabs [role="tab"]')) {
    btn.setAttribute('aria-selected', String(btn.dataset.tab === session.activeTab));
  }
  for (const panel of document.querySelectorAll('#workspace-shell .tab-panel')) {
    panel.hidden = panel.id !== `panel-${session.activeTab}`;
  }
  session.dirtyTabs.add('members');
  session.dirtyTabs.add('messages');
  if (!isPeerTeam(team)) {
    session.dirtyTabs.add('workspace');
    if (selectionChanged) session.dirtyTabs.add('docs');
  }
  renderVisibleTeamTab(team, forceInputs || selectionChanged);
  requestAnimationFrame(syncIndicators);
}

async function refresh(forceInputs = false) {
  const seq = ++session.pollSeq;
  try {
    const path = forceInputs ? '/control?force=1' : '/control';
    const data = await api(path);
    if (seq !== session.pollSeq) return;
    setConnection(true);
    render(data, forceInputs);
  } catch (err) {
    if (seq !== session.pollSeq) return;
    if (err.unauthorized) {
      session.memoryBearerToken = '';
      setConnection(false, err.message, true);
    } else {
      setConnection(false, '连不上本机 Hub，请确认服务已启动', false);
    }
  }
}

function setNewTeamMode(mode) {
  newTeamMode = mode === 'peer' ? 'peer' : 'structured';
  const peer = newTeamMode === 'peer';
  for (const btn of document.querySelectorAll('#new-team-mode-seg [data-team-mode]')) {
    btn.classList.toggle('active', btn.dataset.teamMode === newTeamMode);
  }
  byId('new-team-mode-hint').textContent = peer
    ? '跨项目平级沟通，不绑定工作区，不使用 Hook 注入团队身份。'
    : '绑定单一工作区，支持角色分工、Hook 注入与规范文档管理。';
  byId('new-team-workspace-field').hidden = peer;
  byId('new-team-workspace').required = !peer;
  byId('new-team-name').placeholder = '';
}

function openCreateTeamDialog(initialMode = 'structured') {
  byId('create-team-form').reset();
  setNewTeamMode(initialMode);
  byId('create-team-error').textContent = '';
  byId('create-team-dialog').showModal();
  byId('new-team-name').focus();
}

let renamingTeamId = null;

function openRenameTeamDialog(team) {
  if (!team) return;
  renamingTeamId = team.id;
  byId('rename-team-error').textContent = '';
  const input = byId('rename-team-name');
  input.value = team.name || '';
  byId('rename-team-dialog').showModal();
  input.focus();
  input.select();
}

async function runArchiveCurrentTeam(btn) {
  const team = currentTeam();
  if (!team) return;
  const hasHooks = Boolean(!isPeerTeam(team) && team.hooks?.deployed);
  const promptMsg = hasHooks
    ? `确认移除 Team「${team.name}」？\n系统将先预检可归档状态、撤销当前工作区的 Hook 配置，再归档此 Team。`
    : `确认移除 Team「${team.name}」？`;
  if (!confirm(promptMsg)) return;
  btn.disabled = true;
  let hooksRemoved = false;
  try {
    await api('/control/team', { action: 'archive_check', team_id: team.id });
    if (hasHooks) {
      await api('/control/project', { team_id: team.id, action: 'remove' });
      hooksRemoved = true;
    }
    await api('/control/team', { action: 'archive', team_id: team.id });
    resetDocsOverview();
    await refresh(true);
    toast(`已移除 ${team.name}`, 'warn');
  } catch (err) {
    if (hooksRemoved) {
      toast(`已撤销工作区 Hook，但归档被阻塞（${err.message}）。可稍后重试移除，或在「工作区」页重新部署 Hook。`, 'err');
    } else {
      handleError(err);
    }
    await refresh(true);
  } finally {
    btn.disabled = false;
  }
}

function bindGlobalEvents() {
  byId('theme-toggle').addEventListener('click', () => {
    const next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
    applyTheme(next, true);
  });

  window.addEventListener('resize', () => requestAnimationFrame(syncIndicators));

  byId('offline-retry-btn').addEventListener('click', () => refresh(true));
  byId('bearer-fallback-form').addEventListener('submit', event => {
    event.preventDefault();
    const input = byId('bearer-fallback-input');
    const tok = input.value.trim();
    if (!tok) return;
    session.memoryBearerToken = tok;
    input.value = '';
    refresh(true);
  });

  for (const tabBtn of document.querySelectorAll('#main-tabs [role="tab"]')) {
    tabBtn.addEventListener('click', () => switchTab(tabBtn.dataset.tab, true));
  }
  for (const tabBtn of document.querySelectorAll('#group-tabs [role="tab"]')) {
    tabBtn.addEventListener('click', () => switchGroupTab(tabBtn.dataset.groupTab, true));
  }

  for (const closeBtn of document.querySelectorAll('[data-close-dialog]')) {
    closeBtn.addEventListener('click', () => byId(closeBtn.dataset.closeDialog).close());
  }

  for (const btn of document.querySelectorAll('#new-team-mode-seg [data-team-mode]')) {
    btn.addEventListener('click', () => setNewTeamMode(btn.dataset.teamMode));
  }

  byId('open-create-team').addEventListener('click', () => openCreateTeamDialog('structured'));
  byId('empty-create-structured').addEventListener('click', () => openCreateTeamDialog('structured'));
  byId('empty-create-peer').addEventListener('click', () => openCreateTeamDialog('peer'));
  byId('empty-create-group').addEventListener('click', () => openCreateGroupDialog(null));
  byId('team-rename-btn').addEventListener('click', () => {
    const team = currentTeam();
    if (team) openRenameTeamDialog(team);
  });

  byId('rename-team-form').addEventListener('submit', async event => {
    event.preventDefault();
    if (!renamingTeamId) return;
    const btn = event.submitter;
    btn.disabled = true;
    byId('rename-team-error').textContent = '';
    try {
      await api('/control/team', {
        action: 'rename',
        team_id: renamingTeamId,
        name: byId('rename-team-name').value,
      });
      byId('rename-team-dialog').close();
      await refresh(true);
      toast('Team 名称已更新');
    } catch (err) {
      handleError(err, byId('rename-team-error'));
    } finally {
      btn.disabled = false;
    }
  });

  byId('create-team-form').addEventListener('submit', async event => {
    event.preventDefault();
    const btn = event.submitter;
    btn.disabled = true;
    byId('create-team-error').textContent = '';
    try {
      const payload = {
        action: 'create',
        mode: newTeamMode,
        name: byId('new-team-name').value,
      };
      if (newTeamMode === 'structured') {
        payload.workspace = byId('new-team-workspace').value;
      }
      const reply = await api('/control/team', payload);
      byId('create-team-dialog').close();
      selectView('team', reply.team_id, 'members');
      await refresh(true);
      toast(newTeamMode === 'peer' ? '无分工 Team 已创建' : '分工 Team 已创建');
    } catch (err) {
      handleError(err, byId('create-team-error'));
    } finally {
      btn.disabled = false;
    }
  });

  byId('archive-team').addEventListener('click', e => runArchiveCurrentTeam(e.currentTarget));
  byId('peer-archive-team').addEventListener('click', e => runArchiveCurrentTeam(e.currentTarget));

  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) refresh(false);
  });
}

bindGlobalEvents();
initSwitcherEvents({
  onSelect: (kind, id) => selectView(kind, id),
  onCreateTeam: () => openCreateTeamDialog('structured'),
  onCreateGroup: () => openCreateGroupDialog(null),
});
initMembersEvents({
  refresh,
  onSelectGroup: groupId => selectView('group', groupId, 'group-members'),
});
initMessagesEvents({ refresh });
initWorkspaceEvents({ refresh, onWorkspaceChanged: resetDocsOverview });
initDocsStudioEvents({ refresh });
initCrossGroupsEvents({
  refresh,
  onSelectGroup: groupId => selectView('group', groupId, 'group-members'),
  onArchived: () => {
    saveLastView();
  },
});

refresh(true);
setInterval(() => {
  if (!document.hidden) refresh(false);
}, 3500);
