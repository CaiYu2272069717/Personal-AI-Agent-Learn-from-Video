/**
 * Chat.js — Agent 流式对话前端
 * 支持 SSE 实时流式、思考过程展开/折叠、工具调用状态、Markdown 渲染
 */

/* ====== State ====== */
let conversationId = 0;
let currentRunId = null;
let isStreaming = false;
let currentReader = null;
let messages = [];  // {role, content}
let fullAccess = false;
let welcomeHtmlCache = '';  // 首页 welcome 缓存
let uploadedFiles = [];  // 已上传到工作目录的文件 [{name, rel_path}]
let userScrolledUp = false;  // 用户手动上翻时暂停流式自动滚底

/* ====== DOM refs ====== */
const $ = id => document.getElementById(id);

/* ====== Init ====== */
document.addEventListener('DOMContentLoaded', () => {
    const params = new URLSearchParams(window.location.search);
    const prefill = params.get('prefill');
    const chatInput = $('chat-input');
    if (prefill && chatInput) {
        chatInput.value = prefill;
        autoResize();
        window.history.replaceState({}, '', '/chat');
        chatInput.focus();
    } else if (chatInput) {
        // 切页草稿恢复
        const draft = sessionStorage.getItem('lfv.draft.chatInput');
        if (draft) {
            chatInput.value = draft;
            autoResize();
        }
    }
    if (chatInput) {
        chatInput.addEventListener('input', () => {
            sessionStorage.setItem('lfv.draft.chatInput', chatInput.value);
        });
    }
    // 监听消息区滚动：用户上翻时暂停自动滚底，回到贴底附近恢复
    const msgContainer = $('chat-messages');
    if (msgContainer) {
        msgContainer.addEventListener('scroll', () => {
            const distToBottom = msgContainer.scrollHeight - msgContainer.scrollTop - msgContainer.clientHeight;
            userScrolledUp = distToBottom > 64;
        }, { passive: true });
    }
    // 缓存 welcome HTML（只在首次加载时保存，后续不会丢失）
    const welcomeEl = $('chat-welcome');
    if (welcomeEl) welcomeHtmlCache = welcomeEl.outerHTML;
    loadConversations();
    loadFullAccessState();
    loadModelSwitcherState();
    loadContextUsage();
    // 工作空间弹窗中的 full-access 开关也绑定同步
    const wsToggle = $('workspace-full-access');
    if (wsToggle) {
        wsToggle.addEventListener('change', function() {
            setAgentFullAccess(this.checked);
        });
    }
    // 点击外部关闭模型切换浮层与上下文浮层
    document.addEventListener('click', (e) => {
        const wrap = $('model-switcher');
        const pop = $('model-switcher-popover');
        if (wrap && pop && pop.style.display !== 'none' && !wrap.contains(e.target)) {
            pop.style.display = 'none';
        }
        const ctxWrap = $('context-widget');
        const ctxPop = $('context-popover');
        if (ctxWrap && ctxPop && ctxPop.style.display !== 'none' && !ctxWrap.contains(e.target)) {
            ctxPop.style.display = 'none';
        }
    });
});

function autoResize() {
    const el = $('chat-input');
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = Math.min(el.scrollHeight, 200) + 'px';
}

/* ====== Slash Command Suggestions ====== */
let skillsCache = null;
let selectedSuggestionIdx = -1;

async function loadSkillsCache() {
    if (skillsCache) return skillsCache;
    try {
        const resp = await fetch('/api/extensions/skills');
        if (resp.ok) {
            skillsCache = await resp.json();
        }
    } catch(e) { console.error(e); }
    return skillsCache || [];
}

function handleInput() {
    autoResize();
    const ta = $('chat-input');
    if (!ta) return;
    checkVideoUrlHint(ta.value);
    // '/' 仅在开头唤起技能；'@' 在任意位置唤起工作区文件检索
    if (ta.value.startsWith('/')) {
        hideFileSuggestions();
        handleSlashSuggestion(ta.value);
    } else {
        $('skill-suggestions').style.display = 'none';
        handleFileSuggestion(ta);
    }
}

async function handleSlashSuggestion(value) {
    const panel = $('skill-suggestions');
    if (!panel) return;
    // Only trigger when input starts with '/'
    if (!value.startsWith('/')) {
        panel.style.display = 'none';
        selectedSuggestionIdx = -1;
        return;
    }
    const query = value.slice(1).trim().toLowerCase();
    const skills = await loadSkillsCache();
    let filtered = skills;
    if (query) {
        filtered = skills.filter(s =>
            s.name.toLowerCase().includes(query) ||
            (s.description || '').toLowerCase().includes(query) ||
            (s.display_name || '').toLowerCase().includes(query)
        );
    }
    if (filtered.length === 0) {
        panel.style.display = 'none';
        selectedSuggestionIdx = -1;
        return;
    }
    const items = filtered.slice(0, 8).map((s, i) => `
        <div class="skill-suggestion-item${i === selectedSuggestionIdx ? ' active' : ''}" data-idx="${i}" data-name="${s.name}">
            <span class="skill-name">/${s.name}</span>
            <span class="skill-desc">${s.display_name || s.description || ''}</span>
            <span class="skill-kbd">Tab</span>
        </div>
    `).join('');
    panel.innerHTML = `<div class="skill-suggestions-header">Skills · 输入过滤 · ↑↓ 选择 · Tab 确认</div>${items}`;
    panel.style.display = 'block';
    panel.querySelectorAll('.skill-suggestion-item').forEach(item => {
        item.onclick = () => selectSkillSuggestion(item.dataset.name);
    });
}

function selectSkillSuggestion(name) {
    const ta = $('chat-input');
    ta.value = '/' + name + ' ';
    ta.focus();
    $('skill-suggestions').style.display = 'none';
    selectedSuggestionIdx = -1;
}

function handleSuggestionKeydown(e) {
    const panel = $('skill-suggestions');
    if (!panel || panel.style.display === 'none') return false;
    const items = panel.querySelectorAll('.skill-suggestion-item');
    if (items.length === 0) return false;
    if (e.key === 'ArrowDown') {
        e.preventDefault();
        selectedSuggestionIdx = (selectedSuggestionIdx + 1) % items.length;
        updateSuggestionHighlight(items);
        return true;
    } else if (e.key === 'ArrowUp') {
        e.preventDefault();
        selectedSuggestionIdx = (selectedSuggestionIdx - 1 + items.length) % items.length;
        updateSuggestionHighlight(items);
        return true;
    } else if (e.key === 'Tab' || (e.key === 'Enter' && selectedSuggestionIdx >= 0)) {
        e.preventDefault();
        if (selectedSuggestionIdx >= 0 && selectedSuggestionIdx < items.length) {
            selectSkillSuggestion(items[selectedSuggestionIdx].dataset.name);
        } else if (items.length > 0) {
            selectSkillSuggestion(items[0].dataset.name);
        }
        return true;
    } else if (e.key === 'Escape') {
        panel.style.display = 'none';
        selectedSuggestionIdx = -1;
        return true;
    }
    return false;
}

function updateSuggestionHighlight(items) {
    items.forEach((item, i) => {
        item.classList.toggle('active', i === selectedSuggestionIdx);
    });
}


/* ====== @ 工作区文件检索 ====== */
let fileSuggestState = { items: [], idx: -1, tokenStart: -1, query: '' };
let fileSuggestTimer = null;

function hideFileSuggestions() {
    const panel = $('file-suggestions');
    if (panel) panel.style.display = 'none';
    fileSuggestState.idx = -1;
    fileSuggestState.tokenStart = -1;
}

function currentAtToken(ta) {
    // 找到光标前最近的 '@'，且其后不含空白，视为正在输入的引用 token
    const pos = ta.selectionStart;
    const text = ta.value.slice(0, pos);
    const at = text.lastIndexOf('@');
    if (at === -1) return null;
    const token = text.slice(at + 1);
    if (/\s/.test(token)) return null;
    // '@' 前必须是行首或空白，避免匹配邮箱等
    if (at > 0 && !/\s/.test(text[at - 1])) return null;
    return { start: at, query: token };
}

function handleFileSuggestion(ta) {
    const tok = currentAtToken(ta);
    if (!tok) { hideFileSuggestions(); return; }
    fileSuggestState.tokenStart = tok.start;
    fileSuggestState.query = tok.query;
    if (fileSuggestTimer) clearTimeout(fileSuggestTimer);
    fileSuggestTimer = setTimeout(() => fetchFileSuggestions(tok.query), 120);
}

async function fetchFileSuggestions(query) {
    let items = [];
    try {
        const resp = await fetch('/api/agent/workspace-files?query=' + encodeURIComponent(query));
        if (resp.ok) items = (await resp.json()).items || [];
    } catch(e) { /* ignore */ }
    fileSuggestState.items = items;
    fileSuggestState.idx = -1;
    renderFileSuggestions();
}

