import {
  PRODUCTS,
  ROLES,
  STATUS_LABELS,
  api,
  byId,
  currentGroup,
  el,
  flashButtonDone,
  handleError,
  isIssueStatus,
  isPendingStatus,
  session,
  setSelectOptions,
  shortenPath,
  syncIndicators,
  toast,
} from './core.js';
import { openBindDialog, openMemberDialog } from './members.js';

let groupMsgFilter = 'all';
let editingGroupId = null;
let addMenuOpen = false;
let refreshFn = () => Promise.resolve();
let onGroupCreatedOrArchived = () => {};

function closeAddMenu() {
  addMenuOpen = false;
  const menu = byId('group-add-menu');
  const btn = byId('group-add-team-btn');
  if (menu) menu.hidden = true;
  if (btn) btn.setAttribute('aria-expanded', 'false');
}

function makeSoloTeamProxy(teamEntry) {
  return {
    id: teamEntry.team_id,
    name: teamEntry.name,
    mode: 'solo',
    workspace: '',
    members: teamEntry.all_members || [],
    worktrees: [],
    roles: {},
  };
}

export function renderGroupSummary(group) {
  if (!group) return;
  byId('active-group-name').textContent = group.name;
  const noteEl = byId('active-group-note');
  noteEl.textContent = group.note || '轻量跨队沟通 · 点名发送 · 不改动任何团队工作区与分工';
  noteEl.title = group.note || '';

  byId('stat-online').textContent = `${group.online_count || 0}/${group.selected_count || 0}`;
  byId('metric-hooks-sep').hidden = true;
  byId('metric-hooks-wrap').hidden = true;
  byId('stat-queued').textContent = String(group.pending_count || 0);

  byId('badge-group-members').textContent = String(group.selected_count || 0);
  const qBadge = byId('badge-group-queued');
  const pending = group.pending_count || 0;
  qBadge.textContent = String(pending);
  qBadge.hidden = pending === 0;
}

function renderAddTeamMenu(group) {
  const menu = byId('group-add-menu');
  if (!menu) return;
  const joinedIds = new Set((group.teams || []).map(t => t.team_id));
  const availTeams = (session.snapshot?.teams || []).filter(t => !joinedIds.has(t.id));
  const availSolos = (session.snapshot?.solo_teams || []).filter(s => !joinedIds.has(s.team_id));

  const frag = document.createDocumentFragment();
  if (availTeams.length) {
    frag.append(el('div', 'menu-section-title', '已有 Team'));
    for (const t of availTeams) {
      const btn = el('button', 'menu-item');
      btn.type = 'button';
      const label = el('span', 'menu-item-name', t.name);
      const count = el('span', 'muted-label', `${(t.members || []).length} 人`);
      btn.append(label, count);
      btn.addEventListener('click', async () => {
        closeAddMenu();
        try {
          await api('/control/cross-group', { action: 'add_team', group_id: group.id, team_id: t.id });
          await refreshFn();
          toast(`已拉入团队「${t.name}」`);
        } catch (err) {
          handleError(err);
        }
      });
      frag.append(btn);
    }
  } else {
    frag.append(el('div', 'menu-empty', '全部已有 Team 均已加入'));
  }

  if (availSolos.length) {
    frag.append(el('div', 'menu-divider'));
    frag.append(el('div', 'menu-section-title', '已有独立单成员'));
    for (const s of availSolos) {
      const btn = el('button', 'menu-item');
      btn.type = 'button';
      btn.append(el('span', 'menu-item-name', s.name), el('span', 'tag-soft tag-shared', '单成员'));
      btn.addEventListener('click', async () => {
        closeAddMenu();
        try {
          await api('/control/cross-group', { action: 'add_team', group_id: group.id, team_id: s.team_id });
          await refreshFn();
          toast(`已拉入单成员「${s.name}」`);
        } catch (err) {
          handleError(err);
        }
      });
      frag.append(btn);
    }
  }

  frag.append(el('div', 'menu-divider'));
  const addSoloBtn = el('button', 'menu-item menu-item-accent', '＋ 添加单成员（作为单人团队接入）');
  addSoloBtn.type = 'button';
  addSoloBtn.addEventListener('click', () => {
    closeAddMenu();
    byId('solo-member-form').reset();
    byId('solo-member-error').textContent = '';
    byId('solo-member-dialog').showModal();
    byId('solo-name').focus();
  });
  frag.append(addSoloBtn);
  menu.replaceChildren(frag);
}

