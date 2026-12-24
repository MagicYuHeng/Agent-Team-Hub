import {
  REV_SOURCE,
  ROLE_DOCS,
  api,
  byId,
  currentTeam,
  el,
  flashButtonDone,
  fmtTime,
  formatCommitSummary,
  handleError,
  session,
  setSelectOptions,
  shortenPath,
  syncIndicators,
  toast,
} from './core.js';
import { closeInlineDiff, initDocsDiffEvents, openInlineDiff } from './docs_diff.js';

let activeDocKey = 'agents';     // 'agents' | 'team_rules' | 'captain' | 'worker' | 'reviewer' | 'helper'
let activeAgentsMode = 'shared'; // 'shared' | 'create_shared' | 'worktree'
let activeDocWorktree = '';
let activeInspector = 'history'; // 'history' | 'similar' | 'append' | 'sync'
let currentDocData = null;
let agentsOverview = null;
// Atomic committed view snapshot: null while loading or after a load error.
// { seq, teamId, workspaceRoot, docKey, agentsMode, worktree, docData, overview, readOnly }
let activeView = null;
let previewRevMeta = null; // { seq, teamId, workspaceRoot, revId, content, isSharedHistory }
let lastCommittedRootKey = '';      // `${teamId}|${workspaceRoot}`
let createSharedDraftRootKey = '';  // `${teamId}|${workspaceRoot}` that owns current create_shared textarea draft
let similarThreshold = 0.55;
let similarActionMode = 'remove'; // 'remove' | 'replace'
let similarMatches = [];
let docLoadSeq = 0;
let refreshFn = () => Promise.resolve();

function clearCrossRootInputs({ clearEditor = false } = {}) {
  for (const id of ['append-text-input', 'append-note', 'similar-query-input', 'similar-replace-input', 'similar-remove-note', 'doc-note']) {
    const node = byId(id);
    if (node) node.value = '';
  }
  if (clearEditor) {
    const ta = byId('doc-textarea');
    if (ta) ta.value = '';
  }
}

function setWriteControlsDisabled(disabled) {
  const saveBtn = byId('doc-save-btn');
  if (saveBtn) saveBtn.disabled = disabled;
  const resetBtn = byId('doc-reset-btn');
  if (resetBtn) resetBtn.disabled = disabled;
  const acceptBtn = byId('doc-accept-external-btn');
  if (acceptBtn) acceptBtn.disabled = disabled;
  const simRmBtn = byId('similar-remove-btn');
  if (simRmBtn && disabled) simRmBtn.disabled = true;
  const appBtn = byId('append-apply-btn');
  if (appBtn && disabled) appBtn.disabled = true;
  const sharedPanel = byId('doc-shared-versions-panel');
  if (sharedPanel && disabled) {
    for (const btn of sharedPanel.querySelectorAll('button')) {
      btn.disabled = true;
    }
  }
}

function invalidateActiveView({ closeModals = true, clearBatch = true } = {}) {
  activeView = null;
  currentDocData = null;
  setWriteControlsDisabled(true);
  closeInlineDiff();
  if (closeModals) {
    previewRevMeta = null;
    const dlg = byId('rev-preview-dialog');
    if (dlg && dlg.open && typeof dlg.close === 'function') {
      dlg.close();
    }
  }
  if (clearBatch) {
    similarMatches = [];
    const simList = byId('similar-results-list');
    if (simList) simList.replaceChildren();
    const simChecks = byId('similar-commit-checks');
    if (simChecks) simChecks.replaceChildren();
    const simCommitBox = byId('similar-commit-box');
    if (simCommitBox) simCommitBox.hidden = true;
    const appMatrix = byId('append-wt-matrix');
    if (appMatrix) appMatrix.replaceChildren();
  }
}

function requireCommittedView(team) {
  const snap = activeView;
  if (!team || !snap || snap.seq !== docLoadSeq || snap.teamId !== team.id || !snap.workspaceRoot) {
    return null;
  }
  if (snap.teamWorkspace && team.workspace && snap.teamWorkspace !== team.workspace) {
    return null;
  }
  return snap;
}

export function hasAgentsOverview() {
  return Boolean(agentsOverview);
}

export function resetDocsOverview() {
  docLoadSeq += 1;
  agentsOverview = null;
  lastCommittedRootKey = '';
  createSharedDraftRootKey = '';
  clearCrossRootInputs({ clearEditor: activeAgentsMode === 'create_shared' });
  invalidateActiveView({ closeModals: true, clearBatch: true });
  if (activeAgentsMode === 'create_shared') {
    activeAgentsMode = 'shared';
  }
}

export function setActiveDocWorktree(wt) {
  activeDocWorktree = wt || '';
}

export function selectAlertDoc(docKey, target = '') {
  if (docKey === 'agents_shared') {
    activeDocKey = 'agents';
    activeAgentsMode = 'shared';
    return;
  }
  activeDocKey = docKey;
  if (docKey === 'agents') {
    activeAgentsMode = 'worktree';
    activeDocWorktree = target || '';
  }
}

export function switchInspector(name) {
  const isAgents = activeDocKey === 'agents';
  const target = (!isAgents && name !== 'history') ? 'history' : name;
  activeInspector = target;
  for (const btn of document.querySelectorAll('#inspector-tabs .seg-btn')) {
    const k = btn.dataset.insp;
    btn.hidden = (!isAgents && k !== 'history');
    btn.setAttribute('aria-selected', String(k === target));
  }
  for (const pane of document.querySelectorAll('.insp-pane')) {
    pane.hidden = pane.id !== `insp-${target}`;
  }
  requestAnimationFrame(syncIndicators);
}

export function renderLeftRail(team) {
  const alerts = team.external_alerts || [];
  const sharedAlert = alerts.find(a => a.doc_key === 'agents_shared');
  const alertWtSet = new Set(alerts.filter(a => a.doc_key === 'agents').map(a => a.target || ''));
  const alertRoleSet = new Set(alerts.filter(a => a.doc_key !== 'agents' && a.doc_key !== 'agents_shared').map(a => a.doc_key));

  const tree = byId('agents-tree-list');
  const nodes = [];
  const sg = agentsOverview?.shared_group || {};
  const sgExt = sg.external || null;
  const wts = agentsOverview?.worktrees || [];

  if (sg.count > 0 || sgExt?.broken_members?.length) {
    const li = el('li');
    const btn = el('button', 'tree-item-btn tree-shared');
    btn.type = 'button';
    btn.setAttribute('aria-current', String(activeDocKey === 'agents' && activeAgentsMode === 'shared'));
    const main = el('span', 'tree-main');
    main.append(el('span', 'tree-title', '★ 主项目共享规范'));
    const right = el('span', 'tree-right');
    if (sharedAlert) {
      const badge = sharedAlert.broken_count > 0
        ? '异常'
        : sharedAlert.version_count >= 2
          ? `${sharedAlert.version_count} 版本`
          : '外改';
      right.append(el('span', 'status-txt-warn', badge), el('span', 'dot dot-warn'));
    } else {
      right.append(
        el('span', 'muted-label', `${sg.synced_count}/${sg.count}`),
        el('span', sg.drifted_count > 0 ? 'dot dot-warn' : 'dot dot-shared'),
      );
    }
    btn.append(main, right);
    btn.addEventListener('click', () => {
      activeDocKey = 'agents';
      activeAgentsMode = 'shared';
      loadDocsStudio();
    });
    li.append(btn);
    nodes.push(li);
  } else if (wts.length > 0) {
    const li = el('li');
    const btn = el('button', 'tree-item-btn tree-shared');
    btn.type = 'button';
    btn.setAttribute('aria-current', String(activeDocKey === 'agents' && activeAgentsMode === 'create_shared'));
    const main = el('span', 'tree-main');
    main.append(el('span', 'tree-title', '+ 创建 AGENTS.md 共享区'));
    btn.append(main);
    btn.addEventListener('click', () => enterCreateSharedMode());
    li.append(btn);
    nodes.push(li);
  }

  const groups = [
    ['shared', '共享组'],
    ['root', '容器根'],
    ['standalone', '独立'],
  ];
  for (const [gKey, gTitle] of groups) {
    const list = wts.filter(w => w.group === gKey);
    if (!list.length) continue;
    const head = el('li', 'rail-group-label');
    head.append(el('span', '', gTitle), el('span', '', String(list.length)));
    nodes.push(head);

    for (const wt of list) {
      const li = el('li');
      const btn = el('button', 'tree-item-btn');
      btn.type = 'button';
      const isCurrent = activeDocKey === 'agents' && activeAgentsMode === 'worktree' && activeDocWorktree === wt.relative;
      btn.setAttribute('aria-current', String(isCurrent));

      const main = el('span', 'tree-main');
      main.append(el('span', 'tree-title', wt.label));
      if (wt.branch && wt.branch !== wt.relative) {
        main.append(el('span', 'tree-sub', wt.branch));
      }

      const right = el('span', 'tree-right');
      if (alertWtSet.has(wt.relative)) {
        right.append(el('span', 'status-txt-warn', '外改'), el('span', 'dot dot-warn'));
      } else if (!wt.exists) {
        right.append(el('span', 'status-txt-muted', '未建'), el('span', 'dot dot-hollow'));
      } else if (wt.group === 'shared') {
        if (wt.shared_status === 'drifted') {
          right.append(el('span', 'status-txt-warn', '漂移'), el('span', 'dot dot-warn'));
        } else {
          right.append(el('span', 'dot dot-ok'));
        }
      }
      btn.append(main, right);
      btn.addEventListener('click', () => {
        activeDocKey = 'agents';
        activeAgentsMode = 'worktree';
        activeDocWorktree = wt.relative;
        loadDocsStudio();
      });
      li.append(btn);
      nodes.push(li);
    }
  }
  tree.replaceChildren(...nodes);

  const roleList = byId('role-doc-list');
  roleList.replaceChildren(...ROLE_DOCS.map(([key, label]) => {
    const li = el('li');
    const btn = el('button', 'tree-item-btn');
    btn.type = 'button';
    btn.setAttribute('aria-current', String(activeDocKey === key));
    btn.append(el('span', 'tree-title', label));
    if (alertRoleSet.has(key)) {
      const r = el('span', 'tree-right');
      r.append(el('span', 'dot dot-warn'));
      btn.append(r);
    }
    btn.addEventListener('click', () => {
      activeDocKey = key;
      loadDocsStudio();
    });
    li.append(btn);
    return li;
  }));
}