function renderFileSuggestions() {
    const panel = $('file-suggestions');
    if (!panel) return;
    const items = fileSuggestState.items;
    if (!items.length) { hideFileSuggestions(); return; }
    const rows = items.map((it, i) => {
        const icon = it.type === 'dir' ? '📁' : '📄';
        return `
        <div class="skill-suggestion-item${i === fileSuggestState.idx ? ' active' : ''}" data-idx="${i}">
            <span class="skill-name">${icon} ${escapeHtml(it.name)}</span>
            <span class="skill-desc">${escapeHtml(it.rel_path)}</span>
            <span class="skill-kbd">Tab</span>
        </div>`;
    }).join('');
    panel.innerHTML = `<div class="skill-suggestions-header">工作区文件 · ↑↓ 选择 · Tab 确认</div>${rows}`;
    panel.style.display = 'block';
    panel.querySelectorAll('.skill-suggestion-item').forEach(item => {
        item.onclick = () => selectFileSuggestion(parseInt(item.dataset.idx));
    });
}

function selectFileSuggestion(idx) {
    const it = fileSuggestState.items[idx];
    const ta = $('chat-input');
    if (!it || !ta) return;
    const start = fileSuggestState.tokenStart;
    const pos = ta.selectionStart;
    const before = ta.value.slice(0, start);
    const after = ta.value.slice(pos);
    const insert = '@' + it.rel_path + (it.type === 'dir' ? '' : ' ');
    ta.value = before + insert + after;
    const caret = (before + insert).length;
    ta.focus();
    ta.setSelectionRange(caret, caret);
    // 选中目录后继续检索其子项；选中文件后关闭
    if (it.type === 'dir') {
        handleFileSuggestion(ta);
    } else {
        hideFileSuggestions();
    }
    autoResize();
}

function handleFileSuggestKeydown(e) {
    const panel = $('file-suggestions');
    if (!panel || panel.style.display === 'none') return false;
    const items = fileSuggestState.items;
    if (!items.length) return false;
    if (e.key === 'ArrowDown') {
        e.preventDefault();
        fileSuggestState.idx = (fileSuggestState.idx + 1) % items.length;
        renderFileSuggestions();
        return true;
    } else if (e.key === 'ArrowUp') {
        e.preventDefault();
        fileSuggestState.idx = (fileSuggestState.idx - 1 + items.length) % items.length;
        renderFileSuggestions();
        return true;
    } else if (e.key === 'Tab' || (e.key === 'Enter' && fileSuggestState.idx >= 0)) {
        e.preventDefault();
        selectFileSuggestion(fileSuggestState.idx >= 0 ? fileSuggestState.idx : 0);
        return true;
    } else if (e.key === 'Escape') {
        hideFileSuggestions();
        return true;
    }
    return false;
}

/* ====== Send Message ====== */
function handleKey(e) {
    // Let suggestion panels handle keys first (skill '/' then file '@')
    if (handleSuggestionKeydown(e)) return;
    if (handleFileSuggestKeydown(e)) return;
    if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        sendMessage();
    }
}

async function sendMessage() {
    const input = $('chat-input');
    let message = input.value.trim();
    if ((!message && !uploadedFiles.length) || isStreaming) return;

    // 把已上传文件作为工作区引用附加到消息，让 Agent 知道可直接读取这些文件
    if (uploadedFiles.length) {
        const refs = uploadedFiles.map(f => `@${f.rel_path}`).join(' ');
        const note = `[已上传到工作目录的文件：${refs}]`;
        message = message ? `${message}\n\n${note}` : note;
    }

    input.value = '';
    input.style.height = 'auto';
    // Close suggestion panels
    const sugPanel = $('skill-suggestions');
    if (sugPanel) sugPanel.style.display = 'none';
    hideFileSuggestions();

    // 移除欢迎区（避免残留 DOM 触发 :has(.chat-welcome) 导致消息区无法滚动）
    const welcome = $('chat-welcome');
    if (welcome) welcome.remove();

    // Show user message (revert button added after backend confirms)
    const userMsgEl = appendUserMessage(message);
    messages.push({ role: 'user', content: message });

    // 发送后清空附件列表
    uploadedFiles = [];
    renderUploadedFiles();

    // Use backend run system (persists conversation + messages)
    startAgentRun(message, userMsgEl);
}

/* ====== Agent Run System (persistent, event-based) ====== */
async function startAgentRun(message, userMsgEl) {
    isStreaming = true;
    toggleStreamUI(true);

    const msgEl = createAssistantBubble();
    const thinkingContainer = msgEl.querySelector('.msg-thinking');
    const thinkingContent = msgEl.querySelector('.msg-thinking-body');
    const contentEl = msgEl.querySelector('.message-content');
    const statusEl = msgEl.querySelector('.msg-status');
    const processList = ensureProcessPanel(msgEl);

    let thinkingText = '';
    let contentText = '';
    try {
        // Step 1: Create run via backend (persists conversation + user message)
        const chatResp = await fetch('/api/agent/chat', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                message,
                conversation_id: conversationId || 0,
            }),
        });
        if (!chatResp.ok) {
            const err = await chatResp.json().catch(() => ({}));
            throw new Error(err.detail || `HTTP ${chatResp.status}`);
        }
        const runData = await chatResp.json();
        conversationId = runData.conversation_id;
        currentRunId = runData.run_id;

        // Add revert button to user message now that we have the ID
        if (userMsgEl && runData.user_message_id) {
            const body = userMsgEl.querySelector('.message-body');
            if (body) {
                const btn = document.createElement('button');
                btn.className = 'msg-revert-btn';
                btn.title = '回退到此轮之前';
                btn.innerHTML = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="1 4 1 10 7 10"/><path d="M3.51 15a9 9 0 1 0 2.13-9.36L1 10"/></svg>';
                btn.onclick = (e) => { e.stopPropagation(); revertToTurn(runData.user_message_id, btn); };
                body.appendChild(btn);
            }
        }

        // Step 2: Connect to SSE event stream
        const streamResp = await fetch(`/api/agent/runs/${runData.run_id}/stream`);
        if (!streamResp.ok) throw new Error(`Stream HTTP ${streamResp.status}`);

        const reader = streamResp.body.getReader();
        const decoder = new TextDecoder();
        currentReader = reader;
        let buffer = '';

        function pump() {
            reader.read().then(({ done, value }) => {
                if (done) {
                    finishStream(contentText, msgEl);
                    loadConversations();
                    return;
                }

                buffer += decoder.decode(value, { stream: true });
                const { events, remaining } = parseSSE(buffer);
                buffer = remaining;

                for (const evt of events) {
                    const data = evt.data || {};
                    switch (evt.type || data.type) {
                        case 'thinking':
                            if (data.content) {
                                thinkingContainer.style.display = 'block';
                                thinkingText += data.content;
                                thinkingContent.textContent = thinkingText;
                                thinkingContent.scrollTop = thinkingContent.scrollHeight;
                                appendProcessEvent(processList, 'thinking', data.content);
                            }
                            break;

                        case 'thinking_done':
                            thinkingContainer.classList.add('collapsed');
                            appendProcessEvent(processList, 'thinking_done', data);
                            break;

                        case 'text':
                        case 'content':
                            contentText += (data.content || '');
                            contentEl.innerHTML = renderMarkdown(contentText);
                            break;

                        case 'text_discard':
                            // 丢弃本轮工具调用前的临时正文，避免与最终答案重复显示
                            contentText = '';
                            contentEl.innerHTML = '';
                            break;

                        case 'tool_call':
                            statusEl.style.display = 'block';
                            appendProcessEvent(processList, 'tool_call', data);
                            statusEl.innerHTML = `<span class="msg-tool-badge">⚡ ${escapeHtml(data.tool || data.content || '工具调用')}</span>`;
                            break;

                        case 'tool_result':
                            appendProcessEvent(processList, 'tool_result', data);
                            statusEl.innerHTML = `<span class="msg-tool-badge done">✓ ${escapeHtml(data.tool || data.content || '完成')}</span>`;
                            break;

                        case 'tool_blocked':
                            appendProcessEvent(processList, 'tool_blocked', data);
                            statusEl.style.display = 'block';
                            statusEl.innerHTML = `<span class="msg-tool-badge">${escapeHtml(data.reason || data.tool || '工具已拦截')}</span>`;
                            break;

                        case 'status':
                            statusEl.style.display = 'block';
                            appendProcessEvent(processList, 'status', data);
                            statusEl.innerHTML = `<span class="msg-tool-badge">${escapeHtml(data.label || data.content || '处理中')}</span>`;
                            break;

                        case 'todos_update':
                            renderAgentTodos(msgEl, data.todos || []);
                            break;

                        case 'usage':
                            updateTelemetryFromEvent(data);
                            break;

                        case 'confirm_needed':
                            showConfirmDialog(data);
                            appendProcessEvent(processList, 'confirm_needed', data);
                            break;

                        case 'done':
                            if (!contentText && data.content) {
                                contentText = data.content;
                                contentEl.innerHTML = renderMarkdown(contentText);
                            }
                            finishStream(contentText, msgEl);
                            loadConversations();
                            loadContextUsage();
                            return;

                        case 'error':
                            appendProcessEvent(processList, 'error', data);
                            contentEl.innerHTML += `<span class="msg-error">❌ ${escapeHtml(data.content || '未知错误')}</span>`;
                            finishStream(contentText, msgEl);
                            loadConversations();
                            return;

                        case 'cancelled':
                            appendProcessEvent(processList, 'cancelled', data);
                            contentEl.innerHTML += `<span class="msg-error">⏹ ${escapeHtml(data.content || '已停止')}</span>`;
                            finishStream(contentText, msgEl);
                            return;
                    }
                }

                scrollToBottom();
                if (isStreaming) pump();
            }).catch(err => {
                console.error('Stream read error:', err);
                contentEl.innerHTML += `<br><span class="msg-error">连接中断: ${err.message}</span>`;
                finishStream(contentText, msgEl);
            });
        }

        pump();
    } catch (err) {
        console.error('Agent run error:', err);
        contentEl.innerHTML = `<span class="msg-error">请求失败: ${escapeHtml(err.message)}</span>`;
        finishStream('', msgEl);
    }
}

