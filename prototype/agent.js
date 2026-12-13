'use strict';

function sessionFor(sessions, name, timestamp) {
  const requested = name.trim();
  if (!requested) throw new Error('请指定任务会话名称');
  const existing = sessions.find(session => session.name === requested);
  if (existing) return existing;
  const session = { name: requested, updated: timestamp, turns: [] };
  sessions.push(session);
  return session;
}

function sortedSessions(sessions) {
  return [...sessions].sort((left, right) => right.updated - left.updated);
}

function sessionState(session) {
  if (session.turns.some(turn => turn.state === 'processing')) return ['处理中', 'processing'];
  if (session.turns.at(-1)?.state === 'error') return ['失败', 'error'];
  return ['已完成', ''];
}

const positions = [
  ['screenwriter', '编剧', '定稿全剧故事和分集剧本，按审核意见修改。'],
  ['script_reviewer', '剧本审核', '审核故事和剧本，复核定向修改。'],
  ['art_director', '美术总监', '规划视觉风格，编写关键素材提示词。'],
  ['director', '导演', '按剧本拆分镜头，安排镜头衔接。'],
  ['storyboard_director', '分镜导演', '设计单镜首帧、表演和运镜。'],
  ['image_producer', '图片制作', '制作关键素材和首帧并检查候选图。'],
  ['video_producer', '视频制作', '制作带声视频并检查预览。'],
  ['sound_director', '配音音效', '配音音效尚未开放。'],
  ['quality_reviewer', '质量审核', '审核素材提示词与候选图片，成片质量审核尚未开放。'],
];

function positionStatus(agent) {
  if (agent.id === 'sound_director') return '尚未开放';
  const duty = agent.id === 'quality_reviewer' ? '图片审核' : '';
  return duty + (agent.active ? '已启动' : '已停止');
}

if (typeof module !== 'undefined') module.exports = { sessionFor, sortedSessions, sessionState, positions, positionStatus };
if (typeof document !== 'undefined') mountAgentWorkspace();