function buildSoloCard(group, teamEntry) {
  const card = el('article', 'surface-block group-team-card group-solo-card');
  const slot = (teamEntry.all_members || [])[0];
  const proxyTeam = makeSoloTeamProxy(teamEntry);

  const head = el('div', 'block-head');
  const headLeft = el('div', 'title-with-badge');
  const isBound = Boolean(slot && (slot.codex_bound || slot.window_bound || slot.desktop_bound || slot.acp_bound || slot.cli_bound));
  const dotClass = !slot ? 'dot'
    : slot.paused ? 'dot dot-danger'
    : slot.online ? 'dot dot-ok'
    : isBound ? 'dot dot-warn' : 'dot';
  headLeft.append(
    el('span', dotClass),
    el('h3', 'group-team-title', slot ? slot.name : teamEntry.name),
    el('span', 'tag-soft tag-shared', '独立单成员 · 单人团队'),
  );
  if (slot) {
    headLeft.append(el('span', 'muted-label', PRODUCTS[slot.product] || slot.product));
  }

  const actions = el('div', 'btn-group');
  if (slot) {
    const bindBtn = el('button', isBound ? 'btn-ghost btn-sm' : 'btn-tint btn-sm', isBound ? '换绑' : '绑定');
    bindBtn.type = 'button';
    bindBtn.addEventListener('click', () => openBindDialog(proxyTeam, slot));
    actions.append(bindBtn);

    if (isBound) {
      const unbindBtn = el('button', 'btn-ghost btn-sm', '解绑');
      unbindBtn.type = 'button';
      unbindBtn.addEventListener('click', async () => {
        if (!confirm(`确认解绑「${slot.name}」的当前原会话？解绑后将取消该席位尚未送达的排队消息。`)) return;
        unbindBtn.disabled = true;
        try {
          await api('/control/team', { action: 'unbind_member', team_id: teamEntry.team_id, member: slot.member });
          await refreshFn();
          toast(`${slot.name} 已解绑`, 'warn');
        } catch (err) {
          handleError(err);
        } finally {
          unbindBtn.disabled = false;
        }
      });
      actions.append(unbindBtn);
    }

    const pauseBtn = el('button', 'btn-ghost btn-sm', slot.paused ? '恢复' : '暂停');
    pauseBtn.type = 'button';
    pauseBtn.addEventListener('click', async () => {
      pauseBtn.disabled = true;
      try {
        await api('/control/pause', { member: slot.member, paused: !slot.paused });
        await refreshFn();
        toast(slot.paused ? `${slot.name} 已恢复` : `${slot.name} 已暂停`, slot.paused ? 'ok' : 'warn');
      } catch (err) {
        handleError(err);
      } finally {
        pauseBtn.disabled = false;
      }
    });
    actions.append(pauseBtn);

    const editBtn = el('button', 'btn-ghost btn-sm', '编辑');
    editBtn.type = 'button';
    editBtn.addEventListener('click', () => openMemberDialog(proxyTeam, slot));
    actions.append(editBtn);
  }

  const removeBtn = el('button', 'btn-danger-ghost btn-sm', '移出');
  removeBtn.type = 'button';
  removeBtn.addEventListener('click', async () => {
    if (!confirm(`确认将独立单成员「${teamEntry.name}」移出此跨队讨论组？若未加入其他讨论组将自动解绑归档。`)) return;
    removeBtn.disabled = true;
    try {
      await api('/control/cross-group', { action: 'remove_team', group_id: group.id, team_id: teamEntry.team_id });
      await refreshFn();
      toast(`已移出 ${teamEntry.name}`, 'warn');
    } catch (err) {
      handleError(err);
      removeBtn.disabled = false;
    }
  });
  actions.append(removeBtn);

  head.append(headLeft, actions);
  card.append(head);

  const body = el('div', 'block-body solo-card-body');
  const statusText = !slot ? '席位异常'
    : slot.paused ? '已暂停接收消息'
    : slot.online ? '在线 · 可直接参与跨队点名收发'
    : isBound ? '已绑定 · 当前离线'
    : '尚未绑定原会话，请点击右侧「绑定」完成接入';
  body.append(el('span', 'muted-label', statusText));
  if (slot) {
    body.append(el('code', 'mono-inline', `t:${teamEntry.team_id}/${slot.member}`));
  }
  card.append(body);
  return card;
}

