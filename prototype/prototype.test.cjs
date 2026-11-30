'use strict';

const { test } = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { makeProject, progress, projectState, ready, retryTask, taskOutputs, libraryAssets, versionGroups, visibleTasks, graphLayout, fitGraph } = require('./prototype.js');

test('the standalone entry page loads its stylesheet and script from the same folder', () => {
  const html = readFileSync(join(__dirname, 'index.html'), 'utf8');
  assert.match(html, /<link rel="stylesheet" href="prototype\.css">/);
  assert.match(html, /<script src="prototype\.js" defer><\/script>/);
  for (const asset of ['prototype.css', 'prototype.js']) {
    assert.ok(readFileSync(join(__dirname, asset)).length > 0);
  }
});

test('progress reflects completed nodes and project status', () => {
  const project = makeProject(1, '午夜来电');
  assert.equal(progress(project), 68);
  assert.equal(projectState(project)[0], '运行中');
  project.paused = true;
  assert.equal(projectState(project)[0], '已暂停');
  for (const task of project.tasks) task.state = 'complete';
  assert.equal(progress(project), 100);
  assert.equal(projectState(project)[0], '已完成');
});

test('an active task may finish during pause without releasing its dependent task', () => {
  const project = makeProject(1, '午夜来电');
  const voice = project.tasks.find(task => task.id === 'voice2');
  project.paused = true;
  voice.state = 'complete';
  assert.equal(progress(project), 71);
  assert.deepEqual(ready(project), []);
  assert.equal(project.tasks.find(task => task.id === 'video2').state, 'waiting');
  project.paused = false;
  assert.deepEqual(ready(project).map(task => task.id), ['video2']);
});

test('a new project has a waiting root and starts with planning', () => {
  const project = makeProject(1, '新项目', 'new');
  assert.equal(progress(project), 0);
  assert.equal(project.tasks[0].state, 'waiting');
  assert.equal(project.tasks[0].name, '短剧制作');
  assert.deepEqual(ready(project).map(task => task.id), ['idea']);
});

test('task output preserves exact versions and works independently of library filters', () => {
  const project = makeProject(1, '午夜来电');
  const old = { task: 'board1', group: 's01', type: '分镜', episode: '1', shot: '01', version: 1, adopted: true };
  const latest = { ...old, task: 'redo', version: 2, adopted: false };
  const sound = { task: 'board1', group: 'sound', type: '音频', episode: 'common', version: 1 };
  project.assets.push(old, latest, sound);
  const filters = { type: '音频', episode: 'common', shot: '' };

  assert.deepEqual(libraryAssets(project, filters), [sound]);
  assert.deepEqual(taskOutputs(project, 'board1'), [old, sound]);
  assert.deepEqual(libraryAssets(project, filters), [sound]);
  assert.deepEqual(taskOutputs(project, 'missing'), []);
  assert.deepEqual(versionGroups(project.assets), [[sound], [latest, old]]);
  assert.equal(versionGroups(project.assets)[1][1].adopted, true);
  assert.deepEqual(libraryAssets(project, { type: '全部', episode: '1', shot: '01' }), [old, latest]);
});

test('the running tree merges shared ancestors and keeps its root when nothing runs', () => {
  const { tasks } = makeProject(1, '午夜来电');
  assert.deepEqual(visibleTasks(tasks).map(task => task.id), ['root', 'episodes', 'ep2', 'av2', 'voice2', 'silent2']);
  for (const task of tasks.filter(task => task.state === 'running')) task.state = 'complete';
  assert.deepEqual(visibleTasks(tasks).map(task => task.id), ['root']);
});

test('the selected subtree includes children and grandchildren across every state', () => {
  const { tasks } = makeProject(1, '午夜来电');
  const visible = visibleTasks(tasks, 'ep2');
  assert.deepEqual([...new Set(visible.map(task => task.state))].sort(), ['complete', 'running', 'timeout', 'waiting']);
  assert.ok(visible.some(task => task.id === 'voice2'));
  assert.ok(!visibleTasks(tasks, 'episodes').some(task => task.id === 'voice2'));
  assert.deepEqual(visibleTasks(tasks, 'voice2').map(task => task.id), ['voice2']);
});

test('the narrow task canvas fits all visible circles without clipping', () => {
  const { tasks } = makeProject(1, '午夜来电');
  const width = 445;
  const height = 530;
  for (const subtree of [null, 'root', 'ep2', 'voice2']) {
    const graph = graphLayout(tasks, subtree);
    const view = fitGraph(graph, width, height);
    for (const node of graph.nodes) {
      assert.ok(view.x + (node.x - 15) * view.zoom >= 0);
      assert.ok(view.y + (node.y - 15) * view.zoom >= 0);
      assert.ok(view.x + (node.x + 15) * view.zoom <= width);
      assert.ok(view.y + (node.y + 15) * view.zoom <= height);
    }
  }
});

test('asset scope and keyword search can be combined', () => {
  const project = makeProject(1, '午夜来电');
  const episode = { name: '雨夜电话亭', episode: '1', shot: '01', type: '分镜' };
  const common = { name: '电话亭设置', episode: 'common', type: '角色、场景与道具' };
  project.assets.push(episode, common);
  assert.deepEqual(libraryAssets(project, { type: '全部', query: ' 电话亭 ' }), [episode, common]);
  assert.deepEqual(libraryAssets(project, { type: '全部', query: '电话亭', episode: 'common' }), [common]);
  assert.deepEqual(libraryAssets(project, { type: '分镜', query: '电话亭', episode: '1', shot: '01' }), [episode]);
});

