/* 提交任务恢复层：支持 URL 参数恢复、分享文案正则提取、后台任务列表与草稿缓存。 */

let pipelineEventSource = null;
let pipelineTaskId = null;
let pipelineExitStage = 7;
let pipelineVisitedStages = [];

function extractUrlFromText(raw) {
  const s = String(raw || '').trim();
  if (!s) return '';
  const match = s.match(/https?:\/\/[^\s<>"'\]）)，。；;！？!]+/i);
  if (match) {
    return match[0].replace(/[\/.,;:!?，。；：！？]+$/, '');
  }
  return s;
}

function buildProgressSteps(visitedStages) {
  const visited = Array.isArray(visitedStages) ? visitedStages : [];
  const skippedMediaAudio = visited.includes(6) && !visited.includes(3) && !visited.includes(4) && !visited.includes(5);
  document.getElementById('progress-steps').innerHTML = stages.map((stage, index) => {
    const stageNum = index + 1;
    let label = stage;
    if (skippedMediaAudio && stageNum === 2) label = '下载图片 / 获取字幕';
    if (skippedMediaAudio && (stageNum === 3 || stageNum === 4 || stageNum === 5)) {
      label = `${stage}（图文/字幕直出，已跳过）`;
    }
    return `
      <div class="progress-step" id="pstep-${index}" data-skipped="${(skippedMediaAudio && stageNum >= 3 && stageNum <= 5) ? '1' : '0'}">
        <div class="progress-step-dot"></div><span>${label}</span>
      </div>`;
  }).join('');
}

function renderPipelineStage(stage, status = 'running', visitedStages = null) {
  if (Array.isArray(visitedStages) && visitedStages.length) {
    pipelineVisitedStages = visitedStages;
    buildProgressSteps(pipelineVisitedStages);
  }
  for (let index = 0; index < stages.length; index++) {
    const element = document.getElementById(`pstep-${index}`);
    if (!element) continue;
    const isSkipped = element.dataset.skipped === '1';
    element.className = 'progress-step';
    if (isSkipped) {
      element.style.opacity = '0.45';
      element.style.textDecoration = 'line-through';
      continue;
    }
    element.style.opacity = '';
    element.style.textDecoration = '';
    if (index < stage - 1 || (status === 'completed' && index < pipelineExitStage)) element.classList.add('done');
    else if (index === stage - 1 && status === 'running') element.classList.add('active');
  }
}

async function attachPipelineTask(taskId) {
  if (pipelineEventSource) pipelineEventSource.close();
  pipelineTaskId = taskId;
  pipelineVisitedStages = [];
  localStorage.setItem('lfv.pipelineTaskId', String(taskId));
  const progress = document.getElementById('submit-progress');
  const result = document.getElementById('submit-result');
  progress.classList.add('active');
  buildProgressSteps([]);
  result.textContent = `后台任务 #${taskId} 运行中；你可以离开此页面，稍后在下方任务队列随时查看。`;

  try {
    const taskResponse = await fetch(`/api/pipeline/tasks/${taskId}`);
    const task = await taskResponse.json();
    if (task.status === 'not_found') throw new Error('任务不存在');
    pipelineExitStage = task.exit_stage || 7;
    if (task.input_text) {
      const urlInput = document.getElementById('submit-url');
      if (urlInput && !urlInput.value.trim()) urlInput.value = task.input_text;
    }
    renderPipelineStage(task.current_stage, task.status);
    if (['completed', 'failed', 'cancelled'].includes(task.status)) {
      finishPipelineTask(task.status, task.error || '');
      loadRecentTasks();
      return;
    }
  } catch (error) {
    result.textContent = `无法恢复任务: ${error.message}`;
    localStorage.removeItem('lfv.pipelineTaskId');
    return;
  }

  const source = new EventSource(`/api/pipeline/tasks/${taskId}/stream`);
  pipelineEventSource = source;
  source.onmessage = event => {
    const data = JSON.parse(event.data);
    if (data.type === 'progress') {
      renderPipelineStage(data.stage, data.status, data.visited_stages);
      result.textContent = `后台处理中 (#${taskId}) · ${stages[(data.stage || 1) - 1] || data.stage_name}`;
      loadRecentTasks();
    } else if (data.type === 'done') {
      source.close();
      if (Array.isArray(data.visited_stages)) {
        renderPipelineStage(pipelineExitStage, data.status, data.visited_stages);
      }
      finishPipelineTask(data.status, data.error || '');
      loadRecentTasks();
    }
  };
  source.onerror = () => {
    result.textContent = `正在重新连接后台任务 #${taskId}…`;
  };
}

function finishPipelineTask(status, error) {
  if (pipelineEventSource) pipelineEventSource.close();
  pipelineEventSource = null;
  const result = document.getElementById('submit-result');
  if (status === 'completed') {
    renderPipelineStage(pipelineExitStage, 'completed', pipelineVisitedStages);
    result.innerHTML = pipelineExitStage === 7
      ? '✓ 处理完成，已写入知识库 · <a href="/library" style="color:var(--accent);text-decoration:underline">去知识库查看</a>'
      : '✓ 已完成指定处理阶段。';
  } else {
    result.textContent = `✕ ${status === 'cancelled' ? '任务已取消' : '处理失败'}: ${error || '未知错误'}`;
  }
  localStorage.removeItem('lfv.pipelineTaskId');
  pipelineTaskId = null;
}

async function submitUrl() {
  const inputEl = document.getElementById('submit-url');
  const cleaned = extractUrlFromText(inputEl.value);
  if (!cleaned) return;
  inputEl.value = cleaned;
  const result = document.getElementById('submit-result');
  result.textContent = '正在提交任务…';
  try {
    const template = document.getElementById('tpl-select').value;
    pipelineExitStage = currentMode === 'semi' ? parseInt(document.getElementById('exit-select').value) : 7;
    const response = await fetch('/api/pipeline/submit', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({url: cleaned, mode: currentMode, exit_stage: pipelineExitStage, template}),
    });
    const data = await response.json();
    if (!response.ok || !data.task_id) throw new Error(data.error || '提交失败');
    sessionStorage.removeItem('lfv.draft.submitUrl');
    attachPipelineTask(data.task_id);
    loadRecentTasks();
  } catch (error) {
    result.textContent = `✕ 网络错误: ${error.message}`;
  }
}

function _escSubmit(s) {
  return String(s || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

async function loadRecentTasks(manual = false) {
  const listEl = document.getElementById('recent-tasks-list');
  const badgeEl = document.getElementById('recent-tasks-badge');
  const refreshBtn = document.getElementById('recent-tasks-refresh-btn');
  if (!listEl) return;
  if (manual && refreshBtn) {
    refreshBtn.disabled = true;
    refreshBtn.textContent = '刷新中...';
  }
  try {
    const resp = await fetch('/api/pipeline/tasks', { cache: 'no-store' });
    const data = await resp.json();
    const tasks = (data.tasks || []).slice(0, 12);
    const activeCnt = tasks.filter(t => ['running', 'queued', 'pending'].includes(t.status)).length;
    if (badgeEl) {
      if (activeCnt > 0) {
        badgeEl.textContent = `${activeCnt} 个进行中`;
        badgeEl.style.display = 'inline-block';
      } else {
        badgeEl.style.display = 'none';
      }
    }
    if (!tasks.length) {
      listEl.innerHTML = '<div style="padding:18px;text-align:center;border:1px dashed var(--border-default);border-radius:4px;font-size:12.5px;color:var(--text-tertiary)">暂无后台或近期处理任务，提交链接后会在此实时追踪。</div>';
      return;
    }
    const statusMap = {
      running:   { label: '处理中', bg: 'rgba(223,79,46,.12)', color: '#c84222', dot: '#df4f2e' },
      queued:    { label: '排队中', bg: 'rgba(223,79,46,.10)', color: '#c84222', dot: '#df4f2e' },
      pending:   { label: '排队中', bg: 'rgba(223,79,46,.10)', color: '#c84222', dot: '#df4f2e' },
      completed: { label: '已完成', bg: 'rgba(31,122,76,.11)', color: '#1b6d43', dot: '#1f7a4c' },
      failed:    { label: '失败',   bg: 'rgba(200,58,43,.11)', color: '#b42b1e', dot: '#c83a2b' },
      cancelled: { label: '已取消', bg: 'rgba(19,32,57,.07)',  color: '#667080', dot: '#8a94a6' },
    };
    listEl.innerHTML = tasks.map(t => {
      const st = statusMap[t.status] || { label: t.status, bg: 'rgba(19,32,57,.07)', color: '#667080', dot: '#8a94a6' };
      const title = t.item_title || t.input_text || `任务 #${t.id}`;
      const curStage = Math.max(0, Number(t.current_stage || 0));
      const exitStage = Math.max(1, Number(t.exit_stage || 7));
      const pct = t.status === 'completed' ? 100 : Math.min(95, Math.round((curStage / exitStage) * 100));
      const stageLabel = curStage > 0 ? (stages[curStage - 1] || '') : '等待调度';
      const isSelected = Number(pipelineTaskId) === Number(t.id);
      const sourceTag = t.item_source ? `<span style="font:600 10px/1 var(--font-mono,monospace);text-transform:uppercase;padding:2px 6px;border-radius:3px;background:rgba(19,32,57,.07);color:#132039">${_escSubmit(t.item_source)}</span>` : '';
      const libLink = (t.status === 'completed' && t.item_id)
        ? `<a href="/library" onclick="event.stopPropagation()" style="font-size:11.5px;color:var(--accent);text-decoration:underline;margin-left:8px">查看知识库</a>`
        : '';
      const isActive = ['running', 'queued', 'pending'].includes(t.status);
      const cancelBtn = isActive
        ? `<button type="button" onclick="event.stopPropagation();cancelPipelineTask(${t.id}, this)" style="border:1px solid rgba(200,58,43,.35);background:rgba(200,58,43,.06);color:#b42b1e;border-radius:4px;padding:2px 8px;font-size:11px;font-weight:600;cursor:pointer">取消</button>`
        : '';
      return `
        <div onclick="attachPipelineTask(${t.id})" style="padding:12px 14px;border:1px solid ${isSelected ? 'var(--accent)' : 'var(--border-subtle)'};border-left:3px solid ${st.dot};border-radius:4px;background:${isSelected ? '#fffdf8' : 'var(--bg-surface, #f8f5ed)'};box-shadow:${isSelected ? '0 2px 10px rgba(19,32,57,.06)' : 'none'};cursor:pointer;transition:border-color .15s,background .15s">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:10px">
            <div style="min-width:0;flex:1;display:flex;align-items:center;gap:8px">
              <span style="font:600 11px/1 var(--font-mono,monospace);color:var(--text-tertiary)">#${t.id}</span>
              ${sourceTag}
              <span style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis;color:var(--text-primary);font-size:13px;font-weight:600">${_escSubmit(title)}</span>
            </div>
            <div style="flex-shrink:0;display:flex;align-items:center;gap:8px">
              ${cancelBtn}
              <span style="display:inline-flex;align-items:center;gap:5px;padding:3px 8px;border-radius:99px;background:${st.bg};color:${st.color};font-size:11px;font-weight:600">
                <span style="width:6px;height:6px;border-radius:50%;background:${st.dot}"></span>${st.label}
              </span>
            </div>
          </div>
          <div style="margin-top:8px;height:3px;border-radius:2px;background:rgba(19,32,57,.08);overflow:hidden">
            <div style="width:${pct}%;height:100%;background:${st.dot};transition:width .25s ease"></div>
          </div>
          <div style="display:flex;align-items:center;justify-content:space-between;margin-top:6px;font-size:11.5px;color:var(--text-tertiary)">
            <span>${_escSubmit(stageLabel)}${t.error ? ' · ' + _escSubmit(String(t.error).slice(0, 60)) : ''}${libLink}</span>
            <span style="font-family:var(--font-mono,monospace);font-size:11px">${_escSubmit(t.created_at || '')}</span>
          </div>
        </div>`;
    }).join('');
  } catch (e) {
    listEl.innerHTML = `<div style="padding:12px;font-size:12px;color:var(--error,#c83a2b)">加载任务列表失败：${_escSubmit(e.message)}</div>`;
  } finally {
    if (manual && refreshBtn) {
      refreshBtn.disabled = false;
      refreshBtn.textContent = '刷新队列';
    }
  }
}

async function cancelPipelineTask(taskId, btnEl) {
  if (btnEl) {
    btnEl.disabled = true;
    btnEl.textContent = '取消中...';
  }
  try {
    const resp = await fetch(`/api/pipeline/tasks/${taskId}/cancel`, { method: 'POST' });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || data.error) {
      alert('取消失败: ' + (data.error || data.detail || `HTTP ${resp.status}（如刚更新后端代码，请先重启 main.py）`));
      if (btnEl) { btnEl.disabled = false; btnEl.textContent = '取消'; }
      return;
    }
    if (Number(pipelineTaskId) === Number(taskId)) {
      finishPipelineTask('cancelled', '用户已取消');
    }
    await loadRecentTasks();
  } catch (e) {
    alert('取消请求失败: ' + e.message);
    if (btnEl) { btnEl.disabled = false; btnEl.textContent = '取消'; }
  }
}

// 粘贴分享文案自动提取链接 + 草稿自动缓存
(function initSubmitPage() {
  const urlInput = document.getElementById('submit-url');
  if (urlInput) {
    const draft = sessionStorage.getItem('lfv.draft.submitUrl');
    if (draft && !urlInput.value) urlInput.value = draft;
    urlInput.addEventListener('input', () => {
      sessionStorage.setItem('lfv.draft.submitUrl', urlInput.value);
    });
    urlInput.addEventListener('paste', () => {
      setTimeout(() => {
        const extracted = extractUrlFromText(urlInput.value);
        if (extracted && extracted !== urlInput.value.trim()) {
          urlInput.value = extracted;
          sessionStorage.setItem('lfv.draft.submitUrl', extracted);
        }
      }, 0);
    });
  }

  const params = new URLSearchParams(window.location.search);
  const queryTaskId = parseInt(params.get('task_id') || '0', 10);
  const savedTaskId = parseInt(localStorage.getItem('lfv.pipelineTaskId') || localStorage.getItem('lfv_active_task_id') || '0', 10);
  const initialTaskId = queryTaskId || savedTaskId;
  if (initialTaskId) {
    attachPipelineTask(initialTaskId);
  }
  loadRecentTasks();
})();