function showConfirmDialog(data) {
    const panel = $('chat-confirm');
    if (!panel) return;
    window._pendingCallId = data.call_id || '';
    const body = $('confirm-body');
    if (body) {
        body.innerHTML = `
            <p><strong>工具请求确认</strong></p>
            <p>工具: <code>${escapeHtml(data.tool || '')}</code></p>
            <pre style="max-height:200px;overflow:auto;font-size:12px;background:rgba(0,0,0,.03);padding:8px;border-radius:3px">${escapeHtml(JSON.stringify(data.args || data.arguments || {}, null, 2))}</pre>
        `;
    }
    panel.style.display = 'flex';
}

async function handleConfirm(approved) {
    const panel = $('chat-confirm');
    if (panel) panel.style.display = 'none';
    const callId = window._pendingCallId || '';
    if (!callId) { console.error('No pending call_id for confirm'); return; }
    try {
        const resp = await fetch('/api/agent/confirm', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                conversation_id: conversationId || 0,
                call_id: callId,
                approved,
            }),
        });
        if (!resp.ok) {
            const err = await resp.json().catch(() => ({}));
            console.error('confirm failed:', err.detail || resp.statusText);
        }
    } catch(e) { console.error('confirm error:', e); }
    window._pendingCallId = '';
}

/* ====== SSE Parser ====== */
function parseSSE(buffer) {
    const events = [];
    const blocks = buffer.split('\n\n');
    let remaining = '';

    for (let i = 0; i < blocks.length; i++) {
        const block = blocks[i];
        // Last block might be incomplete
        if (i === blocks.length - 1 && !buffer.endsWith('\n\n')) {
            remaining = block;
            break;
        }
        if (!block.trim()) continue;

        let eventType = null;
        let dataStr = null;

        for (const line of block.split('\n')) {
            if (line.startsWith('event: ')) {
                eventType = line.slice(7).trim();
            } else if (line.startsWith('data: ')) {
                dataStr = line.slice(6);
            } else if (line.startsWith('id: ') || line.startsWith(':')) {
                // id field or comment/heartbeat — skip
            }
        }

        if (dataStr !== null) {
            try {
                const data = JSON.parse(dataStr);
                // Type comes from 'event:' line or from inside JSON data
                const type = eventType || data.type || 'unknown';
                events.push({ type, data });
            } catch (e) {
                // Malformed JSON — skip this block
            }
        }
    }

    return { events, remaining };
}

/* ====== DOM Helpers ====== */
function appendUserMessage(text, opts = {}) {
    const container = $('chat-messages');
    const div = document.createElement('div');
    div.className = 'message user';
    const revertBtn = (opts.canRevert && opts.id)
        ? `<button class="msg-revert-btn" onclick="event.stopPropagation();revertToTurn(${opts.id}, this)" data-text="${escapeHtml(text)}" title="回退到此轮之前"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="1 4 1 10 7 10"/><path d="M3.51 15a9 9 0 1 0 2.13-9.36L1 10"/></svg></button>`
        : '';
    div.innerHTML = `
        <div class="message-avatar user-avatar">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/></svg>
        </div>
        <div class="message-body">
            <div class="message-content">${escapeHtml(text)}</div>
            ${revertBtn}
        </div>
    `;
    container.appendChild(div);
    sessionStorage.removeItem('lfv.draft.chatInput');
    scrollToBottom(true);
    return div;
}

function createAssistantBubble() {
    const container = $('chat-messages');
    const div = document.createElement('div');
    div.className = 'message assistant';
    div.innerHTML = `
        <div class="message-avatar assistant-avatar" style="background:transparent;border:0;padding:0;overflow:hidden">
            <img src="/static/img/logo-shiling.svg?v=1" alt="拾零" style="width:100%;height:100%;display:block">
        </div>
        <div class="message-body">
            <div class="msg-thinking" style="display:none">
                <div class="msg-thinking-header" onclick="this.parentElement.classList.toggle('collapsed')">
                    <span class="msg-thinking-icon">
                        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 2a7 7 0 0 1 7 7c0 2.38-1.19 4.47-3 5.74V17a2 2 0 0 1-2 2h-4a2 2 0 0 1-2-2v-2.26C6.19 13.47 5 11.38 5 9a7 7 0 0 1 7-7z"/><line x1="9" y1="21" x2="15" y2="21"/></svg>
                    </span>
                    <span class="msg-thinking-label">思考过程</span>
                    <span class="msg-thinking-toggle">▼</span>
                </div>
                <div class="msg-thinking-body"></div>
            </div>
            <div class="msg-status" style="display:none"></div>
            <details class="msg-process" open style="display:none"><summary>执行过程 <span class="msg-process-count"></span></summary><div class="msg-process-list"></div></details>
            <div class="message-content"><span class="typing-indicator"><span></span><span></span><span></span></span></div>
        </div>
    `;
    container.appendChild(div);
    scrollToBottom();
    return div;
}

function ensureProcessPanel(msgEl) {
    const panel = msgEl.querySelector('.msg-process');
    if (!panel) return null;
    return panel.querySelector('.msg-process-list');
}

/* ====== Execution trace panel: one collapsible step per event ====== */
const PROCESS_STEP_ICONS = { thinking: '○', tool: '→', done: '✓', error: '✕', wait: '●' };

function refreshProcessSummary(list) {
    const panel = list.closest('.msg-process');
    const count = panel && panel.querySelector('.msg-process-count');
    if (count) count.textContent = list.children.length + ' 步';
}

function createProcessStep(list, type, label, callId) {
    const panel = list.closest('.msg-process');
    if (panel) panel.style.display = 'block';
    const step = document.createElement('details');
    step.className = 'msg-step';
    step.dataset.type = type;
    if (callId) step.dataset.callId = callId;
    step.innerHTML =
        '<summary><span class="msg-step-icon"></span>'
        + '<span class="msg-step-label"></span>'
        + '<span class="msg-step-note"></span></summary>'
        + '<div class="msg-step-body"></div>';
    step.querySelector('.msg-step-label').textContent = label;
    list.appendChild(step);
    refreshProcessSummary(list);
    return step;
}

function setStepState(step, state) {
    step.dataset.state = state;
    const icon = step.querySelector('.msg-step-icon');
    if (icon) icon.textContent = PROCESS_STEP_ICONS[state] || PROCESS_STEP_ICONS.tool;
}

function setStepNote(step, note) {
    const el = step.querySelector('.msg-step-note');
    if (el) el.textContent = note || '';
}

function stepBlock(step, name) {
    const body = step.querySelector('.msg-step-body');
    let block = body.querySelector('pre[data-block="' + name + '"]');
    if (!block) {
        block = document.createElement('pre');
        block.dataset.block = name;
        body.appendChild(block);
    }
    return block;
}

function formatStepPayload(value) {
    if (value === null || value === undefined) return '';
    if (typeof value === 'object') {
        try { return JSON.stringify(value, null, 2); } catch (_) { return String(value); }
    }
    const text = String(value);
    const trimmed = text.trim();
    if (trimmed.startsWith('{') || trimmed.startsWith('[')) {
        try { return JSON.stringify(JSON.parse(trimmed), null, 2); } catch (_) { return text; }
    }
    return text;
}

