import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

const seriesWorkflow = JSON.parse(readFileSync(new URL('../t08-series-plan.json', import.meta.url)));
const episodeWorkflow = JSON.parse(readFileSync(new URL('../t08-episode-script.json', import.meta.url)));
const fixture = JSON.parse(readFileSync(new URL('../../../contracts/production-v1.examples.json', import.meta.url)));
const { visualGuide, assets, ...draft } = fixture.tasks.series_plan.result.data;
const revised = { ...draft, title: 'Revised Night Service' };
const identity = {
  projectId: 'a1b414a2-0552-48dc-b076-13d81f596d30',
  taskId: 'a5fa87ff-4779-49e2-af83-fc9faf95c0d8',
  executionId: '76144577-c7db-4009-a884-d1eac47f24b8',
  schemaVersion: '1',
};
const runIds = {
  writer: '91add48e-2d76-4644-8ede-b1c2a84c73a0',
  reviewer: 'dea98897-cd90-4e27-9d61-3078e27930d8',
  artDirector: '35209953-cc4f-43e2-b8f3-915fc8ab9833',
};
const issue = {
  location: 'Episode 1', description: 'Mei boards without a reason', evidence: 'Mei boards the train.',
  impact: 'The audience cannot follow the choice', suggestion: 'Give her a reason to board',
  acceptance: 'The choice follows from the scene', afterExample: 'Mei hears her brother call from the train.',
};
const approve = { decision: 'PASS', suggestions: [], requiredChanges: [] };
const optional = { ...approve, suggestions: [{ ...issue, severity: 'minor' }] };
const required = { decision: 'REVISE', suggestions: [], requiredChanges: [{ ...issue, severity: 'major' }] };
const rejected = { decision: 'REJECT', suggestions: [], requiredChanges: [{ ...issue, severity: 'critical' }] };
const defaultResponses = {
  draft,
  review: approve,
  revise: { action: 'revise', rationale: 'Added a turn.', draft: revised },
  recheck: approve,
  art: { visualGuide, assets },
};

function execute(responses, {
  workflow = seriesWorkflow, taskType = 'series_plan',
  acceptance = 'accepted', expireDuringPoll = false, terminalError = false,
} = {}) {
  const nodes = new Map(workflow.nodes.map(node => [node.name, node]));
  const sent = [];
  const data = new Map();
  const pending = [{
    name: 'Dispatch',
    json: { body: { ...identity, deadlineAt: '2030-01-01T12:00:00.123456Z', taskType } },
  }];
  let now = Date.parse('2030-01-01T11:55:00Z');
  const Clock = { now: () => now, parse: Date.parse };
  let currentRun;
  let acknowledged;
  let result;
  let stepCount = 0;
  while (pending.length) {
    assert.ok(++stepCount < 150, 'Run exceeded the test step budget');
    const { name, json } = pending.shift();
    const node = nodes.get(name);
    const kind = node.type.split('.').at(-1);
    const $ = label => ({ first: () => ({ json: data.get(label) }) });
    const $input = { first: () => ({ json }), all: () => [{ json }] };
    let output = json;
    let branch = 0;
    if (kind === 'code') {
      const source = node.parameters.jsCode;
      const code = name === 'Agent configuration'
        ? source.replace(/"(writer|reviewer|artDirector)": ""/g, (_, slot) => JSON.stringify(slot) + ': ' + JSON.stringify(runIds[slot]))
        : source;
      const items = new Function('$', '$input', 'Date', code)($, $input, Clock);
      if (!items.length) continue;
      output = items[0].json;
    } else if (kind === 'if') {
      const expression = node.parameters.conditions.conditions[0].leftValue.slice(3, -2);
      branch = new Function('$', '$json', 'return (' + expression + ')')($, json) ? 0 : 1;
    } else if (name === 'Accept') {
      output = acceptance === 'accepted' ? { status: acceptance, input: fixture.tasks[taskType].input } : { status: acceptance };
    } else if (name === 'Acknowledge') {
      acknowledged = json.status;
    } else if (name.endsWith('platform status')) {
      output = { active: true };
    } else if (name.endsWith('submit')) {
      sent.push(json);
      const step = json.stepKey.split('.').at(-1);
      const turnNo = sent.filter(item => item.sessionName === json.sessionName).length;
      currentRun = { ...json, step, turnNo };
      output = { id: String(sent.length), status: 'queued' };
    } else if (name.endsWith('poll')) {
      if (expireDuringPoll) output = { status: 'reconciling' };
      else if (terminalError) output = { status: 'failed' };
      else output = {
        status: 'succeeded', turnNo: currentRun.turnNo,
        result: { schemaVersion: currentRun.stepVersion, data: responses[currentRun.step] },
      };
    } else if (kind === 'wait' && expireDuringPoll) {
      now = Date.parse('2030-01-01T12:00:01Z');
    } else if (name === 'Submit result') {
      result = json;
    }
    data.set(name, output);
    for (const edge of workflow.connections[name]?.main[branch] ?? []) {
      pending.push({ name: edge.node, json: output });
    }
  }
  return { sent, acknowledged, result };
}