function renderDocRevisions(revisions, { isSharedHistory = false } = {}) {
  const list = byId('doc-revisions');
  byId('doc-rev-count').textContent = `${revisions.length} 条版本`;
  if (!revisions.length) {
    list.replaceChildren(el('li', 'muted-label', '暂无历史记录'));
    return;
  }
  list.replaceChildren(...revisions.map(rev => {
    const li = el('li', 'insp-row');
    const top = el('div', 'insp-row-top');
    const left = el('div', 'insp-row-left');
    left.append(
      el('strong', '', `#${rev.id}`),
      el('span', rev.source === 'external' ? 'tag-soft tag-warn' : 'tag-soft', REV_SOURCE[rev.source] || rev.source),
    );
    const right = el('div', 'insp-row-right');
    const viewBtn = el('button', 'btn-link', '预览');
    viewBtn.type = 'button';
    viewBtn.addEventListener('click', () => openRevisionPreview(rev.id, { isSharedHistory }));
    right.append(viewBtn);
    const snapRoot = activeView?.workspaceRoot || '';
    const canRollback = !isSharedHistory && !activeView?.readOnly && Boolean(rev.workspace_root && snapRoot && rev.workspace_root === snapRoot);
    if (canRollback) {
      const rbBtn = el('button', 'btn-link', '回档');
      rbBtn.type = 'button';
      rbBtn.addEventListener('click', () => doRollback(rev.id));
      right.append(rbBtn);
    }
    top.append(left, right);

    const sub = el('div', 'muted-label', `${rev.note || '无备注'} · ${fmtTime(rev.created_at)}`);
    li.append(top, sub);
    return li;
  }));
}

function renderSharedVersionsPanel(team, sg) {
  const panel = byId('doc-shared-versions-panel');
  const brokenBox = byId('shared-broken-box');
  const listBox = byId('shared-versions-list');
  const pairBar = byId('shared-pair-bar');
  const adoptFooter = byId('shared-adopt-footer');
  const ext = sg?.external || null;

  const broken = ext?.broken_members || [];
  const versions = ext?.versions || [];
  const showMulti = Boolean(ext && (broken.length > 0 || versions.length >= 2));

  panel.hidden = !showMulti;
  if (!showMulti) {
    brokenBox.replaceChildren();
    listBox.replaceChildren();
    return;
  }

  if (broken.length > 0) {
    byId('shared-ext-title').textContent = `共享组存在 ${broken.length} 棵异常或待退组成员，请先处理单树后再采纳共享规范`;
    brokenBox.hidden = false;
    brokenBox.replaceChildren(...broken.map(m => {
      const card = el('div', 'shared-version-card');
      const top = el('div', 'shared-version-top');
      const left = el('div', 'insp-row-left');
      left.append(el('span', 'dot dot-warn'), el('strong', '', m.label), el('span', 'tag-soft tag-warn', m.state));
      const jumpBtn = el('button', 'btn-ghost btn-sm', '去单树处理 →');
      jumpBtn.type = 'button';
      jumpBtn.addEventListener('click', () => {
        activeDocKey = 'agents';
        activeAgentsMode = 'worktree';
        activeDocWorktree = m.worktree;
        loadDocsStudio();
      });
      top.append(left, jumpBtn);
      card.append(top, el('div', 'muted-label', m.reason || ''));
      return card;
    }));
  } else {
    byId('shared-ext-title').textContent = `共享规范存在 ${versions.length} 个不同版本，请比对后选择采纳版本`;
    brokenBox.hidden = true;
    brokenBox.replaceChildren();
  }

  if (versions.length >= 2) {
    pairBar.hidden = false;
    const opts = versions.map(v => [v.hash, `${v.id}（${v.worktree_labels.join('、')}）`]);
    if (ext.baseline_hash && !versions.some(v => v.hash === ext.baseline_hash)) {
      opts.push(['baseline', 'Hub 原共享基线']);
    }
    setSelectOptions(byId('shared-pair-left'), opts, opts[0][0]);
    setSelectOptions(byId('shared-pair-right'), opts, opts[1][0]);
  } else {
    pairBar.hidden = true;
  }

  adoptFooter.hidden = broken.length > 0 || versions.length < 2;
  byId('shared-adopt-commit').checked = false;

  listBox.replaceChildren(...versions.map(v => {
    const card = el('div', 'shared-version-card');
    const top = el('div', 'shared-version-top');
    const left = el('div', 'insp-row-left');
    left.append(
      el('strong', '', v.id),
      el('span', 'muted-label', `${v.line_count} 行 · ${v.worktrees.length} 棵树`),
    );
    if (v.is_baseline) {
      left.append(el('span', 'tag-soft', '原 Hub 基线'));
    }

    const actions = el('div', 'btn-group');
    if (v.diff_from_baseline) {
      const diffBtn = el('button', 'btn-ghost btn-sm', '与基线对比');
      diffBtn.type = 'button';
      diffBtn.addEventListener('click', () => {
        openInlineDiff(`外改对比：Hub 共享基线 → ${v.id}`, v.diff_from_baseline, { isAgents: true });
      });
      actions.append(diffBtn);
    }
    const loadBtn = el('button', 'btn-ghost btn-sm', '载入编辑器');
    loadBtn.type = 'button';
    loadBtn.addEventListener('click', () => {
      byId('doc-textarea').value = v.body || '';
      switchInspector('sync');
      toast(`已将 ${v.id} 载入编辑器，可在右侧勾选工作树后同步保存`);
    });
    actions.append(loadBtn);

    if (broken.length === 0) {
      const adoptBtn = el('button', 'btn-primary btn-sm', '采纳并同步全部共享树');
      adoptBtn.type = 'button';
      adoptBtn.addEventListener('click', async () => {
        const snap = requireCommittedView(currentTeam());
        if (!snap || snap.docKey !== 'agents' || snap.agentsMode !== 'shared') {
          byId('doc-error').textContent = '文档视图尚未加载完成或已切换，请刷新后重试。';
          return;
        }
        adoptBtn.disabled = true;
        byId('doc-error').textContent = '';
        try {
          const allSharedWts = (snap.overview?.worktrees || []).filter(w => w.group === 'shared').map(w => w.relative);
          const commitWts = byId('shared-adopt-commit').checked ? allSharedWts : [];
          const res = await api('/control/doc', {
            team_id: snap.teamId,
            action: 'accept_shared_external',
            mode: 'adopt_and_sync',
            chosen_hash: v.hash,
            expected_state: ext.expected_state,
            commit_worktrees: commitWts,
            note: byId('doc-note').value.trim(),
          });
          await refreshFn();
          await loadDocsStudio();
          const cs = formatCommitSummary(res.commits);
          const msg = res.synced?.length
            ? `已采纳 ${v.id} 并同步 ${res.synced.length} 棵分歧工作树`
            : `已采纳 ${v.id}`;
          toast(cs ? `${msg}（${cs}）` : msg);
        } catch (err) {
          handleError(err, byId('doc-error'));
        } finally {
          if (activeView && activeView.seq === snap.seq) adoptBtn.disabled = false;
        }
      });
      actions.append(adoptBtn);
    }

    top.append(left, actions);
    card.append(top, el('div', 'muted-label', `工作树：${v.worktree_labels.join('、')}`));
    return card;
  }));
}