function oneLine(text, limit) {
    const flat = String(text || '').replace(/\s+/g, ' ').trim();
    return flat.length > limit ? flat.slice(0, limit) + '…' : flat;
}

function findToolStep(list, callId, toolName) {
    if (callId) {
        const byId = list.querySelector('.msg-step[data-call-id="' + CSS.escape(callId) + '"]');
        if (byId) return byId;
    }
    // 无 call_id 时（部分代理不回传）回填最后一个同名未完成步骤。
    const steps = list.querySelectorAll('.msg-step[data-type="tool"][data-state="tool"]');
    for (let i = steps.length - 1; i >= 0; i--) {
        if (!toolName || steps[i].dataset.tool === toolName) return steps[i];
    }
    return null;
}

function appendProcessEvent(list, type, payload) {
    if (!list) return;
    const data = (typeof payload === 'string') ? { content: payload } : (payload || {});

    if (type === 'thinking') {
        // 推理是逐字增量，合并到当前思考步骤，避免上百个碎片行。
        const last = list.lastElementChild;
        let step = (last && last.dataset.type === 'thinking' && last.dataset.state === 'thinking') ? last : null;
        if (!step) {
            step = createProcessStep(list, 'thinking', '思考');
            setStepState(step, 'thinking');
        }
        const block = stepBlock(step, 'thinking');
        block.textContent += (data.content || '');
        setStepNote(step, oneLine(block.textContent.slice(-160), 90));
        return;
    }

    if (type === 'thinking_done') {
        const steps = list.querySelectorAll('.msg-step[data-type="thinking"]');
        const step = steps[steps.length - 1];
        if (step) {
            setStepState(step, 'done');
            const chars = (stepBlock(step, 'thinking').textContent || '').length;
            setStepNote(step, chars ? chars + ' 字' : '');
        }
        return;
    }

    if (type === 'tool_call' || type === 'confirm_needed') {
        const name = data.tool || data.content || '工具调用';
        let step = findToolStep(list, data.call_id, name);
        if (!step || step.dataset.tool !== name) {
            step = createProcessStep(list, 'tool', name, data.call_id);
            step.dataset.tool = name;
        }
        setStepState(step, type === 'confirm_needed' ? 'wait' : 'tool');
        if (data.args !== undefined) {
            const args = formatStepPayload(data.args);
            stepBlock(step, 'args').textContent = args;
            setStepNote(step, oneLine(args, 80));
        }
        if (type === 'confirm_needed') setStepNote(step, data.reason ? oneLine(data.reason, 80) : '等待确认');
        return;
    }

    if (type === 'tool_result') {
        const name = data.tool || '工具';
        let step = findToolStep(list, data.call_id, name);
        if (!step) {
            step = createProcessStep(list, 'tool', name, data.call_id);
            step.dataset.tool = name;
        }
        const result = formatStepPayload(data.result !== undefined ? data.result : data.content);
        if (result) stepBlock(step, 'result').textContent = result;
        const failed = data.rejected || /^\s*\{"error"/.test(result);
        setStepState(step, failed ? 'error' : 'done');
        setStepNote(step, oneLine(result, 80));
        return;
    }

    if (type === 'status') return;  // 心跳事件，已由顶部状态徽章展示

    const labels = { tool_blocked: '工具已拦截', error: '错误', cancelled: '已停止' };
    const step = createProcessStep(list, type, labels[type] || type);
    setStepState(step, type === 'cancelled' ? 'done' : 'error');
    const detail = formatStepPayload(data.reason || data.content || data.result || '');
    if (detail) stepBlock(step, 'detail').textContent = detail;
    setStepNote(step, oneLine([data.tool, detail].filter(Boolean).join(' '), 80));
}

function restoreProcessTrace(msgEl, trace) {
    if (!msgEl || !trace || !Array.isArray(trace.events) || !trace.events.length) return;
    const list = ensureProcessPanel(msgEl);
    if (!list) return;
    for (const event of trace.events) appendProcessEvent(list, event.type, event);
    const panel = list.closest('.msg-process');
    if (panel && list.children.length) panel.removeAttribute('open');
}

function finishStream(text, el) {
    isStreaming = false;
    currentReader = null;
    toggleStreamUI(false);

    // Remove typing indicator if content is empty
    const contentEl = el.querySelector('.message-content');
    const indicator = contentEl.querySelector('.typing-indicator');
    if (indicator) indicator.remove();

    // Hide status after a moment
    const statusEl = el.querySelector('.msg-status');
    if (statusEl) setTimeout(() => { statusEl.style.display = 'none'; }, 3000);
    const processPanel = el.querySelector('.msg-process');
    if (processPanel) processPanel.removeAttribute('open');

    // Save to history
    if (text) {
        messages.push({ role: 'assistant', content: text });
    }

    // Highlight code blocks
    if (typeof hljs !== 'undefined') {
        el.querySelectorAll('pre code').forEach(block => hljs.highlightElement(block));
    }
}

function toggleStreamUI(streaming) {
    const sendBtn = $('send-btn');
    const stopBtn = $('stop-btn');
    if (sendBtn) sendBtn.style.display = streaming ? 'none' : 'flex';
    if (stopBtn) stopBtn.style.display = streaming ? 'flex' : 'none';
}

async function stopGeneration() {
    if (currentReader) {
        currentReader.cancel();
        currentReader = null;
    }
    // Cancel backend run
    if (currentRunId) {
        try {
            await fetch(`/api/agent/runs/${currentRunId}/cancel`, { method: 'POST' });
        } catch(e) { console.error('cancel error:', e); }
        currentRunId = null;
    }
    isStreaming = false;
    toggleStreamUI(false);
}

function scrollToBottom(force = false) {
    const container = $('chat-messages');
    if (!container) return;
    if (force) {
        userScrolledUp = false;
        container.scrollTop = container.scrollHeight;
        return;
    }
    if (!userScrolledUp) {
        container.scrollTop = container.scrollHeight;
    }
}

/* ====== Markdown Renderer ====== */
function renderMarkdown(text) {
    if (!text) return '';
    // Use marked.js if available
    if (typeof marked !== 'undefined') {
        marked.setOptions({
            highlight: function(code, lang) {
                if (typeof hljs !== 'undefined' && lang && hljs.getLanguage(lang)) {
                    return hljs.highlight(code, { language: lang }).value;
                }
                return code;
            },
            breaks: true
        });
        return marked.parse(text);
    }
    // Fallback: basic markdown
    let html = escapeHtml(text);
    html = html.replace(/```(\w*)\n([\s\S]*?)```/g, '<pre><code class="language-$1">$2</code></pre>');
    html = html.replace(/`([^`]+)`/g, '<code>$1</code>');
    html = html.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
    html = html.replace(/\*([^*]+)\*/g, '<em>$1</em>');
    html = html.replace(/\n/g, '<br>');
    return html;
}

function escapeHtml(text) {
    const div = document.createElement('div');
    div.textContent = text;
    return div.innerHTML;
}

/* ====== History Panel ====== */
function toggleHistory() {
    const panel = $('history-panel');
    if (panel) panel.classList.toggle('open');
}

const collapsedHistoryGroups = new Set();

async function loadConversations() {
    try {
        const resp = await fetch('/api/agent/conversations');
        if (!resp.ok) return;
        const data = await resp.json();
        const list = $('history-list');
        if (!list) return;
        list.innerHTML = '';
        const convs = data.conversations || [];
        if (!convs.length) {
            list.innerHTML = '<div class="history-empty">暂无历史会话</div>';
            return;
        }
        // 按工作目录分组（各组按组内最新会话时间排序，组内会话也按时间倒序）
        const groups = new Map();
        for (const conv of convs) {
            const key = (conv.working_dir || '').trim();
            const label = conv.workdir_label || 'workspace';
            if (!groups.has(key)) {
                groups.set(key, { key, label, items: [] });
            }
            groups.get(key).items.push(conv);
        }
        const folderIcon = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></svg>';
        for (const group of groups.values()) {
            const groupEl = document.createElement('div');
            groupEl.className = 'history-group';
            const isCollapsed = collapsedHistoryGroups.has(group.key);
            const header = document.createElement('button');
            header.type = 'button';
            header.className = 'history-group-header' + (isCollapsed ? ' collapsed' : '');
            header.title = group.key || '默认工作目录 workspace/';
            header.innerHTML = `<span class="history-group-chevron">${isCollapsed ? '▸' : '▾'}</span>${folderIcon}<span class="history-group-name">${escapeHtml(group.label)}</span><span class="history-group-count">${group.items.length}</span>`;
            const itemsWrap = document.createElement('div');
            itemsWrap.className = 'history-group-items';
            if (isCollapsed) itemsWrap.style.display = 'none';
            header.onclick = () => {
                if (collapsedHistoryGroups.has(group.key)) {
                    collapsedHistoryGroups.delete(group.key);
                    header.classList.remove('collapsed');
                    header.querySelector('.history-group-chevron').textContent = '▾';
                    itemsWrap.style.display = '';
                } else {
                    collapsedHistoryGroups.add(group.key);
                    header.classList.add('collapsed');
                    header.querySelector('.history-group-chevron').textContent = '▸';
                    itemsWrap.style.display = 'none';
                }
            };
            for (const conv of group.items) {
                const item = document.createElement('div');
                item.className = 'history-item' + (conv.id === conversationId ? ' active' : '');
                const isRunning = conv.run_status === 'running' || conv.run_status === 'queued';
                item.innerHTML = `
                    <div class="history-item-copy">
                        <div class="history-item-title">${isRunning ? '<span class="history-running-dot"></span>' : ''}${escapeHtml(conv.title || '新对话')}</div>
                    </div>
                    <button class="history-delete-btn" onclick="event.stopPropagation();deleteConversation(${conv.id}, this)" title="删除">&times;</button>
                `;
                item.onclick = () => loadConversation(conv.id, { closeHistory: true });
                itemsWrap.appendChild(item);
            }
            groupEl.appendChild(header);
            groupEl.appendChild(itemsWrap);
            list.appendChild(groupEl);
        }
    } catch(e) { console.error('loadConversations error:', e); }
}

async function loadConversation(id, opts = {}) {
    conversationId = id;
    messages = [];
    currentRunId = null;
    const container = $('chat-messages');
    container.innerHTML = '';

    try {
        const resp = await fetch(`/api/agent/conversations/${id}/messages`);
        if (!resp.ok) return;
        const data = await resp.json();
        let lastAssistantEl = null;
        let lastAssistantTexts = [];
        for (const msg of (data.messages || [])) {
            if (msg.role === 'user') {
                lastAssistantEl = null;
                lastAssistantTexts = [];
                appendUserMessage(msg.content, { id: msg.id, canRevert: !!msg.can_revert });
                messages.push({ role: 'user', content: msg.content });
            } else if (msg.role === 'assistant') {
                const partText = (msg.content || '').trim();
                if (lastAssistantEl) {
                    // 同一轮多步工具调用产生的连续 assistant 消息合并到同一个回复气泡，避免输出分裂
                    if (msg.agent_trace) restoreProcessTrace(lastAssistantEl, msg.agent_trace);
                    if (partText) {
                        lastAssistantTexts.push(partText);
                        const contentEl = lastAssistantEl.querySelector('.message-content');
                        if (contentEl) contentEl.innerHTML = renderMarkdown(lastAssistantTexts.join('\n\n'));
                    }
                } else {
                    lastAssistantEl = appendAssistantMessage(partText);
                    lastAssistantTexts = partText ? [partText] : [];
                    restoreProcessTrace(lastAssistantEl, msg.agent_trace);
                }
                messages.push({ role: 'assistant', content: msg.content });
            }
        }
    } catch(e) { console.error('loadConversation error:', e); }

    // Check for active run and reconnect
    try {
        const runResp = await fetch(`/api/agent/conversations/${id}/active-run`);
        if (runResp.ok) {
            const runData = await runResp.json();
            if (runData.run) {
                currentRunId = runData.run.id;
                reconnectToRun(runData.run.id);
            }
        }
    } catch(e) { /* no active run */ }

    loadConversations();
    loadContextUsage();
    if (opts.closeHistory) toggleHistory();
}

async function reconnectToRun(runId) {
    isStreaming = true;
    toggleStreamUI(true);
    const msgEl = createAssistantBubble();
    const thinkingContainer = msgEl.querySelector('.msg-thinking');
    const thinkingContent = msgEl.querySelector('.msg-thinking-body');
    const contentEl = msgEl.querySelector('.message-content');
    const statusEl = msgEl.querySelector('.msg-status');
    const processList = ensureProcessPanel(msgEl);
    let thinkingText = '';
    let contentText = '';

    try {
        const streamResp = await fetch(`/api/agent/runs/${runId}/stream`);
        if (!streamResp.ok) { finishStream('', msgEl); return; }
        const reader = streamResp.body.getReader();
        const decoder = new TextDecoder();
        currentReader = reader;
        let buffer = '';

        function pump() {
            reader.read().then(({ done, value }) => {
                if (done) { finishStream(contentText, msgEl); loadConversations(); return; }
                buffer += decoder.decode(value, { stream: true });
                const { events, remaining } = parseSSE(buffer);
                buffer = remaining;
                for (const evt of events) {
                    const data = evt.data || {};
                    switch (evt.type || data.type) {
                        case 'thinking':
                            if (data.content) { thinkingContainer.style.display = 'block'; thinkingText += data.content; thinkingContent.textContent = thinkingText; appendProcessEvent(processList, 'thinking', data.content); }
                            break;
                        case 'thinking_done': thinkingContainer.classList.add('collapsed'); appendProcessEvent(processList, 'thinking_done', data); break;
                        case 'text': case 'content':
                            contentText += (data.content || ''); contentEl.innerHTML = renderMarkdown(contentText); break;
                        case 'text_discard':
                            contentText = ''; contentEl.innerHTML = ''; break;
                        case 'tool_call': statusEl.style.display = 'block'; statusEl.innerHTML = `<span class="msg-tool-badge">⚡ ${escapeHtml(data.tool || data.content || '工具调用')}</span>`; appendProcessEvent(processList, 'tool_call', data); break;
                        case 'tool_result': statusEl.innerHTML = `<span class="msg-tool-badge done">✓ ${escapeHtml(data.tool || data.content || '完成')}</span>`; appendProcessEvent(processList, 'tool_result', data); break;
                        case 'tool_blocked': statusEl.style.display = 'block'; statusEl.innerHTML = `<span class="msg-tool-badge">${escapeHtml(data.reason || data.tool || '工具已拦截')}</span>`; appendProcessEvent(processList, 'tool_blocked', data); break;
                        case 'status': statusEl.style.display = 'block'; statusEl.innerHTML = `<span class="msg-tool-badge">${escapeHtml(data.label || data.content || '处理中')}</span>`; appendProcessEvent(processList, 'status', data); break;
                        case 'todos_update': renderAgentTodos(msgEl, data.todos || []); break;
                        case 'confirm_needed': showConfirmDialog(data); appendProcessEvent(processList, 'confirm_needed', data); break;
                        case 'done': if (!contentText && data.content) { contentText = data.content; contentEl.innerHTML = renderMarkdown(contentText); } finishStream(contentText, msgEl); loadConversations(); return;
                        case 'error': appendProcessEvent(processList, 'error', data); contentEl.innerHTML += `<span class="msg-error">❌ ${escapeHtml(data.content || '')}</span>`; finishStream(contentText, msgEl); return;
                        case 'cancelled': appendProcessEvent(processList, 'cancelled', data); contentEl.innerHTML += `<span class="msg-error">⏹ ${escapeHtml(data.content || '已停止')}</span>`; finishStream(contentText, msgEl); return;
                    }
                }
                scrollToBottom();
                if (isStreaming) pump();
            }).catch(err => { finishStream(contentText, msgEl); });
        }
        pump();
    } catch(e) { finishStream('', msgEl); }
}

function appendAssistantMessage(text) {
    const container = $('chat-messages');
    const div = document.createElement('div');
    div.className = 'message assistant';
    div.innerHTML = `
        <div class="message-avatar assistant-avatar" style="background:transparent;border:0;padding:0;overflow:hidden">
            <img src="/static/img/logo-shiling.svg?v=1" alt="拾零" style="width:100%;height:100%;display:block">
        </div>
        <div class="message-body">
            <details class="msg-process" style="display:none"><summary>执行过程 <span class="msg-process-count"></span></summary><div class="msg-process-list"></div></details>
            <div class="message-content">${renderMarkdown(text)}</div>
        </div>
    `;
    container.appendChild(div);
    if (typeof hljs !== 'undefined') {
        div.querySelectorAll('pre code').forEach(block => hljs.highlightElement(block));
    }
    return div;
}

async function newConversation() {
    conversationId = 0;
    currentRunId = null;
    messages = [];
    const container = $('chat-messages');
    container.innerHTML = welcomeHtmlCache || '';
    resetTelemetryStats();
    loadConversations();
    loadContextUsage();
}

function deleteConversation(id, btn) {
    // Double-click to delete: first click shows trash icon, second click deletes
    if (btn && !btn.dataset.armed) {
        btn.dataset.armed = '1';
        btn.innerHTML = '🗑';
        btn.title = '再次点击确认删除';
        setTimeout(() => {
            if (btn) { btn.dataset.armed = ''; btn.innerHTML = '&times;'; btn.title = '删除'; }
        }, 3000);
        return;
    }
    fetch(`/api/agent/conversations/${id}`, { method: 'DELETE' })
        .then(() => { if (id === conversationId) newConversation(); else loadConversations(); })
        .catch(e => console.error(e));
}

async function revertToTurn(userMessageId, btnEl) {
    if (!conversationId) return;
    if (isStreaming) {
        alert('Agent 正在运行，请先停止后再回退。');
        return;
    }
    // Find the original text from the message
    const msgBody = btnEl ? btnEl.closest('.message-body') : null;
    const originalText = msgBody ? msgBody.querySelector('.message-content').textContent : '';

    try {
        const resp = await fetch('/api/agent/revert', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                conversation_id: conversationId,
                user_message_id: userMessageId,
            }),
        });
        if (!resp.ok) {
            const err = await resp.json().catch(() => ({}));
            alert('回退失败: ' + (err.detail || resp.statusText));
            return;
        }
        // Reload messages
        await loadConversation(conversationId);
        // Fill input with original text for easy re-editing
        if (originalText) {
            const input = $('chat-input');
            if (input) { input.value = originalText; input.focus(); autoResize(); }
        }
    } catch(e) {
        console.error('revert error:', e);
        alert('回退请求失败: ' + e.message);
    }
}

function exportChat() {
    const lines = messages.map(m => `${m.role === 'user' ? '用户' : 'Agent'}: ${m.content}`).join('\n\n');
    const blob = new Blob([lines], { type: 'text/plain' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = `chat-${Date.now()}.txt`;
    a.click();
}

/* ====== Agent Todo Progress Card ====== */
function renderAgentTodos(msgEl, todos) {
    if (!msgEl || !Array.isArray(todos) || !todos.length) return;
    const body = msgEl.querySelector('.message-body');
    if (!body) return;
    let card = body.querySelector('.agent-todo-card');
    if (!card) {
        card = document.createElement('div');
        card.className = 'agent-todo-card';
        const contentEl = body.querySelector('.message-content');
        body.insertBefore(card, contentEl || null);
    }
    const done = todos.filter(t => t.status === 'completed').length;
    const itemsHtml = todos.map(t => {
        const icon = t.status === 'completed' ? '✓' : (t.status === 'in_progress' ? '◐' : '○');
        return `<div class="agent-todo-item status-${escapeHtml(t.status || 'pending')}"><span class="todo-icon">${icon}</span><span class="todo-text">${escapeHtml(t.content || '')}</span></div>`;
    }).join('');
    card.innerHTML = `<div class="agent-todo-head"><span>任务进度</span><span class="agent-todo-count">${done}/${todos.length}</span></div><div class="agent-todo-list">${itemsHtml}</div>`;
}

/* ====== Inline Working Directory Switcher ====== */
let currentWorkdirValue = '';

function updateWorkdirLabel(rawDir) {
    const label = $('workdir-switcher-label');
    const btn = $('workdir-switcher-btn');
    const clean = (rawDir || '').trim();
    currentWorkdirValue = clean;
    if (label) {
        if (!clean) {
            label.textContent = 'workspace';
        } else {
            const segs = clean.replace(/[\\/]+$/, '').split(/[\\/]/).filter(Boolean);
            label.textContent = segs[segs.length - 1] || clean;
        }
    }
    if (btn) btn.title = clean ? `当前工作目录：${clean}` : '当前工作目录：默认 workspace/';
}

function toggleWorkdirPopover(e) {
    if (e) e.stopPropagation();
    const pop = $('workdir-popover');
    const modelPop = $('model-switcher-popover');
    if (modelPop) modelPop.style.display = 'none';
    if (!pop) return;
    const isOpen = pop.style.display === 'block';
    pop.style.display = isOpen ? 'none' : 'block';
    if (!isOpen) {
        const input = $('workdir-inline-input');
        if (input) {
            input.value = currentWorkdirValue;
            setTimeout(() => input.focus(), 20);
        }
    }
}

async function saveInlineWorkdir() {
    const input = $('workdir-inline-input');
    const hint = $('workdir-popover-hint');
    const val = input ? input.value.trim() : '';
    try {
        const resp = await fetch('/api/settings/working-dir', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ working_dir: val }),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) {
            if (hint) { hint.textContent = data.detail || '保存失败'; hint.style.color = '#d9483b'; }
            return;
        }
        updateWorkdirLabel(data.working_dir || '');
        if (hint) { hint.textContent = `已切换至 ${data.resolved_dir || 'workspace/'}`; hint.style.color = ''; }
        const pop = $('workdir-popover');
        if (pop) pop.style.display = 'none';
    } catch (e) {
        if (hint) { hint.textContent = '保存失败: ' + e.message; hint.style.color = '#d9483b'; }
    }
}

async function resetInlineWorkdir() {
    const input = $('workdir-inline-input');
    if (input) input.value = '';
    await saveInlineWorkdir();
}

async function browseInlineWorkdir(btn) {
    const hint = $('workdir-popover-hint');
    const input = $('workdir-inline-input');
    if (btn) { btn.disabled = true; btn.textContent = '等待选择...'; }
    if (hint) { hint.textContent = '请在弹出的系统文件夹选择框中选取目录...'; hint.style.color = ''; }
    try {
        const resp = await fetch('/api/settings/browse-folder', { method: 'POST' });
        const data = await resp.json().catch(() => ({}));
        if (data.path && input) {
            input.value = data.path;
            await saveInlineWorkdir();
        } else if (hint) {
            hint.textContent = '已取消选择';
        }
    } catch (e) {
        if (hint) { hint.textContent = '打开文件夹弹窗失败: ' + e.message; hint.style.color = '#d9483b'; }
    } finally {
        if (btn) { btn.disabled = false; btn.textContent = '浏览...'; }
    }
}

/* ====== Full Access Toggle ====== */
function setAgentFullAccess(checked) {
    fullAccess = checked;
    fetch('/api/settings', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ agent_permission: { full_access: checked } })
    }).then(resp => {
        if (checked && resp.ok) {
            const panel = $('chat-confirm');
            if (panel) panel.style.display = 'none';
            window._pendingCallId = '';
        }
    }).catch(e => console.error('同步完全访问设置失败:', e));
    const inputToggle = $('agent-full-access');
    if (inputToggle) inputToggle.checked = checked;
}

async function loadFullAccessState() {
    try {
        const resp = await fetch('/api/settings');
        if (!resp.ok) return;
        const data = await resp.json();
        const perm = data.agent_permission || {};
        fullAccess = !!perm.full_access;
        const inputToggle = $('agent-full-access');
        if (inputToggle) inputToggle.checked = fullAccess;
        updateWorkdirLabel(perm.working_dir || '');
    } catch(e) { /* ignore */ }
}

document.addEventListener('click', (e) => {
    const wd = $('workdir-switcher');
    const pop = $('workdir-popover');
    if (wd && pop && pop.style.display === 'block' && !wd.contains(e.target)) {
        pop.style.display = 'none';
    }
});

/* ====== File Upload（真实上传到工作目录，可累加、可删除）====== */
async function handleFileUpload(event) {
    const files = Array.from(event.target.files || []);
    // 允许再次选择同一文件：用完即清空 input
    event.target.value = '';
    if (!files.length) return;

    const form = new FormData();
    for (const f of files) form.append('files', f);

    // 先放置"上传中"占位标签
    renderUploadedFiles();
    try {
        const resp = await fetch('/api/agent/upload', { method: 'POST', body: form });
        if (!resp.ok) {
            const err = await resp.json().catch(() => ({}));
            alert('上传失败: ' + (err.detail || resp.status));
            return;
        }
        const data = await resp.json();
        for (const it of (data.files || [])) {
            // 去重（同名覆盖为后端返回的最终名）
            uploadedFiles.push({ name: it.name, rel_path: it.rel_path, size: it.size });
        }
        renderUploadedFiles();
    } catch (e) {
        alert('上传出错: ' + e.message);
    }
}

function renderUploadedFiles() {
    const list = $('file-list');
    if (!list) return;
    list.innerHTML = '';
    uploadedFiles.forEach((f, idx) => {
        const tag = document.createElement('span');
        tag.className = 'upload-file-tag';
        tag.innerHTML = `<span title="${escapeHtml(f.rel_path)}">📄 ${escapeHtml(f.name)}</span>` +
            `<button type="button" title="移除" aria-label="移除">&times;</button>`;
        tag.querySelector('button').onclick = () => removeUploadedFile(idx);
        list.appendChild(tag);
    });
}

function removeUploadedFile(idx) {
    uploadedFiles.splice(idx, 1);
    renderUploadedFiles();
}

/* ====== Inline Model Switcher (ZCode 2-Level Flyout) ====== */
let modelSwitcherData = { providers: [], activeProviderId: '', activeModel: '', viewingProviderId: '' };

function shortModelName(name) {
    if (!name) return '未配置模型';
    const idx = name.lastIndexOf('/');
    return idx >= 0 && name.length > 26 ? name.slice(idx + 1) : name;
}

function isVisionModel(name) {
    return /(vl|vision|omni|gemini|gpt-4o|gpt-5|gpt-6|claude-3|claude-4|kimi|glm-4v|glm-5|qwen3|qwen2\.5-vl|minimax)/i.test(name || '');
}

async function loadModelSwitcherState() {
    try {
        const resp = await fetch('/api/settings');
        if (!resp.ok) return;
        const data = await resp.json();
        const agentLlm = data.agent_llm || {};
        const providers = (data.providers || []).filter(p => p && p.enabled !== false);
        const activePid = agentLlm.provider_id || (providers[0] ? providers[0].id : '');
        modelSwitcherData = {
            providers,
            activeProviderId: agentLlm.provider_id || '',
            activeModel: agentLlm.model || '',
            viewingProviderId: activePid,
        };
        updateModelSwitcherLabel();
    } catch (e) {
        console.error('加载模型切换器失败:', e);
    }
}

function updateModelSwitcherLabel() {
    const label = $('model-switcher-label');
    if (!label) return;
    const activeP = modelSwitcherData.providers.find(p => p.id === modelSwitcherData.activeProviderId);
    const modelShort = shortModelName(modelSwitcherData.activeModel);
    label.textContent = activeP ? `${activeP.name} · ${modelShort}` : modelShort;
    label.title = activeP
        ? `${activeP.name} / ${modelSwitcherData.activeModel}`
        : modelSwitcherData.activeModel;
}

async function toggleModelSwitcher(event) {
    if (event) event.stopPropagation();
    const pop = $('model-switcher-popover');
    if (!pop) return;
    const opening = pop.style.display === 'none' || !pop.style.display;
    if (!opening) {
        pop.style.display = 'none';
        const fly = $('model-provider-flyout');
        if (fly) fly.style.display = 'none';
        return;
    }
    await loadModelSwitcherState();
    pop.style.display = 'flex';
    const fly = $('model-provider-flyout');
    if (fly) fly.style.display = modelSwitcherData.providers.length > 0 ? 'flex' : 'none';
    renderProviderFlyout();
    const search = $('model-switcher-search');
    if (search) {
        search.value = '';
        search.focus();
    }
    renderModelSwitcherList('');
}

function openProviderFlyout() {
    const fly = $('model-provider-flyout');
    if (fly) {
        renderProviderFlyout();
        fly.style.display = 'flex';
    }
}

function toggleProviderFlyout(event) {
    if (event) event.stopPropagation();
    const fly = $('model-provider-flyout');
    if (!fly) return;
    const show = fly.style.display === 'none' || !fly.style.display;
    if (show) renderProviderFlyout();
    fly.style.display = show ? 'flex' : 'none';
}

function renderProviderFlyout() {
    const list = $('model-provider-list');
    if (!list) return;
    const providers = modelSwitcherData.providers || [];
    if (!providers.length) {
        list.innerHTML = '<div class="model-switcher-empty">暂无预置供应商</div>';
        return;
    }
    const cubeSvg = '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/></svg>';
    list.innerHTML = providers.map(p => {
        const isViewing = p.id === modelSwitcherData.viewingProviderId;
        const isActive = p.id === modelSwitcherData.activeProviderId;
        return `<button type="button" class="model-provider-row${isViewing ? ' viewing' : ''}${isActive ? ' active' : ''}" data-pid="${escapeHtml(p.id)}">
            <span class="model-provider-row-left">${cubeSvg}<span class="model-provider-row-name">${escapeHtml(p.name || p.id)}</span><span class="model-api-pill">API</span></span>
            ${isActive ? '<span class="model-item-check">✓</span>' : ''}
        </button>`;
    }).join('');

    list.querySelectorAll('.model-provider-row').forEach(btn => {
        const selectView = () => {
            modelSwitcherData.viewingProviderId = btn.dataset.pid || '';
            renderProviderFlyout();
            const search = $('model-switcher-search');
            renderModelSwitcherList(search ? search.value : '');
        };
        btn.onclick = (e) => { e.stopPropagation(); selectView(); };
    });
}

function renderModelSwitcherList(query) {
    const list = $('model-switcher-list');
    const titleEl = $('model-current-provider-name');
    if (!list) return;
    const q = (query || '').trim().toLowerCase();

    const viewingProvider = (modelSwitcherData.providers || []).find(
        p => p.id === modelSwitcherData.viewingProviderId
    ) || modelSwitcherData.providers[0] || null;

    if (titleEl) {
        titleEl.textContent = viewingProvider ? (viewingProvider.name || viewingProvider.id) : '当前默认配置';
    }

    let models = [];
    let favs = new Set();
    let targetPid = '';

    if (viewingProvider) {
        targetPid = viewingProvider.id;
        const favArr = Array.isArray(viewingProvider.favorite_models) ? viewingProvider.favorite_models : [];
        const allArr = Array.isArray(viewingProvider.models) ? viewingProvider.models : [];
        favs = new Set(favArr);
        models = Array.from(new Set([...favArr, ...allArr])).filter(Boolean);
    } else if (modelSwitcherData.activeModel) {
        targetPid = modelSwitcherData.activeProviderId || '';
        models = [modelSwitcherData.activeModel];
    }

    const filtered = q ? models.filter(m => m.toLowerCase().includes(q)) : models;

    if (!filtered.length) {
        list.innerHTML = '<div class="model-switcher-empty">该供应商下暂无匹配模型，可点击左侧「管理模型」添加或拉取。</div>';
        return;
    }

    const visionSet = new Set(Array.isArray(viewingProvider && viewingProvider.vision_models) ? viewingProvider.vision_models : []);
    list.innerHTML = filtered.slice(0, 60).map(m => {
        const isActive = m === modelSwitcherData.activeModel && (!targetPid || targetPid === modelSwitcherData.activeProviderId);
        const star = favs.has(m) ? '<span class="model-fav-star" title="常用模型">★</span>' : '';
        const hasVision = viewingProvider ? visionSet.has(m) : isVisionModel(m);
        const visionBadge = hasVision ? '<span class="model-cap-pill" title="已标记支持原生视觉直传">视觉</span>' : '';
        return `<button type="button" class="model-switcher-item${isActive ? ' active' : ''}" data-pid="${escapeHtml(targetPid)}" data-model="${escapeHtml(m)}">
            <span class="model-item-main"><span class="model-item-name">${star}${escapeHtml(m)}</span>${visionBadge}</span>
            ${isActive ? '<span class="model-item-check">✓</span>' : ''}
        </button>`;
    }).join('');

    list.querySelectorAll('.model-switcher-item').forEach(btn => {
        btn.onclick = () => selectInlineModel(btn.dataset.pid || '', btn.dataset.model || '');
    });
}

async function selectInlineModel(providerId, modelName) {
    if (!modelName) return;
    try {
        const resp = await fetch('/api/settings/agent-model', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                provider_id: providerId || null,
                model: modelName,
            }),
        });
        if (!resp.ok) {
            const err = await resp.json().catch(() => ({}));
            alert('切换模型失败: ' + (err.detail || resp.status));
            return;
        }
        modelSwitcherData.activeProviderId = providerId;
        modelSwitcherData.viewingProviderId = providerId;
        modelSwitcherData.activeModel = modelName;
        updateModelSwitcherLabel();
        const wsModel = $('agent-model');
        if (wsModel) wsModel.value = modelName;
        const pop = $('model-switcher-popover');
        if (pop) pop.style.display = 'none';
        const fly = $('model-provider-flyout');
        if (fly) fly.style.display = 'none';
    } catch (e) {
        alert('切换模型出错: ' + e.message);
    }
}

/* ====== Quick Video URL Detection & Ingest ====== */
let detectedVideoUrl = '';
let dismissedVideoUrl = '';

function checkVideoUrlHint(text) {
    const bar = $('url-quick-bar');
    if (!bar) return;
    const match = (text || '').match(/https?:\/\/[^\s<>"']*(?:bilibili\.com|b23\.tv|douyin\.com|iesdouyin\.com)[^\s<>"']*/i);
    const url = match ? match[0].replace(/[.,;!?]+$/, '') : '';
    if (!url || url === dismissedVideoUrl) {
        bar.style.display = 'none';
        detectedVideoUrl = '';
        return;
    }
    detectedVideoUrl = url;
    const label = $('url-quick-label');
    if (label) {
        const platform = /bilibili|b23\.tv/i.test(url) ? 'B站' : '抖音';
        label.textContent = `检测到${platform}链接，是否直接总结沉淀到知识库？`;
    }
    bar.style.display = 'flex';
}

function dismissDetectedUrl() {
    dismissedVideoUrl = detectedVideoUrl;
    const bar = $('url-quick-bar');
    if (bar) bar.style.display = 'none';
}

async function quickIngestDetectedUrl() {
    if (!detectedVideoUrl) return;
    const btn = $('url-quick-ingest');
    const targetUrl = detectedVideoUrl;
    if (btn) { btn.disabled = true; btn.textContent = '提交中...'; }
    try {
        const resp = await fetch('/api/pipeline/submit', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ url: targetUrl, mode: 'auto', template: 'knowledge' }),
        });
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        const data = await resp.json();
        if (data.task_id) {
            localStorage.setItem('lfv.pipelineTaskId', String(data.task_id));
        }
        const label = $('url-quick-label');
        if (label) {
            const href = data.task_id ? `/submit?task_id=${data.task_id}` : '/submit';
            label.innerHTML = `✓ 已提交后台总结任务 (#${data.task_id || ''}) · <a href="${href}" style="color:var(--accent);text-decoration:underline">查看进度</a>`;
        }
        const ta = $('chat-input');
        if (ta && ta.value.trim() === targetUrl) {
            ta.value = '';
            autoResize();
        }
        setTimeout(() => {
            const bar = $('url-quick-bar');
            if (bar) bar.style.display = 'none';
        }, 5000);
    } catch (e) {
        alert('提交总结任务失败: ' + e.message);
    } finally {
        if (btn) { btn.disabled = false; btn.textContent = '直接总结入库'; }
    }
}

