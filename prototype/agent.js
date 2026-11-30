'use strict';

function sessionFor(sessions, name, prompt, timestamp) {
  const requested = name.trim();
  if (requested) {
    const existing = sessions.find(session => session.name === requested);
    if (existing) return existing;
  }
  const base = requested || Array.from(prompt.trim().replace(/\s+/gu, ' ')).slice(0, 18).join('');
  let unique = base;
  for (let index = 2; sessions.some(session => session.name === unique); index++) unique = base + '（' + index + '）';
  const session = { name: unique, updated: timestamp, turns: [] };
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

function agentDeletionBlock(agent) {
  if (agent.sessions.some(session => sessionState(session)[1] === 'processing')) return '当前有请求正在处理，请等它结束后再删除。';
  if (agent.active) return '请先停止这个 Agent，再删除。';
  return '';
}

if (typeof module !== 'undefined') module.exports = { sessionFor, sortedSessions, sessionState, agentDeletionBlock };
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
  const skills = [
    { id: 1, name: '分场结构', purpose: '统一剧本场次格式', content: '用场号、内外景、地点与时间标记每个场景。明确动作、对白及每场的叙事目的。' },
    { id: 2, name: '角色一致性', purpose: '检查人物设定与对白', content: '跟踪人物的措辞、关系和行为动机，标记与前文设定相冲突的内容。' },
    { id: 3, name: '镜头语言', purpose: '选择景别与机位', content: '根据情绪与信息变化选择景别、机位和运动。以观众需要看到的内容检验每次切换。' },
  ];
  const agents = [
    {
      id: 4, name: '短剧编剧', icon: '✎', model: 'Claude Sonnet', prompt: '为竖屏短剧制作节奏明确的剧本。通过动作与对白推进剧情。',
      active: true, skills: [1, 2],
      sessions: [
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
      ],
    },
    { id: 5, name: '分镜设计', icon: '▤', model: 'GPT-5', prompt: '把剧本转成可执行的镜头清单，描述景别、动作和声音。', active: true, skills: [3], sessions: [
      { name: '电话亭场景', updated: now - 18 * 60_000, turns: [
        turn('为雨夜电话亭设计三个镜头。', '01 远景：雨中街道，电话亭是唯一暖色光源。\n02 特写：手指擦去玻璃上的雨水。\n03 中近景：林夏停下脚步，电话铃声使她回头。', 'complete', 18),
      ] },
    ] },
    { id: 6, name: '对白校对', icon: '◈', model: 'GPT-5 mini', prompt: '识别对白中多余的信息，保留每个角色自己的语气。', active: false, skills: [2], sessions: [] },
  ];
  let nextId = 7;
  let selectedAgent = agents[0];
  let selectedSkill = skills[0];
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
    if (isAgent && !get('agent-page').hidden) restoreLog();
    if (isAgent && !sampleStarted) {
      sampleStarted = true;
      const session = agents[0].sessions[0];
      finishLater(agents[0], session, session.turns[1], 45_000, '林夏把手机贴在木桌上，按住外放键。提示音停了一拍，又从抽屉深处传来。她拉开抽屉，露出那台一直没插线的旧座机。');
    }
  }

  function section(isSkills) {
    if (isSkills) rememberLog();
    get('agent-page').hidden = isSkills;
    get('skills-page').hidden = !isSkills;
    get('agents-tab').setAttribute('aria-pressed', String(!isSkills));
    get('skills-tab').setAttribute('aria-pressed', String(isSkills));
    if (!isSkills) restoreLog();
  }

  function rememberLog() {
    if (displayedSession && !get('agent-workspace').hidden && !get('agent-page').hidden) {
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
      row.append(glyph(agent.icon), block('', el('strong', '', agent.name), el('span', 'agent-subtle', agent.model), status(agent.active ? '已启动' : '已停止', agent.active ? 'started' : '')));
      return row;
    });
    list.replaceChildren(...(rows.length ? rows : [empty('还没有 Agent')]));
    const agent = selectedAgent;
    if (!agent) {
      get('agent-context').replaceChildren();
      get('session-context').replaceChildren();
      get('session-list').replaceChildren();
      get('session-count').textContent = '0';
      drawLog(null, !jump);
      log.replaceChildren(empty('新建专业 Agent 后可查看会话记录'));
      return;
    }
    const busy = agent.sessions.some(session => sessionState(session)[1] === 'processing');
    const toggle = btn(agent.active ? '停止' : '启动', () => {
      agent.active = !agent.active;
      renderAgents();
    });
    const demo = btn('模拟上游请求', () => requestForm(agent));
    demo.disabled = !agent.active || busy;
    const context = block('agent-context',
      block('agent-heading-identity', glyph(agent.icon), block('', el('h2', '', agent.name), el('span', 'agent-subtle', agent.model))),
      block('agent-actions', demo, toggle, btn('编辑', () => editAgent(agent)), btn('删除', () => removeAgent(agent), 'danger')));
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
    if (displayedSession && rememberPosition && !get('agent-workspace').hidden && !get('agent-page').hidden) {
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

  function renderSkills() {
    const list = get('skill-list');
    list.replaceChildren(...(skills.length ? skills.map(skill => {
      const row = pressedButton('', skill === selectedSkill, () => {
        selectedSkill = skill;
        renderSkills();
        list.querySelector('[aria-pressed="true"]')?.focus({ preventScroll: true });
      }, 'agent-row');
      const count = attached(skill).length;
      row.append(glyph('✧'), block('', el('strong', '', skill.name), ...(skill.purpose ? [el('span', 'agent-subtle', skill.purpose)] : []), el('span', 'agent-subtle', count ? '已挂载 · ' + count + ' 个 Agent' : '未挂载')));
      return row;
    }) : [empty('还没有技能')]));
    const detail = get('skill-detail');
    const skill = selectedSkill;
    if (!skill) {
      detail.replaceChildren(empty('新建技能后可将它挂载到专业 Agent'));
      return;
    }
    const used = attached(skill);
    const remove = btn('删除', () => removeSkill(skill), 'danger');
    remove.disabled = used.length > 0;
    detail.replaceChildren(block('skill-heading', glyph('✧'), el('h2', '', skill.name),
      block('agent-actions', btn('编辑', () => editSkill(skill)), remove)),
    block('skill-body', ...(skill.purpose ? [el('h2', '', '用途'), el('p', '', skill.purpose)] : []), el('h2', '', '技能内容'), el('p', '', skill.content),
      el('h2', '', '挂载情况'),
      used.length ? block('agent-chips', ...used.map(agent => el('span', 'agent-chip', agent.name))) : el('p', 'agent-subtle', '未挂载'),
      ...(used.length ? [el('p', 'agent-subtle', '解除全部挂载后可删除此技能。')] : [])));
  }

  const attached = skill => agents.filter(agent => agent.skills.includes(skill.id));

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
      block('agent-actions', ...(submit ? [btn('取消', () => dialog.close())] : []), confirm));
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
      submit?.(submitData);
    };
    dialog.showModal();
  }

  function editAgent(agent) {
    const choices = el('fieldset');
    choices.append(el('legend', '', '挂载技能'));
    for (const skill of skills) {
      const label = el('label');
      const checkbox = el('input');
      checkbox.type = 'checkbox';
      checkbox.name = 'skills';
      checkbox.value = skill.id;
      checkbox.checked = agent?.skills.includes(skill.id) || false;
      label.append(checkbox, document.createTextNode(skill.name));
      choices.append(label);
    }
    if (!skills.length) choices.append(el('p', 'agent-subtle', '技能库暂无技能'));
    openForm(agent ? '编辑 Agent' : '新建专业 Agent', '保存', [
      field('名称', 'name', agent?.name),
      field('模型', 'model', agent?.model),
      field('提示词', 'prompt', agent?.prompt, true),
      choices,
    ], data => {
      const target = agent || { id: nextId++, icon: '✦', active: false, sessions: [] };
      for (const key of ['name', 'model', 'prompt']) target[key] = data.get(key).trim();
      target.skills = data.getAll('skills').map(Number);
      if (!agent) agents.push(target);
      selectedAgent = target;
      renderAgents();
      renderSkills();
    });
  }

  function editSkill(skill) {
    openForm(skill ? '编辑技能' : '新建技能', '保存', [
      field('名称', 'name', skill?.name),
      field('用途（可选）', 'purpose', skill?.purpose, false, false),
      field('技能内容', 'content', skill?.content, true),
    ], data => {
      const target = skill || { id: nextId++ };
      target.name = data.get('name').trim();
      target.purpose = data.get('purpose').trim();
      target.content = data.get('content').trim();
      if (!skill) skills.push(target);
      selectedSkill = target;
      renderSkills();
    });
  }

  function removeAgent(agent) {
    const reason = agentDeletionBlock(agent);
    if (reason) {
      openForm('暂时无法删除', '知道了', [el('p', 'confirm-copy', reason)]);
      return;
    }
    openForm('删除 Agent', '确认删除', [
      el('p', 'confirm-copy', '删除「' + agent.name + '」及其全部会话记录？'),
    ], () => {
      agents.splice(agents.indexOf(agent), 1);
      selectedSessions.delete(agent.id);
      for (const session of agent.sessions) logPositions.delete(session);
      selectedAgent = agents[0];
      renderAgents();
      renderSkills();
    });
  }

  function removeSkill(skill) {
    openForm('删除技能', '确认删除', [el('p', 'confirm-copy', '删除「' + skill.name + '」？')], () => {
      skills.splice(skills.indexOf(skill), 1);
      selectedSkill = skills[0];
      renderSkills();
    });
  }

  function requestForm(agent) {
    openForm('模拟上游请求', '发出模拟请求', [
      el('p', 'confirm-copy', '指定 Agent：' + agent.name),
      field('会话名称（可选）', 'session', '', false, false),
      field('请求提示', 'prompt', '', true),
    ], data => {
      const prompt = data.get('prompt').trim();
      const time = Date.now();
      const session = sessionFor(agent.sessions, data.get('session'), prompt, time);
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
      if (!agents.includes(agent)) return;
      item.state = 'complete';
      item.answer = answer;
      session.updated = Date.now();
      if (selectedAgent !== agent) return;
      const isNearBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 30;
      const shouldJump = !get('agent-workspace').hidden && !get('agent-page').hidden &&
        displayedSession === session && isNearBottom;
      if (shouldJump) logPositions.delete(session);
      renderAgents(shouldJump);
    }, delay);
  }

  get('show-projects').addEventListener('click', () => workspace(false));
  get('show-agents').addEventListener('click', () => workspace(true));
  get('agents-tab').addEventListener('click', () => section(false));
  get('skills-tab').addEventListener('click', () => section(true));
  get('add-agent').addEventListener('click', () => editAgent());
  get('add-skill').addEventListener('click', () => editSkill());
  renderAgents(true);
  renderSkills();
}