function buildTeamCard(group, teamEntry) {
  const card = el('article', 'surface-block group-team-card');
  const head = el('div', 'block-head');
  const headLeft = el('div', 'title-with-badge');
  headLeft.append(
    el('h3', 'group-team-title', teamEntry.name),
    el('span', teamEntry.mode === 'peer' ? 'tag-soft tag-shared' : 'tag-soft', teamEntry.mode === 'peer' ? '平级' : '分工'),
  );
  if (teamEntry.workspace) {
    const pathSpan = el('span', 'muted-label mono-path', shortenPath(teamEntry.workspace, 36));
    pathSpan.title = teamEntry.workspace;
    headLeft.append(pathSpan);
  }

  const selectedSet = new Set(teamEntry.selected_members || []);
  const allMembers = teamEntry.all_members || [];
  const headRight = el('div', 'btn-group');
  headRight.append(el('span', 'muted-label', `已选 ${selectedSet.size}/${allMembers.length}`));

  const removeBtn = el('button', 'btn-danger-ghost btn-sm', '移出团队');
  removeBtn.type = 'button';
  removeBtn.addEventListener('click', async () => {
    if (!confirm(`确认将团队「${teamEntry.name}」移出本跨队讨论组？（不影响原 Team 运行，但会取消未送达的跨队排队消息）`)) return;
    removeBtn.disabled = true;
    try {
      await api('/control/cross-group', { action: 'remove_team', group_id: group.id, team_id: teamEntry.team_id });
      await refreshFn();
      toast(`已移出团队「${teamEntry.name}」`, 'warn');
    } catch (err) {
      handleError(err);
      removeBtn.disabled = false;
    }
  });
  headRight.append(removeBtn);
  head.append(headLeft, headRight);
  card.append(head);

  const body = el('div', 'block-body');
  if (!allMembers.length) {
    body.append(el('p', 'muted-label', '该 Team 暂无成员，请先在原 Team 中添加成员。'));
  } else {
    const grid = el('div', 'group-member-grid');
    for (const slot of allMembers) {
      const checked = selectedSet.has(slot.member);
      const item = el('label', checked ? 'group-member-chip is-checked' : 'group-member-chip');
      const cb = el('input');
      cb.type = 'checkbox';
      cb.checked = checked;
      const toggleKey = `${teamEntry.team_id}:${slot.member}`;
      cb.dataset.toggleKey = toggleKey;
      cb.addEventListener('change', async () => {
        const nextState = cb.checked;
        cb.disabled = true;
        try {
          await api('/control/cross-group', {
            action: 'toggle_member',
            group_id: group.id,
            team_id: teamEntry.team_id,
            member: slot.member,
            selected: nextState,
          });
          await refreshFn();
          toast(nextState ? `已勾选 ${slot.name}` : `已取消勾选 ${slot.name}`, nextState ? 'ok' : 'warn');
        } catch (err) {
          cb.checked = !nextState;
          handleError(err);
        } finally {
          const liveCb = byId('group-teams-list')?.querySelector(`input[data-toggle-key="${CSS.escape(toggleKey)}"]`);
          if (liveCb) {
            liveCb.disabled = false;
            liveCb.focus();
          } else {
            cb.disabled = false;
          }
        }
      });

      const isBound = Boolean(slot.codex_bound || slot.window_bound || slot.desktop_bound || slot.acp_bound || slot.cli_bound);
      const dotClass = slot.paused ? 'dot dot-danger'
        : slot.online ? 'dot dot-ok'
        : isBound ? 'dot dot-warn' : 'dot';

      const info = el('span', 'group-chip-info');
      const topLine = el('span', 'group-chip-top');
      topLine.append(el('span', dotClass), el('span', 'group-chip-name', slot.name));
      const subParts = [PRODUCTS[slot.product] || slot.product];
      if (teamEntry.mode === 'structured' && slot.role && ROLES[slot.role]) {
        subParts.push(ROLES[slot.role]);
      }
      info.append(topLine, el('span', 'group-chip-sub', subParts.join(' · ')));

      item.append(cb, info);
      grid.append(item);
    }
    body.append(grid);
  }
  card.append(body);
  return card;
}

export function renderGroupMembers(group) {
  if (!group) return;
  const wrap = byId('group-teams-list');
  const empty = byId('group-teams-empty');
  const teams = group.teams || [];
  empty.hidden = teams.length > 0;
  wrap.hidden = teams.length === 0;
  if (addMenuOpen) renderAddTeamMenu(group);

  const sig = JSON.stringify({ id: group.id, revision: group.revision, teams });
  if (wrap.dataset.sig === sig) return;
  wrap.dataset.sig = sig;

  wrap.replaceChildren(...teams.map(entry =>
    entry.is_solo ? buildSoloCard(group, entry) : buildTeamCard(group, entry)
  ));
}