/* ====== Context Window & Token Telemetry (WorkBuddy + DSH) ====== */
const CTX_PRESETS = [
    { tokens: 32000, label: '32K', desc: '精简' },
    { tokens: 64000, label: '64K', desc: '适中' },
    { tokens: 128000, label: '128K', desc: '标准' },
    { tokens: 200000, label: '200K', desc: '长程' },
    { tokens: 400000, label: '400K', desc: '超长' },
    { tokens: 600000, label: '600K', desc: '极长' },
];
let lastContextData = null;

function formatTokenCount(n) {
    const num = Number(n || 0);
    if (num >= 1000000) return (num / 1000000).toFixed(2) + 'M';
    if (num >= 1000) return (num / 1000).toFixed(1) + 'K';
    return String(Math.round(num));
}

function nearestPresetIndex(tokens) {
    const val = Number(tokens || 64000);
    let bestIdx = 1;
    let bestDiff = Infinity;
    CTX_PRESETS.forEach((p, idx) => {
        const d = Math.abs(p.tokens - val);
        if (d < bestDiff) { bestDiff = d; bestIdx = idx; }
    });
    return bestIdx;
}

function resetTelemetryStats() {
    const turnsEl = $('telemetry-turns-text');
    const tpsEl = $('telemetry-tps-text');
    const tokEl = $('telemetry-tok-text');
    const cacheEl = $('telemetry-cache-text');
    if (turnsEl) turnsEl.textContent = '0 轮 0 步';
    if (tpsEl) tpsEl.textContent = '-- tok/s';
    if (tokEl) tokEl.textContent = '0 tok';
    if (cacheEl) cacheEl.textContent = '缓存命中 0%';
}