function triggerSimilarFromHunk(oldText, newText, mode) {
  if (mode === 'append') {
    byId('append-text-input').value = newText;
    switchInspector('append');
    runAppendPreview();
    return;
  }
  byId('similar-query-input').value = oldText;
  setSimilarActionMode(mode);
  if (mode === 'replace') {
    byId('similar-replace-input').value = newText;
  }
  switchInspector('similar');
  runSimilarSearch();
}

function enterCreateSharedMode() {
  const wasCreate = activeDocKey === 'agents' && activeAgentsMode === 'create_shared';
  activeDocKey = 'agents';
  activeAgentsMode = 'create_shared';
  if (!wasCreate) {
    createSharedDraftRootKey = '';
    const ta = byId('doc-textarea');
    if (ta) ta.value = '';
  }
  loadDocsStudio();
}

function buildSyncInsertRow(wt) {
  const row = el('div', 'insp-row');
  row.dataset.syncKind = 'insert';
  row.dataset.worktree = wt.relative;

  const top = el('div', 'insp-row-top');
  const left = el('div', 'insp-row-left');
  left.append(
    el('span', wt.exists ? 'dot' : 'dot dot-hollow'),
    el('strong', '', wt.label),
  );
  const isBlockedMarker = ['invalid', 'symlink_readonly', 'link_escape', 'unreadable'].includes(wt.shared_marker_state);
  if (wt.shared_marker_state === 'symlink_readonly') {
    left.append(el('span', 'status-txt-warn', '只读链接'));
  } else if (isBlockedMarker) {
    left.append(el('span', 'status-txt-warn', '标记异常'));
  } else if (wt.is_root) {
    left.append(el('span', 'tag-soft', '容器根'));
  } else if (!wt.exists) {
    left.append(el('span', 'status-txt-muted', '未建'));
  }

  const right = el('div', 'insp-row-right');
  const wLbl = el('label', 'check-inline');
  const wCb = el('input');
  wCb.type = 'checkbox';
  wCb.dataset.role = 'write';
  wCb.dataset.kind = 'insert';
  wCb.value = wt.relative;
  wCb.checked = false;
  if (isBlockedMarker) {
    wCb.disabled = true;
    wLbl.title = wt.shared_marker_error || '当前工作树不可写，请先手工修复';
  }
  wLbl.append(wCb, el('span', '', '写'));

  const cLbl = el('label', 'check-inline');
  const cCb = el('input');
  cCb.type = 'checkbox';
  cCb.dataset.role = 'commit';
  cCb.value = wt.relative;
  cCb.checked = false;
  cCb.disabled = true;
  if (!wt.exists) {
    cCb.dataset.untracked = '1';
    cLbl.title = '新建 AGENTS.md 尚未被 Git 跟踪，无法自动提交';
  }
  cLbl.append(cCb, el('span', '', '提交'));

  let posBox = null;
  if (wt.exists) {
    posBox = el('div', 'insp-insert-pos');
    posBox.hidden = true;

    const posSel = el('select');
    posSel.dataset.role = 'insert-pos';
    posSel.setAttribute('aria-label', `${wt.label} 插入位置`);
    const sections = wt.sections || [];
    const posOpts = [
      ['end', '文件末尾'],
      ['start', '文件开头'],
    ];
    if (sections.length > 0) {
      posOpts.push(['before_section', '指定 ## 小节前'], ['after_section', '指定 ## 小节后']);
    }
    setSelectOptions(posSel, posOpts, 'end');

    const secSel = el('select');
    secSel.dataset.role = 'insert-section';
    secSel.setAttribute('aria-label', `${wt.label} 目标小节`);
    secSel.hidden = true;
    setSelectOptions(secSel, sections.map(s => [s, `## ${s}`]), sections[0] || '');

    posSel.addEventListener('change', () => {
      secSel.hidden = !(posSel.value === 'before_section' || posSel.value === 'after_section');
    });
    posBox.append(posSel, secSel);
  } else {
    posBox = el('div', 'muted-label', '将新建 AGENTS.md 并写入共享区（新文件不自动提交）');
    posBox.hidden = true;
  }

  wCb.addEventListener('change', () => {
    posBox.hidden = !wCb.checked;
    if (!wCb.checked) {
      cCb.checked = false;
      cCb.disabled = true;
    } else if (wt.exists) {
      cCb.disabled = false;
    } else {
      cCb.checked = false;
      cCb.disabled = true;
    }
  });
  cCb.addEventListener('change', () => {
    if (cCb.checked) {
      wCb.checked = true;
      posBox.hidden = false;
    }
  });

  right.append(wLbl, cLbl);
  top.append(left, right);
  row.append(top, posBox);
  return row;
}

function renderSyncInspector() {
  const sg = agentsOverview?.shared_group || {};
  const allWts = agentsOverview?.worktrees || [];
  const sharedWts = allWts.filter(w => w.group === 'shared');
  const unsharedWts = allWts.filter(w => w.group !== 'shared');
  const isSharedMode = activeDocKey === 'agents' && activeAgentsMode === 'shared';
  const isCreateMode = activeDocKey === 'agents' && activeAgentsMode === 'create_shared';
  const isEditableSync = isSharedMode || isCreateMode;
  const canonicalLabel = sg.canonical_label || sg.canonical_worktree || '-';

  if (isCreateMode) {
    byId('sync-summary').textContent = `尚未建立共享规范 · 共 ${allWts.length} 棵工作树可选`;
  } else if (sg.count) {
    byId('sync-summary').textContent = unsharedWts.length
      ? `共享组 ${sg.count} 棵（${sg.synced_count} 一致 / ${sg.drifted_count} 漂移）· ${unsharedWts.length} 棵未加入`
      : `共享组 ${sg.count} 棵 · ${sg.synced_count} 一致 / ${sg.drifted_count} 漂移`;
  } else {
    byId('sync-summary').textContent = '当前项目尚未建立共享规范';
  }

  byId('sync-batch-actions').hidden = !isEditableSync;
  byId('sync-write-all').textContent = isCreateMode ? '全选写入' : '全选已加入';
  const jumpBtn = byId('sync-jump-shared');
  jumpBtn.hidden = isEditableSync || !allWts.length;
  jumpBtn.textContent = sg.count > 0 ? '去改共享规范 →' : '创建共享区 →';

  byId('sync-footer').hidden = !isEditableSync;
  byId('sync-footer-hint').textContent = isCreateMode
    ? '勾选并选定插入位置后点击「创建并同步」'
    : '勾选后点击左侧「同步保存」执行';
  byId('sync-error').textContent = '';

  const matrix = byId('sync-wt-matrix');
  if (!isEditableSync && !sharedWts.length) {
    matrix.replaceChildren(el('p', 'muted-label', '点击上方「创建共享区」为工作区建立 AGENTS.md 共享规范'));
    return;
  }

  const items = [];
  if (!isCreateMode && sharedWts.length) {
    if (isSharedMode) {
      const head = el('div', 'insp-section-label');
      head.append(el('span', '', '已加入共享区'), el('span', '', String(sharedWts.length)));
      items.push(head);
    }
    for (const wt of sharedWts) {
      const row = el('div', 'insp-row');
      row.dataset.syncKind = 'replace';
      row.dataset.worktree = wt.relative;
      const top = el('div', 'insp-row-top');
      const left = el('div', 'insp-row-left');
      left.append(
        el('span', wt.shared_status === 'drifted' ? 'dot dot-warn' : 'dot dot-ok'),
        el('strong', '', wt.label),
      );
      if (wt.shared_status === 'drifted') {
        left.append(el('span', 'status-txt-warn', '漂移'));
      }

      const right = el('div', 'insp-row-right');
      if (wt.drift_inline) {
        const diffBtn = el('button', 'btn-link', '对比');
        diffBtn.type = 'button';
        diffBtn.addEventListener('click', () => {
          openInlineDiff(`漂移对比：基准 (${canonicalLabel}) → ${wt.label}`, wt.drift_inline, { isAgents: true });
        });
        right.append(diffBtn);
      }

      if (isSharedMode) {
        const wLbl = el('label', 'check-inline');
        const wCb = el('input');
        wCb.type = 'checkbox';
        wCb.dataset.role = 'write';
        wCb.dataset.kind = 'replace';
        wCb.value = wt.relative;
        wCb.checked = true;
        wLbl.append(wCb, el('span', '', '写'));

        const cLbl = el('label', 'check-inline');
        const cCb = el('input');
        cCb.type = 'checkbox';
        cCb.dataset.role = 'commit';
        cCb.value = wt.relative;
        cCb.checked = false;
        cLbl.append(cCb, el('span', '', '提交'));

        wCb.addEventListener('change', () => {
          if (!wCb.checked) { cCb.checked = false; cCb.disabled = true; }
          else { cCb.disabled = false; }
        });
        cCb.addEventListener('change', () => { if (cCb.checked) wCb.checked = true; });
        right.append(wLbl, cLbl);
      }

      top.append(left, right);
      row.append(top);
      items.push(row);
    }
  }

  if (isCreateMode) {
    const head = el('div', 'insp-section-label');
    head.append(el('span', '', '选择要写入共享区的工作区'), el('span', '', String(allWts.length)));
    items.push(head);
    for (const wt of allWts) {
      items.push(buildSyncInsertRow(wt));
    }
  } else if (isSharedMode && unsharedWts.length) {
    const head = el('div', 'insp-section-label');
    head.append(el('span', '', '未加入共享区 · 勾选后插入'), el('span', '', String(unsharedWts.length)));
    items.push(head);
    for (const wt of unsharedWts) {
      items.push(buildSyncInsertRow(wt));
    }
  }

  matrix.replaceChildren(...items);
}