test('required revisions use new step keys and preserve both sessions', () => {
  const { sent, result } = execute({ ...defaultResponses, review: required });
  assert.deepEqual(sent.map(item => item.stepKey), [
    'series-plan.draft', 'series-plan.review', 'series-plan.revise', 'series-plan.recheck', 'series-plan.art',
  ]);
  assert.equal(sent[2].sessionName, sent[0].sessionName);
  assert.equal(sent[3].sessionName, sent[1].sessionName);
  assert.deepEqual(sent[2].preserveTurns, [1]);
  assert.deepEqual(sent[3].preserveTurns, [1]);
  assert.deepEqual(JSON.parse(sent[2].prompt.split('\n').at(-1)), { draftTurn: 1, review: required });
  assert.deepEqual(JSON.parse(sent[3].prompt.split('\n').at(-1)), { reviewTurn: 1, revision: defaultResponses.revise });
  assert.ok(sent.every(item => item.deadlineAt === '2030-01-01T12:00:00.123456Z'));
  assert.ok(sent[4].prompt.includes(revised.title));
  assert.deepEqual(result, { ...identity, outcome: 'completed', data: { ...revised, visualGuide, assets }, outputs: [] });
});

test('optional notes do not start a revision, and mandatory changes cannot be retained', () => {
  const retain = { action: 'retain', rationale: 'Retain the draft.' };
  const accepted = execute({ ...defaultResponses, review: optional, revise: retain });
  assert.equal(accepted.sent.length, 3);
  assert.equal(accepted.result.data.title, draft.title);
  const failed = execute({ ...defaultResponses, review: required, revise: retain });
  assert.equal(failed.sent.length, 3);
  assert.equal(failed.result.errorCode, 'script_review_limit');
});

test('rejection stops before revision or adoption, including on recheck', () => {
  const first = execute({ ...defaultResponses, review: rejected });
  assert.deepEqual(first.sent.map(item => item.stepKey), ['series-plan.draft', 'series-plan.review']);
  assert.equal(first.result.errorCode, 'script_review_rejected');
  const second = execute({ ...defaultResponses, review: required, recheck: rejected });
  assert.equal(second.sent.length, 4);
  assert.equal(second.result.errorCode, 'script_review_rejected');
});

test('re-review requiring changes ends without calling art', () => {
  const { sent, result } = execute({ ...defaultResponses, review: required, recheck: required });
  assert.equal(sent.length, 4);
  assert.equal(result.errorCode, 'script_review_limit');
});

test('Agent failure is reported, while an unknown run at deadline remains for reconciliation', () => {
  const failed = execute(defaultResponses, { terminalError: true });
  assert.equal(failed.result.errorCode, 'agent_step_failed');
  const unknown = execute(defaultResponses, { expireDuringPoll: true });
  assert.equal(unknown.sent.length, 1);
  assert.equal(unknown.result, undefined);
});

test('a duplicate dispatch never submits Agent work', () => {
  const { sent, acknowledged, result } = execute(defaultResponses, { acceptance: 'already_accepted' });
  assert.equal(acknowledged, 'already_accepted');
  assert.deepEqual(sent, []);
  assert.equal(result, undefined);
});

test('episode script review checks each handoff against its draft and adopts the revised pair', () => {
  const original = { script: 'Mei leaves the pass at the station.', nextEpisodeHandoff: 'The attendant holds the pass.' };
  const draft = { script: 'Mei keeps the pass and boards the train.', nextEpisodeHandoff: 'Mei holds the pass.' };
  const revision = { action: 'revise', rationale: 'Mei keeps the pass for the next episode.', draft };
  const { sent, result } = execute(
    { draft: original, review: required, revise: revision, recheck: approve },
    { workflow: episodeWorkflow, taskType: 'episode_script' },
  );
  assert.deepEqual(sent.map(item => item.stepVersion), [
    'episode-script-draft-v2', 'episode-script-review-v3', 'episode-script-revision-v2', 'episode-script-review-v3',
  ]);
  assert.ok(sent.every(item => item.prompt.includes('previousEpisodeHandoff')));
  assert.deepEqual(JSON.parse(sent[2].prompt.split('\n')[1]), { draftTurn: 1, review: required });
  assert.deepEqual(JSON.parse(sent[1].prompt.split('\n')[1]).draft, original);
  assert.deepEqual(JSON.parse(sent[3].prompt.split('\n')[1]).revision, revision);
  assert.deepEqual(result, { ...identity, outcome: 'completed', data: draft, outputs: [] });
});

test('keeping the original episode script also keeps its handoff', () => {
  const draft = { script: 'Mei hands over the pass.', nextEpisodeHandoff: 'The attendant holds the pass.' };
  const { result } = execute(
    { draft, review: optional, revise: { action: 'retain', rationale: 'Preserve the reveal.' } },
    { workflow: episodeWorkflow, taskType: 'episode_script' },
  );
  assert.deepEqual(result, { ...identity, outcome: 'completed', data: draft, outputs: [] });
});
