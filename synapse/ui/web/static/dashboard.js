(() => {
  'use strict';
  const {api, element: el, icon, clear, notify, json, date, openConnection} = window.synapse;
  const $ = id => document.getElementById(id);
  const steps = [
    ['perceive', 'Восприятие'], ['recall', 'Память'], ['plan', 'Планирование'],
    ['security', 'Безопасность'], ['act', 'Действие'], ['observe', 'Наблюдение'],
    ['evaluate', 'Оценка'], ['learn', 'Обучение'],
  ];
  const statusNames = {
    queued: 'В очереди', running: 'Выполняется', completed: 'Завершено',
    failed: 'Ошибка', approval_required: 'Нужно подтверждение',
    cancelling: 'Останавливается', cancelled: 'Остановлена',
  };
  const state = {
    sessionId: null, session: null, sessions: [], tasks: [], events: [],
    feedback: {}, feedbackPending: new Set(),
    selectedTaskId: null, filter: '', lastEventId: 0, filePath: null,
    folder: '', pollTimer: null, refreshTimer: null, submitting: false,
    authRequired: false, initPromise: null,
    pendingAgentApproval: null,
  };
  const storedSession = sessionStorage.getItem('synapse-session');
  if (storedSession) state.sessionId = storedSession;
  const AUTH_BLOCK = 'Этот сервер требует ключ доступа. Введите ключ, предоставленный администратором.';

  function taskById(id) { return state.tasks.find(task => task.id === id); }
  function isActive(task) { return task && ['queued', 'running', 'cancelling'].includes(task.status); }

  function freshAgentKey() {
    return window.crypto?.randomUUID
      ? window.crypto.randomUUID()
      : `agent-${Date.now()}-${Math.random().toString(36).slice(2)}`;
  }
  function agentTaskKey() {
    return state.pendingAgentApproval?.key || freshAgentKey();
  }
  function agentTaskUrl(sessionId, key, approvalId) {
    const base = `/sessions/${encodeURIComponent(sessionId)}/agent-tasks?idempotency_key=${encodeURIComponent(key)}`;
    return approvalId ? `${base}&approval_id=${encodeURIComponent(approvalId)}` : base;
  }
  function handleAgentApproval(error, key, body, sessionId) {
    const detail = error?.detail;
    if (error?.status !== 403 || detail?.status !== 'approval_required' || !detail?.approval_id) return false;
    state.pendingAgentApproval = {key, approvalId: detail.approval_id, sessionId, body};
    notify(`Требуется одобрение ${detail.approval_id}. Подтвердите его во вкладке Approvals и повторите действие.`, true);
    return true;
  }

  function setComposerState(text, kind) {
    const node = $('composer-state');
    if (!node) return;
    node.textContent = text;
    node.className = `composer-state${kind ? ` ${kind}` : ''}`;
  }
  function setSendBusy(busy) {
    const label = $('send-label');
    const button = $('send-task');
    if (label) label.textContent = busy ? 'Отправка…' : 'Отправить';
    if (button) button.setAttribute('aria-label', busy ? 'Отправка задачи' : 'Отправить задачу');
  }
  function refreshComposerEnabled() {
    setComposerBlocked(state.authRequired ? AUTH_BLOCK : '');
  }
  function setComposerBlocked(message) {
    const box = $('composer-blocked');
    if (!box) return;
    box.hidden = !message;
    box.textContent = message || '';
    $('task').disabled = Boolean(message);
    $('send-task').disabled = Boolean(message) || state.submitting;
  }
  function markAuthRequired() {
    state.authRequired = true;
    setConnection(false, true);
    const prompt = $('connection-prompt');
    if (prompt) prompt.hidden = false;
    refreshComposerEnabled();
    setComposerState('Требуется подключение', 'error');
  }
  function clearAuthRequired() {
    state.authRequired = false;
    const prompt = $('connection-prompt');
    if (prompt) prompt.hidden = true;
    const action = $('connection-action');
    if (action) action.hidden = true;
    refreshComposerEnabled();
    if (!state.submitting && !state.tasks.some(isActive)) setComposerState('Готово к задаче');
  }
  function handleError(error) {
    if (error && error.status === 401 && !error.stale) { markAuthRequired(); stopPolling(); }
    return error;
  }
  function scrollConversation() {
    requestAnimationFrame(() => { $('conversation-scroll').scrollTop = $('conversation-scroll').scrollHeight; });
  }
  function statusPill(status) { return el('span', statusNames[status] || status, `status-pill ${status}`); }

  function renderSessions() {
    const root = clear($('sessions'));
    const sessions = state.sessions.filter(item => item.title.toLowerCase().includes(state.filter.toLowerCase()));
    $('session-count').textContent = state.sessions.length;
    if (!sessions.length) {
      root.append(el('p', state.filter ? 'Ничего не найдено.' : 'Создайте первую задачу.', 'muted sidebar-empty'));
      return;
    }
    for (const session of sessions) {
      const button = el('button', undefined, `session-item${session.id === state.sessionId ? ' active' : ''}`);
      button.type = 'button';
      button.title = session.title;
      button.append(icon('chat'));
      const copy = el('span', undefined, 'session-item-copy');
      copy.append(el('span', session.title, 'session-item-title'), el('span', `${session.task_count} запусков · ${date(session.updated_at)}`, 'session-item-meta'));
      button.append(copy);
      if (session.last_status === 'running' || session.last_status === 'queued') button.append(el('span', undefined, 'spinner'));
      else if (session.last_status === 'failed') { const dot = el('span', undefined, 'status-dot offline'); dot.title = 'Последняя задача завершилась с ошибкой'; button.append(dot); }
      button.addEventListener('click', () => selectSession(session.id));
      root.append(button);
    }
  }

  function miniTimeline(task) {
    const details = el('div', undefined, 'task-progress');
    const toggle = el('button', undefined, 'task-progress-toggle');
    toggle.type = 'button';
    if (isActive(task)) toggle.append(el('span', undefined, 'spinner'));
    else toggle.append(icon(task.status === 'completed' ? 'check' : 'panels'));
    toggle.append(el('span', statusNames[task.status] || task.status), el('span', undefined, 'spacer'));
    if (task.duration_ms !== null && task.duration_ms !== undefined) toggle.append(el('span', `${(task.duration_ms / 1000).toFixed(1)} с`));
    toggle.append(icon('chevron'));
    const list = el('div', undefined, 'mini-steps');
    list.hidden = true;
    toggle.addEventListener('click', () => { list.hidden = !list.hidden; });
    for (const [key, label] of steps) {
      const event = state.events.filter(item => item.task_id === task.id && item.event === key).at(-1);
      list.append(el('span', label, `mini-step ${event?.data?.status || ''}`));
    }
    toggle.addEventListener('dblclick', () => selectTask(task.id));
    details.append(toggle, list);
    return details;
  }

  function outputMetaText(task) {
    const result = task?.result || {};
    const outputs = result.action_result?.outputs;
    const out = Array.isArray(outputs)
      ? (outputs.find(item => item && (item.provider || item.content !== undefined)) || outputs[0])
      : null;
    const describe = value => {
      if (!value) return '';
      if (typeof value === 'string') return value;
      if (typeof value === 'object') return [value.provider, value.model].filter(Boolean).join('/');
      return String(value);
    };
    const providerLabel = provider => provider === 'local_transformers' ? 'Локальная модель' : String(provider);
    const parts = [];
    if (out && typeof out === 'object') {
      if (out.provider) parts.push(providerLabel(out.provider));
      if (out.model) parts.push(String(out.model));
      if (out.adapter_applied) {
        const name = String(out.adapter_path || '').split(/[\\/]/).filter(Boolean).pop();
        parts.push(name ? `адаптер ${name} применён` : 'адаптер применён');
      }
    } else {
      // Completed tasks may expose the real provider at the top level or in a
      // router decision. Never print a guessed model here.
      const route = result.route_decision || result.decision || {};
      if (result.provider || route.provider) parts.push(providerLabel(result.provider || route.provider));
      if (result.model || route.model) parts.push(String(result.model || route.model));
    }
    const fallbackFrom = describe(out?.fallback_from || result.fallback_from);
    if (fallbackFrom) parts.push(`fallback: ${fallbackFrom}`);
    if (out?.quota_exhausted || result.quota_exhausted) {
      parts.push(fallbackFrom?.startsWith('opencode/') ? 'лимит OpenCode исчерпан' : 'лимит модели исчерпан');
    }
    const reason = describe(out?.fallback_reason || result.fallback_reason);
    if (reason) parts.push(reason);
    return parts.join(' · ');
  }

  // Only real local_transformers Qwen output is known to prepend an empty
  // <think> pair. Detection uses the persisted task result, never user text.
  function localQwenOutput(task) {
    const result = task?.result || {};
    const outputs = result.action_result?.outputs;
    const out = Array.isArray(outputs)
      ? (outputs.find(item => item && (item.provider || item.content !== undefined)) || outputs[0])
      : null;
    const provider = out?.provider || result.provider || result.route_decision?.provider || result.decision?.provider;
    const model = out?.model || result.model || result.route_decision?.model || result.decision?.model;
    return provider === 'local_transformers' && /qwen/i.test(String(model || '')) ? out : null;
  }

  function messageView(message) {
    const task = message.task_id ? taskById(message.task_id) : null;
    if (message.role === 'user') {
      const row = el('article', undefined, 'message user-message');
      row.append(el('div', `Вы · ${date(message.created_at)}`, 'message-label'));
      const bubble = el('div', message.content, 'user-bubble');
      if (task?.payload?.path) {
        const file = el('div', undefined, 'file-context');
        file.append(icon('file'), el('span', task.payload.path));
        row.append(file);
      }
      row.append(bubble);
      return row;
    }
    const row = el('article', undefined, 'message agent-message');
    const avatar = el('div', undefined, 'agent-avatar'); avatar.append(icon('shield'));
    const body = el('div');
    body.append(el('div', 'Synapse', 'agent-name'));
    const managed = task?.payload?.managed_agent;
    if (isActive(task)) {
      const label = managed ? statusNames[task.status] : (task.status === 'queued' ? 'Задача добавлена в очередь…' : 'Выполняю когнитивный цикл…');
      body.append(el('div', label, 'agent-content'), miniTimeline(task));
      if (!managed) body.append(el('div', 'Отмена задачи недоступна: запрос выполнится до завершения.', 'step-note'));
    } else {
      const raw = message.content || 'Нет ответа.';
      // Display-only cleanup for the known empty Qwen <think> decoration.
      // Persisted text and the raw inspector keep the unchanged payload.
      const display = task?.status === 'completed' && localQwenOutput(task)
        ? raw.replace(/^\s*<think>[\s\u00a0]*<\/think>\s*/i, '')
        : raw;
      body.append(el('div', display || 'Нет ответа.', `agent-content${task?.status === 'failed' ? ' error' : ''}`));
      const meta = outputMetaText(task);
      if (meta) body.append(el('div', meta, 'step-note'));
      const learning = task?.result?.learning;
      if (managed && learning) {
        const note = learning.recorded ? (learning.eligible ? 'Включено в обучающие примеры' : 'Можно подтвердить как обучающий пример') : 'Обучающий пример не сохранён';
        body.append(el('div', note, 'step-note'));
      }
      if (task) body.append(miniTimeline(task));
    }
    if (task) {
      const actions = el('div', undefined, 'task-actions');
      const inspect = el('button', 'Детали', 'small-button'); inspect.type = 'button';
      inspect.setAttribute('aria-label', `Открыть детали задачи: ${task.task}`);
      inspect.addEventListener('click', () => selectTask(task.id, inspect));
      const copy = el('button', 'Копировать', 'small-button'); copy.type = 'button';
      copy.addEventListener('click', () => copyText(message.content));
      actions.append(inspect, copy);
      if (managed && isActive(task)) {
        const stop = el('button', 'Остановить', 'small-button');
        stop.type = 'button';
        stop.disabled = task.status === 'cancelling';
        stop.addEventListener('click', async () => {
          stop.disabled = true;
          try {
            const record = await api(`/tasks/${encodeURIComponent(task.id)}/cancel?idempotency_key=${encodeURIComponent(freshAgentKey())}`, {method: 'POST'});
            mergeTasks([record]);
            await loadSession();
          } catch (error) {
            notify(error.message, true);
            stop.disabled = false;
          }
        });
        actions.append(stop);
      }
      if (!isActive(task)) {
        const retry = el('button', 'Повторить', 'small-button'); retry.type = 'button';
        retry.addEventListener('click', () => retryTask(task.id));
        actions.append(retry);
      }
      if (task.status === 'completed' && message.task_id) {
        const rated = state.feedback[task.id];
        if (rated) {
          // Persisted server-side verdict: after a reload show a short state,
          // never an already-submitted enabled pair.
          actions.append(el('span', `${rated.passed ? 'Полезно' : 'Неточно'} · оценка сохранена`, 'feedback-state'));
        } else {
          // Explicit human judgement is an independent verifier: approval can
          // turn this answer into training evidence for the next self-training run.
          const good = el('button', managed ? 'Подтвердить для обучения' : 'Полезно', 'small-button'); good.type = 'button';
          good.title = 'Подтвердить ответ как обучающий пример';
          const bad = el('button', 'Неточно', 'small-button'); bad.type = 'button';
          bad.title = 'Не использовать этот ответ для обучения';
          good.addEventListener('click', () => sendFeedback(task.id, true, good, bad));
          bad.addEventListener('click', () => sendFeedback(task.id, false, good, bad));
          actions.append(good, bad);
        }
      }
      body.append(actions);
    }
    row.append(avatar, body);
    return row;
  }

  async function sendFeedback(taskId, passed, good, bad) {
    if (!taskId || state.feedback[taskId] || state.feedbackPending.has(taskId)) return;
    state.feedbackPending.add(taskId);
    good.disabled = bad.disabled = true;
    try {
      const result = await api(`/tasks/${taskId}/feedback`, {
        method: 'POST',
        body: JSON.stringify({passed}),
      });
      // Only a successful POST is recorded. training_eligible is the server's
      // verdict; the UI never decides training eligibility on its own.
      state.feedback[taskId] = {
        passed,
        training_ready: Boolean(result.training_eligible),
      };
      renderMessages();
      notify(result.training_eligible
        ? 'Ответ подтверждён и станет обучающим примером.'
        : 'Оценка сохранена. Этот ответ не пойдёт в обучение.');
    } catch (err) {
      handleError(err);
      if (!err.stale) {
        good.disabled = bad.disabled = false;
        notify(err.message, true);
      }
    } finally {
      state.feedbackPending.delete(taskId);
    }
  }

  function renderMessages() {
    $('welcome').hidden = state.session?.task_count > 0 || state.tasks.length > 0;
    const root = clear($('messages'));
    const messages = state.session?.messages || [];
    for (const message of messages) root.append(messageView(message));
    for (const task of state.tasks.filter(isActive)) {
      if (!messages.some(message => message.task_id === task.id && message.role === 'user')) {
        root.append(messageView({role: 'user', content: task.task, task_id: task.id}));
      }
      if (!messages.some(message => message.task_id === task.id && message.role === 'assistant')) {
        root.append(messageView({role: 'assistant', content: '', task_id: task.id}));
      }
    }
    if (!state.submitting && !state.authRequired) {
      const active = state.tasks.some(isActive);
      setComposerState(active ? 'Задача выполняется…' : 'Готово к задаче', active ? 'active' : '');
    }
    scrollConversation();
  }

  function renderTimeline(task) {
    if (!task) return;
    const root = clear($('timeline'));
    for (const [key, label] of steps) {
      const event = state.events.filter(item => item.task_id === task.id && item.event === key).at(-1);
      const status = event?.data?.status || '';
      const item = el('li', undefined, `timeline-step ${status}`);
      const marker = el('span', undefined, 'step-marker');
      if (status === 'completed') marker.append(icon('check'));
      const copy = el('div');
      let note = '';
      if (event?.data?.steps !== undefined) note = `${event.data.steps} шагов · риск ${event.data.risk_level}`;
      if (event?.data?.completed !== undefined) note = `${event.data.completed} из ${event.data.total} действий`;
      if (event?.data?.requires_approval) note = 'Требуется решение пользователя';
      if (event?.data?.score !== undefined && event.data.score !== null) note = `Оценка: ${event.data.score}`;
      copy.append(el('span', label));
      if (note) copy.append(el('small', note, 'step-note'));
      item.append(marker, copy); root.append(item);
    }
  }

  function renderPlan(task) {
    const plan = task?.result?.plan;
    $('plan-section').hidden = !plan;
    if (!plan) return;
    const root = clear($('plan-details'));
    for (const step of plan.steps || []) {
      const card = el('div', undefined, 'plan-card');
      card.append(el('strong', step.action || step.skill), el('small', `${step.skill} · ${json(step.params || {})}`));
      root.append(card);
    }
    const caps = el('div', undefined, 'capability-tags');
    for (const capability of plan.required_capabilities || []) caps.append(el('span', capability, 'capability-tag'));
    root.append(caps);
  }

  function renderInspector() {
    const task = taskById(state.selectedTaskId) || state.tasks.at(-1);
    $('run-empty').hidden = !!task;
    $('run-details').hidden = !task;
    if (!task) return;
    state.selectedTaskId = task.id;
    $('run-status').textContent = statusNames[task.status] || task.status;
    $('run-status').className = `status-pill ${task.status}`;
    $('run-duration').textContent = task.duration_ms !== null && task.duration_ms !== undefined ? `${(task.duration_ms / 1000).toFixed(2)} с` : '';
    $('run-task').textContent = task.task;
    $('run-id').textContent = task.id;
    $('run-result').textContent = task.error || (task.result ? json(task.result) : 'Выполнение ещё не завершено.');
    $('retry-task').disabled = isActive(task);

    const routerEvent = state.events.filter(item => item.task_id === task.id && item.event === 'router').at(-1);
    const routerCard = $('router-decision');
    if (routerCard) {
      if (routerEvent?.data) {
        routerCard.hidden = false;
        const d = routerEvent.data;
        $('router-model').textContent = d.model || 'auto';
        $('router-domain').textContent = d.detected_domain || 'general';
        $('router-cost').textContent = d.cost_tier || '$';
        $('router-reason').textContent = d.reason || '';
      } else {
        routerCard.hidden = true;
      }
    }

    renderTimeline(task); renderPlan(task);
  }

  function renderSessionDetails() {
    const session = state.session;
    $('stat-total').textContent = state.tasks.length;
    $('stat-completed').textContent = state.tasks.filter(task => task.status === 'completed').length;
    $('stat-failed').textContent = state.tasks.filter(task => task.status === 'failed').length;
    $('session-id').textContent = session?.id || '—';
    $('session-created').textContent = date(session?.created_at);
    $('export-session').disabled = !session;
    $('archive-session').disabled = !session || state.tasks.some(isActive);
  }

  function approvalView(item) {
    const isAction = item.kind === 'action';
    const base = isAction ? '/platform/approvals' : '/approvals';
    const title = isAction ? (item.action_key || item.action) : item.action;
    const card = el('article', undefined, 'approval-card');
    card.append(el('span', `Уровень риска ${item.risk_level} из 5`, 'risk-label'), el('h3', title));
    card.append(el('p', isAction
      ? 'Действие платформы: проверьте точные параметры и полномочия. Подтверждение одноразовое и привязано к пользователю, tenant и версии действия.'
      : 'Проверьте действие и параметры перед выполнением. Подтверждение одноразовое.'));
    if (isAction) {
      if (item.required_capabilities?.length)
        card.append(el('p', `Требуемые полномочия: ${item.required_capabilities.join(', ')}`, 'muted'));
      if (item.expires_at) card.append(el('p', `Действует до ${date(item.expires_at)}`, 'muted'));
    }
    if (Object.keys(item.details || {}).length) card.append(el('pre', json(item.details), 'result-viewer'));
    const actions = el('div', undefined, 'approval-actions');
    const approve = el('button', 'Подтвердить', 'approve-button'); approve.type = 'button';
    const reject = el('button', 'Отклонить', 'secondary'); reject.type = 'button';
    approve.addEventListener('click', async () => {
      if (!window.confirm(`Подтвердить действие «${title}»?`)) return;
      approve.disabled = reject.disabled = true;
      try {
        const result = await api(`${base}/${encodeURIComponent(item.id)}/approve`, {method: 'POST'});
        notify(isAction ? 'Действие подтверждено. Повторите запрос с approval_id.' : 'Подтверждение применено. Действие выполнено.');
        if (!isAction && result.execution_task_id) state.selectedTaskId = result.execution_task_id;
        await loadApprovals();
        if (!isAction) { await loadSession(); showTab('run'); }
      } catch (error) { notify(error.message, true); approve.disabled = reject.disabled = false; }
    });
    reject.addEventListener('click', async () => {
      approve.disabled = reject.disabled = true;
      try { await api(`${base}/${encodeURIComponent(item.id)}/reject`, {method: 'POST'}); notify('Действие отклонено.'); await loadApprovals(); if (!isAction) await loadSession(); }
      catch (error) { notify(error.message, true); approve.disabled = reject.disabled = false; }
    });
    actions.append(approve, reject); card.append(actions);
    return card;
  }

  async function loadApprovals() {
    const root = clear($('approvals'));
    const items = [];
    try {
      const actions = await api('/platform/approvals?status=pending');
      for (const item of actions.approvals || []) items.push({...item, kind: 'action'});
    } catch (error) {
      // The approval store may be unavailable; plan approvals remain usable.
    }
    try {
      const data = await api('/approvals/pending');
      for (const item of data.approvals || []) {
        if (state.tasks.some(task => task.id === item.task_id)) items.push({...item, kind: 'plan'});
      }
    } catch (error) { root.append(el('p', error.message, 'error')); }
    $('approval-count').textContent = items.length;
    $('approval-count').hidden = !items.length;
    if (!items.length) root.append(el('p', 'Нет ожидающих подтверждений.', 'muted panel-description'));
    else for (const item of items) root.append(approvalView(item));
  }

  function mergeTasks(tasks) {
    for (const task of tasks) {
      const index = state.tasks.findIndex(item => item.id === task.id);
      if (index === -1) state.tasks.push(task); else state.tasks[index] = task;
    }
  }

  async function pollEvents() {
    if (!state.sessionId || document.hidden) return;
    try {
      const data = await api(`/sessions/${encodeURIComponent(state.sessionId)}/events?after=${state.lastEventId}`);
      if (!data.events.length) return;
      const hasUpdate = data.events.some(event => event.event === 'task' || event.event === 'approval');
      for (const event of data.events) {
        if (!state.events.some(item => item.id === event.id)) state.events.push(event);
        state.lastEventId = Math.max(state.lastEventId, event.id);
        if (event.event === 'feedback' && event.task_id) {
          state.feedback[event.task_id] = {
            passed: Boolean(event.data?.passed),
            training_ready: Boolean(event.data?.training_ready),
          };
        }
      }
      renderTimeline(taskById(state.selectedTaskId) || state.tasks.at(-1));
      renderMessages();
      if (hasUpdate) {
        const session = await api(`/sessions/${encodeURIComponent(state.sessionId)}`);
        state.session = {...state.session, ...session}; mergeTasks(session.tasks);
        renderMessages(); renderInspector(); renderSessionDetails(); await loadApprovals(); await loadSessions();
      }
    } catch (error) {
      handleError(error);
      if (error.status === 401) stopPolling();
    }
  }

  function startPolling() {
    stopPolling();
    const tick = async () => {
      await pollEvents();
      if (state.pollTimer !== null) state.pollTimer = setTimeout(tick, 900);
    };
    state.pollTimer = setTimeout(tick, 0);
  }
  function stopPolling() { clearTimeout(state.pollTimer); state.pollTimer = null; }

  async function loadSession() {
    if (!state.sessionId) { renderAll(); return; }
    try {
      const session = await api(`/sessions/${encodeURIComponent(state.sessionId)}`);
      const [events, approvals] = await Promise.all([
        api(`/sessions/${encodeURIComponent(state.sessionId)}/events`), api('/approvals/pending'),
      ]);
      state.session = session; state.tasks = session.tasks;
      state.events = events.events; state.lastEventId = events.events.at(-1)?.id || 0;
      state.feedback = {};
      for (const event of events.events) {
        if (event.event === 'feedback' && event.task_id) {
          state.feedback[event.task_id] = {
            passed: Boolean(event.data?.passed),
            training_ready: Boolean(event.data?.training_ready),
          };
        }
      }
      if (state.selectedTaskId && !taskById(state.selectedTaskId)) state.selectedTaskId = null;
      $('session-title').textContent = session.title;
      $('rename-session').hidden = false;
      sessionStorage.setItem('synapse-session', state.sessionId);
      document.title = `${session.title} — Synapse`;
      if (!state.authRequired) setConnection(true);
      renderAll();
      renderApprovals(approvals.approvals.filter(item => state.tasks.some(task => task.id === item.task_id)));
    } catch (error) {
      if (error.status === 404) { await createSession(); return; }
      handleError(error);
      if (!state.authRequired && !error.stale) { setConnection(false); notify(error.message, true); }
    }
  }

  function renderApprovals(items) {
    const root = clear($('approvals'));
    $('approval-count').textContent = items.length; $('approval-count').hidden = !items.length;
    if (!items.length) root.append(el('p', 'В этой сессии нет ожидающих подтверждений.', 'muted panel-description'));
    else for (const item of items) root.append(approvalView(item));
  }

  function renderAll() { renderSessions(); renderMessages(); renderInspector(); renderSessionDetails(); }

  async function loadSessions() {
    try {
      const data = await api('/sessions');
      state.sessions = data.sessions;
      // A resolved GET /sessions is an authorized response from the current
      // generation: superseded generations surface as stale errors, which
      // handleError keeps ignoring. Clear a lingering auth block here so a
      // saved key restores connection and the composer without a reload;
      // reinitialize then restores polling. Failed keys never reach here.
      if (state.authRequired && Array.isArray(data.sessions)) clearAuthRequired();
      if (!state.authRequired) setConnection(true);
      renderSessions();
      if (!state.sessionId && state.sessions.length) await selectSession(state.sessions[0].id, false);
      else if (state.sessionId && !state.sessions.some(item => item.id === state.sessionId)) await createSession();
    } catch (error) {
      handleError(error);
      if (!state.authRequired) setConnection(false);
      if (error.status !== 401 && !error.stale) notify(error.message, true);
    }
  }

  async function selectSession(id, refreshList = true) {
    state.sessionId = id; state.session = null; state.tasks = []; state.events = [];
    state.feedback = {}; state.feedbackPending.clear();
    state.selectedTaskId = null; state.lastEventId = 0;
    clear($('messages')); $('welcome').hidden = true;
    closeSidebar();
    await loadSession();
    if (refreshList) renderSessions();
  }

  async function createSession() {
    try {
      const session = await api('/sessions', {method: 'POST', body: JSON.stringify({title: 'Новая задача'})});
      // Persist the successful new id before any further async work: a reload
      // (or a later step failing) must restore this session, not the previous
      // one. loadSession/selectSession keep using the same same-tab key.
      sessionStorage.setItem('synapse-session', session.id);
      state.sessionId = session.id; state.session = {...session, messages: []}; state.tasks = [];
      state.events = []; state.lastEventId = 0; state.selectedTaskId = null; state.filePath = null;
      state.feedback = {}; state.feedbackPending.clear();
      $('session-title').textContent = session.title; $('rename-session').hidden = false;
      $('task').value = ''; $('payload').value = ''; renderFileContext();
      closeSidebar(); await loadSessions(); renderAll(); $('task').focus();
    } catch (error) { handleError(error); if (!error.stale) notify(error.message, true); }
  }

  function selectTask(id, source) {
    state.selectedTaskId = id; showTab('run'); renderInspector();
    setInspector(true);
    // The Details button keeps focus: keyboard users can keep inspecting.
    if (source && typeof source.focus === 'function') source.focus();
  }

  function showTab(name) {
    for (const button of document.querySelectorAll('[data-tab]')) {
      const active = button.dataset.tab === name;
      button.classList.toggle('active', active);
      button.setAttribute('aria-selected', String(active));
      // Roving tabindex: only the active tab is in the Tab order, arrows move
      // between tabs. Without this a keyboard user had to tab through all ten.
      button.tabIndex = active ? 0 : -1;
      if (active) {
        const strip = button.closest('.inspector-tabs');
        if (strip) {
          const left = button.offsetLeft;
          if (left < strip.scrollLeft || left + button.offsetWidth > strip.scrollLeft + strip.clientWidth) {
            strip.scrollLeft = Math.max(0, left - 8);
          }
        }
      }
    }
    for (const panel of document.querySelectorAll('.inspector-content')) panel.hidden = panel.id !== `inspector-${name}`;
    if (name === 'approvals') loadApprovals();
  }

  function renderFileContext() {
    $('file-context').hidden = !state.filePath;
    $('file-context-name').textContent = state.filePath || '';
  }

  async function loadFiles(path = '') {
    const browser = clear($('file-browser'));
    browser.append(el('p', 'Загрузка файлов…', 'muted'));
    try {
      const data = await api(`/workspace/files?path=${encodeURIComponent(path)}`);
      state.folder = data.path; $('file-path').textContent = `workspace/${data.path}`;
      clear(browser);
      if (path) {
        const up = el('button', '..', 'file-row'); up.type = 'button'; up.prepend(icon('folder'));
        up.addEventListener('click', () => loadFiles(path.split('/').slice(0, -1).join('/'))); browser.append(up);
      }
      for (const directory of data.directories) {
        const row = el('button', directory.name, 'file-row'); row.type = 'button'; row.prepend(icon('folder'));
        row.addEventListener('click', () => loadFiles(directory.path)); browser.append(row);
      }
      for (const file of data.files) {
        const row = el('button', file.name, 'file-row'); row.type = 'button'; row.prepend(icon('file'));
        row.addEventListener('click', () => {
          state.filePath = file.path;
          if (!$('task').value.trim() || $('task').value.trim() === 'Read a file') $('task').value = 'Read a file';
          $('payload').value = json({path: file.path}); $('advanced-payload').open = false;
          renderFileContext(); $('file-dialog').close(); $('task').focus();
        });
        browser.append(row);
      }
      if (!data.directories.length && !data.files.length) browser.append(el('p', 'В этой папке нет доступных файлов.', 'muted'));
    } catch (error) { clear(browser).append(el('p', error.message, 'error')); }
  }

  // Unicode property escapes give a real word boundary after Cyrillic verbs;
  // \b is ASCII-only (and was double-escaped here), so "изучи математику" was missed.
  const LEARNING_INTENT = /^(?:(?:synapse|синапс)[,\s]*)?(изучи|обучись|научись|освой|подготовься)(?![\p{L}\p{N}_])/iu;
  // The built-in "Изучи приложение и рабочую среду ..." prompt is a local
  // read-only audit workflow, not a request to create a learning goal.
  const AUDIT_SUGGESTION = /^изучи приложение и рабочую среду/iu;

  async function submitTask(event) {
    event.preventDefault();
    if (state.submitting) return;
    const text = $('task').value.trim();
    if (!text) return;

    // Learning intent is routed to the durable learning-goal engine, not to a
    // generic chat task. No JSON is required from the user.
    if (LEARNING_INTENT.test(text) && !AUDIT_SUGGESTION.test(text)) {
      state.submitting = true; $('send-task').disabled = true; setSendBusy(true); setComposerState('Отправка задачи…', 'active');
      try {
        // A fresh dashboard has no session yet: create one so the confirmation
        // has somewhere to render. If it fails, do not post a goal we cannot show.
        if (!state.session) await createSession();
        if (!state.session) return;
        const data = await api('/platform/learning/goal', {method: 'POST', body: JSON.stringify({request: text})});
        state.session.messages = state.session.messages || [];
        state.session.messages.push({role: 'user', content: text});
        state.session.messages.push({role: 'assistant', content: `Создана учебная цель ${data.goal_id}. План и бюджет доступны в разделе Self-Development.`});
        $('task').value = ''; resizeComposer(); renderMessages();
        if (data.goal_id) $('lg-goal-id').value = data.goal_id;
      } catch (error) {
        handleError(error);
        if (!state.authRequired && !error.stale) setComposerState('Ошибка: цель не создана', 'error');
        if (!$('task').value.trim() && text) { $('task').value = text; resizeComposer(); }
        if (!error.stale) notify(error.message || String(error), true);
      }
      finally { state.submitting = false; setSendBusy(false); refreshComposerEnabled(); }
      return;
    }

    if (text.startsWith('/')) {
      state.submitting = true; $('send-task').disabled = true; setSendBusy(true); setComposerState('Отправка задачи…', 'active');
      const commandName = text.split(' ')[0];
      try {
        if (!state.sessionId) await createSession();
        state.session.messages = state.session.messages || [];
        state.session.messages.push({role: 'user', content: text, created_at: new Date().toISOString()});
        state.session.messages.push({role: 'assistant', content: `Выполняю команду ${commandName}… Это может занять несколько минут.`, created_at: new Date().toISOString(), pending_slash: true});
        renderMessages();
        const slashRes = await api('/platform/slash/execute', {
          method: 'POST', body: JSON.stringify({command: text})
        });
        const outStr = typeof slashRes.output === 'object' ? JSON.stringify(slashRes.output, null, 2) : String(slashRes.output);
        // Replace the pending placeholder with the actual command result.
        const pending = state.session.messages.findLast(message => message.pending_slash);
        if (pending) {
          pending.content = outStr;
          delete pending.pending_slash;
        } else {
          state.session.messages.push({role: 'assistant', content: outStr, created_at: new Date().toISOString()});
        }
        renderMessages();
        $('task').value = ''; resizeComposer();
        notify(`Команда ${commandName} выполнена.`);
      } catch (err) {
        handleError(err);
        if (!state.authRequired && !err.stale) setComposerState('Ошибка: команда не выполнена', 'error');
        if (!$('task').value.trim() && text) { $('task').value = text; resizeComposer(); }
        const pending = state.session.messages?.findLast?.(message => message.pending_slash);
        if (pending) {
          if (!err.stale) pending.content = `Команда ${commandName} завершилась с ошибкой: ${err.message}`;
          delete pending.pending_slash;
          renderMessages();
        }
        if (!err.stale) notify(err.message, true);
      } finally {
        state.submitting = false; setSendBusy(false); refreshComposerEnabled(); $('task').focus();
      }
      return;
    }

    let payload = null;
    let managedAgent = null;
    try {
      const raw = $('payload').value.trim();
      if (raw) {
        payload = JSON.parse(raw);
        if (!payload || Array.isArray(payload) || typeof payload !== 'object') throw new Error('Параметры должны быть JSON-объектом.');
      } else if (state.filePath) payload = {path: state.filePath};
      const selectedModel = $('model-select')?.value;
      const externalAgent = $('external-agent-select')?.value;
      if (externalAgent && externalAgent !== 'auto') {
        payload = payload || {};
        const [agent, model] = externalAgent.slice('agent:'.length).split(':', 2);
        if (payload.path || payload.local_only || payload.privacy) {
          throw new Error('Для внешнего агента введите текст задачи без файла и режима приватности.');
        }
        managedAgent = {agent, model: model || payload.model, task: text,
          acceptance_criteria: payload.acceptance_criteria, timeout_seconds: payload.timeout_seconds};
      } else if (selectedModel && selectedModel !== 'auto') {
        payload = payload || {};
        if (selectedModel.startsWith('agent:')) {
          payload.executor = selectedModel.slice('agent:'.length);
          if (!payload.model && state.agentDefaults?.[payload.executor]) {
            payload.model = state.agentDefaults[payload.executor];
          }
        } else {
          payload.model = selectedModel;
        }
        if (selectedModel.startsWith('llama') || selectedModel.startsWith('codellama')) {
          payload.local_only = true;
        }
      }
    } catch (error) { notify(error instanceof SyntaxError ? 'Проверьте синтаксис JSON.' : error.message, true); return; }
    state.submitting = true; $('send-task').disabled = true; setSendBusy(true); setComposerState('Отправка задачи…', 'active');
    let key = null;
    try {
      if (!state.sessionId) await createSession();
      let approvalId = null;
      if (managedAgent) {
        key = agentTaskKey();
        const pending = state.pendingAgentApproval;
        if (pending && pending.sessionId === state.sessionId && JSON.stringify(pending.body) === JSON.stringify(managedAgent)) {
          approvalId = pending.approvalId;
        }
      }
      const task = await api(managedAgent
        ? agentTaskUrl(state.sessionId, key, approvalId)
        : `/sessions/${encodeURIComponent(state.sessionId)}/tasks`, {
        method: 'POST', body: JSON.stringify(managedAgent || {task: text, payload, session_id: state.sessionId}),
      });
      state.pendingAgentApproval = null;
      if (state.session.title === 'Новая задача') {
        state.session = await api(`/sessions/${encodeURIComponent(state.sessionId)}`, {method: 'PATCH', body: JSON.stringify({title: text.slice(0, 80)})});
        $('session-title').textContent = state.session.title;
      }
      state.session.messages = state.session.messages || [];
      state.session.messages.push({role: 'user', content: text, task_id: task.id, created_at: task.created_at});
      state.session.task_count = (state.session.task_count || 0) + 1;
      state.tasks.push(task); state.selectedTaskId = task.id;
      $('task').value = ''; $('payload').value = ''; state.filePath = null; resizeComposer(); renderFileContext();
      renderAll(); showTab('run'); await loadSessions(); startPolling();
    } catch (error) {
      handleError(error);
      const approvalHandled = managedAgent && key
        && handleAgentApproval(error, key, managedAgent, state.sessionId);
      if (approvalHandled) {
        setComposerState('Требуется одобрение задачи', 'active');
      } else {
        if (!state.authRequired && !error.stale) setComposerState('Ошибка: задача не отправлена', 'error');
        if (!$('task').value.trim() && text) { $('task').value = text; resizeComposer(); }
        if (!error.stale) notify(error.message, true);
      }
    }
    finally { state.submitting = false; setSendBusy(false); refreshComposerEnabled(); $('task').focus(); }
  }

  async function retryTask(id) {
    let key = null;
    let body = null;
    let sessionId = null;
    try {
      const previous = taskById(id);
      const payload = previous?.payload;
      let task;
      if (payload?.managed_agent) {
        key = freshAgentKey();
        sessionId = previous.session_id;
        body = {agent: payload.managed_agent, task: previous.task,
          model: payload.model, acceptance_criteria: payload.acceptance_criteria, timeout_seconds: payload.timeout_seconds};
        const pending = state.pendingAgentApproval;
        const approvalId = pending && pending.sessionId === sessionId
          && JSON.stringify(pending.body) === JSON.stringify(body) ? pending.approvalId : null;
        task = await api(agentTaskUrl(sessionId, key, approvalId), {
          method: 'POST', body: JSON.stringify(body),
        });
        state.pendingAgentApproval = null;
      } else {
        task = await api(`/tasks/${encodeURIComponent(id)}/retry`, {method: 'POST'});
      }
      mergeTasks([task]); state.selectedTaskId = task.id;
      await loadSession(); showTab('run'); startPolling(); notify('Задача добавлена в очередь.');
    } catch (error) {
      handleError(error);
      if (!(body && handleAgentApproval(error, key, body, sessionId)) && !error.stale) notify(error.message, true);
    }
  }

  async function copyText(text) {
    try { await navigator.clipboard.writeText(text || ''); notify('Скопировано.'); }
    catch { notify('Браузер не разрешил доступ к буферу обмена.', true); }
  }

  async function loadAgentAvailability() {
    const group = $('agent-options-group');
    if (!group) return;
    try {
      const data = await api('/agent-executors');
      state.agentDefaults = {};
      clear(group);
      for (const agent of data.agents) {
        const choices = agent.models.length ? agent.models : [null];
        for (const model of choices) {
          const option = document.createElement('option');
          option.value = `agent:${agent.id}${model ? ':' + model.id : ''}`;
          const name = model ? `${agent.name} (текст) · ${model.display_name}` : agent.name;
          option.disabled = !agent.available || model?.available === false;
          option.textContent = option.disabled ? `${name} · недоступен` : name;
          group.append(option);
        }
      }
      const external = $('external-agent-select');
      if (external && external.value !== 'auto' && external.selectedOptions[0]?.disabled) external.value = 'auto';
      updateComposerModel();
    } catch (error) { handleError(error); }
  }

  function exportSession() {
    if (!state.session) return;
    const content = json({...state.session, tasks: state.tasks, events: state.events});
    const url = URL.createObjectURL(new Blob([content], {type: 'application/json;charset=utf-8'}));
    const link = document.createElement('a'); link.href = url;
    link.download = `synapse-${state.session.id}.json`; link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    notify('Экспорт подготовлен.');
  }

  function resizeComposer() {
    const input = $('task'); input.style.height = 'auto'; input.style.height = `${Math.min(input.scrollHeight, 180)}px`;
  }
  // The drawer is a mobile-only overlay. Keep its ARIA state in sync and move
  // focus only for a real mobile transition: never steal focus on desktop or
  // when the drawer was already closed (e.g. Escape elsewhere in the app).
  function isMobileDrawer() { return window.matchMedia && window.matchMedia('(max-width: 760px)').matches; }
  // Each open gets a token so a retry scheduled for an earlier open can never
  // focus the close control after Escape/close or after a reopen.
  let sidebarFocusToken = 0;
  // On narrow viewports the close control starts off-screen and visibility:hidden
  // until the drawer's slide-in transition completes; focus() is ignored until
  // then. Retry across animation frames, but only while the drawer is still
  // open/mobile and within a short bound, and only once it is really visible.
  const SIDEBAR_FOCUS_TIMEOUT = 450;
  function focusCloseWhenReady(sidebar, close, token, deadline) {
    return requestAnimationFrame(now => {
      // Stale request: a newer open/close (or Escape) superseded this attempt.
      if (token !== sidebarFocusToken) return;
      if (!sidebar.classList.contains('open') || !isMobileDrawer()) return;
      if (now > deadline) return;
      const style = window.getComputedStyle(close);
      const rect = close.getBoundingClientRect();
      const onScreen = rect.width > 0 && rect.height > 0
        && rect.right > 0 && rect.left < window.innerWidth
        && rect.bottom > 0 && rect.top < window.innerHeight;
      if (style.visibility === 'visible' && style.display !== 'none' && onScreen) {
        close.focus();
        return;
      }
      focusCloseWhenReady(sidebar, close, token, deadline);
    });
  }
  function setSidebar(open, moveFocus = false) {
    const sidebar = $('sidebar');
    if (!sidebar) return;
    const wasOpen = sidebar.classList.contains('open');
    sidebar.classList.toggle('open', Boolean(open));
    $('open-sidebar').setAttribute('aria-expanded', String(Boolean(open)));
    if (!moveFocus || !isMobileDrawer() || !(open || wasOpen)) return;
    // Invalidate any retry scheduled for a previous open before doing anything.
    sidebarFocusToken++;
    if (!open) { $('open-sidebar').focus(); return; }
    const close = $('close-sidebar');
    focusCloseWhenReady(sidebar, close, sidebarFocusToken, performance.now() + SIDEBAR_FOCUS_TIMEOUT);
  }
  function closeSidebar() { setSidebar(false, true); }
  function setInspector(open, moveFocus = false) {
    const shell = document.querySelector('.app-shell');
    const panel = $('inspector');
    if (!shell || !panel) return;
    shell.classList.toggle('inspector-open', Boolean(open));
    panel.hidden = !open;
    $('toggle-inspector').setAttribute('aria-expanded', String(Boolean(open)));
    if (moveFocus) (open ? $('close-inspector') : $('toggle-inspector')).focus();
  }
  function setConnection(online, needKey = false) {
    const dot = $('connection-dot');
    const label = $('connection-label');
    const action = $('connection-action');
    if (action) action.hidden = !needKey;
    if (!dot || !label) return;
    dot.classList.toggle('offline', !online || needKey);
    label.textContent = needKey ? 'Нужен API-ключ' : online ? 'Система готова' : 'Нет соединения';
  }

  $('task-form').addEventListener('submit', submitTask);
  $('task').addEventListener('input', resizeComposer);
  $('task').addEventListener('keydown', event => {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) { event.preventDefault(); $('task-form').requestSubmit(); }
  });
  $('new-session').addEventListener('click', createSession);
  $('session-search').addEventListener('input', event => { state.filter = event.target.value; renderSessions(); });
  $('open-sidebar').addEventListener('click', () => setSidebar(true, true));
  $('close-sidebar').addEventListener('click', closeSidebar);
  $('sidebar-scrim').addEventListener('click', closeSidebar);
  $('toggle-inspector').addEventListener('click', () => setInspector($('inspector').hidden, true));
  $('close-inspector').addEventListener('click', () => setInspector(false, true));
  const inspectorTabs = [...document.querySelectorAll('[data-tab]')];
  for (const button of inspectorTabs) {
    const panel = document.getElementById(`inspector-${button.dataset.tab}`);
    if (panel) {
      panel.setAttribute("aria-labelledby", button.id);
      button.setAttribute("aria-controls", panel.id);
    }
    button.tabIndex = button.classList.contains("active") ? 0 : -1;
    button.addEventListener('click', () => showTab(button.dataset.tab));
    button.addEventListener('keydown', event => {
      const index = inspectorTabs.indexOf(button);
      let next = null;
      if (event.key === 'ArrowRight') next = inspectorTabs[(index + 1) % inspectorTabs.length];
      else if (event.key === 'ArrowLeft') next = inspectorTabs[(index - 1 + inspectorTabs.length) % inspectorTabs.length];
      else if (event.key === 'Home') next = inspectorTabs[0];
      else if (event.key === 'End') next = inspectorTabs[inspectorTabs.length - 1];
      if (next) {
        event.preventDefault();
        showTab(next.dataset.tab);
        next.focus();
      }
    });
  }
  for (const button of document.querySelectorAll('[data-prompt]')) button.addEventListener('click', () => {
    $('task').value = button.dataset.prompt;
    if (button.dataset.prompt === 'Read a file') openFilePicker(); else $('task').focus();
    resizeComposer();
  });
  function openFilePicker() {
    if (!$('file-dialog').open) $('file-dialog').showModal();
    loadFiles();
  }

  $('choose-file').addEventListener('click', openFilePicker);
  $('file-dialog').addEventListener('close', () => { state.folder = ''; });
  $('clear-file').addEventListener('click', () => { state.filePath = null; $('payload').value = ''; renderFileContext(); });
  $('copy-result').addEventListener('click', () => copyText($('run-result').textContent));
  $('retry-task').addEventListener('click', () => { if (state.selectedTaskId) retryTask(state.selectedTaskId); });
  $('model-select')?.addEventListener('change', () => {
    sessionStorage.setItem('synapse-model', $('model-select').value);
    updateComposerModel();
  });
  $('external-agent-select')?.addEventListener('change', updateComposerModel);
  $('export-session').addEventListener('click', exportSession);
  $('rename-session').addEventListener('click', async () => {
    const title = window.prompt('Название сессии', state.session?.title || '');
    if (!title?.trim()) return;
    try { state.session = await api(`/sessions/${state.sessionId}`, {method: 'PATCH', body: JSON.stringify({title: title.trim()})}); $('session-title').textContent = state.session.title; await loadSessions(); }
    catch (error) { notify(error.message, true); }
  });
  $('archive-session').addEventListener('click', async () => {
    if (!state.session || !window.confirm('Архивировать эту сессию? Выполненные действия не отменяются.')) return;
    try { await api(`/sessions/${state.sessionId}`, {method: 'DELETE'}); sessionStorage.removeItem('synapse-session'); state.sessionId = null; await createSession(); }
    catch (error) { notify(error.message, true); }
  });
  $('connection-action')?.addEventListener('click', openConnection);
  $('mode-button')?.addEventListener('click', () => notify('Текущий режим: локальный автономный runtime. Навыки и разрешения выбирает планировщик.'));
  document.addEventListener('keydown', event => {
    if (event.ctrlKey && event.key.toLowerCase() === 'k') { event.preventDefault(); if (state.authRequired) openConnection(); else createSession(); }
    if (event.key === 'Escape') {
      closeSidebar();
      if (!$('inspector').hidden) { setInspector(false, true); }
    }
  });
  window.addEventListener('synapse-refresh', () => { reinitialize(); });
  document.addEventListener('visibilitychange', () => { if (!document.hidden) pollEvents(); });

  // Platform Tools Handlers (Security Audit, Memory Vault, Hallmark Benchmarks)
  $('run-security-scan-btn')?.addEventListener('click', async () => {
    const btn = $('run-security-scan-btn');
    btn.disabled = true; btn.textContent = 'Сканирование...';
    try {
      const rep = await api('/platform/security/audit', {method: 'POST', body: JSON.stringify({target_dir: '.'})});
      $('security-report-card').hidden = false;
      $('sec-grade').textContent = rep.grade;
      $('sec-grade').style.color = rep.grade === 'A+' || rep.grade === 'A' ? '#4ade80' : (rep.grade === 'B' ? '#facc15' : '#f87171');
      $('sec-score').textContent = `${rep.score}/100`;
      $('sec-files').textContent = rep.scanned_files_count;
      $('sec-total').textContent = rep.total_findings;
      const list = clear($('security-findings-list'));
      if (!rep.findings.length) {
        list.append(el('p', 'Уязвимостей и секретов не обнаружено. Кодовая база безопасна!', 'muted'));
      } else {
        for (const f of rep.findings) {
          const item = el('div', undefined, 'finding-item');
          const header = el('div', undefined, 'finding-header');
          header.append(el('strong', f.title), el('span', f.severity, `severity-pill ${f.severity}`));
          item.append(header, el('div', `${f.file_path}${f.line_number ? ':' + f.line_number : ''}`, 'muted'));
          if (f.snippet) item.append(el('pre', f.snippet, 'finding-snippet'));
          if (f.recommendation) item.append(el('div', `Рекомендация: ${f.recommendation}`, 'finding-recom'));
          list.append(item);
        }
      }
      notify(`Аудит завершен. Оценка: ${rep.grade} (${rep.score}/100)`);
    } catch (err) {
      notify(err.message, true);
    } finally {
      btn.disabled = false; btn.innerHTML = '<svg><use href="#i-shield"/></svg> Запустить аудит безопасности';
    }
  });

  async function loadMemories(q = '') {
    const list = clear($('memory-entries-list'));
    try {
      const url = q ? `/platform/memory/entries?q=${encodeURIComponent(q)}` : '/platform/memory/entries';
      const data = await api(url);
      if (!data.entries.length) {
        list.append(el('p', 'Записей в памяти не найдено.', 'muted'));
        return;
      }
      for (const m of data.entries) {
        const item = el('div', undefined, 'memory-item');
        const header = el('div', undefined, 'memory-header');
        header.append(el('strong', m.title), el('span', m.memory_type, 'memory-type-badge'));
        item.append(header, el('p', m.content));
        if (m.tags && m.tags.length) {
          const tagRow = el('div', undefined, 'tag-row');
          for (const t of m.tags) tagRow.append(el('span', `#${t}`, 'tag-badge'));
          item.append(tagRow);
        }
        list.append(item);
      }
    } catch (err) {
      list.append(el('p', err.message, 'error'));
    }
  }

  $('memory-search-btn')?.addEventListener('click', () => {
    loadMemories($('memory-search-input').value.trim());
  });
  $('memory-search-input')?.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); loadMemories($('memory-search-input').value.trim()); }
  });
  $('save-memory-btn')?.addEventListener('click', async () => {
    const title = $('new-mem-title').value.trim();
    const content = $('new-mem-content').value.trim();
    const type = $('new-mem-type').value;
    if (!title || !content) { notify('Заполните заголовок и содержимое.', true); return; }
    try {
      await api('/platform/memory/entries', {
        method: 'POST', body: JSON.stringify({title, content, memory_type: type})
      });
      $('new-mem-title').value = ''; $('new-mem-content').value = '';
      notify('Правило сохранено в долговременную память.');
      loadMemories();
    } catch (err) {
      notify(err.message, true);
    }
  });

  $('run-benchmarks-btn')?.addEventListener('click', async () => {
    const btn = $('run-benchmarks-btn');
    btn.disabled = true; btn.textContent = 'Тестирование...';
    try {
      const rep = await api('/platform/benchmarks/run', {method: 'POST', body: JSON.stringify({suite_id: 'core_eval_v1'})});
      $('benchmark-results-container').hidden = false;
      $('bench-grade').textContent = rep.grade;
      $('bench-grade').style.color = rep.grade === 'A+' || rep.grade === 'A' ? '#4ade80' : '#facc15';
      $('bench-pass-rate').textContent = `${rep.pass_rate}%`;
      $('bench-passed').textContent = rep.passed_tasks;
      $('bench-total').textContent = rep.total_tasks;
      const list = clear($('benchmark-tasks-list'));
      for (const t of rep.results) {
        const item = el('div', undefined, 'task-summary-item');
        const header = el('div', undefined, 'task-summary-header');
        header.append(el('strong', t.task_id), el('span', t.passed ? 'PASSED' : 'FAILED', `severity-pill ${t.passed ? 'LOW' : 'CRITICAL'}`));
        item.append(header, el('div', `Категория: ${t.category} · Баллы: ${t.score} · Латентность: ${t.latency_ms}мс`, 'muted'));
        list.append(item);
      }
      notify(`Бенчмарк завершен: ${rep.pass_rate}% пройдено (Грейд: ${rep.grade})`);
    } catch (err) {
      notify(err.message, true);
    } finally {
      btn.disabled = false; btn.innerHTML = '<svg><use href="#i-refresh"/></svg> Запустить Hallmark бенчмарк';
    }
  });

  // Mycelial growth network: tasks, skills, providers and their learned paths.
  let teacherStats = null;
  let teacherQuotaDeadline = 0;

  function teacherLineText() {
    if (!teacherStats) return '';
    const data = teacherStats;
    const opencode = data.opencode || {};
    const quota = opencode.quota || {};
    let opencodeText;
    if (quota.exhausted) {
      const remaining = teacherQuotaDeadline
        ? Math.max(0, teacherQuotaDeadline - Date.now())
        : 0;
      const minutes = Math.ceil(remaining / 60000);
      const eta = minutes > 0 ? `, сброс через ~${minutes} мин` : ', сброс ожидается';
      opencodeText = `OpenCode: ${opencode.model_count ?? 0} моделей · лимит исчерпан${eta}, будет локальный fallback`;
    } else {
      opencodeText = `OpenCode: ${opencode.available_models ?? 0} моделей`;
    }
    return `Учителя: ${opencodeText} · локальных: ${data.local_models ?? 0} · агентов: ${data.external_agents ?? 0}`;
  }

  function renderTeacherOptions(data) {
    const select = $('learning-teacher-select');
    const line = $('learning-teacher-line');
    if (!select || !line) return;
    if (!data) {
      line.textContent = 'Учителя: каталог недоступен.';
      return;
    }
    const current = select.value;
    clear(select);
    for (const teacher of data.teachers || []) {
      const option = el('option', teacher.label || teacher.id);
      option.value = teacher.id;
      select.append(option);
    }
    if (current && [...select.options].some(option => option.value === current)) {
      select.value = current;
    }
    teacherStats = data;
    const retry = Number((data.opencode?.quota || {}).retry_after_seconds || 0);
    teacherQuotaDeadline = retry > 0 ? Date.now() + retry * 1000 : 0;
    line.textContent = teacherLineText();
  }

  setInterval(() => {
    const line = $('learning-teacher-line');
    if (line && teacherStats) line.textContent = teacherLineText();
  }, 30000);

  const GRAPH_KIND_ORDER = ['task', 'skill', 'provider', 'model'];
  const GRAPH_KIND_LABELS = {
    task: 'задачи',
    skill: 'навыки',
    provider: 'провайдеры',
    model: 'модели',
  };
  const GRAPH_KIND_COLORS = {
    task: '#6ea8fe',
    skill: '#7ee2b8',
    provider: '#f6c177',
    model: '#c792ea',
  };

  function svgNode(name, attrs) {
    const node = document.createElementNS('http://www.w3.org/2000/svg', name);
    for (const [key, value] of Object.entries(attrs || {})) node.setAttribute(key, value);
    return node;
  }

  async function loadGrowthGraph() {
    const host = $('growth-graph');
    const note = $('growth-graph-note');
    if (!host || !note) return;
    host.replaceChildren();
    try {
      const data = await api('/growth/graph?node_limit=60&edge_limit=160');
      const nodes = data.nodes || [];
      const edges = data.edges || [];
      if (!nodes.length) {
        note.textContent = 'Сеть ещё пуста: выполните несколько задач, и карта появится.';
        return;
      }
      const width = 660;
      const height = 340;
      const padX = 84;
      const padY = 40;
      const grouped = new Map(GRAPH_KIND_ORDER.map(kind => [kind, []]));
      for (const node of nodes) {
        if (!grouped.has(node.kind)) grouped.set(node.kind, []);
        grouped.get(node.kind).push(node);
      }
      const columns = [...grouped.entries()].filter(([, items]) => items.length);
      // Keep the task → skill → provider → model flow stable even when one
      // layer has no nodes yet: an empty layer leaves a gap, not a shift.
      const stepX = (width - padX * 2) / (GRAPH_KIND_ORDER.length - 1);
      const positions = new Map();
      const columnX = columns.map(([kind]) =>
        padX + stepX * Math.max(0, GRAPH_KIND_ORDER.indexOf(kind)));
      columns.forEach(([, items], columnIndex) => {
        const sorted = items.slice().sort((a, b) => Number(b.weight) - Number(a.weight));
        const stepY = (height - padY * 2) / Math.max(1, sorted.length - 1);
        sorted.forEach((node, index) => {
          positions.set(node.id, {x: columnX[columnIndex], y: padY + stepY * index, node});
        });
      });

      const svg = svgNode('svg', {
        viewBox: `0 0 ${width} ${height}`,
        role: 'presentation',
        'aria-hidden': 'true',
      });
      columns.forEach(([kind], columnIndex) => {
        const label = svgNode('text', {
          x: String(columnX[columnIndex]),
          y: '15',
          'text-anchor': 'middle',
          class: 'graph-kind-label',
        });
        label.textContent = GRAPH_KIND_LABELS[kind] || kind;
        svg.append(label);
      });

      const edgeLayer = svgNode('g', {class: 'graph-edges'});
      for (const edge of edges) {
        const from = positions.get(edge.source_id);
        const to = positions.get(edge.target_id);
        if (!from || !to) continue;
        const weight = Number(edge.weight) || 0.1;
        const coactivation = edge.relation === 'co_activates';
        const path = svgNode('path', {
          d: `M ${from.x} ${from.y} C ${from.x + 40} ${from.y}, ${to.x - 40} ${to.y}, ${to.x} ${to.y}`,
          class: `graph-edge${edge.myelinated ? ' myelinated' : ''}`,
          stroke: coactivation ? '#7ee2b8' : '#8b93a7',
          'stroke-width': String(Math.max(0.6, Math.min(4, weight))),
          'stroke-dasharray': coactivation ? '3 3' : 'none',
          opacity: String(Math.min(0.85, 0.22 + weight / 4)),
        });
        const title = svgNode('title');
        title.textContent = `${edge.source} → ${edge.target} · ${edge.relation} · вес ${weight.toFixed(2)} · успехов ${edge.successes}, ошибок ${edge.failures}`;
        path.append(title);
        edgeLayer.append(path);
      }
      svg.append(edgeLayer);

      const nodeLayer = svgNode('g', {class: 'graph-nodes'});
      for (const {x, y, node} of positions.values()) {
        const radius = 4 + Math.min(7, Math.sqrt(Number(node.activations) || 1));
        const circle = svgNode('circle', {
          cx: String(x),
          cy: String(y),
          r: String(radius),
          fill: GRAPH_KIND_COLORS[node.kind] || '#9aa4b2',
          class: 'graph-node',
        });
        const title = svgNode('title');
        title.textContent = `${node.kind}: ${node.label} · вес ${Number(node.weight).toFixed(2)} · активаций ${node.activations}`;
        circle.append(title);
        nodeLayer.append(circle);
      }
      svg.append(nodeLayer);
      host.append(svg);
      const shown = `Показано ${nodes.length} из ${data.nodes_total} узлов и ${edges.length} из ${data.edges_total} связей`;
      note.textContent = data.truncated ? `${shown}: карта обрезана по важности.` : `${shown}.`;
    } catch (err) {
      note.textContent = `Карта недоступна: ${err.message}`;
    }
  }

  async function loadGrowth() {
    try {
      const [data, autonomy, teachers] = await Promise.all([
        api('/growth/status'),
        api('/growth/autonomy').catch(() => null),
        api('/growth/teachers').catch(() => null),
      ]);
      renderTeacherOptions(teachers);
      const nodes = data.nodes ?? 0;
      $('growth-count').textContent = nodes;
      $('growth-events').textContent = data.events ?? 0;
      $('growth-nodes').textContent = nodes;
      $('growth-edges').textContent = data.edges ?? 0;
      $('growth-myelinated').textContent = data.myelinated_paths ?? 0;

      const statusLine = $('growth-status-line');
      if (!nodes) {
        statusLine.textContent = 'Сеть ещё не сформирована. Выполните задачи, чтобы вырастить первые связи.';
      } else {
        const kinds = data.nodes_by_kind || {};
        const parts = Object.entries(kinds).map(([kind, count]) => `${kind}: ${count}`);
        const last = data.last_consolidation || {};
        const replay = last.replayed_paths != null ? ` · replay: ${last.replayed_paths}` : '';
        statusLine.textContent = `Состояние: ${data.status} · ${parts.join(' · ')} · консолидаций: ${data.consolidation_passes ?? 0} · ко-активаций: ${data.coactivation_paths ?? 0}${replay}`;
      }

      const autonomyLine = $('growth-autonomy-line');
      if (autonomy) {
        const train = autonomy.last_train_result || {};
        const trainText = autonomy.auto_train_enabled
          ? `включено (${train.status || 'ещё не запускалось'})`
          : 'выключено';
        const mode = autonomy.paused
          ? `на паузе${autonomy.paused_at ? ` с ${date(autonomy.paused_at)}` : ''}`
          : (autonomy.status === 'running' ? 'работает' : 'ожидает');
        autonomyLine.textContent = `Автономный цикл: ${mode} · автообучение: ${trainText} · тиков: ${autonomy.ticks ?? 0} · консолидаций: ${autonomy.last_consolidation_pass ?? 0}`;
        const pauseButton = $('autonomy-pause-btn');
        if (pauseButton) {
          pauseButton.dataset.paused = autonomy.paused ? '1' : '0';
          pauseButton.textContent = autonomy.paused ? 'Возобновить автономность' : 'Пауза автономности';
        }
      }

      const readinessLine = $('growth-readiness-line');
      const readiness = autonomy?.training_readiness;
      if (readinessLine && readiness) {
        const blockerLabels = {
          autonomy_paused: 'автономность на паузе',
          auto_train_disabled: 'автообучение выключено',
          not_enough_verified_experience: 'мало проверенного опыта',
          configured_training_model_unavailable: 'целевая модель не загружена',
          no_new_verified_experience: 'нет нового проверенного опыта',
          cooldown: 'пауза между запусками',
          training_already_running: 'обучение уже идёт',
        };
        const blockers = (readiness.blockers || []).map(item => blockerLabels[item] || item);
        const tail = readiness.ready
          ? 'можно запускать'
          : `блокеры: ${blockers.join(', ') || 'нет данных'}`;
        const cooldown = Number(readiness.cooldown_remaining_seconds || 0);
        const cooldownText = cooldown > 0
          ? ` · пауза ещё ${Math.ceil(cooldown / 3600)} ч`
          : '';
        const study = autonomy?.last_self_study_result;
        const studyTail = study
          ? ` · самообучение: ${study.created ?? 0} фактов`
          : '';
        const trainingModel = readiness.training_target ? ` · модель ${readiness.training_target}` : '';
        readinessLine.textContent = `Готовность к обучению: ${readiness.ready ? 'да' : 'нет'} · проверено: ${readiness.verified_records ?? 0}, нужно всего ≥${readiness.required_records ?? 0} · новых: ${readiness.new_verified_records ?? 0}, нужно ≥${readiness.required_new_records ?? 0} · ${tail}${trainingModel}${cooldownText}${studyTail}`;
      }

      const adapterLine = $('growth-adapter-line');
      const adapter = data.self_development || {};
      if (adapter.status === 'no_local_model') {
        adapterLine.textContent = 'Локальная модель не загружена: обучение недоступно.';
      } else if (adapter.selected) {
        const applied = adapter.applied ? 'применён к инференсу' : 'выбран, применится при следующем ответе';
        const error = adapter.error ? ` · ошибка: ${adapter.error}` : '';
        adapterLine.textContent = `Обученный адаптер: ${adapter.adapter_name || adapter.adapter_path} · ${applied}${error}`;
      } else {
        adapterLine.textContent = 'Обученный адаптер: пока нет promoted-адаптера, ответы идут с базовой модели.';
      }

      const list = clear($('growth-fast-paths'));      const fast = data.fast_paths || [];
      const weak = data.weak_paths || [];
      if (!fast.length && !weak.length) {
        list.append(el('p', 'Пока нет ни быстрых, ни слабых путей. Сеть начнёт различать их по мере накопления опыта.', 'muted'));
      }
      for (const path of fast.slice(0, 6)) {
        const item = el('div', undefined, 'memory-item');
        const header = el('div', undefined, 'memory-header');
        header.append(
          el('strong', `${path.source} → ${path.target}`),
          el('span', 'быстрый путь', 'severity-pill LOW'),
        );
        item.append(header, el('p', `${path.relation} · вес ${path.weight} · успехов ${path.successes} · ошибок ${path.failures}`));
        list.append(item);
      }
      for (const path of weak.slice(0, 4)) {
        const item = el('div', undefined, 'memory-item');
        const header = el('div', undefined, 'memory-header');
        header.append(
          el('strong', `${path.source} → ${path.target}`),
          el('span', 'слабый путь', 'severity-pill CRITICAL'),
        );
        item.append(header, el('p', `${path.relation} · вес ${path.weight} · успехов ${path.successes} · ошибок ${path.failures}`));
        list.append(item);
      }
    } catch (err) {
      console.error('Failed to load growth network:', err);
      const statusLine = $('growth-status-line');
      if (statusLine) statusLine.textContent = `Сеть недоступна: ${err.message}. Нажмите «Обновить сеть».`;
    }
    await Promise.all([loadAdapters(), loadTrainingJobs(), loadGrowthGraph()]);
  }

  const JOB_STATUS_LABELS = {
    queued: 'в очереди',
    running: 'идёт',
    completed: 'завершён',
    failed: 'ошибка',
    blocked: 'заблокирован',
    cancelled: 'отменён',
    interrupted: 'прерван',
  };
  const JOB_PHASE_LABELS = {
    queued: 'подготовка',
    loading_model: 'загрузка модели',
    measuring_holdout: 'замер holdout',
    training: 'обучение',
    saving_adapter: 'сохранение адаптера',
    completed: 'готово',
    done: 'готово',
  };

  async function cancelTrainingJob(runId, button) {
    button.disabled = true;
    try {
      const data = await api(`/training/runs/${encodeURIComponent(runId)}/cancel`, {method: 'POST'});
      notify(data.cancelled
        ? 'Отмена запрошена: прогон остановится после текущего шага.'
        : 'Прогон уже завершён, отменять нечего.');
      await loadTrainingJobs();
    } catch (err) {
      notify(err.message, true);
      button.disabled = false;
    }
  }

  async function loadTrainingJobs() {
    const list = $('training-jobs');
    if (!list) return;
    clear(list);
    try {
      const data = await api('/training/runs?limit=5');
      const jobs = data.jobs || [];
      if (!jobs.length) {
        list.append(el('p', 'Фоновых прогонов пока нет.', 'muted'));
        return;
      }
      for (const job of jobs) {
        const item = el('div', undefined, 'memory-item');
        const header = el('div', undefined, 'memory-header');
        header.append(el('strong', job.run_id));
        header.append(el('span', JOB_STATUS_LABELS[job.status] || job.status,
          ['failed', 'blocked', 'interrupted'].includes(job.status) ? 'severity-pill CRITICAL' : 'severity-pill LOW'));
        const progress = job.progress || {};
        const details = [];
        if (progress.phase) details.push(JOB_PHASE_LABELS[progress.phase] || progress.phase);
        if (progress.step != null && progress.steps != null) details.push(`шаг ${progress.step}/${progress.steps}`);
        if (progress.loss != null) details.push(`loss ${Number(progress.loss).toFixed(3)}`);
        if (job.duration_seconds != null) details.push(`${Math.round(job.duration_seconds)} с`);
        item.append(header, el('p', details.join(' · ') || '—'));
        if (job.error) item.append(el('p', String(job.error), 'muted'));
        if (['queued', 'running'].includes(job.status)) {
          const button = el('button', job.cancel_requested ? 'Отмена запрошена…' : 'Отменить', 'secondary small-button');
          button.type = 'button';
          button.disabled = Boolean(job.cancel_requested);
          button.addEventListener('click', () => cancelTrainingJob(job.run_id, button));
          item.append(button);
        }
        list.append(item);
      }
    } catch (err) {
      list.append(el('p', `Прогоны недоступны: ${err.message}`, 'muted'));
    }
  }

  setInterval(() => {
    const panel = $('inspector-evolution');
    if (!panel || panel.hidden || document.hidden) return;
    loadTrainingJobs();
  }, 5000);

  async function activateAdapter(name, button) {
    if (button) button.disabled = true;
    try {
      const data = await api(`/training/adapters/${encodeURIComponent(name)}/activate`, {method: 'POST'});
      notify(`Адаптер закреплён: ${data.pinned || name}. Он применится при следующем ответе.`);
      await Promise.all([loadAdapters(), loadGrowth()]);
    } catch (err) {
      notify(err.message, true);
    } finally {
      if (button) button.disabled = false;
    }
  }

  async function loadAdapters() {
    const list = $('adapter-history');
    if (!list) return;
    clear(list);
    try {
      const data = await api('/training/adapters');
      const rows = data.adapters || [];
      if (!rows.length) {
        list.append(el('p', 'Адаптеров пока нет: обучение ещё не дало promoted-результата.', 'muted'));
        return;
      }
      for (const row of rows) {
        const item = el('div', undefined, 'memory-item');
        const header = el('div', undefined, 'memory-header');
        header.append(el('strong', row.name));
        if (row.selected) header.append(el('span', 'используется', 'severity-pill LOW'));
        if (row.pinned) header.append(el('span', 'закреплён', 'severity-pill LOW'));
        if (row.promotion_status !== 'promoted') {
          header.append(el('span', row.promotion_status || 'unknown', 'severity-pill CRITICAL'));
        }
        const before = row.holdout_loss_before != null ? Number(row.holdout_loss_before).toFixed(4) : '—';
        const after = row.holdout_loss_after != null ? Number(row.holdout_loss_after).toFixed(4) : '—';
        const details = [`holdout ${before} → ${after}`, `шагов ${row.steps ?? '—'}`];
        if (row.records != null) details.push(`пар ${row.records}`);
        if (row.topic) details.push(row.topic);
        if (row.teacher) details.push(`учитель ${row.teacher}`);
        item.append(header, el('p', details.join(' · ')));
        if (row.promotion_status === 'promoted' && !row.pinned) {
          const button = el('button', 'Закрепить', 'secondary small-button');
          button.type = 'button';
          button.addEventListener('click', () => activateAdapter(row.name, button));
          item.append(button);
        }
        list.append(item);
      }
    } catch (err) {
      list.append(el('p', `История адаптеров недоступна: ${err.message}`, 'muted'));
    }
  }

  $('adapter-auto-btn')?.addEventListener('click', async () => {
    const button = $('adapter-auto-btn');
    button.disabled = true;
    try {
      await api('/training/adapters/auto', {method: 'POST'});
      notify('Выбор адаптера возвращён к «самый новый promoted».');
      await Promise.all([loadAdapters(), loadGrowth()]);
    } catch (err) {
      notify(err.message, true);
    } finally {
      button.disabled = false;
    }
  });

  $('refresh-growth-btn')?.addEventListener('click', () => loadGrowth());

  $('learning-start-btn')?.addEventListener('click', async () => {
    const btn = $('learning-start-btn');
    const topic = ($('learning-topic-input')?.value || '').trim();
    const teacher = $('learning-teacher-select')?.value || 'auto';
    if (!topic) {
      notify('Укажите тему для обучения.', true);
      return;
    }
    btn.disabled = true;
    try {
      if (!state.sessionId) await createSession();
      const record = await api(`/sessions/${encodeURIComponent(state.sessionId)}/tasks`, {
        method: 'POST',
        body: JSON.stringify({
          task: `научи меня ${topic}`,
          payload: {
            learning_topic: topic,
            teacher,
            max_cycles: 2,
            pairs_per_cycle: 8,
          },
          session_id: state.sessionId,
        }),
      });
      state.selectedTaskId = record.id;
      $('learning-topic-input').value = '';
      notify(`Обучение запущено: тема «${topic}», учитель ${teacher}. Результат появится в чате.`);
      showTab('run');
      await loadSession();
    } catch (err) {
      notify(err.message, true);
    } finally {
      btn.disabled = false;
    }
  });

  $('consolidate-growth-btn')?.addEventListener('click', async () => {
    const btn = $('consolidate-growth-btn');
    btn.disabled = true;
    try {
      const result = await api('/growth/consolidate', {method: 'POST'});
      const summary = result.summary || {};
      notify(`Консолидация №${summary.pass ?? '?'}: узлов ${summary.nodes ?? 0}, связей ${summary.edges ?? 0}.`);
      await loadGrowth();
    } catch (err) {
      notify(err.message, true);
    } finally {
      btn.disabled = false;
    }
  });

  $('autonomy-tick-btn')?.addEventListener('click', async () => {
    const btn = $('autonomy-tick-btn');
    btn.disabled = true;
    try {
      const result = await api('/growth/autonomy/tick', {method: 'POST'});
      const cycle = result.cycle || {};
      const training = cycle.training || {};
      const parts = [];
      if (cycle.skipped === 'autonomy_paused') parts.push('автономность на паузе');
      else if (cycle.skipped === 'autonomy_owned_by_another_process') parts.push('циклом управляет другой процесс');
      if (cycle.consolidated) parts.push('сеть консолидирована');
      if (training.status) parts.push(`обучение: ${training.status}`);
      if (!parts.length) parts.push('изменений не требуется');
      notify(`Цикл саморазвития №${cycle.tick ?? '?'}: ${parts.join(' · ')}.`);
      await loadGrowth();
    } catch (err) {
      notify(err.message, true);
    } finally {
      btn.disabled = false;
    }
  });

  $('autonomy-train-btn')?.addEventListener('click', async () => {
    const btn = $('autonomy-train-btn');
    btn.disabled = true;
    try {
      const result = await api('/growth/autonomy/train', {method: 'POST'});
      const training = result.training || {};
      if (training.status === 'skipped') {
        const readiness = result.readiness || {};
        const blockerLabels = {
          autonomy_paused: 'автономность на паузе',
          auto_train_disabled: 'автообучение выключено',
          not_enough_verified_experience: 'мало проверенного опыта',
          no_new_verified_experience: 'нет нового проверенного опыта',
          cooldown: 'пауза между запусками',
          training_already_running: 'обучение уже идёт',
        };
        const blockers = (readiness.blockers || []).map(item => blockerLabels[item] || item);
        notify(`Обучение не запущено: ${blockers.join(', ') || training.reason || 'нет условий'}.`, true);
      } else {
        notify(`Обучение: ${training.status || 'запущено'} · promotion: ${training.promotion_status || '—'} · адаптер: ${training.adapter_path || '—'}.`);
      }
      await loadGrowth();
    } catch (err) {
      notify(err.message, true);
    } finally {
      btn.disabled = false;
    }
  });

  $('autonomy-study-btn')?.addEventListener('click', async () => {
    const btn = $('autonomy-study-btn');
    btn.disabled = true;
    try {
      const result = await api('/growth/autonomy/self-study?max_records=8', {method: 'POST'});
      const created = result.created ?? 0;
      const skipped = result.skipped ?? 0;
      notify(`Самообучение: создано ${created} проверенных фактов, пропущено ${skipped}.`);
      await loadGrowth();
    } catch (err) {
      notify(err.message, true);
    } finally {
      btn.disabled = false;
    }
  });

  $('autonomy-pause-btn')?.addEventListener('click', async () => {
    const button = $('autonomy-pause-btn');
    const wasPaused = button.dataset.paused === '1';
    button.disabled = true;
    try {
      await api(`/growth/autonomy/${wasPaused ? 'resume' : 'pause'}`, {method: 'POST'});
      notify(wasPaused
        ? 'Автономность возобновлена: консолидация и обучение снова разрешены.'
        : 'Автономность на паузе: новые циклы и автообучение не запускаются.');
      await loadGrowth();
    } catch (err) {
      notify(err.message, true);
    } finally {
      button.disabled = false;
    }
  });

  // Self-Evolution & Trajectory Export Handlers
  async function loadTrajectories() {
    await loadGrowth();
    try {
      const data = await api('/platform/trajectories?limit=50');
      const trajs = data.trajectories || [];
      const successful = trajs.filter(t => t.success);
      $('evo-count').textContent = trajs.length;
      $('evo-total-trajs').textContent = trajs.length;
      $('evo-sft-ready').textContent = successful.length;

      const list = clear($('trajectories-list'));
      if (!trajs.length) {
        list.append(el('p', 'Траекторий пока нет. Запустите задачи для накопления опыта.', 'muted'));
        return;
      }
      for (const t of trajs.slice(0, 10)) {
        const item = el('div', undefined, 'memory-item');
        const header = el('div', undefined, 'memory-header');
        header.append(
          el('strong', t.objective || t.trajectory_id),
          el('span', t.success ? 'Успешно' : 'Ошибка', `severity-pill ${t.success ? 'LOW' : 'CRITICAL'}`)
        );
        item.append(header, el('p', `Модель: ${t.model} · Шагов: ${t.total_steps} · Время: ${t.duration_ms}мс`));
        list.append(item);
      }
    } catch (err) {
      console.error('Failed to load trajectories:', err);
    }
  }

  function downloadJsonlBlob(dataList, filename) {
    const content = dataList.map(item => JSON.stringify(item)).join('\n');
    const blob = new Blob([content], {type: 'application/x-jsonlines;charset=utf-8'});
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
  }

  $('export-sft-btn')?.addEventListener('click', async () => {
    try {
      const res = await api('/platform/trajectories/export/sft?format=chatml');
      if (!res.samples || !res.samples.length) {
        notify('Нет успешных траекторий для экспорта SFT.', true);
        return;
      }
      downloadJsonlBlob(res.samples, 'synapse_frontier_sft.jsonl');
      notify(`Экспортировано ${res.count} обучающих примеров SFT`);
    } catch (err) {
      notify(err.message, true);
    }
  });

  $('export-dpo-btn')?.addEventListener('click', async () => {
    try {
      const res = await api('/platform/trajectories/export/dpo');
      if (!res.pairs || !res.pairs.length) {
        notify('Нет траекторий для формирования DPO пар.', true);
        return;
      }
      downloadJsonlBlob(res.pairs, 'synapse_frontier_dpo.jsonl');
      notify(`Экспортировано ${res.count} контрастивных DPO пар`);
    } catch (err) {
      notify(err.message, true);
    }
  });

  $('analyze-patterns-btn')?.addEventListener('click', async () => {
    try {
      const data = await api('/platform/learning/patterns');
      $('evolution-insights-card').hidden = false;
      $('evo-insights-title').textContent = 'Результаты анализа паттернов:';
      $('evo-insights-body').textContent = JSON.stringify(data, null, 2);
      notify('Паттерны успешно проанализированы.');
    } catch (err) {
      notify(err.message, true);
    }
  });

  $('optimize-agent-btn')?.addEventListener('click', async () => {
    const agent = $('evo-agent-select').value;
    try {
      const res = await api('/platform/learning/optimize-prompts', {
        method: 'POST',
        body: JSON.stringify({agent_name: agent}),
      });
      $('evolution-insights-card').hidden = false;
      $('evo-insights-title').textContent = `Оптимизация инструкций агента: ${agent}`;
      $('evo-insights-body').textContent = res.suggestion;
      notify(`Инструкции агента '${agent}' оптимизированы.`);
    } catch (err) {
      notify(err.message, true);
    }
  });

  // Computer Use / Browser Controller Handlers
  $('browser-action-select')?.addEventListener('change', (e) => {
    const act = e.target.value;
    const isElem = act === 'click' || act === 'fill';
    $('browser-selector-input').style.display = isElem ? '' : 'none';
    $('browser-value-input').style.display = act === 'fill' ? '' : 'none';
  });

  $('execute-browser-btn')?.addEventListener('click', async () => {
    const btn = $('execute-browser-btn');
    btn.disabled = true; btn.textContent = 'Выполнение...';
    const action = $('browser-action-select').value;
    const url = $('browser-url-input').value.trim() || undefined;
    const selector = $('browser-selector-input').value.trim() || undefined;
    const value = $('browser-value-input').value.trim() || undefined;

    try {
      const res = await api('/platform/browser/execute', {
        method: 'POST',
        body: JSON.stringify({action, url, selector, value}),
      });
      $('browser-viewport').hidden = false;
      $('browser-status-line').textContent = `Статус: ${res.status} (${res.action})`;
      $('browser-url-display').textContent = res.url || '';

      if (res.screenshot) {
        $('browser-screenshot-img').src = res.screenshot;
        $('browser-screenshot-img').style.display = 'block';
        $('browser-content-display').style.display = 'none';
      } else if (res.content) {
        $('browser-content-display').textContent = res.content;
        $('browser-content-display').style.display = 'block';
        $('browser-screenshot-img').style.display = 'none';
      } else {
        $('browser-content-display').textContent = JSON.stringify(res, null, 2);
        $('browser-content-display').style.display = 'block';
        $('browser-screenshot-img').style.display = 'none';
      }
      notify(`Действие '${action}' завершено со статусом: ${res.status}`);
    } catch (err) {
      notify(err.message, true);
    } finally {
      btn.disabled = false; btn.textContent = 'Выполнить действие браузера';
    }
  });

  // OmniRouter Interactive Explorer
  async function loadRouterCatalog() {
    const list = $('router-catalog-list');
    if (!list) return;
    clear(list).append(el('p', 'Загрузка каталога моделей…', 'muted'));
    try {
      const data = await api('/router/catalog');
      clear(list);
      for (const m of (data.catalog || [])) {
        const item = el('div', '', 'memory-item');
        const header = el('div', '', 'memory-header');
        header.style.display = 'flex'; header.style.justifyContent = 'space-between'; header.style.alignItems = 'center';

        const titleSpan = el('strong', m.display_name || m.id);
        const metaSpan = el('span', `${m.provider.toUpperCase()} · ${m.tier.toUpperCase()} · ${m.cost_tier}`, 'domain-badge');
        header.append(titleSpan, metaSpan);

        const desc = el('p', `Контекст: ${(m.context_window / 1000).toFixed(0)}k токенов · Вывод: ${(m.max_output / 1000).toFixed(0)}k · Сильные стороны: ${(m.strengths || []).join(', ')}`, 'memory-body');
        desc.style.fontSize = '11px'; desc.style.margin = '4px 0';

        item.append(header, desc);
        list.append(item);
      }
    } catch (e) {
      handleError(e);
      clear(list).append(el('p', e.message, 'error'));
    }
  }

  $('refresh-router-catalog')?.addEventListener('click', () => loadRouterCatalog());

  $('router-test-btn')?.addEventListener('click', async () => {
    const task = $('router-test-task')?.value.trim();
    if (!task) { notify('Введите описание задачи для анализа маршрута.', true); return; }
    const btn = $('router-test-btn'); btn.disabled = true;
    try {
      const requirements = {};
      if ($('router-test-local')?.checked) requirements.local_only = true;
      if ($('router-test-fast')?.checked) requirements.latency = 'fast';

      const res = await api('/router/route', {
        method: 'POST',
        body: JSON.stringify({task, requirements}),
      });
      const d = res.decision;
      $('router-test-result').hidden = false;
      $('rt-model').textContent = d.model;
      $('rt-domain').textContent = d.detected_domain;
      $('rt-cost').textContent = d.cost_tier;
      $('rt-conf').textContent = `${Math.round(d.confidence * 100)}%`;
      $('rt-reason').textContent = d.reason;
      $('rt-fallback').textContent = (d.fallback_chain || []).map(f => `${f.provider}/${f.model}`).join(' → ') || 'нет';
      $('rt-output-box').hidden = true;
      notify(`Маршрут определен: ${d.model} (${d.detected_domain})`);
    } catch (err) {
      notify(err.message, true);
    } finally {
      btn.disabled = false;
    }
  });

  $('router-exec-btn')?.addEventListener('click', async () => {
    const task = $('router-test-task')?.value.trim();
    if (!task) { notify('Введите описание задачи для выполнения через роутер.', true); return; }
    const btn = $('router-exec-btn'); btn.disabled = true; btn.textContent = 'Запуск...';
    try {
      const requirements = {};
      if ($('router-test-local')?.checked) requirements.local_only = true;
      if ($('router-test-fast')?.checked) requirements.latency = 'fast';

      const res = await api('/router/execute', {
        method: 'POST',
        body: JSON.stringify({task, requirements}),
      });
      $('router-test-result').hidden = false;
      const d = res.route_decision || {};
      $('rt-model').textContent = res.model_used || d.model || 'auto';
      $('rt-domain').textContent = d.detected_domain || 'general';
      $('rt-cost').textContent = d.cost_tier || '$$';
      $('rt-conf').textContent = `${Math.round((d.confidence ?? 0.9) * 100)}%`;
      $('rt-reason').textContent = d.reason || 'Автоматическое выполнение через OmniRouter';
      $('rt-fallback').textContent = (d.fallback_chain || []).map(f => `${f.provider}/${f.model}`).join(' → ') || 'нет';

      $('rt-output-box').hidden = false;
      $('rt-output').textContent = res.content ?? '[Пустой ответ]';
      $('rt-meta').textContent = `Провайдер: ${res.provider_used} · Модель: ${res.model_used} · Время: ${res.duration_seconds}с (Всего: ${res.total_duration_seconds}с)`;
      notify(`Выполнение через OmniRouter завершено (${res.model_used})`);
    } catch (err) {
      notify(err.message, true);
    } finally {
      btn.disabled = false; btn.textContent = 'Запуск';
    }
  });

  // Composable Skills Catalog Explorer
  async function loadSkillsCatalog() {
    const list = $('skills-catalog-list');
    if (!list) return;
    clear(list).append(el('p', 'Загрузка каталога навыков…', 'muted'));
    try {
      const data = await api('/platform/skills/catalog');
      clear(list);
      for (const skill of (data.skills || [])) {
        const item = el('div', '', 'memory-item');
        const header = el('div', '', 'memory-header');
        header.style.display = 'flex'; header.style.justifyContent = 'space-between'; header.style.alignItems = 'center';

        const titleSpan = el('strong', skill.name);
        const riskBadge = el('span', `Риск: ${skill.risk_level}`, 'model-badge');
        header.append(titleSpan, riskBadge);

        const desc = el('p', skill.description, 'memory-body');
        desc.style.fontSize = '11px'; desc.style.margin = '4px 0';

        const foot = el('div');
        foot.style.display = 'flex'; foot.style.justifyContent = 'space-between'; foot.style.alignItems = 'center'; foot.style.marginTop = '4px';
        const caps = el('span', `Требует: ${(skill.required_capabilities || []).join(', ') || 'нет'}`, 'tab-count');
        caps.style.fontSize = '10px';

        const runBtn = el('button', 'Запустить', 'secondary small-button');
        runBtn.type = 'button';
        runBtn.addEventListener('click', async () => {
          runBtn.disabled = true; runBtn.textContent = 'Выполнение...';
          try {
            const params = JSON.parse($('skill-exec-params')?.value || '{}');
            if (!params || Array.isArray(params) || typeof params !== 'object') {
              throw new Error('Параметры навыка должны быть JSON-объектом.');
            }
            const res = await api(`/platform/skills/${encodeURIComponent(skill.id)}/execute`, {
              method: 'POST', body: JSON.stringify(params),
            });
            $('skill-exec-card').hidden = false;
            $('skill-exec-title').textContent = `Результат навыка: ${skill.name}`;
            $('skill-exec-result').textContent = JSON.stringify(res.result || res, null, 2);
            notify(`Навык '${skill.name}' успешно выполнен.`);
          } catch (e) {
            notify(e.message, true);
          } finally {
            runBtn.disabled = false; runBtn.textContent = 'Запустить';
          }
        });

        foot.append(caps, runBtn);
        item.append(header, desc, foot);
        list.append(item);
      }
    } catch (e) {
      clear(list).append(el('p', e.message, 'error'));
    }
  }

  $('refresh-skills-btn')?.addEventListener('click', () => loadSkillsCatalog());

  async function loadProfile() {
    try {
      const data = await api('/platform/profile');
      const p = data.profile || {};
      const prefs = p.preferences || {};
      $('pf-display-name').value = p.display_name || '';
      $('pf-language').value = prefs.language || '';
      $('pf-style').value = prefs.communication_style || '';
      $('pf-instructions').value = prefs.instructions || '';
      $('pf-interests').value = (prefs.interests || []).join(', ');
      const projectsInput = $('pf-projects');
      if (projectsInput) projectsInput.value = (p.projects || []).join(', ');
      $('pf-models').value = (prefs.models || []).join(', ');
      $('pf-autonomy').value = prefs.autonomy || 'supervised';
      const root = clear($('pf-allowed-tools'));
      root.append(el('dt', 'Разрешённые возможности'));
      root.append(el('dd', (p.allowed_tools || []).join(', ') || 'не настроены'));
    } catch (error) { notify(error.message, true); }
  }

  async function saveProfile() {
    const payload = {
      display_name: $('pf-display-name').value.trim(),
      preferences: {
        language: $('pf-language').value.trim(),
        communication_style: $('pf-style').value.trim(),
        instructions: $('pf-instructions').value.trim(),
        interests: $('pf-interests').value.split(',').map(s => s.trim()).filter(Boolean),
        models: $('pf-models').value.split(',').map(s => s.trim()).filter(Boolean),
        autonomy: $('pf-autonomy').value,
      },
      projects: $('pf-projects').value.split(',').map(s => s.trim()).filter(Boolean),
    };
    try {
      await api('/platform/profile', {method: 'PUT', body: JSON.stringify(payload)});
      notify('Профиль сохранён.');
      await loadProfile();
    } catch (error) { notify(error.message, true); }
  }

  async function loadGoals() {
    const root = clear($('goals-list'));
    try {
      const data = await api('/platform/goals');
      const goals = data.goals || [];
      if (!goals.length) { root.append(el('p', 'Целей пока нет.', 'muted')); return; }
      for (const goal of goals) {
        const card = el('article', undefined, 'approval-card');
        card.append(el('span', goal.status, `status-pill ${goal.status}`));
        card.append(el('h3', goal.description));
        card.append(el('p', goal.desired_outcome || 'Без описанного результата', 'muted'));
        const bar = el('div', undefined, 'task-progress');
        bar.append(el('span', `Прогресс ${Math.round((goal.progress || 0) * 100)}%`));
        card.append(bar);
        const actions = el('div', undefined, 'approval-actions');
        const details = el('button', 'Подробнее', 'secondary'); details.type = 'button';
        details.addEventListener('click', () => showGoalDetail(goal.goal_id));
        const run = el('button', 'Выполнить шаг', 'approve-button'); run.type = 'button';
        run.addEventListener('click', async () => {
          run.disabled = true;
          try {
            const result = await api(`/platform/goals/${encodeURIComponent(goal.goal_id)}/run`, {method: 'POST'});
            notify(result.execution?.success ? 'Шаг выполнен.' : 'Шаг не выполнен.');
            await loadGoals(); await showGoalDetail(goal.goal_id);
          } catch (error) { notify(error.message, true); run.disabled = false; }
        });
        actions.append(details, run); card.append(actions); root.append(card);
      }
    } catch (error) { root.append(el('p', error.message, 'error')); }
  }

  async function showGoalDetail(goalId) {
    const box = $('goal-detail'); box.hidden = false; box.textContent = 'Загрузка...';
    try {
      const data = await api(`/platform/goals/${encodeURIComponent(goalId)}`);
      box.textContent = json(data);
    } catch (error) { box.textContent = error.message; }
  }

  async function loadPersonalMemory(query) {
    const root = clear($('pm-list'));
    try {
      const data = query
        ? await api(`/platform/personal-memory/search?query=${encodeURIComponent(query)}`)
        : await api('/platform/personal-memory');
      const memories = data.memories || [];
      if (!memories.length) { root.append(el('p', 'Личная память пуста.', 'muted')); return; }
      for (const m of memories) {
        const card = el('article', undefined, 'approval-card');
        card.append(el('span', `${m.memory_type} · ${m.provenance} · v${m.revision}`, 'risk-label'));
        card.append(el('p', m.content));
        const actions = el('div', undefined, 'approval-actions');
        const del = el('button', 'Забыть', 'text-danger'); del.type = 'button';
        del.addEventListener('click', async () => {
          try { await api(`/platform/personal-memory/${encodeURIComponent(m.memory_id)}`, {method: 'DELETE'}); notify('Запись удалена.'); await loadPersonalMemory(query); }
          catch (error) { notify(error.message, true); }
        });
        actions.append(del); card.append(actions); root.append(card);
      }
    } catch (error) { root.append(el('p', error.message, 'error')); }
  }

  async function inspectComputer() {
    const box = $('computer-inspect-result'); box.hidden = false; box.textContent = 'Проверка...';
    try {
      const data = await api('/platform/computer/inspect', {method: 'POST', body: '{}'});
      box.textContent = json({result: data.result, evidence: data.evidence, receipt: data.invocation_receipt});
    } catch (error) { box.textContent = error.message; }
  }

  function renderProjectAnalysis(data) {
    const summary = data.summary || {};
    const sBox = clear($('project-analysis-summary'));
    sBox.append(el('p', `${summary.root || ''} · снимок ${(summary.digest || '').slice(0, 12)} · доверие ${summary.analysis_confidence ?? '?'} · цель ${data.goal?.goal_id || '-'}`));
    sBox.append(el('pre', summary.text || '', 'result-viewer'));
    const oBox = clear($('project-analysis-observations'));
    (summary.observations || []).forEach(item => {
      oBox.append(el('p', `[${item.observation_type}] ${item.statement} — ${item.source_path}:${item.line_range || '-'} (${(item.content_digest || 'no-digest').slice(0, 12)})`));
    });
    const semantic = data.semantic || {};
    const semBox = clear($('project-analysis-semantic'));
    semBox.append(el('p', `Семантический анализ: ${semantic.status || 'not_requested'}${semantic.model ? ' · ' + semantic.model : ''}`));
    if (semantic.status === 'semantic') {
      Object.entries(semantic.review || {}).forEach(([key, value]) => {
        semBox.append(el('p', `${key}: ${Array.isArray(value) ? value.length : 0} утверждений`));
      });
      semBox.append(el('p', `Источники: ${(semantic.source_paths || []).join(', ') || 'не указаны'}`));
    } else {
      semBox.append(el('p', semantic.note || 'Семантический анализ не выполнялся.'));
    }
    $('project-analysis-details').hidden = false;
  }

  async function loadProjectHistory() {
    const root = clear($('project-analysis-history'));
    try {
      const data = await api('/platform/project/analyses');
      (data.analyses || []).forEach(item => {
        root.append(el('p', `${item.analysis_id} · ${item.status} · ${(item.snapshot_digest || '').slice(0, 12)} · ${item.created_at}`));
      });
      if (!(data.analyses || []).length) root.append(el('p', 'Анализов пока нет.'));
    } catch (error) { root.append(el('p', error.message, 'error')); }
  }

  async function analyzeProjectFolder() {
    const box = $('project-analyze-result'); box.hidden = false; box.textContent = 'Читаю разрешённую папку...';
    try {
      const path = $('project-path-input')?.value.trim();
      const payload = path ? {target_dir: path} : {};
      const data = await api('/platform/project/analyze', {method: 'POST', body: JSON.stringify(payload)});
      box.textContent = json({status: data.status, snapshot: data.snapshot_digest, changed_files: data.changed_files, receipt: data.invocation_receipt});
      renderProjectAnalysis(data);
      await loadGoals();
      await loadProjectHistory();
    } catch (error) { box.textContent = error.message; }
  }

  function showCodingResult(data) {
    const box = $('coding-result'); box.hidden = false;
    const evidence = data.test_evidence || data.evidence || {};
    const mode = evidence.execution_mode;
    if (mode) {
      const label = mode === 'isolated' ? 'Тесты пройдены в изолированном runner'
        : mode === 'trusted_local' ? 'Тесты пройдены в trusted-local режиме (не sandbox)'
        : 'Тесты не выполнялись';
      box.textContent = `${label}\n\n${json(data)}`;
    } else {
      box.textContent = json(data);
    }
  }

  function codingError(error) {
    const box = $('coding-result'); box.hidden = false;
    const detail = error?.detail;
    if (detail && detail.requires_approval) {
      box.textContent = `Требуется одобрение ${detail.approval_id}. Подтвердите его во вкладке Approvals и повторите действие.`;
    } else {
      box.textContent = detail?.error || error.message || String(error);
    }
  }

  $('coding-plan-btn')?.addEventListener('click', async () => {
    const analysisId = $('coding-analysis-input')?.value.trim();
    if (!analysisId) { notify('Укажите ID анализа.', true); return; }
    try {
      const data = await api('/platform/coding/plan-fix', {method: 'POST', body: JSON.stringify({analysis_id: analysisId})});
      showCodingResult({status: data.status, task_id: data.task_id, goal_id: data.goal_id, issues: data.issues});
      if (data.task_id) $('coding-task-input').value = data.task_id;
    } catch (error) { codingError(error); }
  });

  $('coding-propose-btn')?.addEventListener('click', async () => {
    const taskId = $('coding-task-input')?.value.trim();
    if (!taskId) { notify('Укажите ID coding задачи.', true); return; }
    try {
      const data = await api('/platform/coding/propose-patch', {method: 'POST', body: JSON.stringify({task_id: taskId})});
      const diffBox = $('coding-diff'); diffBox.hidden = false;
      diffBox.textContent = (data.proposal?.changes || []).map(c => c.unified_diff).join('\n');
      showCodingResult({proposal: data.proposal?.fingerprint, status: data.status});
    } catch (error) { codingError(error); }
  });

  $('coding-disposable-btn')?.addEventListener('click', async () => {
    const taskId = $('coding-task-input')?.value.trim();
    if (!taskId) { notify('Укажите ID coding задачи.', true); return; }
    try {
      const data = await api('/platform/coding/prepare-disposable', {method: 'POST', body: JSON.stringify({task_id: taskId})});
      showCodingResult({status: data.status, workspace_id: data.workspace_id, included_user_paths: data.included_user_paths, git_state: data.git_state});
    } catch (error) { codingError(error); }
  });

  $('coding-transfer-btn')?.addEventListener('click', async () => {
    const taskId = $('coding-task-input')?.value.trim();
    if (!taskId) { notify('Укажите ID coding задачи.', true); return; }
    try {
      const data = await api('/platform/coding/prepare-transfer', {method: 'POST', body: JSON.stringify({task_id: taskId})});
      showCodingResult({status: data.status, transfer_id: data.transfer_id, verification: data.verification});
    } catch (error) { codingError(error); }
  });

  $('coding-resume-btn')?.addEventListener('click', async () => {
    const taskId = $('coding-task-input')?.value.trim();
    const approvalId = $('coding-approval-input')?.value.trim();
    if (!taskId || !approvalId) { notify('Укажите задачу и approval_id.', true); return; }
    try {
      const data = await api('/platform/coding/resume', {method: 'POST', body: JSON.stringify({task_id: taskId, approval_id: approvalId})});
      showCodingResult(data);
      await loadGoals();
    } catch (error) { codingError(error); }
  });

  $('coding-tests-btn')?.addEventListener('click', async () => {
    const taskId = $('coding-task-input')?.value.trim();
    if (!taskId) { notify('Укажите ID coding задачи.', true); return; }
    try {
      const data = await api('/platform/coding/run-tests', {method: 'POST', body: JSON.stringify({task_id: taskId, trusted_local: true})});
      showCodingResult({status: data.status, evidence: data.test_evidence});
    } catch (error) { codingError(error); }
  });

  $('coding-verify-btn')?.addEventListener('click', async () => {
    const taskId = $('coding-task-input')?.value.trim();
    if (!taskId) { notify('Укажите ID coding задачи.', true); return; }
    try {
      const data = await api('/platform/coding/verify-fix', {method: 'POST', body: JSON.stringify({task_id: taskId})});
      showCodingResult({status: data.status, stages: data.stages, goal_updated: data.goal_updated});
      await loadGoals();
    } catch (error) { codingError(error); }
  });

  $('model-release-status-btn')?.addEventListener('click', async () => {
    const box = $('model-release-status'); box.hidden = false; box.textContent = 'Загрузка...';
    try {
      const data = await api('/platform/models/release-qualification');
      box.textContent = json(data);
    } catch (error) { box.textContent = error.message; }
  });

  function showPersonalLearning(data) {
    const box = $('pl-result'); box.hidden = false; box.textContent = json(data);
  }

  function personalLearningError(error) {
    const detail = error?.detail;
    if (detail && detail.requires_approval) {
      showPersonalLearning(`Требуется одобрение ${detail.approval_id}. Подтвердите его во вкладке Approvals, затем повторите действие.`);
    } else {
      showPersonalLearning(detail?.error || error.message || String(error));
    }
  }

  $('pl-memory-btn')?.addEventListener('click', async () => {
    const text = $('pl-memory-text')?.value.trim();
    if (!text) { notify('Введите знание.', true); return; }
    try {
      const data = await api('/platform/personal-memory', {method: 'POST', body: JSON.stringify({
        memory_type: 'semantic', content: text, provenance: 'user_explicit',
        confidence: 1.0, verification_status: 'user_confirmed',
      })});
      showPersonalLearning({status: 'saved', memory: data.memory});
    } catch (error) { personalLearningError(error); }
  });

  $('pl-context-btn')?.addEventListener('click', async () => {
    try {
      const data = await api('/platform/personal-learning/context', {method: 'POST', body: JSON.stringify({
        query: $('pl-context-query')?.value.trim() || '',
      })});
      showPersonalLearning({blocks: data.assembly?.blocks, used_tokens: data.assembly?.used_tokens, budget: data.assembly?.token_budget});
    } catch (error) { personalLearningError(error); }
  });

  $('pl-train-btn')?.addEventListener('click', async () => {
    const baseModel = $('pl-base-model')?.value.trim();
    if (!baseModel) { notify('Укажите путь к базовой модели.', true); return; }
    const examples = [
      {example_id: 'e1', objective: 'Повтори: Synapse', response: 'Synapse', source: 'user', consent: 'explicit_owner_consent', verified: true},
      {example_id: 'e2', objective: 'Напиши OK', response: 'OK', source: 'user', consent: 'explicit_owner_consent', verified: true},
      {example_id: 'e3', objective: 'Столица России?', response: 'Москва', source: 'user', consent: 'explicit_owner_consent', verified: true, split: 'holdout'},
    ];
    try {
      await api('/platform/personal-learning/dataset', {method: 'POST', body: JSON.stringify({dataset_id: 'my-dataset', examples})});
      const data = await api('/platform/personal-learning/train', {method: 'POST', body: JSON.stringify({dataset_id: 'my-dataset', base_model: baseModel, steps: 1})});
      showPersonalLearning(data);
    } catch (error) { personalLearningError(error); }
  });

  $('pl-datasets-btn')?.addEventListener('click', async () => {
    try { showPersonalLearning(await api('/platform/personal-learning/datasets')); }
    catch (error) { personalLearningError(error); }
  });

  $('pl-adapters-btn')?.addEventListener('click', async () => {
    try { showPersonalLearning(await api('/platform/personal-learning/adapters')); }
    catch (error) { personalLearningError(error); }
  });

  function showLearning(data) {
    const box = $('lg-result'); box.hidden = false; box.textContent = json(data);
  }

  function learningError(error) {
    const detail = error?.detail;
    if (detail && detail.requires_approval) {
      showLearning(`Требуется одобрение ${detail.approval_id}. Подтвердите его во вкладке Approvals, затем повторите обучение.`);
    } else {
      showLearning(detail?.error || error.message || String(error));
    }
  }

  // 'chat-learn-btn' was removed from the dashboard welcome; learning goals are
  // created below through 'lg-create-btn' / 'lg-*' in the Obучение tab. The
  // chat-learn-btn listener was dead code (optional chaining on a missing id).

  $('lg-create-btn')?.addEventListener('click', async () => {
    const request = $('lg-request')?.value.trim();
    if (!request) { notify('Опишите цель обучения.', true); return; }
    try {
      const data = await api('/platform/learning/goal', {method: 'POST', body: JSON.stringify({request})});
      showLearning(data);
      if (data.goal_id) $('lg-goal-id').value = data.goal_id;
    } catch (error) { learningError(error); }
  });

  $('lg-plan-btn')?.addEventListener('click', async () => {
    const goal_id = $('lg-goal-id')?.value.trim();
    if (!goal_id) { notify('Укажите ID цели.', true); return; }
    try { showLearning(await api('/platform/learning/plan', {method: 'POST', body: JSON.stringify({goal_id})})); }
    catch (error) { learningError(error); }
  });

  $('lg-sources-btn')?.addEventListener('click', async () => {
    const goal_id = $('lg-goal-id')?.value.trim();
    if (!goal_id) { notify('Укажите ID цели.', true); return; }
    try { showLearning(await api('/platform/learning/sources', {method: 'POST', body: JSON.stringify({goal_id})})); }
    catch (error) { learningError(error); }
  });

  $('lg-pdf-btn')?.addEventListener('click', async () => {
    const goal_id = $('lg-goal-id')?.value.trim();
    if (!goal_id) { notify('Укажите ID цели.', true); return; }
    try { showLearning(await api('/platform/learning/curriculum', {method: 'POST', body: JSON.stringify({goal_id})})); }
    catch (error) { learningError(error); }
  });

  $('lg-corpus-btn')?.addEventListener('click', async () => {
    const goal_id = $('lg-goal-id')?.value.trim();
    if (!goal_id) { notify('Укажите ID цели.', true); return; }
    try { showLearning(await api('/platform/learning/corpus', {method: 'POST', body: JSON.stringify({goal_id})})); }
    catch (error) { learningError(error); }
  });

  $('lg-train-btn')?.addEventListener('click', async () => {
    const goal_id = $('lg-goal-id')?.value.trim();
    const base_model = $('lg-base-model')?.value.trim();
    if (!goal_id || !base_model) { notify('Нужны ID цели и модель.', true); return; }
    try { showLearning(await api('/platform/learning/train', {method: 'POST', body: JSON.stringify({goal_id, base_model})})); }
    catch (error) { learningError(error); }
  });

  $('lg-upgrade-btn')?.addEventListener('click', async () => {
    try { showLearning(await api('/platform/learning/upgrade-proposal', {method: 'POST', body: '{}'})); }
    catch (error) { learningError(error); }
  });

  $('lg-error-report-btn')?.addEventListener('click', async () => {
    try { showLearning(await api('/platform/learning/error-detection-report')); }
    catch (error) { learningError(error); }
  });

  $('lg-p115-report-btn')?.addEventListener('click', async () => {
    try { showLearning(await api('/platform/learning/p115-report')); }
    catch (error) { learningError(error); }
  });

  $('lg-p116-report-btn')?.addEventListener('click', async () => {
    try { showLearning(await api('/platform/learning/p116-report')); }
    catch (error) { learningError(error); }
  });

  $('lg-p117-report-btn')?.addEventListener('click', async () => {
    try { showLearning(await api('/platform/learning/p117-report')); }
    catch (error) { learningError(error); }
  });

  $('lg-p118-report-btn')?.addEventListener('click', async () => {
    try { showLearning(await api('/platform/learning/p118-report')); }
    catch (error) { learningError(error); }
  });

  $('lg-p119-report-btn')?.addEventListener('click', async () => {
    try { showLearning(await api('/platform/learning/p119-report')); }
    catch (error) { learningError(error); }
  });

  $('lg-p120-report-btn')?.addEventListener('click', async () => {
    try { showLearning(await api('/platform/learning/p120-report')); }
    catch (error) { learningError(error); }
  });

  $('lg-status-btn')?.addEventListener('click', async () => {
    const goal_id = $('lg-goal-id')?.value.trim();
    if (!goal_id) { notify('Укажите ID цели.', true); return; }
    try { showLearning(await api('/platform/learning/status', {method: 'POST', body: JSON.stringify({goal_id})})); }
    catch (error) { learningError(error); }
  });

  document.querySelectorAll('[data-tab]').forEach(b => {
    if (b.dataset.tab === 'profile') b.addEventListener('click', () => loadProfile());
    if (b.dataset.tab === 'goals') b.addEventListener('click', () => loadGoals());
    if (b.dataset.tab === 'memory') b.addEventListener('click', () => loadPersonalMemory());
    if (b.dataset.tab === 'evolution') b.addEventListener('click', () => loadTrajectories());
    if (b.dataset.tab === 'router') b.addEventListener('click', () => loadRouterCatalog());
    if (b.dataset.tab === 'skills') b.addEventListener('click', () => loadSkillsCatalog());
    if (b.dataset.tab === 'computer') b.addEventListener('click', async () => {
      try {
        const st = await api('/platform/browser/status');
        $('browser-status-line').textContent = `Разрешено доменов: ${st.allowed_domains.length} · Выполнено: ${st.statistics.actions_executed}`;
      } catch (e) { /* ignore */ }
    });
  });

  $('pf-save')?.addEventListener('click', saveProfile);
  $('goal-create')?.addEventListener('click', async () => {
    const description = $('goal-description').value.trim();
    if (!description) { notify('Опишите цель.', true); return; }
    const criteria = $('goal-criteria').value.split(',').map(s => s.trim()).filter(Boolean);
    try {
      await api('/platform/goals', {method: 'POST', body: JSON.stringify({
        description,
        desired_outcome: $('goal-outcome').value.trim(),
        acceptance_criteria: criteria,
        milestones: [{id: 'inspect', action: 'computer/inspect', depends_on: []}],
      })});
      $('goal-description').value = ''; notify('Цель сохранена.'); await loadGoals();
    } catch (error) { notify(error.message, true); }
  });
  $('pm-save')?.addEventListener('click', async () => {
    const content = $('pm-content').value.trim();
    if (!content) { notify('Введите текст.', true); return; }
    try {
      await api('/platform/personal-memory', {method: 'POST', body: JSON.stringify({
        content, memory_type: $('pm-type').value, provenance: 'user_explicit',
      })});
      $('pm-content').value = ''; notify('Запомнил.'); await loadPersonalMemory();
    } catch (error) { notify(error.message, true); }
  });
  $('pm-search-btn')?.addEventListener('click', () => loadPersonalMemory($('pm-search').value.trim()));
  $('pm-export')?.addEventListener('click', async () => {
    try {
      const data = await api('/platform/personal-memory/export');
      const blob = new Blob([JSON.stringify(data.export || data, null, 2)], {type: 'application/json'});
      const url = URL.createObjectURL(blob); const link = document.createElement('a');
      link.href = url; link.download = 'synapse-memory.json'; link.click(); URL.revokeObjectURL(url);
    } catch (error) { notify(error.message, true); }
  });
  $('computer-inspect-btn')?.addEventListener('click', inspectComputer);
  $('project-analyze-btn')?.addEventListener('click', analyzeProjectFolder);
  $('project-history-btn')?.addEventListener('click', loadProjectHistory);

  const PROVIDER_LABELS = {
    local_transformers: 'Локальные веса',
    opencode: 'OpenCode',
    anthropic: 'Anthropic',
    openai: 'OpenAI',
    ollama: 'Ollama',
  };
  const UNAVAILABLE_LABELS = {
    provider_not_configured: 'провайдер не настроен',
    provider_unreachable: 'провайдер недоступен',
    provider_unavailable: 'провайдер недоступен',
    model_not_installed: 'модель не установлена',
    model_not_downloaded: 'модель не скачана',
    quota_exhausted: 'лимит исчерпан',
  };

  function updateComposerModel() {
    const node = $('composer-model');
    const select = $('model-select');
    if (!node || !select) return;
    const chosen = select.options[select.selectedIndex];
    const modelText = chosen ? chosen.textContent : 'автовыбор';
    const agent = $('external-agent-select');
    const external = agent && agent.value !== 'auto' ? agent.value.slice('agent:'.length) : null;
    node.textContent = external ? `Агент: ${external}` : `Модель: ${modelText}`;
    node.title = node.textContent;
  }

  async function loadModelOptions() {
    const select = $('model-select');
    if (!select) return;
    // The selection survives a same-tab reload; the catalog remains the source
    // of truth for which models are actually enabled. A missing key is "no
    // choice yet"; a saved 'auto' is an explicit operator choice.
    const stored = sessionStorage.getItem('synapse-model');
    select.querySelectorAll('optgroup.dynamic-model-options').forEach(node => node.remove());
    try {
      const data = await api('/router/catalog?refresh=true');
      const models = data.catalog || [];
      if (!models.length) { updateComposerModel(); return; }
      const groups = new Map();
      for (const model of models) {
        if (!groups.has(model.provider)) groups.set(model.provider, []);
        groups.get(model.provider).push(model);
      }
      const order = ['local_transformers', 'opencode', 'anthropic', 'openai', 'ollama'];
      const keys = [...groups.keys()].sort((a, b) => {
        const left = order.includes(a) ? order.indexOf(a) : order.length;
        const right = order.includes(b) ? order.indexOf(b) : order.length;
        return left - right || a.localeCompare(b);
      });
      const fragment = document.createDocumentFragment();
      for (const key of keys) {
        const group = document.createElement('optgroup');
        group.className = 'dynamic-model-options';
        group.label = PROVIDER_LABELS[key] || key;
        const items = groups.get(key).slice().sort((a, b) =>
          Number(Boolean(b.available)) - Number(Boolean(a.available))
          || String(a.display_name || a.id).localeCompare(String(b.display_name || b.id)));
        for (const model of items) {
          const option = document.createElement('option');
          option.value = model.id;
          const reason = UNAVAILABLE_LABELS[model.unavailable_reason] || model.unavailable_reason || 'нет данных';
          option.textContent = model.available
            ? (model.display_name || model.id)
            : `${model.display_name || model.id} · недоступно: ${reason}`;
          option.disabled = !model.available;
          group.append(option);
        }
        fragment.append(group);
      }
      select.append(fragment);
      let next = [...select.options].some(option => option.value === stored && !option.disabled) ? stored : null;
      if (!next) {
        const localAvailable = models.filter(model => model.available && model.provider === 'local_transformers'
          && /qwen/i.test(String(model.id || model.display_name || '')));
        if (localAvailable.length === 1) next = localAvailable[0].id;
      }
      select.value = next || 'auto';
      // Do not turn "no choice yet" into a saved 'auto': opt-in auto is only
      // recorded by the change handler. That keeps the local Qwen fallback
      // reachable on the next load.
      if (next) sessionStorage.setItem('synapse-model', next);
    } catch (error) {
      // Keep the previous selection; the catalog panel shows the real error.
      handleError(error);
    }
    updateComposerModel();
  }

  async function loadWorkspaceInfo() {
    const label = $('workspace-label');
    if (!label) return;
    try {
      const info = await api('/workspace');
      label.textContent = info.root;
      label.title = info.root;
    } catch (error) {
      handleError(error);
      if (error.status !== 401 && !error.stale) notify(error.message, true);
    }
  }

  // One authorized initialization path: key save, first load and manual refresh
  // all re-read workspace, catalog, agent availability, sessions and polling.
  async function reinitialize() {
    if (state.initPromise) await state.initPromise.catch(() => {});
    state.initPromise = (async () => {
      await Promise.allSettled([
        loadWorkspaceInfo(), loadAgentAvailability(), loadModelOptions(), loadRouterCatalog(),
      ]);
      await loadSessions();
      await loadSession();
      if (!state.authRequired) {
        clearAuthRequired();
        updateComposerModel();
        startPolling();
      }
    })();
    try { await state.initPromise; }
    finally { state.initPromise = null; }
  }

  reinitialize();
})();