function readInspMatrix(container) {
  const write = Array.from(container.querySelectorAll('input[data-role="write"]:checked'), cb => cb.value);
  const commit = Array.from(container.querySelectorAll('input[data-role="commit"]:checked'), cb => cb.value)
    .filter(v => write.includes(v));
  return { write, commit };
}

function syncAppendButton() {
  const sel = readInspMatrix(byId('append-wt-matrix'));
  const btn = byId('append-apply-btn');
  btn.disabled = !activeView || sel.write.length === 0;
  btn.textContent = sel.write.length ? `添加到 ${sel.write.length} 棵` : '批量添加';
}

function buildAppendRow(item) {
  const row = el('div', 'insp-row');
  const top = el('div', 'insp-row-top');
  const left = el('div', 'insp-row-left');
  left.append(el('strong', '', item.label));
  if (item.badge) left.append(el('span', item.badgeClass || 'tag-soft', item.badge));

  const right = el('div', 'insp-row-right');
  const wLbl = el('label', 'check-inline');
  const wCb = el('input');
  wCb.type = 'checkbox';
  wCb.dataset.role = 'write';
  wCb.value = item.worktree;
  wCb.checked = Boolean(item.defaultWrite);
  wLbl.append(wCb, el('span', '', '加'));

  const cLbl = el('label', 'check-inline');
  const cCb = el('input');
  cCb.type = 'checkbox';
  cCb.dataset.role = 'commit';
  cCb.value = item.worktree;
  cCb.checked = Boolean(item.defaultCommit && item.defaultWrite);
  cCb.disabled = !wCb.checked;
  cLbl.append(cCb, el('span', '', '提交'));

  wCb.addEventListener('change', () => {
    if (!wCb.checked) { cCb.checked = false; cCb.disabled = true; }
    else { cCb.disabled = false; }
    syncAppendButton();
  });
  cCb.addEventListener('change', () => {
    if (cCb.checked) wCb.checked = true;
    syncAppendButton();
  });

  right.append(wLbl, cLbl);
  top.append(left, right);
  row.append(top);
  if (item.sub) row.append(el('div', 'muted-label', item.sub));
  return row;
}

function renderAppendInspector(scope = 'shared') {
  const sections = agentsOverview?.all_sections || [];
  setSelectOptions(byId('append-section-select'), sections.map(s => [s, `## ${s}`]), sections[0] || '');
  const wts = agentsOverview?.worktrees || [];
  const matrix = byId('append-wt-matrix');
  matrix.replaceChildren(...wts.map(wt => {
    const pick = scope === 'shared' ? wt.group === 'shared' : wt.exists;
    return buildAppendRow({
      worktree: wt.relative,
      label: wt.label,
      sub: wt.exists ? '' : '将新建 AGENTS.md',
      badge: '',
      defaultWrite: pick,
      defaultCommit: false,
    });
  }));
  syncAppendButton();
}