export function renderGroupMessages(group) {
  if (!group) return;
  const activity = group.activity || [];
  const filtered = activity.filter(item => {
    if (groupMsgFilter === 'pending' && !isPendingStatus(item.status)) return false;
    if (groupMsgFilter === 'accepted' && item.status !== 'accepted' && item.status !== 'delivered') return false;
    if (groupMsgFilter === 'issue' && !isIssueStatus(item.status)) return false;
    return true;
  }).sort((a, b) => Number(isPendingStatus(b.status)) - Number(isPendingStatus(a.status)));

  const list = byId('group-messages-list');
  byId('group-messages-empty').hidden = filtered.length > 0;
  const sig = JSON.stringify(filtered);
  if (list.dataset.sig === sig) return;
  const openKeys = new Set(Array.from(list.querySelectorAll('details[open]'), n => n.dataset.key));
  list.dataset.sig = sig;

  list.replaceChildren(...filtered.map(rec => {
    const det = el('details', 'msg-item');
    det.dataset.key = rec.id;
    det.dataset.pending = String(isPendingStatus(rec.status));
    det.open = openKeys.has(rec.id);

    const sum = el('summary', 'msg-summary');
    const statusClass = (rec.status === 'delivered' || rec.status === 'accepted') ? 'tag-soft tag-ok'
      : isPendingStatus(rec.status) ? 'tag-soft tag-warn' : 'tag-soft';
    const fromLabel = rec.sender_team ? `${rec.sender_team} / ${rec.sender}` : rec.sender;
    const toLabel = rec.recipient_team ? `${rec.recipient_team} / ${rec.recipient}` : rec.recipient;
    sum.append(
      el('span', 'msg-route', `${fromLabel} → ${toLabel}`),
      el('span', 'msg-preview', (rec.body || '').replace(/\s+/g, ' ').slice(0, 80)),
      el('span', statusClass, STATUS_LABELS[rec.status] || rec.status),
    );

    const body = el('div', 'msg-body');
    body.append(el('p', '', rec.body || ''));
    const actions = el('div', 'msg-actions');
    const copyBtn = el('button', 'btn-ghost btn-sm', '复制');
    copyBtn.type = 'button';
    copyBtn.addEventListener('click', async () => {
      try {
        await navigator.clipboard.writeText(rec.body || '');
        flashButtonDone(copyBtn, '✓ 已复制');
        toast('已复制正文');
      } catch {
        toast('无法访问剪贴板', 'warn');
      }
    });
    actions.append(copyBtn);

    if (rec.status === 'queued' || rec.status === 'submitting') {
      const cancelBtn = el('button', 'btn-danger-ghost btn-sm', '取消送达');
      cancelBtn.type = 'button';
      cancelBtn.addEventListener('click', async () => {
        cancelBtn.disabled = true;
        try {
          const reply = await api('/control/message/cancel', { team_id: rec.recipient_team_id, id: rec.id });
          if (reply.cancel_requested) {
            await refreshFn();
            toast('已请求取消（等待外部投递结果）', 'warn');
            return;
          }
          await refreshFn();
          toast('已取消送达', 'warn');
        } catch (err) {
          handleError(err);
          cancelBtn.disabled = false;
        }
      });
      actions.append(cancelBtn);
    }

    body.append(actions);
    det.append(sum, body);
    return det;
  }));
}

export function openCreateGroupDialog(existing = null) {
  editingGroupId = existing ? existing.id : null;
  byId('create-group-title').textContent = existing ? '编辑跨队讨论组' : '新建跨队讨论组';
  byId('save-group-btn').textContent = existing ? '保存' : '创建';
  byId('group-name-input').value = existing?.name || '';
  byId('group-note-input').value = existing?.note || '';
  byId('create-group-error').textContent = '';
  byId('create-group-dialog').showModal();
  byId('group-name-input').focus();
}