function updateTelemetryFromEvent(ev) {
    if (!ev) return;
    const turnsEl = $('telemetry-turns-text');
    const tpsEl = $('telemetry-tps-text');
    const tokEl = $('telemetry-tok-text');
    const cacheEl = $('telemetry-cache-text');
    if (turnsEl) turnsEl.textContent = `${ev.turns || 0} 轮 ${ev.steps || 0} 步`;
    if (tpsEl) tpsEl.textContent = ev.tok_per_sec > 0 ? `${Math.round(ev.tok_per_sec)} tok/s` : '-- tok/s';
    if (tokEl) tokEl.textContent = `${formatTokenCount(ev.total_tokens || 0)} tok`;
    if (cacheEl) cacheEl.textContent = `缓存命中 ${Math.round(ev.cache_hit_rate || 0)}%`;
    if (ev.context) renderContextUsage(ev.context);
}

function renderContextUsage(ctx) {
    if (!ctx) return;
    lastContextData = ctx;
    const pct = Math.max(0, Math.min(100, Number(ctx.percent || 0)));
    const used = Number(ctx.used_tokens || 0);
    const maxTok = Number(ctx.max_tokens || 64000);

    // 环形进度条（周长 2 * pi * 7.5 = 47.12）
    const ring = $('ctx-ring-fg');
    if (ring) {
        const circ = 47.12;
        ring.style.strokeDashoffset = String(circ * (1 - pct / 100));
        ring.style.stroke = pct >= 85 ? '#ef4444' : (pct >= 65 ? '#f59e0b' : 'var(--accent, #df4f2e)');
    }
    const pctBadge = $('telemetry-ctx-pct');
    if (pctBadge) pctBadge.textContent = `${Math.round(pct)}%`;

    const popPct = $('ctx-pop-pct');
    const popUsed = $('ctx-pop-used');
    if (popPct) popPct.textContent = `${pct.toFixed(1)}%`;
    if (popUsed) popUsed.textContent = `已使用 ${formatTokenCount(used)} / ${formatTokenCount(maxTok)}`;

    const b = ctx.breakdown || {};
    const map = [
        ['system_prompt', 'sys'],
        ['tools_subagents', 'tools'],
        ['messages', 'msgs'],
        ['mcp', 'mcp'],
        ['skills', 'skills'],
    ];
    map.forEach(([key, suffix]) => {
        const item = b[key] || { tokens: 0, percent: 0 };
        const pVal = Math.max(0, Math.min(100, Number(item.percent || 0)));
        const seg = $('ctx-seg-' + suffix);
        const valEl = $('ctx-val-' + suffix);
        if (seg) seg.style.width = `${pVal}%`;
        if (valEl) valEl.textContent = `${pVal}%`;
    });

    const idx = nearestPresetIndex(maxTok);
    const slider = $('ctx-window-slider');
    const label = $('ctx-slider-label');
    if (slider) slider.value = String(idx);
    if (label) {
        const p = CTX_PRESETS[idx];
        label.textContent = `${p.label} 上下文 · ${p.desc}`;
    }
    if (ctx.turns !== undefined) {
        const turnsEl = $('telemetry-turns-text');
        if (turnsEl && turnsEl.textContent.startsWith('0 轮')) {
            turnsEl.textContent = `${ctx.turns} 轮 0 步`;
        }
    }
}