function mountAgentWorkspace() {
  const get = id => document.getElementById(id);
  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text) node.textContent = text;
    return node;
  };
  const btn = (label, action, className = '') => {
    const node = el('button', className, label);
    node.type = 'button';
    node.addEventListener('click', action);
    return node;
  };
  const glyph = symbol => {
    const node = el('span', 'agent-glyph', symbol);
    node.setAttribute('aria-hidden', 'true');
    return node;
  };
  const status = (label, tone) => el('span', 'row-status ' + tone, label);
  const empty = message => el('p', 'empty', message);
  const block = (className, ...children) => {
    const div = el('div', className);
    div.append(...children);
    return div;
  };
  const clock = new Intl.DateTimeFormat('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
  const now = Date.now();
  const turn = (prompt, answer, state, age) => ({ prompt, answer, state, time: now - age * 60_000 });
  const models = ['演示模型 A', '演示模型 B'];
  const agents = positions.map(([id, name, description]) => ({
    id, name, description, icon: name[0], model: models[0], active: id !== 'sound_director', sessions: [],
  }));
  agents[0].sessions = [
    { name: '第 2 集 · 清晨回放', updated: now - 60_000, turns: [
      turn('续写第 2 集开场。林夏天亮后回放午夜的来电录音，保留一处可以贯穿本集的声音线索。',
        '内景 · 林夏家 · 清晨\n\n光从百叶窗斜落在桌面。林夏反复拖动播放条，一段三短一长的提示音每次都从同一个位置响起。\n\n林夏按下暂停。提示音没有停，声音从身后的旧座机里传来。', 'complete', 3),
      turn('把旧座机的揭晓往后移一拍，先给林夏一个主动试探声音来源的动作。', '', 'processing', 1),
    ] },
    { name: '角色对白润色', updated: now - 54 * 60_000, turns: [
      turn('改写林夏与同事初遇的对白。', '已达到本次请求的处理时限。', 'error', 54),
    ] },
    { name: '第 1 集 · 失效号码', updated: now - 116 * 60_000, turns: [
      turn('为第 1 集设计开场钩子和结尾悬念。', '开场：屏幕上显示号码已停机，电话仍然接通。\n结尾：录音里出现林夏自己的声音，说出明天才会发生的事。', 'complete', 116),
    ] },
  ];
  agents.find(agent => agent.id === 'director').sessions = [
    { name: '电话亭场景', updated: now - 18 * 60_000, turns: [
      turn('为雨夜电话亭设计三个镜头。', '01 远景：雨中街道，电话亭是唯一暖色光源。\n02 特写：手指擦去玻璃上的雨水。\n03 中近景：林夏停下脚步，电话铃声使她回头。', 'complete', 18),
    ] },
  ];
  let selectedAgent = agents[0];
  const selectedSessions = new Map([[selectedAgent.id, selectedAgent.sessions[0]]]);
  const logPositions = new Map();
  let displayedSession;
  let sampleStarted = false;
  const dialog = get('agent-dialog');
  const form = get('agent-form');
  const log = get('conversation-log');

  function workspace(isAgent) {
    if (!isAgent) rememberLog();
    get('project-workspace').hidden = isAgent;
    get('agent-workspace').hidden = !isAgent;
    get('show-projects').setAttribute('aria-pressed', String(!isAgent));
    get('show-agents').setAttribute('aria-pressed', String(isAgent));
    if (isAgent) restoreLog();
    if (isAgent && !sampleStarted) {
      sampleStarted = true;
      const session = agents[0].sessions[0];
      finishLater(agents[0], session, session.turns[1], 45_000, '林夏把手机贴在木桌上，按住外放键。提示音停了一拍，又从抽屉深处传来。她拉开抽屉，露出那台一直没插线的旧座机。');
    }
  }

  function rememberLog() {
    if (displayedSession && !get('agent-workspace').hidden) {
      logPositions.set(displayedSession, log.scrollTop);
    }
  }

  function restoreLog() {
    if (displayedSession) log.scrollTop = logPositions.get(displayedSession) ?? log.scrollHeight;
  }

  function pressedButton(label, selected, action, className) {
    const button = btn(label, action, className);
    button.setAttribute('aria-pressed', String(selected));
    return button;
  }

  function renderAgents(jump = false) {
    const list = get('agent-list');
    const rows = agents.map(agent => {
      const row = pressedButton('', selectedAgent === agent, () => {
        selectedAgent = agent;
        renderAgents();
        list.querySelector('[aria-pressed="true"]')?.focus({ preventScroll: true });
      }, 'agent-row');
      row.append(glyph(agent.icon), block('', el('strong', '', agent.name), el('span', 'agent-subtle', agent.model), status(positionStatus(agent), agent.active ? 'started' : '')));
      return row;
    });
    list.replaceChildren(...rows);
    const agent = selectedAgent;
    const busy = agent.sessions.some(session => sessionState(session)[1] === 'processing');
    const toggle = btn((agent.active ? '停止' : '启动') + (agent.id === 'quality_reviewer' ? '图片审核' : ''), () => {
      agent.active = !agent.active;
      renderAgents();
    });
    toggle.disabled = agent.id === 'sound_director';
    const demo = btn('模拟上游请求', () => requestForm(agent));
    demo.disabled = !agent.active || busy;
    const context = block('agent-context',
      block('agent-heading-identity', glyph(agent.icon), block('', el('h2', '', agent.name), el('span', 'agent-subtle', agent.model))),
      block('agent-actions', demo, toggle, btn('配置模型', () => editModel(agent))),
      el('p', 'agent-duty', agent.description));
    get('agent-context').replaceChildren(context);

    const ordered = sortedSessions(agent.sessions);
    const session = selectedSessions.get(agent.id) || ordered[0];
    if (session) selectedSessions.set(agent.id, session);
    get('session-count').textContent = ordered.length + ' 个';
    const sessionList = get('session-list');
    const entries = ordered.map(item => {
      const row = pressedButton('', item === session, () => {
        selectedSessions.set(agent.id, item);
        renderAgents();
        sessionList.querySelector('[aria-pressed="true"]')?.focus({ preventScroll: true });
      }, 'agent-row session-row');
      row.append(el('strong', '', item.name), status(...sessionState(item)), el('span', 'agent-subtle', clock.format(item.updated)));
      return row;
    });
    sessionList.replaceChildren(...(entries.length ? entries : [empty('还没有会话')]));
    get('session-context').replaceChildren(block('session-context',
      block('', el('strong', '', session?.name || '会话记录'), el('span', 'agent-subtle readonly-label', '只读')),
      ...(session ? [btn('定位到最近 ↓', () => { log.scrollTop = log.scrollHeight; })] : [])));
    drawLog(session, !jump);
  }

  function drawLog(session, rememberPosition) {
    if (displayedSession && rememberPosition && !get('agent-workspace').hidden) {
      logPositions.set(displayedSession, log.scrollTop);
    }
    displayedSession = session;
    if (!session) {
      log.replaceChildren(empty('上游请求发出后，会话记录将在这里出现'));
      return;
    }
    const messages = session.turns.flatMap(item => {
      const request = block('chat-message request', block('chat-meta', el('span', '', clock.format(item.time)), el('strong', '', '上游请求')),
        el('div', 'chat-bubble', item.prompt));
      const reply = el('div', 'chat-bubble', item.answer);
      if (item.state === 'processing') reply.append(status('处理中', 'processing'));
      if (item.state === 'error') reply.prepend(status('失败', 'error'));
      const response = block('chat-message' + (item.state === 'error' ? ' message-error' : ''),
        block('chat-meta', el('strong', '', selectedAgent.name)), reply);
      return [request, response];
    });
    log.replaceChildren(...messages);
    log.scrollTop = logPositions.get(session) ?? log.scrollHeight;
  }

  function field(label, key, value = '', multiline = false, required = true) {
    const input = el(multiline ? 'textarea' : 'input');
    input.name = key;
    input.required = required;
    input.value = value;
    if (multiline) input.rows = 4;
    input.addEventListener('input', () => input.setCustomValidity(''));
    const wrapper = el('label', '', label);
    wrapper.append(input);
    return wrapper;
  }

  function openForm(title, submitLabel, controls, submit) {
    const close = btn('×', () => dialog.close());
    close.setAttribute('aria-label', '关闭');
    const heading = el('h2', '', title);
    heading.id = 'agent-dialog-title';
    dialog.setAttribute('aria-labelledby', heading.id);
    const confirm = el('button', 'primary', submitLabel);
    confirm.type = 'submit';
    form.replaceChildren(block('dialog-heading', heading, close), ...controls,
      block('agent-actions', btn('取消', () => dialog.close()), confirm));
    form.onsubmit = event => {
      event.preventDefault();
      const required = Array.from(form.elements).find(input => input.required && !input.value.trim());
      if (required) {
        required.setCustomValidity('请输入内容');
        required.reportValidity();
        return;
      }
      const submitData = new FormData(form);
      dialog.close();
      submit(submitData);
    };
    dialog.showModal();
  }

  function editModel(agent) {
    const label = el('label', '', '模型');
    const select = el('select');
    select.name = 'model';
    for (const name of models) select.append(el('option', '', name));
    select.value = agent.model;
    label.append(select);
    openForm(agent.name + ' · 配置模型', '保存', [label], data => {
      agent.model = data.get('model');
      renderAgents();
    });
  }

  function requestForm(agent) {
    openForm('模拟上游请求', '发出模拟请求', [
      el('p', 'confirm-copy', '指定 Agent：' + agent.name),
      field('任务会话名称', 'session', '', false),
      field('请求提示', 'prompt', '', true),
    ], data => {
      const prompt = data.get('prompt').trim();
      const time = Date.now();
      const session = sessionFor(agent.sessions, data.get('session'), time);
      const item = { prompt, answer: '', state: 'processing', time };
      session.turns.push(item);
      session.updated = time;
      selectedSessions.set(agent.id, session);
      logPositions.delete(session);
      renderAgents(true);
      finishLater(agent, session, item, 7500, '演示回复：已收到并处理这次请求。');
    });
  }

  function finishLater(agent, session, item, delay, answer) {
    setTimeout(() => {
      item.state = 'complete';
      item.answer = answer;
      session.updated = Date.now();
      if (selectedAgent !== agent) return;
      const isNearBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 30;
      const shouldJump = !get('agent-workspace').hidden &&
        displayedSession === session && isNearBottom;
      if (shouldJump) logPositions.delete(session);
      renderAgents(shouldJump);
    }, delay);
  }

  get('show-projects').addEventListener('click', () => workspace(false));
  get('show-agents').addEventListener('click', () => workspace(true));
  renderAgents(true);
}