export async function loadDocsStudio() {
  const team = currentTeam();
  if (!team) {
    docLoadSeq += 1;
    invalidateActiveView({ closeModals: true, clearBatch: true });
    return;
  }
  const reqSeq = ++docLoadSeq;
  const reqTeamId = team.id;
  // Immediately invalidate the previous committed snapshot & disable write actions
  // before awaiting overview/get so a slow or failed load can never submit stale drafts.
  invalidateActiveView({ closeModals: true, clearBatch: true });
  byId('doc-error').textContent = '';
  try {
    const overview = await api('/control/doc', { team_id: reqTeamId, action: 'agents_overview' });
    if (reqSeq !== docLoadSeq || session.viewKind !== 'team' || session.selectedTeamId !== reqTeamId) return;
    agentsOverview = overview;
    const ovRoot = overview.workspace_root || '';
    const curRootKey = `${reqTeamId}|${ovRoot}`;
    const rootChanged = Boolean(lastCommittedRootKey && lastCommittedRootKey !== curRootKey);
    if (rootChanged) {
      clearCrossRootInputs({ clearEditor: activeAgentsMode === 'create_shared' });
      createSharedDraftRootKey = '';
    }
    const sg = overview.shared_group || {};
    const sgExt = sg.external || null;
    if (activeDocKey === 'agents' && activeAgentsMode === 'create_shared' && sg.count > 0) {
      activeAgentsMode = 'shared';
      createSharedDraftRootKey = '';
    } else if (activeDocKey === 'agents' && activeAgentsMode === 'shared' && !sg.count && !(sgExt?.broken_members?.length)) {
      activeAgentsMode = 'worktree';
      activeDocWorktree = overview.worktrees?.[0]?.relative || '';
    }

    const ta = byId('doc-textarea');
    byId('doc-note').value = '';
    byId('selection-actions').hidden = true;
    closeInlineDiff();

    if (activeDocKey === 'agents' && activeAgentsMode === 'create_shared') {
      if (createSharedDraftRootKey !== curRootKey) {
        ta.value = '';
        createSharedDraftRootKey = curRootKey;
      }
      lastCommittedRootKey = curRootKey;
      activeView = {
        seq: reqSeq,
        teamId: reqTeamId,
        teamWorkspace: team.workspace || '',
        workspaceRoot: ovRoot,
        docKey: 'agents',
        agentsMode: 'create_shared',
        worktree: '',
        docData: null,
        overview,
        readOnly: false,
      };
      currentDocData = null;
      renderLeftRail(currentTeam() || team);
      byId('doc-external-banner').hidden = true;
      byId('doc-drift-banner').hidden = true;
      byId('doc-shared-versions-panel').hidden = true;
      byId('doc-reset-btn').hidden = true;
      byId('doc-single-commit-wrap').hidden = true;
      byId('doc-editor-title').textContent = '创建 AGENTS.md 共享区';
      byId('doc-editor-sub').textContent = '编写共享规范正文，并在右侧勾选目标工作区与插入位置';
      byId('doc-path-hint').textContent = '自动包裹 SHARED 标记';
      byId('doc-path-hint').title = '保存时自动包裹 <!-- SHARED-START --> 与 <!-- SHARED-END -->';
      ta.placeholder = '输入主项目共享规范正文（无需手写 <!-- SHARED-START --> 标记）';
      byId('doc-save-btn').textContent = '创建并同步';
      byId('doc-save-btn').disabled = false;
      renderSyncInspector();
      renderAppendInspector('all');
      renderDocRevisions([], { isSharedHistory: true });
      switchInspector('sync');
      return;
    }

    if (activeDocKey === 'agents' && activeAgentsMode === 'shared') {
      lastCommittedRootKey = curRootKey;
      createSharedDraftRootKey = '';
      activeView = {
        seq: reqSeq,
        teamId: reqTeamId,
        teamWorkspace: team.workspace || '',
        workspaceRoot: ovRoot,
        docKey: 'agents',
        agentsMode: 'shared',
        worktree: '',
        docData: null,
        overview,
        readOnly: false,
      };
      currentDocData = null;
      renderLeftRail(currentTeam() || team);
      ta.placeholder = '';
      const canonicalLabel = sg.canonical_label || sg.canonical_worktree || '-';
      byId('doc-editor-title').textContent = '主项目共享规范';
      byId('doc-editor-sub').textContent = `共享组 ${sg.count} 棵 · 基准 ${canonicalLabel}`;
      byId('doc-path-hint').textContent = '同步到已勾选工作区';
      byId('doc-path-hint').title = '同步更新已加入共享区并按需纳入未加入工作区';
      ta.value = sg.canonical_shared || '';
      byId('doc-reset-btn').hidden = true;
      byId('doc-drift-banner').hidden = true;
      byId('doc-single-commit-wrap').hidden = true;
      byId('doc-save-btn').textContent = '同步保存';
      byId('doc-save-btn').disabled = false;

      const singleSharedExt = Boolean(
        sgExt && sgExt.has_external_change && !sgExt.broken_members?.length && sgExt.version_count === 1
      );
      byId('doc-external-banner').hidden = !singleSharedExt;
      if (singleSharedExt) {
        const v0 = sgExt.versions[0];
        const diff = v0?.diff_from_baseline;
        byId('doc-external-text').textContent = diff
          ? `共享规范存在外部修改（${sg.count} 棵树已一致，+${diff.added} / -${diff.removed} 行）`
          : `共享规范存在外部修改（${sg.count} 棵树已一致）`;
        byId('doc-toggle-ext-diff').hidden = !diff;
        const acceptBtn = byId('doc-accept-external-btn');
        acceptBtn.disabled = false;
        acceptBtn.textContent = '采纳磁盘版';
      }
      renderSharedVersionsPanel(currentTeam() || team, sg);
      renderSyncInspector();
      renderAppendInspector('shared');
      renderDocRevisions(overview.shared_revisions || [], { isSharedHistory: true });
      switchInspector(activeInspector === 'similar' || activeInspector === 'append' ? activeInspector : 'sync');
      return;
    }

    const fetchDocKey = activeDocKey;
    const fetchTarget = fetchDocKey === 'agents' ? activeDocWorktree : '';
    const data = await api('/control/doc', {
      team_id: reqTeamId,
      action: 'get',
      doc_key: fetchDocKey,
      worktree: fetchTarget,
    });
    if (reqSeq !== docLoadSeq || session.viewKind !== 'team' || session.selectedTeamId !== reqTeamId) return;
    const docRoot = data.workspace_root || ovRoot;
    if (ovRoot && data.workspace_root && ovRoot !== data.workspace_root) {
      throw new Error('工作区路径在加载期间发生变化，请刷新页面后重试。');
    }
    const isReadOnly = Boolean(
      data.read_only
      || data.probe_state === 'symlink_readonly'
      || data.probe_state === 'link_escape'
      || data.probe_state === 'unreadable'
    );
    lastCommittedRootKey = `${reqTeamId}|${docRoot}`;
    createSharedDraftRootKey = '';
    activeView = {
      seq: reqSeq,
      teamId: reqTeamId,
      teamWorkspace: team.workspace || '',
      workspaceRoot: docRoot,
      docKey: fetchDocKey,
      agentsMode: fetchDocKey === 'agents' ? 'worktree' : 'role',
      worktree: fetchTarget,
      docData: data,
      overview,
      readOnly: isReadOnly,
    };
    currentDocData = data;
    renderLeftRail(currentTeam() || team);
    ta.placeholder = '';
    byId('doc-shared-versions-panel').hidden = true;

    const showExternalBanner = Boolean(data.external_changed);
    byId('doc-external-banner').hidden = !showExternalBanner;
    if (showExternalBanner) {
      const ed = data.external_diff;
      if (data.probe_state === 'deleted') {
        byId('doc-external-text').textContent = '磁盘 AGENTS.md 已被删除';
      } else if (
        data.marker_state === 'invalid'
        || data.probe_state === 'unreadable'
        || data.probe_state === 'link_escape'
        || data.probe_state === 'symlink_readonly'
      ) {
        byId('doc-external-text').textContent = data.marker_error || data.external_reason || '磁盘文档状态异常，请先修复';
      } else {
        byId('doc-external-text').textContent = ed
          ? `磁盘有外部改动（+${ed.added} / -${ed.removed} 行）`
          : (data.external_reason || '磁盘有外部改动');
      }
      byId('doc-toggle-ext-diff').hidden = !ed;
      const acceptBtn = byId('doc-accept-external-btn');
      const canAccept = fetchDocKey !== 'agents' || Boolean(data.can_accept_external);
      acceptBtn.disabled = !canAccept;
      acceptBtn.textContent = data.probe_state === 'deleted' ? '确认删除并退组' : '采纳磁盘版';
    }

    const canonicalLabel = sg.canonical_label || sg.canonical_worktree || '-';
    if (fetchDocKey === 'agents') {
      const wtInfo = (overview.worktrees || []).find(w => w.relative === fetchTarget);
      byId('doc-editor-title').textContent = wtInfo ? wtInfo.label : (fetchTarget || '总工作区');
      byId('doc-editor-sub').textContent = isReadOnly
        ? '只读（受限或符号链接）'
        : data.has_shared_markers
          ? `独立内容 · 已自动挂载共享规范 (${data.shared_line_count} 行)`
          : (wtInfo?.group_label || '独立工作树');
      byId('doc-path-hint').textContent = shortenPath(data.path, 36);
      byId('doc-path-hint').title = data.path;
      ta.value = data.has_shared_markers ? (data.independent_content || '') : (data.content || '');
      byId('doc-reset-btn').hidden = true;
      const hasDrift = Boolean(wtInfo && wtInfo.shared_status === 'drifted' && wtInfo.drift_inline);
      byId('doc-drift-banner').hidden = !hasDrift;
      if (hasDrift) {
        const di = wtInfo.drift_inline;
        byId('doc-drift-text').textContent = `共享规范与基准（${canonicalLabel}）有漂移（+${di.added} / -${di.removed} 行）`;
      }
      byId('doc-single-commit-wrap').hidden = isReadOnly;
      byId('doc-single-commit').checked = false;
      byId('doc-save-btn').textContent = isReadOnly ? '只读' : '保存';
      byId('doc-save-btn').disabled = isReadOnly;
      renderSyncInspector();
      renderAppendInspector(sg.count ? 'shared' : 'all');
      renderDocRevisions(data.revisions || [], { isSharedHistory: false });
      switchInspector(activeInspector === 'sync' ? 'history' : activeInspector);
    } else {
      byId('doc-editor-title').textContent = data.label;
      byId('doc-editor-sub').textContent = data.is_override ? '项目覆盖' : 'Hub 默认';
      byId('doc-path-hint').textContent = shortenPath(data.path, 36);
      byId('doc-path-hint').title = data.path;
      ta.value = data.content || '';
      byId('doc-reset-btn').hidden = !data.has_default || !data.is_override;
      byId('doc-reset-btn').disabled = !data.has_default || !data.is_override;
      byId('doc-drift-banner').hidden = true;
      byId('doc-single-commit-wrap').hidden = true;
      byId('doc-save-btn').textContent = '保存';
      byId('doc-save-btn').disabled = false;
      renderDocRevisions(data.revisions || [], { isSharedHistory: false });
      switchInspector('history');
    }
  } catch (err) {
    if (reqSeq === docLoadSeq) {
      invalidateActiveView({ closeModals: true, clearBatch: true });
      handleError(err, byId('doc-error'));
    }
  }
}

function getEditorSelection() {
  const ta = byId('doc-textarea');
  if (!ta) return '';
  const s = ta.selectionStart || 0;
  const e = ta.selectionEnd || 0;
  return e > s ? ta.value.slice(s, e).trim() : '';
}

function updateSelectionBar() {
  if (activeDocKey !== 'agents') {
    byId('selection-actions').hidden = true;
    return;
  }
  const sel = getEditorSelection();
  byId('selection-actions').hidden = sel.length < 3;
}

function setSimilarActionMode(mode) {
  similarActionMode = mode === 'replace' ? 'replace' : 'remove';
  for (const btn of document.querySelectorAll('[data-sim-action]')) {
    btn.classList.toggle('active', btn.dataset.simAction === similarActionMode);
  }
  const isRep = similarActionMode === 'replace';
  byId('similar-replace-input').hidden = !isRep;
  byId('similar-swap-btn').hidden = !isRep;
  const actionBtn = byId('similar-remove-btn');
  actionBtn.classList.toggle('btn-primary', isRep);
  actionBtn.classList.toggle('btn-danger', !isRep);
  syncSimilarCommitChecks();
}

function syncSimilarCommitChecks() {
  const checkedIds = new Set(Array.from(byId('similar-results-list').querySelectorAll('input[data-match-id]:checked'), cb => cb.dataset.matchId));
  const selected = similarMatches.filter(m => checkedIds.has(m.id));
  const rmBtn = byId('similar-remove-btn');
  const verb = similarActionMode === 'replace' ? '替换' : '移除';
  rmBtn.disabled = !activeView || selected.length === 0;
  rmBtn.textContent = selected.length ? `${verb} ${selected.length} 条` : verb;

  const commitBox = byId('similar-commit-box');
  const checks = byId('similar-commit-checks');
  const prev = new Set(Array.from(checks.querySelectorAll('input:checked'), cb => cb.value));
  const affected = new Map();
  for (const m of selected) {
    if (!affected.has(m.worktree)) affected.set(m.worktree, m.worktree_label);
  }
  commitBox.hidden = affected.size === 0;
  checks.replaceChildren(...Array.from(affected.entries()).map(([wt, label]) => {
    const lbl = el('label', 'check-inline');
    const cb = el('input');
    cb.type = 'checkbox';
    cb.value = wt;
    cb.checked = prev.has(wt);
    lbl.append(cb, el('span', '', label));
    return lbl;
  }));
}