async function loadContextUsage() {
    try {
        const resp = await fetch(`/api/agent/context-usage?conversation_id=${conversationId || 0}`);
        if (!resp.ok) return;
        const data = await resp.json();
        renderContextUsage(data);
    } catch (e) { /* ignore */ }
}

function toggleContextPopover(e) {
    if (e) e.stopPropagation();
    const pop = $('context-popover');
    if (!pop) return;
    const isOpen = pop.style.display === 'block';
    pop.style.display = isOpen ? 'none' : 'block';
    if (!isOpen) loadContextUsage();
}

function closeContextPopover() {
    const pop = $('context-popover');
    if (pop) pop.style.display = 'none';
}

function onContextSliderInput(val) {
    const idx = Math.max(0, Math.min(CTX_PRESETS.length - 1, parseInt(val, 10) || 0));
    const preset = CTX_PRESETS[idx];
    const label = $('ctx-slider-label');
    if (label) label.textContent = `${preset.label} 上下文 · ${preset.desc}`;
    if (lastContextData) {
        const used = Number(lastContextData.used_tokens || 0);
        const pct = Math.min(100, (used / preset.tokens) * 100);
        const popPct = $('ctx-pop-pct');
        const popUsed = $('ctx-pop-used');
        if (popPct) popPct.textContent = `${pct.toFixed(1)}%`;
        if (popUsed) popUsed.textContent = `已使用 ${formatTokenCount(used)} / ${formatTokenCount(preset.tokens)}`;
    }
}

async function onContextSliderCommit(val) {
    const idx = Math.max(0, Math.min(CTX_PRESETS.length - 1, parseInt(val, 10) || 0));
    const preset = CTX_PRESETS[idx];
    try {
        const resp = await fetch('/api/settings/context-window', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ max_context_tokens: preset.tokens }),
        });
        if (resp.ok) await loadContextUsage();
    } catch (e) { console.error('更新上下文上限失败:', e); }
}