test('delivery filtering includes the episode video, captions, and editable timeline', () => {
  const project = makeProject(1, '午夜来电');
  const delivery = ['视频', '交付', '交付'].map(type => ({ task: 'deliver', type, episode: '1' }));
  project.assets.push(...delivery, { task: 'video2', type: '视频', episode: '2' });
  assert.deepEqual(libraryAssets(project, { type: '交付', episode: '1' }), delivery);
});

test('the subtree return connector is above its root, inside the fitted canvas', () => {
  const { tasks } = makeProject(1, '午夜来电');
  assert.equal(graphLayout(tasks, null).back, null);

  for (const id of ['root', 'ep2', 'voice2']) {
    const width = 350;
    const height = 390;
    const graph = graphLayout(tasks, id);
    const view = fitGraph(graph, width, height);
    assert.equal(graph.back.x, graph.nodes[0].x);
    assert.ok(graph.back.y + 32 < graph.nodes[0].y);
    assert.ok(view.y + graph.back.y * view.zoom >= 0);
    assert.ok(view.x + (graph.back.x - 14) * view.zoom >= 0);
    assert.ok(view.x + (graph.back.x + 44) * view.zoom <= width);
  }

  const html = readFileSync(join(__dirname, 'index.html'), 'utf8');
  assert.match(html, /<div id="nodes"><\/div><button id="graph-back"[^>]+hidden>返回<\/button><\/div>/);
});

test('opening task details keeps the card opposite the clicked node', () => {
  const { taskDetailSide } = require('./prototype.js');
  const height = 480;
  const view = { y: 30, zoom: 1.3 };
  assert.equal(taskDetailSide({ y: 40 }, view, height), 'bottom');
  assert.equal(taskDetailSide({ y: 260 }, view, height), 'top');
  assert.equal(taskDetailSide({ y: 260 }, { ...view, y: -170 }, height), 'bottom');
});

test('only a timed-out task can be retried, which makes it dispatchable again', () => {
  const project = makeProject(1, '午夜来电');
  assert.equal(retryTask(project, 'voice2'), false);
  assert.equal(retryTask(project, 'ep1'), false);
  assert.ok(!ready(project).some(task => task.id === 'sound'));
  assert.equal(retryTask(project, 'sound'), true);
  assert.equal(project.tasks.find(task => task.id === 'sound').state, 'waiting');
  assert.ok(ready(project).some(task => task.id === 'sound'));
  assert.equal(retryTask(project, 'sound'), false);
});

test('the Agent workspace is included in the offline prototype and starts hidden', () => {
  const html = readFileSync(join(__dirname, 'index.html'), 'utf8');
  assert.match(html, /<link rel="stylesheet" href="agent\.css">/);
  assert.match(html, /<script src="agent\.js" defer><\/script>/);
  assert.match(html, /id="agent-workspace" class="agent-workspace" hidden/);
  const css = readFileSync(join(__dirname, 'agent.css'), 'utf8');
  assert.match(css, /prefers-reduced-motion:reduce[^\n]+processing::before\{animation:none\}/);
});

test('an explicit session name creates or reuses a session scoped to the specified agent', () => {
  const { sessionFor } = require('./agent.js');
  const first = [];
  const second = [];
  const named = sessionFor(first, '清晨回放', '改写开场', 1);
  assert.equal(named.name, '清晨回放');
  assert.equal(sessionFor(first, ' 清晨回放 ', '继续改写', 2), named);
  assert.notEqual(sessionFor(second, '清晨回放', '拆分镜头', 3), named);
  assert.equal(first.length, 1);
  assert.equal(second.length, 1);
});

test('an unnamed request derives a unique session name from its own opening prompt', () => {
  const { sessionFor } = require('./agent.js');
  const sessions = [];
  const prompt = '   同一个开场。\n继续补写远处的门铃，但保留第一个悬念。';
  const first = sessionFor(sessions, '', prompt, 1);
  const second = sessionFor(sessions, ' ', prompt, 2);
  assert.equal(first.name, '同一个开场。 继续补写远处的门铃，但');
  assert.equal(second.name, first.name + '（2）');
  assert.notEqual(first, second);
});

test('sessions are listed by recent activity and show the latest request outcome', () => {
  const { sortedSessions, sessionState } = require('./agent.js');
  const previous = { name: '甲', updated: 1, turns: [{ state: 'error' }] };
  const current = { name: '乙', updated: 4, turns: [{ state: 'complete' }, { state: 'processing' }] };
  const sessions = [previous, current];
  assert.deepEqual(sortedSessions(sessions), [current, previous]);
  assert.deepEqual(sessions, [previous, current]);
  assert.deepEqual(sessionState(previous), ['失败', 'error']);
  assert.deepEqual(sessionState(current), ['处理中', 'processing']);
  current.turns[1].state = 'complete';
  assert.deepEqual(sessionState(current), ['已完成', '']);
});

test('only stopped agents without unfinished requests can be removed', () => {
  const { agentDeletionBlock } = require('./agent.js');
  const agent = { active: true, sessions: [] };
  assert.match(agentDeletionBlock(agent), /先停止/);
  agent.sessions = [{ turns: [{ state: 'processing' }] }];
  assert.match(agentDeletionBlock(agent), /正在处理/);
  agent.active = false;
  assert.match(agentDeletionBlock(agent), /正在处理/);
  agent.sessions[0].turns[0].state = 'complete';
  assert.equal(agentDeletionBlock(agent), '');
});