function renderSimilarResults(data) {
  similarMatches = data.matches || [];
  const wts = new Set(similarMatches.map(m => m.worktree));
  byId('similar-summary').textContent = similarMatches.length
    ? `命中 ${similarMatches.length} 条 · ${wts.size} 棵工作树`
    : '无命中，可切换「宽松」重试';

  const list = byId('similar-results-list');
  if (!similarMatches.length) {
    list.replaceChildren(el('li', 'muted-label', '暂无匹配项'));
    syncSimilarCommitChecks();
    return;
  }

  list.replaceChildren(...similarMatches.map(m => {
    const li = el('li', 'insp-row');
    li.dataset.matchId = m.id;
    const top = el('div', 'insp-row-top');
    const left = el('div', 'insp-row-left');
    const lbl = el('label', 'check-inline');
    const cb = el('input');
    cb.type = 'checkbox';
    cb.dataset.matchId = m.id;
    cb.checked = Boolean(m.recommended);
    cb.addEventListener('change', syncSimilarCommitChecks);
    lbl.append(cb, el('strong', '', m.worktree_label));
    left.append(lbl, el('span', 'muted-label', `L${m.line_no}`));

    const scoreTag = el('span', m.score >= 0.70 ? 'tag-soft tag-ok' : 'tag-soft tag-warn', `${Math.round(m.score * 100)}%`);
    top.append(left, scoreTag);

    const snip = el('div', 'insp-snippet');
    for (const seg of m.diff_segments || [{ type: 'same', text: m.text }]) {
      if (seg.type === 'diff') snip.append(el('mark', 'diff-hit', seg.text));
      else snip.append(document.createTextNode(seg.text));
    }
    li.append(top, snip);
    return li;
  }));
  syncSimilarCommitChecks();
}

async function runSimilarSearch() {
  const snap = requireCommittedView(currentTeam());
  if (!snap) return;
  const query = byId('similar-query-input').value.trim();
  byId('similar-error').textContent = '';
  if (!query) {
    byId('similar-error').textContent = '请输入检索句';
    return;
  }
  const btn = byId('similar-run-btn');
  btn.disabled = true;
  try {
    const data = await api('/control/doc', {
      team_id: snap.teamId,
      action: 'search_similar',
      query,
      min_score: similarThreshold,
      source_worktree: snap.agentsMode === 'worktree' ? snap.worktree : null,
    });
    if (!activeView || activeView.seq !== snap.seq) return;
    renderSimilarResults(data);
  } catch (err) {
    if (activeView && activeView.seq === snap.seq) handleError(err, byId('similar-error'));
  } finally {
    btn.disabled = false;
  }
}

async function runAppendPreview() {
  const snap = requireCommittedView(currentTeam());
  if (!snap) return;
  const text = byId('append-text-input').value.trim();
  byId('append-error').textContent = '';
  if (!text) {
    byId('append-error').textContent = '请输入要添加的文本';
    return;
  }
  const sel = readInspMatrix(byId('append-wt-matrix'));
  const commitSet = new Set(sel.commit);
  const targets = sel.write.length ? sel.write : (snap.overview?.worktrees || []).filter(w => w.exists).map(w => w.relative);
  const btn = byId('append-preview-btn');
  btn.disabled = true;
  try {
    const res = await api('/control/doc', {
      team_id: snap.teamId,
      action: 'preview_append',
      text,
      worktrees: targets,
      position: byId('append-position').value,
      section_heading: byId('append-section-select').value,
    });
    if (!activeView || activeView.seq !== snap.seq) return;
    const matrix = byId('append-wt-matrix');
    matrix.replaceChildren(...(res.previews || []).map(p => buildAppendRow({
      worktree: p.worktree,
      label: p.worktree_label,
      badge: p.duplicate ? `已有 L${p.duplicate_line}` : '可加',
      badgeClass: p.duplicate ? 'tag-soft tag-warn' : 'tag-soft tag-ok',
      sub: p.duplicate ? `默认跳过：${p.duplicate_text.slice(0, 44)}` : p.resolved_position,
      defaultWrite: p.default_apply,
      defaultCommit: p.default_apply && commitSet.has(p.worktree),
    })));
    syncAppendButton();
    toast('已完成去重检测');
  } catch (err) {
    if (activeView && activeView.seq === snap.seq) handleError(err, byId('append-error'));
  } finally {
    btn.disabled = false;
  }
}

async function openRevisionPreview(revId, { isSharedHistory = false } = {}) {
  const snap = requireCommittedView(currentTeam());
  if (!snap) return;
  try {
    const rev = await api('/control/doc', { team_id: snap.teamId, action: 'revision', revision_id: revId });
    if (!activeView || activeView.seq !== snap.seq) return;
    previewRevMeta = {
      seq: snap.seq,
      teamId: snap.teamId,
      workspaceRoot: snap.workspaceRoot,
      revId: rev.id,
      content: rev.content || '',
      isSharedHistory,
    };
    const sameRoot = Boolean(rev.workspace_root && snap.workspaceRoot && rev.workspace_root === snap.workspaceRoot);
    const canRollback = !isSharedHistory && !snap.readOnly && rev.doc_key !== 'agents_shared' && sameRoot;
    byId('rev-preview-title').textContent = `版本 #${rev.id}`;
    byId('rev-preview-meta').textContent = `${REV_SOURCE[rev.source] || rev.source} · ${fmtTime(rev.created_at)} · ${rev.note || '无备注'}${sameRoot ? '' : '（跨根或旧版历史，仅支持预览/载入编辑器）'}`;
    byId('rev-preview-content').textContent = previewRevMeta.content;
    byId('rev-rollback-confirm').hidden = !canRollback;
    byId('rev-load-editor').hidden = !(isSharedHistory || !canRollback);
    byId('rev-preview-dialog').showModal();
  } catch (err) {
    handleError(err);
  }
}

async function doRollback(revId, expectedMeta = null) {
  const snap = requireCommittedView(currentTeam());
  if (!snap || snap.readOnly) {
    byId('doc-error').textContent = '文档视图尚未加载完成或已切换，请重新加载后再回档。';
    return;
  }
  if (expectedMeta && (expectedMeta.seq !== snap.seq || expectedMeta.workspaceRoot !== snap.workspaceRoot || expectedMeta.teamId !== snap.teamId)) {
    byId('doc-error').textContent = '工作区或文档已切换，该历史回档弹窗已失效，请重新打开。';
    const dlg = byId('rev-preview-dialog');
    if (dlg && dlg.open && typeof dlg.close === 'function') dlg.close();
    return;
  }
  if (!confirm(`确认回档到版本 #${revId}？`)) return;
  try {
    const autoCommit = snap.docKey === 'agents' && snap.agentsMode === 'worktree' && byId('doc-single-commit').checked;
    await api('/control/doc', {
      team_id: snap.teamId,
      action: 'rollback',
      revision_id: revId,
      auto_commit: autoCommit,
      expected_workspace_root: snap.workspaceRoot,
    });
    const dlg = byId('rev-preview-dialog');
    if (dlg && dlg.open && typeof dlg.close === 'function') dlg.close();
    await refreshFn();
    await loadDocsStudio();
    toast(`已回档至 #${revId}`);
  } catch (err) {
    handleError(err, byId('doc-error'));
  }
}

function readSyncTargets() {
  const matrix = byId('sync-wt-matrix');
  const replaceTargets = [];
  const insertTargets = [];
  const commitWorktrees = [];
  for (const row of matrix.querySelectorAll('.insp-row')) {
    const w = row.querySelector('input[data-role="write"]');
    const c = row.querySelector('input[data-role="commit"]');
    if (!w || !w.checked) continue;
    const wtRel = w.value;
    if (w.dataset.kind === 'insert') {
      const posSel = row.querySelector('select[data-role="insert-pos"]');
      const secSel = row.querySelector('select[data-role="insert-section"]');
      const position = posSel ? posSel.value : 'end';
      const sectionHeading = (position === 'before_section' || position === 'after_section') && secSel
        ? secSel.value
        : '';
      insertTargets.push({
        worktree: wtRel,
        position,
        section_heading: sectionHeading,
      });
    } else {
      replaceTargets.push(wtRel);
    }
    if (c && c.checked && !c.disabled) {
      commitWorktrees.push(wtRel);
    }
  }
  return { replaceTargets, insertTargets, commitWorktrees };
}

