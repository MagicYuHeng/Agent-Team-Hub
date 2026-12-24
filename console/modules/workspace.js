import {
  PRODUCTS,
  ROLES,
  api,
  byId,
  currentTeam,
  el,
  flashButtonDone,
  handleError,
  setSelectOptions,
  toast,
} from './core.js';

let ovTeamId = null;
let ovWorktree = '';
let ovSort = 'mtime';
let ovActiveTab = 'git';
let ovSelectedDirPath = '';
let ovLastData = null;

let gitIdentityDirty = false;
let workspacePathDirty = false;
let refreshFn = () => Promise.resolve();
let onWorkspaceReset = () => {};

export function resetGitIdentityDirty() {
  gitIdentityDirty = false;
  workspacePathDirty = false;
}

function formatSize(bytes) {
  if (!Number.isFinite(bytes) || bytes < 0) return '';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function formatShortTime(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso).slice(0, 19);
  const pad = n => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function serializeLabeledPaths(items) {
  return (items || []).map(item => {
    if (!item || !item.path) return '';
    const base = item.path.split('/').pop() || item.path;
    return item.label && item.label !== base ? `${item.label} | ${item.path}` : item.path;
  }).filter(Boolean).join('\n');
}

function parseLabeledLines(text) {
  return String(text || '').split(/\r?\n/).map(line => line.trim()).filter(Boolean);
}

function viewBadgeText(view) {
  if (!view || !view.configured) return '';
  if (view.mode === 'status_and_records') return view.status_file ? '进度+记录' : '记录目录';
  if (view.mode === 'status_only') return '单进度';
  if (view.doc_links?.length) return '已配文档';
  return '';
}

function syncConfigModeFields() {
  const mode = byId('wt-cfg-mode').value;
  byId('wt-cfg-status-wrap').hidden = mode === 'none';
  byId('wt-cfg-records-wrap').hidden = mode !== 'status_and_records';
  byId('wt-cfg-status-hint').textContent = mode === 'status_and_records'
    ? '可留空（例如根容器仅映射子目录记录）'
    : '单进度文件模式必填';
}

function switchOverviewTab(tab) {
  ovActiveTab = tab;
  for (const key of ['git', 'status', 'records', 'links', 'config']) {
    const btn = byId(`wt-tab-${key}`);
    const pane = byId(`wt-pane-${key}`);
    if (btn) btn.classList.toggle('active', key === tab);
    if (pane) pane.hidden = key !== tab;
  }
}

function renderGitPane(git) {
  const metaBox = byId('wt-git-meta');
  const dirtyWrap = byId('wt-git-dirty-wrap');
  const dirtyList = byId('wt-git-dirty-list');
  const commitsList = byId('wt-git-commits');
  const detailPre = byId('wt-git-commit-detail');
  detailPre.hidden = true;
  detailPre.textContent = '';

  if (!git?.is_git) {
    metaBox.replaceChildren(el('span', 'tag-soft', '非 Git 目录'));
    dirtyWrap.hidden = true;
    commitsList.replaceChildren(el('li', 'worktree-row', '当前目录未检测到 Git 仓库'));
    return;
  }

  const chips = [];
  if (git.branch) chips.push(el('span', 'tag-soft', git.branch));
  if (git.head) chips.push(el('span', 'tag-soft', git.head));
  if (git.dirty) {
    const parts = [];
    if (git.modified_count) parts.push(`${git.modified_count} 修改`);
    if (git.untracked_count) parts.push(`${git.untracked_count} 未跟踪`);
    chips.push(el('span', 'tag-soft tag-warn', parts.join(' · ') || '工作树有改动'));
  } else {
    chips.push(el('span', 'tag-soft', '工作树干净'));
  }
  for (const marker of (git.in_progress || [])) {
    chips.push(el('span', 'tag-soft tag-warn', `进行中: ${marker}`));
  }
  metaBox.replaceChildren(...chips);

  const dirtyItems = git.dirty_preview || [];
  if (dirtyItems.length) {
    dirtyWrap.hidden = false;
    dirtyWrap.open = false;
    const totalDirty = (git.modified_count || 0) + (git.untracked_count || 0);
    byId('wt-git-dirty-summary').textContent = totalDirty > dirtyItems.length
      ? `查看未提交文件（显示前 ${dirtyItems.length} / 共 ${totalDirty} 项）`
      : `查看未提交文件（${totalDirty} 项）`;
    dirtyList.replaceChildren(...dirtyItems.map(item => {
      const li = el('li', 'worktree-row');
      const info = el('div', 'worktree-info');
      info.append(el('span', 'tag-soft', item.status), el('span', 'mono-path', ` ${item.path}`));
      li.append(info);
      return li;
    }));
  } else {
    dirtyWrap.hidden = true;
    dirtyList.replaceChildren();
  }

  const commits = git.commits || [];
  if (!commits.length) {
    commitsList.replaceChildren(el('li', 'worktree-row', '暂无 Git 提交记录'));
    return;
  }
  commitsList.replaceChildren(...commits.map(c => {
    const li = el('li', 'worktree-row');
    const info = el('div', 'worktree-info');
    const head = el('div', 'worktree-name');
    head.append(el('span', 'worktree-branch', c.short_sha), el('span', '', c.subject || '(无提交说明)'));
    info.append(head, el('div', 'muted-label', `${c.author || '-'} · ${formatShortTime(c.date)}`));
    const btn = el('button', 'btn-ghost btn-sm', '详情');
    btn.type = 'button';
    btn.addEventListener('click', async () => {
      btn.disabled = true;
      try {
        const res = await api('/control/worktree-overview', {
          team_id: ovTeamId, worktree: ovWorktree, sort: ovSort, commit_sha: c.sha,
        });
        detailPre.textContent = res.git?.selected_commit?.detail || '';
        detailPre.hidden = !detailPre.textContent;
        if (!detailPre.hidden) detailPre.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      } catch (err) {
        handleError(err);
      } finally {
        btn.disabled = false;
      }
    });
    li.append(info, btn);
    return li;
  }));
}

function buildDocMetaChips(doc, relPath) {
  const chips = [el('span', 'mono-path', relPath || doc?.path || '')];
  if (doc?.updated_at) chips.push(el('span', 'muted-label', formatShortTime(doc.updated_at)));
  if (doc?.size) chips.push(el('span', 'muted-label', formatSize(doc.size)));
  const meta = doc?.meta || {};
  for (const key of ['status', 'branch', 'updated_at', 'date']) {
    if (meta[key]) chips.push(el('span', 'tag-soft', `${key}: ${meta[key]}`));
  }
  if (doc?.truncated) chips.push(el('span', 'tag-soft tag-warn', '仅展示前 64 KB'));
  return chips;
}

function renderStatusPane(statusDoc) {
  const metaBox = byId('wt-status-meta');
  const pre = byId('wt-status-content');
  if (!statusDoc) {
    metaBox.replaceChildren();
    pre.textContent = '当前工作树未配置进度文件。';
    return;
  }
  if (statusDoc.error) {
    metaBox.replaceChildren(el('span', 'mono-path', statusDoc.path), el('span', 'tag-soft tag-warn', statusDoc.error));
    pre.textContent = statusDoc.error;
    return;
  }
  if (!statusDoc.exists) {
    metaBox.replaceChildren(el('span', 'mono-path', statusDoc.path), el('span', 'tag-soft', '文件尚不存在'));
    pre.textContent = `未找到已配置的进度文件：${statusDoc.path}`;
    return;
  }
  if (statusDoc.binary) {
    metaBox.replaceChildren(...buildDocMetaChips(statusDoc, statusDoc.path), el('span', 'tag-soft tag-warn', '二进制文件'));
    pre.textContent = '该文件为二进制内容，无法文本预览。';
    return;
  }
  metaBox.replaceChildren(...buildDocMetaChips(statusDoc, statusDoc.path));
  pre.textContent = statusDoc.content || '（空文件）';
}

function renderRecordsPane(recordGroups) {
  const dirBar = byId('wt-records-dir-bar');
  const list = byId('wt-records-list');
  const recMeta = byId('wt-record-meta');
  const recPre = byId('wt-record-content');
  recMeta.hidden = true;
  recPre.hidden = true;
  recPre.textContent = '';

  byId('wt-sort-mtime').classList.toggle('active', ovSort === 'mtime');
  byId('wt-sort-name').classList.toggle('active', ovSort === 'name');

  const groups = recordGroups || [];
  if (!groups.length) {
    dirBar.replaceChildren();
    list.replaceChildren(el('li', 'worktree-row', '当前工作树未配置记录目录'));
    return;
  }

  if (!groups.some(g => g.path === ovSelectedDirPath)) {
    ovSelectedDirPath = groups[0].path;
  }
  const activeGroup = groups.find(g => g.path === ovSelectedDirPath) || groups[0];

  const barItems = [];
  if (groups.length > 1) {
    for (const g of groups) {
      const btn = el('button', `btn-ghost btn-sm${g.path === activeGroup.path ? ' active' : ''}`, `${g.label} (${g.total_count})`);
      btn.type = 'button';
      btn.addEventListener('click', () => {
        ovSelectedDirPath = g.path;
        renderRecordsPane(groups);
      });
      barItems.push(btn);
    }
  } else {
    barItems.push(el('span', 'tag-soft', activeGroup.label));
    barItems.push(el('span', 'mono-path', activeGroup.path));
  }
  if (activeGroup.truncated) {
    barItems.push(el('span', 'muted-label', `显示前 ${activeGroup.entries.length} / 共 ${activeGroup.total_count} 条`));
  } else if (activeGroup.exists) {
    barItems.push(el('span', 'muted-label', `共 ${activeGroup.total_count} 条`));
  }
  dirBar.replaceChildren(...barItems);

  if (activeGroup.error) {
    list.replaceChildren(el('li', 'worktree-row', `读取受限：${activeGroup.error}`));
    return;
  }
  if (!activeGroup.exists) {
    list.replaceChildren(el('li', 'worktree-row', `目录尚不存在：${activeGroup.path}`));
    return;
  }
  if (!activeGroup.entries?.length) {
    list.replaceChildren(el('li', 'worktree-row', `目录「${activeGroup.path}」暂无可预览的 Markdown/文本记录`));
    return;
  }

  list.replaceChildren(...activeGroup.entries.map(item => {
    const li = el('li', 'worktree-row');
    const info = el('div', 'worktree-info');
    info.append(
      el('div', 'worktree-name', item.title || item.name),
      el('div', 'muted-label', `${item.entry} · ${formatShortTime(item.updated_at)} · ${formatSize(item.size)}`),
    );
    const btn = el('button', 'btn-ghost btn-sm', '查看');
    btn.type = 'button';
    btn.addEventListener('click', async () => {
      btn.disabled = true;
      try {
        const res = await api('/control/worktree-overview', {
          team_id: ovTeamId,
          worktree: ovWorktree,
          sort: ovSort,
          read_target: { kind: 'record', dir_path: activeGroup.path, entry: item.entry },
        });
        const doc = res.selected_doc;
        if (doc) {
          recMeta.replaceChildren(...buildDocMetaChips(doc, doc.path));
          recMeta.hidden = false;
          recPre.textContent = doc.binary ? '该文件为二进制内容，无法文本预览。' : (doc.content || '（空文件）');
          recPre.hidden = false;
          recPre.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        }
      } catch (err) {
        handleError(err);
      } finally {
        btn.disabled = false;
      }
    });
    li.append(info, btn);
    return li;
  }));
}

function renderLinksPane(docLinks) {
  const list = byId('wt-links-list');
  const linkMeta = byId('wt-link-meta');
  const linkPre = byId('wt-link-content');
  linkMeta.hidden = true;
  linkPre.hidden = true;
  linkPre.textContent = '';

  const links = docLinks || [];
  if (!links.length) {
    list.replaceChildren(el('li', 'worktree-row', '当前工作树未配置规则或文档入口'));
    return;
  }
  list.replaceChildren(...links.map(item => {
    const li = el('li', 'worktree-row');
    const info = el('div', 'worktree-info');
    const head = el('div', 'worktree-name');
    head.append(el('span', '', item.label));
    if (item.error) head.append(el('span', 'tag-soft tag-warn', item.error));
    else if (!item.exists) head.append(el('span', 'tag-soft', '不存在'));
    const sub = item.exists
      ? `${item.path} · ${formatShortTime(item.updated_at)} · ${formatSize(item.size)}`
      : item.path;
    info.append(head, el('div', 'muted-label', sub));

    const btn = el('button', 'btn-ghost btn-sm', '查看');
    btn.type = 'button';
    btn.disabled = !item.exists || Boolean(item.error);
    btn.addEventListener('click', async () => {
      btn.disabled = true;
      try {
        const res = await api('/control/worktree-overview', {
          team_id: ovTeamId,
          worktree: ovWorktree,
          sort: ovSort,
          read_target: { kind: 'link', path: item.path },
        });
        const doc = res.selected_doc;
        if (doc) {
          linkMeta.replaceChildren(...buildDocMetaChips(doc, doc.path));
          linkMeta.hidden = false;
          linkPre.textContent = doc.binary ? '该文件为二进制内容，无法文本预览。' : (doc.content || '（空文件）');
          linkPre.hidden = false;
          linkPre.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        }
      } catch (err) {
        handleError(err);
      } finally {
        btn.disabled = false;
      }
    });
    li.append(info, btn);
    return li;
  }));
}

function populateConfigForm(team, worktree, view) {
  const cfg = view || { mode: 'none', status_file: '', records_dirs: [], doc_links: [] };
  byId('wt-cfg-mode').value = cfg.mode || 'none';
  byId('wt-cfg-status-file').value = cfg.status_file || '';
  byId('wt-cfg-records-dirs').value = serializeLabeledPaths(cfg.records_dirs);
  byId('wt-cfg-doc-links').value = serializeLabeledPaths(cfg.doc_links);
  byId('wt-cfg-error').textContent = '';
  syncConfigModeFields();

  const siblings = (team?.worktrees || []).filter(wt => wt.relative !== worktree);
  const copyWrap = byId('wt-cfg-copy-wrap');
  const copyBox = byId('wt-cfg-copy-checks');
  if (!siblings.length) {
    copyWrap.hidden = true;
    copyBox.replaceChildren();
  } else {
    copyWrap.hidden = false;
    copyBox.replaceChildren(...siblings.map(wt => {
      const label = el('label', 'check-inline');
      const cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.value = wt.relative;
      label.append(cb, el('span', '', wt.is_root ? '总工作区' : wt.relative));
      return label;
    }));
  }
}

function renderOverviewData(team, data, preferredTab = null) {
  ovLastData = data;
  const view = data.view || { mode: 'none', status_file: '', records_dirs: [], doc_links: [] };
  const hasStatus = Boolean(data.status_doc);
  const hasRecords = Boolean(data.record_groups?.length);
  const hasLinks = Boolean(data.doc_links?.length);

  byId('wt-tab-status').hidden = !hasStatus;
  byId('wt-tab-records').hidden = !hasRecords;
  byId('wt-tab-links').hidden = !hasLinks;

  renderGitPane(data.git);
  renderStatusPane(data.status_doc);
  renderRecordsPane(data.record_groups);
  renderLinksPane(data.doc_links);
  populateConfigForm(team, data.worktree, view);

  let nextTab = preferredTab || ovActiveTab || 'git';
  if (nextTab === 'status' && !hasStatus) nextTab = 'git';
  if (nextTab === 'records' && !hasRecords) nextTab = 'git';
  if (nextTab === 'links' && !hasLinks) nextTab = 'git';
  switchOverviewTab(nextTab);
}

async function fetchAndRenderOverview(team, worktree, { preferredTab = null, openModal = false } = {}) {
  ovTeamId = team.id;
  ovWorktree = worktree;
  byId('wt-overview-title').textContent = `工作树概览 · ${worktree || '总工作区'}`;
  try {
    const data = await api('/control/worktree-overview', {
      team_id: team.id,
      worktree,
      sort: ovSort,
    });
    renderOverviewData(team, data, preferredTab);
    if (openModal && !byId('worktree-overview-dialog').open) {
      byId('worktree-overview-dialog').showModal();
    }
  } catch (err) {
    handleError(err);
  }
}

export function renderWorkspace(team, forceInputs = false) {
  const wsInput = byId('workspace-input');
  if ((forceInputs && !workspacePathDirty) || (!workspacePathDirty && document.activeElement !== wsInput)) {
    wsInput.value = team.workspace || '';
  }
  const hasSavedGit = Boolean(team.git_author_name && team.git_author_email);
  const currentGitEl = byId('git-identity-current');
  if (hasSavedGit) {
    currentGitEl.className = 'saved-identity-text';
    currentGitEl.textContent = `${team.git_author_name} <${team.git_author_email}>`;
  } else {
    currentGitEl.className = 'muted-label';
    currentGitEl.textContent = '当前未配置 Git 提交身份';
  }
  byId('clear-git-identity').hidden = !hasSavedGit;
  byId('save-git-identity-btn').textContent = hasSavedGit ? '替换' : '保存身份';

  if (forceInputs && !gitIdentityDirty) {
    byId('git-author-name').value = team.git_author_name || '';
    byId('git-author-email').value = team.git_author_email || '';
  }
  for (const product of Object.keys(PRODUCTS)) {
    const select = byId('role-' + product);
    if (forceInputs || document.activeElement !== select) {
      setSelectOptions(select, Object.entries(ROLES), team.roles?.[product]);
    }
  }

  const deployed = Boolean(team.hooks?.deployed);
  byId('install-hooks').hidden = deployed;
  byId('sync-hooks').hidden = !deployed;
  byId('remove-hooks').hidden = !deployed;

  const obsBar = byId('hook-observed-bar');
  const obsSig = JSON.stringify(team.hooks || {});
  if (obsBar.dataset.sig !== obsSig) {
    obsBar.dataset.sig = obsSig;
    obsBar.replaceChildren(
      ...Object.entries(PRODUCTS).map(([key, label]) => {
        const seen = team.hooks?.observed?.[key];
        const wrap = el('span', 'hook-item');
        wrap.append(
          el('span', seen ? 'dot dot-ok' : deployed ? 'dot dot-warn' : 'dot'),
          el('span', '', !deployed ? `${label} 未部署` : seen ? `${label} · ${seen}` : `${label} 待触发`),
        );
        return wrap;
      }),
    );
  }

  const wtList = byId('worktree-list');
  const worktrees = team.worktrees || [];
  const wtSig = JSON.stringify(worktrees);
  if (wtList.dataset.sig !== wtSig) {
    wtList.dataset.sig = wtSig;
    if (!worktrees.length) {
      wtList.replaceChildren(el('li', 'worktree-row', '请先配置工作区路径'));
    } else {
      wtList.replaceChildren(...worktrees.map(wt => {
        const li = el('li', 'worktree-row');
        const info = el('div', 'worktree-info');
        const title = el('div', 'worktree-name');
        title.append(el('span', '', wt.is_root ? '总工作区' : wt.relative));
        if (wt.branch && wt.branch !== wt.relative) {
          title.append(el('span', 'worktree-branch', wt.branch));
        }
        const badge = viewBadgeText(wt.view);
        if (badge) {
          title.append(el('span', 'tag-soft', badge));
        }
        info.append(title, el('div', 'mono-path', wt.path));

        const badges = el('div', 'worktree-badges');
        const ovBtn = el('button', 'btn-ghost btn-sm', '概览');
        ovBtn.type = 'button';
        ovBtn.addEventListener('click', () => {
          ovSelectedDirPath = '';
          fetchAndRenderOverview(team, wt.relative, { preferredTab: 'git', openModal: true });
        });
        badges.append(ovBtn);

        const status = el('span', 'hook-item');
        if (wt.up_to_date) status.append(el('span', 'dot dot-ok'), el('span', '', '已同步'));
        else if (wt.deployed) status.append(el('span', 'dot dot-warn'), el('span', '', '需同步'));
        else status.append(el('span', 'dot'), el('span', 'muted-label', '未部署'));
        badges.append(status);
        li.append(info, badges);
        return li;
      }));
    }
  }
}

function currentWorkspacePayload(team) {
  return {
    action: 'workspace', team_id: team.id, workspace: byId('workspace-input').value,
    roles: Object.fromEntries(Object.keys(PRODUCTS).map(p => [p, byId('role-' + p).value])),
  };
}

async function detectAndFillGitIdentity(sourceKey) {
  const team = currentTeam();
  if (!team) return;
  byId('git-identity-error').textContent = '';
  try {
    const info = await api('/control/git-identity/detect', { team_id: team.id });
    const found = info[sourceKey];
    if (!found) {
      toast(sourceKey === 'gh' ? '未检测到 gh 身份' : '未读到仓库 git config', 'warn');
      return;
    }
    gitIdentityDirty = true;
    byId('git-author-name').value = found.name;
    byId('git-author-email').value = found.email;
    toast(`已填入 ${sourceKey} 身份，点击保存生效`);
  } catch (err) {
    handleError(err, byId('git-identity-error'));
  }
}

async function runProjectHookAction(btn, action, doneMsg) {
  const team = currentTeam();
  if (!team) return;
  btn.disabled = true;
  byId('workspace-error').textContent = '';
  try {
    if (action === 'install') await api('/control/team', currentWorkspacePayload(team));
    await api('/control/project', { team_id: team.id, action });
    await refreshFn(true);
    toast(doneMsg);
  } catch (err) {
    handleError(err, byId('workspace-error'));
  } finally {
    btn.disabled = false;
  }
}

export function initWorkspaceEvents({ refresh, onWorkspaceChanged }) {
  refreshFn = refresh;
  onWorkspaceReset = onWorkspaceChanged || (() => {});

  for (const tabBtn of document.querySelectorAll('[data-wt-tab]')) {
    tabBtn.addEventListener('click', () => switchOverviewTab(tabBtn.dataset.wtTab));
  }

  for (const sortBtn of document.querySelectorAll('[data-wt-sort]')) {
    sortBtn.addEventListener('click', async () => {
      const nextSort = sortBtn.dataset.wtSort;
      if (nextSort === ovSort || ovTeamId === null) return;
      ovSort = nextSort;
      const team = currentTeam();
      if (team && team.id === ovTeamId) {
        await fetchAndRenderOverview(team, ovWorktree, { preferredTab: 'records' });
      }
    });
  }

  byId('wt-overview-refresh').addEventListener('click', async () => {
    const team = currentTeam();
    if (!team || team.id !== ovTeamId) return;
    await fetchAndRenderOverview(team, ovWorktree, { preferredTab: ovActiveTab });
    toast('已刷新工作树概览');
  });

  byId('wt-cfg-mode').addEventListener('change', syncConfigModeFields);

  byId('wt-cfg-preset-ai').addEventListener('click', () => {
    byId('wt-cfg-mode').value = 'status_and_records';
    byId('wt-cfg-status-file').value = '.ai/CURRENT.md';
    byId('wt-cfg-records-dirs').value = '交接日志 | .ai/handoffs';
    byId('wt-cfg-error').textContent = '';
    syncConfigModeFields();
    toast('已填入 .ai 预设，点击保存配置生效');
  });

  byId('wt-cfg-reset').addEventListener('click', async event => {
    const team = currentTeam();
    if (!team || ovTeamId !== team.id) return;
    const btn = event.currentTarget;
    btn.disabled = true;
    byId('wt-cfg-error').textContent = '';
    try {
      await api('/control/worktree-view', {
        action: 'reset',
        team_id: team.id,
        worktree: ovWorktree,
      });
      await refreshFn(false);
      await fetchAndRenderOverview(currentTeam() || team, ovWorktree, { preferredTab: 'git' });
      toast('已重置为仅展示 Git 活动');
    } catch (err) {
      handleError(err, byId('wt-cfg-error'));
    } finally {
      btn.disabled = false;
    }
  });

  byId('wt-view-config-form').addEventListener('submit', async event => {
    event.preventDefault();
    const team = currentTeam();
    if (!team || ovTeamId !== team.id) return;
    const btn = byId('wt-cfg-save');
    btn.disabled = true;
    byId('wt-cfg-error').textContent = '';
    const copyTo = Array.from(byId('wt-cfg-copy-checks').querySelectorAll('input[type="checkbox"]:checked'))
      .map(cb => cb.value);
    try {
      const res = await api('/control/worktree-view', {
        action: 'save',
        team_id: team.id,
        worktree: ovWorktree,
        mode: byId('wt-cfg-mode').value,
        status_file: byId('wt-cfg-status-file').value,
        records_dirs: parseLabeledLines(byId('wt-cfg-records-dirs').value),
        doc_links: parseLabeledLines(byId('wt-cfg-doc-links').value),
        copy_to: copyTo,
      });
      await refreshFn(false);
      const nextTab = res.view?.status_file ? 'status'
        : res.view?.records_dirs?.length ? 'records'
        : res.view?.doc_links?.length ? 'links'
        : 'git';
      await fetchAndRenderOverview(currentTeam() || team, ovWorktree, { preferredTab: nextTab });
      toast(res.copied?.length ? `配置已保存并复制到 ${res.copied.length} 个工作树` : '工作树映射配置已保存');
    } catch (err) {
      handleError(err, byId('wt-cfg-error'));
    } finally {
      btn.disabled = false;
    }
  });

  byId('workspace-input').addEventListener('input', () => { workspacePathDirty = true; });
  byId('workspace-path-form').addEventListener('submit', async event => {
    event.preventDefault();
    const team = currentTeam();
    if (!team) return;
    const btn = event.submitter;
    btn.disabled = true;
    byId('workspace-error').textContent = '';
    try {
      await api('/control/team', currentWorkspacePayload(team));
      workspacePathDirty = false;
      onWorkspaceReset();
      await refreshFn(true);
      flashButtonDone(btn, '✓ 已保存');
      toast('路径已更新');
    } catch (err) {
      handleError(err, byId('workspace-error'));
    } finally {
      btn.disabled = false;
    }
  });

  byId('git-author-name').addEventListener('input', () => { gitIdentityDirty = true; });
  byId('git-author-email').addEventListener('input', () => { gitIdentityDirty = true; });
  byId('detect-gh-identity').addEventListener('click', () => detectAndFillGitIdentity('gh'));
  byId('detect-git-identity').addEventListener('click', () => detectAndFillGitIdentity('git'));

  byId('clear-git-identity').addEventListener('click', async event => {
    const team = currentTeam();
    if (!team) return;
    if (!confirm('确认移除当前保存的 Git 提交身份？')) return;
    const btn = event.currentTarget;
    btn.disabled = true;
    byId('git-identity-error').textContent = '';
    try {
      await api('/control/team', {
        action: 'git_identity', team_id: team.id,
        git_author_name: '', git_author_email: '',
      });
      gitIdentityDirty = false;
      await refreshFn(true);
      toast('已移除 Git 提交身份', 'warn');
    } catch (err) {
      handleError(err, byId('git-identity-error'));
    } finally {
      btn.disabled = false;
    }
  });

  byId('git-identity-form').addEventListener('submit', async event => {
    event.preventDefault();
    const team = currentTeam();
    if (!team) return;
    const btn = event.submitter;
    btn.disabled = true;
    byId('git-identity-error').textContent = '';
    try {
      const hadSaved = Boolean(team.git_author_name && team.git_author_email);
      await api('/control/team', {
        action: 'git_identity', team_id: team.id,
        git_author_name: byId('git-author-name').value, git_author_email: byId('git-author-email').value,
      });
      gitIdentityDirty = false;
      await refreshFn(true);
      flashButtonDone(btn, hadSaved ? '✓ 已替换' : '✓ 已保存');
      toast(hadSaved ? 'Git 身份已替换' : 'Git 身份已保存');
    } catch (err) {
      handleError(err, byId('git-identity-error'));
    } finally {
      btn.disabled = false;
    }
  });

  byId('defaults-form').addEventListener('submit', async event => {
    event.preventDefault();
    const team = currentTeam();
    if (!team) return;
    const btn = event.submitter;
    btn.disabled = true;
    try {
      await api('/control/team', currentWorkspacePayload(team));
      await refreshFn(true);
      flashButtonDone(btn, '✓ 已保存');
      toast('默认分工已保存');
    } catch (err) {
      handleError(err);
    } finally {
      btn.disabled = false;
    }
  });

  byId('refresh-worktrees').addEventListener('click', async event => {
    const team = currentTeam();
    if (!team) return;
    const btn = event.currentTarget;
    btn.disabled = true;
    try {
      await api('/control/worktrees', { team_id: team.id, force: true });
      onWorkspaceReset();
      await refreshFn();
      toast('已刷新工作树');
    } catch (err) {
      handleError(err);
    } finally {
      btn.disabled = false;
    }
  });

  byId('install-hooks').addEventListener('click', e => runProjectHookAction(e.currentTarget, 'install', 'Hook 已部署'));
  byId('sync-hooks').addEventListener('click', e => runProjectHookAction(e.currentTarget, 'sync', 'Hook 已同步'));
  byId('remove-hooks').addEventListener('click', e => runProjectHookAction(e.currentTarget, 'remove', 'Hook 已撤销'));
}