export function initCrossGroupsEvents({ refresh, onSelectGroup, onArchived }) {
  refreshFn = refresh;
  onGroupCreatedOrArchived = onSelectGroup;

  const addBtn = byId('group-add-team-btn');
  const addMenu = byId('group-add-menu');
  addBtn.addEventListener('click', event => {
    event.stopPropagation();
    const grp = currentGroup();
    if (!grp) return;
    if (addMenuOpen) {
      closeAddMenu();
    } else {
      addMenuOpen = true;
      renderAddTeamMenu(grp);
      addMenu.hidden = false;
      addBtn.setAttribute('aria-expanded', 'true');
    }
  });

  byId('group-empty-add-team').addEventListener('click', () => addBtn.click());

  document.addEventListener('mousedown', event => {
    if (!addMenuOpen) return;
    if (!addMenu.contains(event.target) && !addBtn.contains(event.target)) {
      closeAddMenu();
    }
  });
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && addMenuOpen) {
      closeAddMenu();
      addBtn.focus();
    }
  });

  byId('group-edit-btn').addEventListener('click', () => {
    const grp = currentGroup();
    if (grp) openCreateGroupDialog(grp);
  });

  byId('group-archive-btn').addEventListener('click', async event => {
    const grp = currentGroup();
    if (!grp) return;
    if (!confirm(`确认解散跨队讨论组「${grp.name}」？\n已有业务 Team 不会受影响；仅为本讨论组创建的独立单成员会自动解绑并归档。`)) return;
    const btn = event.currentTarget;
    btn.disabled = true;
    try {
      await api('/control/cross-group', { action: 'archive', group_id: grp.id });
      await refreshFn(true);
      onArchived(grp.id);
      toast(`已解散讨论组「${grp.name}」`, 'warn');
    } catch (err) {
      handleError(err);
    } finally {
      btn.disabled = false;
    }
  });

  byId('create-group-form').addEventListener('submit', async event => {
    event.preventDefault();
    const btn = event.submitter;
    btn.disabled = true;
    byId('create-group-error').textContent = '';
    try {
      if (editingGroupId) {
        await api('/control/cross-group', {
          action: 'rename',
          group_id: editingGroupId,
          name: byId('group-name-input').value,
          note: byId('group-note-input').value,
        });
        byId('create-group-dialog').close();
        await refreshFn();
        toast('讨论组信息已更新');
      } else {
        const reply = await api('/control/cross-group', {
          action: 'create',
          name: byId('group-name-input').value,
          note: byId('group-note-input').value,
        });
        byId('create-group-dialog').close();
        onGroupCreatedOrArchived(reply.group_id);
        await refreshFn(true);
        toast('跨队讨论组已创建');
      }
    } catch (err) {
      handleError(err, byId('create-group-error'));
    } finally {
      btn.disabled = false;
    }
  });

  byId('solo-member-form').addEventListener('submit', async event => {
    event.preventDefault();
    const grp = currentGroup();
    if (!grp) return;
    const btn = event.submitter;
    btn.disabled = true;
    byId('solo-member-error').textContent = '';
    try {
      const reply = await api('/control/cross-group', {
        action: 'add_solo_member',
        group_id: grp.id,
        name: byId('solo-name').value,
        product: byId('solo-product').value,
      });
      byId('solo-member-dialog').close();
      await refreshFn(true);
      toast(`已添加独立单成员「${reply.name}」`);
      // Open bind dialog immediately so user can bind in one flow.
      const updatedGroup = currentGroup();
      const entry = (updatedGroup?.teams || []).find(t => t.team_id === reply.team_id);
      const slot = entry?.all_members?.[0];
      if (entry && slot) {
        openBindDialog(makeSoloTeamProxy(entry), slot);
      }
    } catch (err) {
      handleError(err, byId('solo-member-error'));
    } finally {
      btn.disabled = false;
    }
  });

  for (const pill of document.querySelectorAll('[data-group-filter]')) {
    pill.addEventListener('click', () => {
      groupMsgFilter = pill.dataset.groupFilter;
      for (const o of document.querySelectorAll('[data-group-filter]')) o.classList.toggle('active', o === pill);
      if (currentGroup()) renderGroupMessages(currentGroup());
    });
  }

  byId('open-group-send-msg').addEventListener('click', () => {
    const grp = currentGroup();
    if (!grp) return;
    const targets = [];
    for (const t of grp.teams || []) {
      const sel = new Set(t.selected_members || []);
      for (const m of t.all_members || []) {
        if (sel.has(m.member)) {
          targets.push([`t:${t.team_id}/${m.member}`, `${t.name} / ${m.name} (${PRODUCTS[m.product] || m.product})`]);
        }
      }
    }
    if (!targets.length) {
      toast('请先勾选至少一位进入讨论组的成员', 'warn');
      return;
    }
    setSelectOptions(byId('send-msg-to'), targets);
    byId('send-msg-form').dataset.groupId = String(grp.id);
    byId('send-msg-body').value = '';
    byId('send-msg-error').textContent = '';
    byId('send-msg-dialog').showModal();
    byId('send-msg-body').focus();
  });
}