async function saveSharedFromStudio(triggerBtn, snap) {
  const isCreateMode = snap.agentsMode === 'create_shared';
  const expectedRootKey = `${snap.teamId}|${snap.workspaceRoot}`;
  if (isCreateMode && createSharedDraftRootKey !== expectedRootKey) {
    byId('doc-error').textContent = '工作区已变化，旧建组草稿已失效，请重新填写后再创建。';
    return;
  }
  const content = byId('doc-textarea').value;
  if (!content.trim()) {
    byId('doc-error').textContent = '请输入共享规范正文';
    byId('doc-textarea').focus();
    return;
  }
  const { replaceTargets, insertTargets, commitWorktrees } = readSyncTargets();
  if (!replaceTargets.length && !insertTargets.length) {
    byId('sync-error').textContent = '请至少勾选一棵目标工作树';
    switchInspector('sync');
    return;
  }
  triggerBtn.disabled = true;
  byId('doc-error').textContent = '';
  byId('sync-error').textContent = '';
  try {
    const res = await api('/control/doc', {
      team_id: snap.teamId,
      action: 'save_shared',
      content,
      target_worktrees: replaceTargets,
      insert_targets: insertTargets,
      commit_worktrees: commitWorktrees,
      note: byId('doc-note').value.trim(),
      expected_workspace_root: snap.workspaceRoot,
    });
    if (isCreateMode) {
      activeAgentsMode = 'shared';
    }
    await refreshFn();
    await loadDocsStudio();
    flashButtonDone(triggerBtn, isCreateMode ? '✓ 已创建' : '✓ 已同步');
    const cs = formatCommitSummary(res.commits);
    const insertedCount = (res.inserted || []).length;
    const replacedCount = (res.synced || []).length - insertedCount;
    let summary;
    if (isCreateMode) {
      summary = `已创建并写入 ${insertedCount} 棵共享规范`;
    } else if (insertedCount > 0 && replacedCount > 0) {
      summary = `已同步 ${replacedCount} 棵，新纳入 ${insertedCount} 棵共享规范`;
    } else if (insertedCount > 0) {
      summary = `已新纳入 ${insertedCount} 棵共享规范`;
    } else {
      summary = `已同步 ${replacedCount} 棵共享规范`;
    }
    toast(cs ? `${summary}（${cs}）` : summary);
  } catch (err) {
    handleError(err, byId('doc-error'));
  } finally {
    if (activeView && activeView.seq === snap.seq) triggerBtn.disabled = false;
  }
}

export function initDocsStudioEvents({ refresh }) {
  refreshFn = refresh;
  initDocsDiffEvents({ onHunkAction: triggerSimilarFromHunk });

  for (const segBtn of document.querySelectorAll('#inspector-tabs .seg-btn')) {
    segBtn.addEventListener('click', () => switchInspector(segBtn.dataset.insp));
  }

  for (const ev of ['mouseup', 'keyup', 'select']) {
    byId('doc-textarea').addEventListener(ev, updateSelectionBar);
  }

  byId('sel-find-similar').addEventListener('click', () => {
    const sel = getEditorSelection();
    byId('similar-query-input').value = sel;
    switchInspector('similar');
    if (sel) runSimilarSearch();
  });

  byId('sel-batch-append').addEventListener('click', () => {
    const sel = getEditorSelection();
    if (sel) byId('append-text-input').value = sel;
    switchInspector('append');
  });

  byId('doc-reload-btn').addEventListener('click', () => loadDocsStudio());

  byId('doc-toggle-ext-diff').addEventListener('click', () => {
    if (activeDocKey === 'agents' && activeAgentsMode === 'shared') {
      const ext = agentsOverview?.shared_group?.external;
      const v0 = ext?.versions?.[0];
      if (v0?.diff_from_baseline) {
        openInlineDiff('外改对比：Hub 共享基线 → 磁盘新版', v0.diff_from_baseline, { isAgents: true });
      }
      return;
    }
    if (currentDocData?.external_diff) {
      openInlineDiff(
        `外改对比：Hub 基线 → 磁盘当前（${currentDocData.target || currentDocData.label}）`,
        currentDocData.external_diff,
        { isAgents: activeDocKey === 'agents' },
      );
    }
  });

  byId('shared-pair-diff-btn').addEventListener('click', async () => {
    const snap = requireCommittedView(currentTeam());
    if (!snap) return;
    const leftHash = byId('shared-pair-left').value;
    const rightHash = byId('shared-pair-right').value;
    if (!leftHash || !rightHash || leftHash === rightHash) {
      toast('请选择两个不同的版本进行对比', 'warn');
      return;
    }
    try {
      const res = await api('/control/doc', {
        team_id: snap.teamId,
        action: 'diff_shared_versions',
        left_hash: leftHash,
        right_hash: rightHash,
      });
      if (!activeView || activeView.seq !== snap.seq) return;
      openInlineDiff(`版本对比：${res.left_label} → ${res.right_label}`, res.diff, { isAgents: true });
    } catch (err) {
      handleError(err, byId('doc-error'));
    }
  });

  byId('doc-toggle-drift-diff').addEventListener('click', () => {
    const sg = agentsOverview?.shared_group || {};
    const canonicalLabel = sg.canonical_label || sg.canonical_worktree || '-';
    const wtInfo = (agentsOverview?.worktrees || []).find(w => w.relative === activeDocWorktree);
    if (wtInfo?.drift_inline) {
      openInlineDiff(`漂移对比：基准 (${canonicalLabel}) → ${wtInfo.label}`, wtInfo.drift_inline, { isAgents: true });
    }
  });

  byId('doc-accept-external-btn').addEventListener('click', async event => {
    const snap = requireCommittedView(currentTeam());
    if (!snap) {
      byId('doc-error').textContent = '文档视图尚未加载完成或已切换，请刷新后重试。';
      return;
    }
    const btn = event.currentTarget;
    btn.disabled = true;
    byId('doc-error').textContent = '';
    try {
      if (snap.docKey === 'agents' && snap.agentsMode === 'shared') {
        const ext = snap.overview?.shared_group?.external;
        const v0 = ext?.versions?.[0];
        if (!ext || !v0) return;
        await api('/control/doc', {
          team_id: snap.teamId,
          action: 'accept_shared_external',
          mode: 'accept_only',
          chosen_hash: v0.hash,
          expected_state: ext.expected_state,
        });
      } else if (snap.docKey === 'agents') {
        if (!snap.docData?.can_accept_external || !snap.docData?.expected_state) return;
        await api('/control/doc', {
          team_id: snap.teamId,
          action: 'accept_external',
          doc_key: 'agents',
          worktree: snap.worktree,
          expected_state: snap.docData.expected_state,
        });
      } else {
        await api('/control/doc', {
          team_id: snap.teamId,
          action: 'accept_external',
          doc_key: snap.docKey,
          worktree: '',
          expected_workspace_root: snap.workspaceRoot,
        });
      }
      await refreshFn();
      await loadDocsStudio();
      toast('已采纳磁盘版本');
    } catch (err) {
      handleError(err, byId('doc-error'));
    } finally {
      if (activeView && activeView.seq === snap.seq) btn.disabled = false;
    }
  });

  byId('doc-save-btn').addEventListener('click', async event => {
    const snap = requireCommittedView(currentTeam());
    if (!snap || snap.readOnly) {
      byId('doc-error').textContent = '文档视图尚未加载完成、为只读或已切换，请先重新加载。';
      return;
    }
    const btn = event.currentTarget;
    if (snap.docKey === 'agents' && (snap.agentsMode === 'shared' || snap.agentsMode === 'create_shared')) {
      await saveSharedFromStudio(btn, snap);
      return;
    }
    btn.disabled = true;
    byId('doc-error').textContent = '';
    try {
      const payload = {
        team_id: snap.teamId,
        action: 'save',
        doc_key: snap.docKey,
        worktree: snap.docKey === 'agents' ? snap.worktree : '',
        content: byId('doc-textarea').value,
        note: byId('doc-note').value.trim(),
        expected_workspace_root: snap.workspaceRoot,
      };
      if (snap.docKey === 'agents') {
        if (snap.docData?.has_shared_markers) {
          payload.content_scope = 'independent';
        }
        if (byId('doc-single-commit').checked) {
          payload.auto_commit = true;
          payload.commit_worktrees = [snap.worktree];
        }
      }
      const res = await api('/control/doc', payload);
      await refreshFn();
      await loadDocsStudio();
      flashButtonDone(btn, '✓ 已保存');
      const cs = formatCommitSummary(res.commits);
      toast(cs ? `已保存（${cs}）` : '已保存');
    } catch (err) {
      handleError(err, byId('doc-error'));
    } finally {
      if (activeView && activeView.seq === snap.seq && !snap.readOnly) btn.disabled = false;
    }
  });

  byId('sync-jump-shared').addEventListener('click', () => {
    const sg = agentsOverview?.shared_group || {};
    if (sg.count > 0) {
      activeDocKey = 'agents';
      activeAgentsMode = 'shared';
      loadDocsStudio();
    } else {
      enterCreateSharedMode();
    }
  });

  byId('mobile-toggle-rail').addEventListener('click', event => {
    const studio = byId('docs-studio');
    const open = studio.classList.toggle('rail-open');
    event.currentTarget.setAttribute('aria-expanded', String(open));
    event.currentTarget.textContent = open ? '收起目录' : '目录';
  });

  byId('mobile-jump-insp').addEventListener('click', () => {
    const insp = document.querySelector('.studio-inspector');
    if (insp) insp.scrollIntoView({ behavior: 'smooth', block: 'start' });
  });

  byId('sync-write-all').addEventListener('click', () => {
    const isCreateMode = activeAgentsMode === 'create_shared';
    for (const row of byId('sync-wt-matrix').querySelectorAll('.insp-row')) {
      const w = row.querySelector('input[data-role="write"]');
      if (!w) continue;
      if (!isCreateMode && w.dataset.kind !== 'replace') continue;
      if (!w.checked) {
        w.checked = true;
        w.dispatchEvent(new Event('change'));
      }
    }
  });
  byId('sync-commit-all').addEventListener('click', () => {
    for (const row of byId('sync-wt-matrix').querySelectorAll('.insp-row')) {
      const w = row.querySelector('input[data-role="write"]');
      const c = row.querySelector('input[data-role="commit"]');
      if (w && w.checked && c && c.dataset.untracked !== '1') {
        c.disabled = false;
        c.checked = true;
      }
    }
  });
  byId('sync-commit-none').addEventListener('click', () => {
    for (const c of byId('sync-wt-matrix').querySelectorAll('input[data-role="commit"]')) c.checked = false;
  });

  byId('doc-reset-btn').addEventListener('click', async event => {
    const snap = requireCommittedView(currentTeam());
    if (!snap || snap.docKey === 'agents') {
      byId('doc-error').textContent = '文档视图尚未加载完成或已切换，请刷新后重试。';
      return;
    }
    if (!confirm('确认恢复为 Hub 默认模板？')) return;
    const btn = event.currentTarget;
    btn.disabled = true;
    try {
      await api('/control/doc', {
        team_id: snap.teamId, action: 'reset', doc_key: snap.docKey,
        expected_workspace_root: snap.workspaceRoot,
      });
      await refreshFn();
      await loadDocsStudio();
      toast('已恢复默认');
    } catch (err) {
      handleError(err, byId('doc-error'));
    } finally {
      if (activeView && activeView.seq === snap.seq) btn.disabled = false;
    }
  });

  byId('rev-rollback-confirm').addEventListener('click', () => {
    if (previewRevMeta != null) doRollback(previewRevMeta.revId, previewRevMeta);
  });

  byId('rev-load-editor').addEventListener('click', () => {
    const snap = requireCommittedView(currentTeam());
    if (!previewRevMeta || !snap || previewRevMeta.seq !== snap.seq) {
      byId('rev-preview-dialog').close();
      return;
    }
    byId('doc-textarea').value = previewRevMeta.content || '';
    byId('rev-preview-dialog').close();
    toast('已将历史版本载入编辑器，确认后手动保存');
  });

  byId('similar-run-btn').addEventListener('click', runSimilarSearch);
  byId('similar-query-input').addEventListener('keydown', e => {
    if (e.key === 'Enter') { e.preventDefault(); runSimilarSearch(); }
  });

  for (const pill of document.querySelectorAll('[data-sim-threshold]')) {
    pill.addEventListener('click', () => {
      similarThreshold = Number(pill.dataset.simThreshold);
      for (const o of document.querySelectorAll('[data-sim-threshold]')) o.classList.toggle('active', o === pill);
      if (byId('similar-query-input').value.trim()) runSimilarSearch();
    });
  }

  byId('similar-select-rec').addEventListener('click', () => {
    for (const cb of byId('similar-results-list').querySelectorAll('input[data-match-id]')) {
      const m = similarMatches.find(x => x.id === cb.dataset.matchId);
      cb.checked = Boolean(m?.recommended);
    }
    syncSimilarCommitChecks();
  });
  byId('similar-select-all').addEventListener('click', () => {
    for (const cb of byId('similar-results-list').querySelectorAll('input[data-match-id]')) cb.checked = true;
    syncSimilarCommitChecks();
  });
  byId('similar-select-none').addEventListener('click', () => {
    for (const cb of byId('similar-results-list').querySelectorAll('input[data-match-id]')) cb.checked = false;
    syncSimilarCommitChecks();
  });
  byId('similar-commit-all').addEventListener('click', () => {
    for (const cb of byId('similar-commit-checks').querySelectorAll('input[type="checkbox"]')) cb.checked = true;
  });
  byId('similar-commit-none').addEventListener('click', () => {
    for (const cb of byId('similar-commit-checks').querySelectorAll('input[type="checkbox"]')) cb.checked = false;
  });

  for (const btn of document.querySelectorAll('[data-sim-action]')) {
    btn.addEventListener('click', () => setSimilarActionMode(btn.dataset.simAction));
  }

  byId('similar-swap-btn').addEventListener('click', () => {
    const qEl = byId('similar-query-input');
    const rEl = byId('similar-replace-input');
    const tmp = qEl.value;
    qEl.value = rEl.value;
    rEl.value = tmp;
    if (qEl.value.trim()) runSimilarSearch();
  });

  byId('similar-remove-btn').addEventListener('click', async event => {
    const snap = requireCommittedView(currentTeam());
    if (!snap) {
      byId('similar-error').textContent = '文档视图尚未加载完成或已切换，请重新检索后再操作。';
      return;
    }
    const checkedIds = new Set(Array.from(byId('similar-results-list').querySelectorAll('input[data-match-id]:checked'), cb => cb.dataset.matchId));
    const items = similarMatches.filter(m => checkedIds.has(m.id)).map(m => ({
      worktree: m.worktree, start_offset: m.start_offset, end_offset: m.end_offset, expected_text: m.text,
    }));
    if (!items.length) return;
    const isRep = similarActionMode === 'replace';
    const replacement = byId('similar-replace-input').value.trim();
    if (isRep && !replacement) {
      byId('similar-error').textContent = '请输入替换后的新正文';
      byId('similar-replace-input').focus();
      return;
    }
    const commitWorktrees = Array.from(byId('similar-commit-checks').querySelectorAll('input:checked'), cb => cb.value);
    const btn = event.currentTarget;
    btn.disabled = true;
    byId('similar-error').textContent = '';
    try {
      const payload = {
        team_id: snap.teamId,
        action: isRep ? 'batch_replace' : 'batch_remove',
        items,
        commit_worktrees: commitWorktrees,
        note: byId('similar-remove-note').value.trim(),
        expected_workspace_root: snap.workspaceRoot,
      };
      if (isRep) payload.replacement = replacement;
      const res = await api('/control/doc', payload);
      for (const row of byId('similar-results-list').querySelectorAll('.insp-row')) {
        if (checkedIds.has(row.dataset.matchId)) row.classList.add('removing');
      }
      setTimeout(async () => {
        await refreshFn();
        await loadDocsStudio();
        await runSimilarSearch();
        const cs = formatCommitSummary(res.commits);
        const count = isRep ? res.replaced_count : res.removed_count;
        const verb = isRep ? '替换' : '移除';
        toast(cs ? `已${verb} ${count} 条（${cs}）` : `已${verb} ${count} 条约束`);
      }, 200);
    } catch (err) {
      handleError(err, byId('similar-error'));
      if (activeView && activeView.seq === snap.seq) btn.disabled = false;
    }
  });

  byId('append-position').addEventListener('change', event => {
    byId('append-section-select').hidden = event.target.value !== 'section';
  });
  byId('append-scope-shared').addEventListener('click', () => renderAppendInspector('shared'));
  byId('append-scope-all').addEventListener('click', () => renderAppendInspector('all'));
  byId('append-preview-btn').addEventListener('click', runAppendPreview);

  byId('append-apply-btn').addEventListener('click', async event => {
    const snap = requireCommittedView(currentTeam());
    if (!snap) {
      byId('append-error').textContent = '文档视图尚未加载完成或已切换，请刷新后再操作。';
      return;
    }
    const text = byId('append-text-input').value.trim();
    const sel = readInspMatrix(byId('append-wt-matrix'));
    byId('append-error').textContent = '';
    if (!text) { byId('append-error').textContent = '请输入文本'; return; }
    if (!sel.write.length) { byId('append-error').textContent = '请勾选目标工作树'; return; }
    const btn = event.currentTarget;
    btn.disabled = true;
    try {
      const res = await api('/control/doc', {
        team_id: snap.teamId, action: 'batch_append', text, worktrees: sel.write,
        position: byId('append-position').value, section_heading: byId('append-section-select').value,
        commit_worktrees: sel.commit, note: byId('append-note').value.trim(),
        expected_workspace_root: snap.workspaceRoot,
      });
      byId('append-text-input').value = '';
      byId('append-note').value = '';
      await refreshFn();
      await loadDocsStudio();
      flashButtonDone(btn, '✓ 已添加');
      const cs = formatCommitSummary(res.commits);
      toast(cs ? `已添加至 ${res.updated_worktrees.length} 棵（${cs}）` : `已添加至 ${res.updated_worktrees.length} 棵`);
    } catch (err) {
      handleError(err, byId('append-error'));
    } finally {
      if (activeView && activeView.seq === snap.seq) btn.disabled = false;
    }
  });
}
