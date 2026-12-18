'use strict';

const { test } = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync, existsSync } = require('node:fs');
const { resolve, dirname } = require('node:path');

// Documentation checks only; runtime scheduling tests belong to the future backend.
for (const file of ['docs/production-flow.md', 'docs/product-design.md']) {
  test(`${file} keeps the agreed shot workflow consistent`, () => {
    const text = readFileSync(resolve(__dirname, '..', file), 'utf8');
    assert.ok(text.includes('制作所有分镜'));
    assert.match(text, /每镜只创建「制作分镜视频」/);
    assert.match(text, /粗剪 MP4、镜头级 WebVTT 字幕和 JSON 时间轴/);
    assert.doesNotMatch(text, /制作分镜对话音频|制作音频 n8n 工作流/);
    assert.match(text, /成片质量审核尚未实现/);
    assert.ok(!text.includes('生成所有分镜视频及音频'));
  });
}

test('production rules document independent cuts and versioned continuation inputs', () => {
  const flow = readFileSync(resolve(__dirname, 'production-flow.md'), 'utf8');
  const section = flow.match(/^### 分镜视频的衔接\r?\n([\s\S]*?)^##+ /m)?.[1];
  assert.ok(section);
  assert.match(section, /普通切镜是默认方式[\s\S]*?自己采用的分镜图作首帧[\s\S]*?可并行生成/);
  assert.match(section, /续拍需明确标记[\s\S]*?整个分镜任务等待上一镜完成[\s\S]*?视频版本选定[\s\S]*?FFmpeg[\s\S]*?作为后镜的首帧/);
  assert.match(section, /记录源视频版本和选帧时间/);
});

test('native video uses bounded repairs and delivers the adopted rough cut', () => {
  const flow = readFileSync(resolve(__dirname, 'production-flow.md'), 'utf8');
  assert.match(flow, /始终检查视频轨、音轨和时长[\s\S]*?关闭自检后[\s\S]*?跳过带声预览和模型返工/);
  assert.match(flow, /每镜使用一个制作会话[\s\S]*?最多重做一次[\s\S]*?原会话复查/);
  assert.match(flow, /采用版视频[\s\S]*?粗剪 MP4、镜头级 WebVTT 字幕和 JSON 时间轴/);
  assert.match(flow, /排他出点[\s\S]*?原声对白保留整镜/);
});

test('collaboration guide delegates production rules to the dedicated document', () => {
  const text = readFileSync(resolve(__dirname, '..', 'AGENTS.md'), 'utf8');
  assert.ok(text.includes('docs/production-flow.md'));
  assert.ok(!text.includes('## 分集制作'));
  assert.ok(!text.includes('首帧'));
});

const roleGuides = ['development-guide.md', 'review-guide.md', 'merge-guide.md'];
const [development, review, merge] = roleGuides.map(file => readFileSync(resolve(__dirname, file), 'utf8'));
const guide = readFileSync(resolve(__dirname, '..', 'AGENTS.md'), 'utf8');

function includesAll(text, terms) {
  for (const term of terms) assert.ok(text.includes(term), `missing ${term}`);
}

test('agent guide routes work independently of the coordination ledger', () => {
  const ledger = readFileSync(resolve(__dirname, 'development-assignments.md'), 'utf8');
  assert.match(ledger, /^# 首版开发分工/m);
  assert.match(ledger, /由协作协调者维护/);
  assert.doesNotMatch(guide, /首版开发分工|development-assignments\.md|\bT\d{2}\b/);
  includesAll(guide, ['git rev-parse --show-toplevel', 'git status --short --branch',
    ...roleGuides.map(file => `(docs/${file})`)]);
  const entry = guide.split('\n').find(line => line.includes('(docs/development-guide.md)'));
  includesAll(entry, ['目标', '范围', '验收标准', '工作分支']);
});

function guideRows() {
  return guide.split(/\r?\n/).filter(line => line.startsWith('|'))
    .map(line => line.split('|').slice(1, -1).map(cell => cell.replaceAll('*', '').trim()));
}

test('risk table pairs each scope with its required review evidence', () => {
  const rows = guideRows();
  function checkRisk(level, scope, evidence) {
    const matches = rows.filter(([name]) => name === level);
    assert.equal(matches.length, 1, level);
    const [, changes, proof] = matches[0];
    includesAll(changes, scope);
    includesAll(proof, evidence);
  }
  checkRisk('低风险', ['文档', '注释', '样式'], ['自检']);
  checkRisk('标准风险', ['协作规则', 'AGENTS.md'], ['不同模型', '独立']);
  checkRisk('高风险', ['调度核心', '任务生命周期', '数据库迁移', 'contracts/', 'OpenAPI',
    '生成类型', 'compose.yaml', 'compose.e2e.yaml', 'infra/', '.github/', '跨模块'], ['GPT', 'Claude', '独立']);
});

test('the lead delegates independent complex work and explains exceptions', () => {
  const plans = new Map(guideRows().filter(row => row.length === 2));
  for (const [size, terms] of [
    ['简单', ['直接完成']],
    ['中等', ['成本', '自行决定']],
    ['复杂', ['拆分', '独立交付', '子代理', '并行']],
    ['大型跨模块', ['架构', '接口', '模块', '委派', '集成']],
  ]) {
    assert.ok(plans.has(size), size);
    includesAll(plans.get(size), terms);
  }
  assert.match(plans.get('复杂'), /必须主动[^。]*委派/);
  const announcement = guide.split(/\r?\n\s*\r?\n/).find(block => block.includes('开工前'));
  assert.ok(announcement);
  includesAll(announcement, ['用户', '执行者', '交付物', '模型', '推理强度', '依赖']);
  includesAll(guide, ['耦合', '串行', '委派开销', '集成验收', '测试结果', '更强的模型']);
  assert.match(guide, /不委派[^。]*原因/);
});

test('the lead chooses concurrency and can delegate to local coding tools', () => {
  const sizing = guide.split(/\r?\n/).find(line => line.includes('子代理数量'));
  assert.ok(sizing, 'missing delegation sizing rule');
  includesAll(sizing, ['主代理', '任务', '成本', '自行决定', '并行度', '不设固定上限']);
  assert.doesNotMatch(guide, /(?:默认|最多)[^。\n]*[一二两三四五六七八九十\d]+\s*个\s*(?:开发)?子代理/);
  assert.ok(guide.includes('子代理未经明确授权不得再派生子代理'));
  for (const text of [guide, development]) {
    includesAll(text, ['GPT', 'Claude Code', 'claude -p', 'DeepSeek Harness', 'dsh headless', '实际模型']);
  }
  includesAll(development, ['再派生', '独立审核', '同一模型']);
});

test('headless setup uses desktop login and checks the final result', () => {
  includesAll(development, ['headless/cordis.patch.yml', '桌面端登录', '--permission-mode read-only',
    '--approval-policy never', '--json', 'final.reason.kind', 'completed', 'final.text']);
  const yaml = development.match(/headless\/cordis\.patch\.yml[\s\S]*?^```yaml\r?\n([\s\S]*?)^```/m)?.[1];
  assert.ok(yaml, 'missing headless profile example');
  const entries = yaml.split(/^- id: /m).slice(1);
  for (const id of ['credentials', 'authorization', 'deepseek-account']) {
    const plugin = entries.find(entry => entry.split(/\r?\n/)[0] === id);
    assert.match(plugin ?? '', /^  disabled: false\s*$/m, id);
  }
  const model = entries.find(entry => /^agent-default-model\r?\n/.test(entry));
  assert.match(model ?? '', /^  config:\r?\n    provider: deepseek-account\r?\n    model: deepseek-flash\s*$/m);
});

test('delegation and paid provider safeguards are discoverable', () => {
  includesAll(guide, ['独立上下文', '开发子代理', '送审材料']);
  const choices = guideRows();
  for (const [task, tier, effort] of [['搜索', '轻量', 'Low'], ['单元测试', '中等', 'Medium'],
    ['排障', '强', 'High'], ['并发', '旗舰', 'High'], ['架构', '旗舰', 'XHigh']]) {
    assert.ok(choices.some(([scope, model, level]) =>
      scope?.includes(task) && model === tier && level === effort), task);
  }
  includesAll(guide, ['Mock', 'Fixture', '付费 API', '授权', '批量', '接单状态', '调用次数', '费用']);
});

test('handoff and review keep commit evidence through branch updates', () => {
  includesAll(development, ['git diff --cached', 'OpenAPI', '调用方', '草稿 PR', 'git rev-parse HEAD',
    '自检', '阻塞', '可审阅', 'git merge-base --is-ancestor', 'git merge-tree --write-tree',
    '^{tree}', '--event pull_request', 'headSha', 'conclusion', 'success']);
  assert.match(development, /草稿 PR[\s\S]*?送审[\s\S]*?可审阅/);
  assert.match(development, /提出阻塞[^。]*复核/);
  includesAll(review, ['只读', '独立', '通过', '阻塞', '提交号', 'PR CI']);
  assert.match(review, /git diff "[^".]+\.{3}[^".]+"/);
  for (const text of [development, review]) assert.match(text, /git diff "[^".]+\.{2}[^".]+"/);
});

test('merge checks target ready PRs, the tested parents and the reviewed head', () => {
  includesAll(merge, ['09:00', '23:00', '21:00', '22:30', '30 分钟', '2 小时', '--base main', '--draft=false',
    'headRefOid', 'Record tested PR merge parents', 'gh pr merge', '--merge --match-head-commit']);
  assert.doesNotMatch(merge, /--auto\b|--disable-auto/);
  const workflow = readFileSync(resolve(__dirname, '..', '.github/workflows/development.yml'), 'utf8');
  assert.match(workflow, /fetch-depth: 2\s+- name: Record tested PR merge parents\s+if: github.event_name == 'pull_request'/);
  assert.match(workflow, /PR_BASE: \$\{\{ github.event.pull_request.base.sha \}\}/);
  assert.match(workflow, /PR_HEAD: \$\{\{ github.event.pull_request.head.sha \}\}/);
  assert.match(workflow, /printf 'Tested merge parents: %s\\n' "\$parents"\s+test "\$parents" = "\$PR_BASE \$PR_HEAD"/);
});

test('frontend CI invokes Corepack from the workspace that declares pnpm', () => {
  const root = resolve(__dirname, '..');
  const manifest = JSON.parse(readFileSync(resolve(root, 'apps/web/package.json'), 'utf8'));
  const workflow = readFileSync(resolve(root, '.github/workflows/development.yml'), 'utf8');
  const pnpmSteps = workflow.split(/^ {6}- /m).filter(step => /^\s+pnpm /m.test(step));
  assert.match(manifest.packageManager, /^pnpm@\d+\.\d+\.\d+$/);
  assert.ok(pnpmSteps.length > 0);
  for (const step of pnpmSteps) {
    assert.match(step, /^\s+working-directory: apps\/web\s*$/m);
  }
  const readme = readFileSync(resolve(root, 'README.md'), 'utf8');
  assert.doesNotMatch(readme, /pnpm --dir apps\/web/);
  assert.match(readme, /Set-Location apps\/web\r?\ncorepack enable\r?\npnpm install --frozen-lockfile/);
  assert.match(readme, /Set-Location apps\/web\r?\npnpm types:generate/);
});

test('PR CI selects documentation checks or the cached test jobs', () => {
  const root = resolve(__dirname, '..');
  const workflow = readFileSync(resolve(root, '.github/workflows/development.yml'), 'utf8');
  const [triggers, scope, quick, verify] = workflow.split(/^ {2}(?:scope|quick|verify):\s*$/m);
  assert.match(triggers, /^ {2}pull_request:\s*$/m);
  // No merge queue on this repository; a merge_group run would classify paths against HEAD^1 only.
  assert.doesNotMatch(triggers, /merge_group/);
  assert.match(triggers, /push:\s+branches: \[main\]/);
  assert.match(triggers, /cancel-in-progress: \$\{\{ github.event_name == 'pull_request' \}\}/);
  assert.match(scope, /GITHUB_EVENT_NAME" = pull_request/);
  assert.match(scope, /git diff --name-only --no-renames HEAD\^1 HEAD/);
  const pathPattern = scope.match(/! grep -qEv '([^']+)'/)?.[1];
  assert.ok(pathPattern);
  const docPath = new RegExp(pathPattern);
  includesAll(development, ['scope', 'verify', 'quick', '跳过', 'AGENTS.md', 'README.md', 'docs/']);
  for (const path of ['README.md', 'AGENTS.md', 'docs/production-flow.md', 'docs/team/guide.md', ...roleGuides.map(file => `docs/${file}`)]) {
    assert.match(path, docPath);
  }
  for (const path of ['apps/backend/studio/settings.py', '.github/workflows/development.yml',
    'docs/production-flow.test.cjs', 'docsx/guide.md', 'README.md.exe', '"docs/quoted.md"']) {
    assert.doesNotMatch(path, docPath);
  }
  // Required checks that are skipped count as passing, so a failed scope job must fail both of them.
  assert.match(quick, /needs: scope\s+#[^\n]*\n\s+if: \$\{\{ !cancelled\(\) && needs.scope.outputs.docs-only != 'true' \}\}/);
  assert.match(verify, /needs: scope\s+if: \$\{\{ !cancelled\(\) \}\}/);
  for (const job of [quick, verify]) {
    assert.match(job, /steps:\s+- name: Require path classification\s+if: needs.scope.result != 'success'\s+run: \|[^\n]*\n[^\n]*\n\s+exit 1/);
  }
  assert.match(verify, /name: Check documentation-only PR\s+if: needs.scope.outputs.docs-only == 'true'\s+run: \|\s+git diff --check HEAD\^1 HEAD\s+node --test docs\/production-flow.test.cjs prototype\/prototype.test.cjs/);
  assert.doesNotMatch(quick, /if: github.event_name/);
  assert.doesNotMatch(quick, /^    services:/m);
  assert.match(quick, /bash \.github\/ci\/test-pull-images\.sh/);
  assert.match(quick, /docker run --detach --rm --pull=never -p 127\.0\.0\.1:5432:5432[\s\S]*?postgres:18[\s\S]*?pg_isready -h 127\.0\.0\.1 -U studio -d studio/);
  assert.match(quick, /docker logs "\$db"; exit 1/);
  assert.match(quick, /trap 'docker stop "\$db"' EXIT/);
  assert.match(quick, /git diff --check HEAD\^1 HEAD/);
  assert.match(quick, /docker\/bake-action@v6[\s\S]*?targets: api[\s\S]*?api\.cache-from=type=gha,scope=python/);
  assert.match(quick, /docker run --rm --network host[\s\S]*STUDIO_DB_HOST=127\.0\.0\.1 short-drama-studio-python:dev/);
  assert.match(quick, /^ {12}pytest\s*$/m);
  assert.match(quick, /key: pnpm-.*hashFiles\('apps\/web\/pnpm-lock.yaml'\)/);
  assert.doesNotMatch(quick, /docker compose|test:e2e/);
  assert.ok(verify.includes('name: Choose integration services'));
  const fullPattern = verify.match(/full='([^']+)'/)?.[1];
  assert.ok(fullPattern);
  const fullStack = new RegExp(fullPattern);
  for (const path of ['compose.yaml', 'infra/python.Dockerfile', 'apps/agents/urls.py', 'apps/render/urls.py',
    'compose.e2e.yaml', 'pyproject.toml', 'uv.lock', '.python-version', '.dockerignore',
    '.github/workflows/development.yml', '.github/actions/prepare-images/action.yml', '.github/ci/pull-images.sh']) {
    assert.match(path, fullStack, path);
  }
  for (const path of ['apps/backend/scheduler/service.py', 'apps/web/src/main.tsx', 'docs/production-flow.test.cjs']) {
    assert.doesNotMatch(path, fullStack, path);
  }
  assert.match(verify, /services=postgres minio api worker agents web/);
  assert.match(verify, /key: studio-minio-v1-.*hashFiles\('infra\/minio.Dockerfile'\)/);
  assert.match(verify, /docker image load -i/);
  assert.match(verify, /targets: \$\{\{ steps.stack.outputs.targets \}\}/);
  for (const target of ['api', 'render', 'web']) {
    assert.match(verify, new RegExp(String.raw`${target}\.cache-to=type=gha,scope=`));
  }
  assert.match(verify, /name: Start development stack\s+if: needs.scope.outputs.docs-only == 'false' && github.event_name != 'push'\s+run: docker compose -f compose.yaml -f compose.e2e.yaml up --no-build --wait --pull never/);
  assert.match(verify, /name: Check object storage\s+if: needs.scope.outputs.docs-only == 'false' && github.event_name != 'push'\s+run: \|\s+docker compose run --rm --no-deps storage-init\s+docker compose exec -T api pytest apps\/backend\/tests\/test_storage.py/);
  assert.match(verify, /PLAYWRIGHT_CHANNEL: chrome[\s\S]*?pnpm test:e2e/);
  const compose = readFileSync(resolve(root, 'compose.yaml'), 'utf8');
  for (const service of ['minio', 'render', 'web']) {
    assert.match(compose, new RegExp(String.raw`^  ${service}:\s+image: short-drama-studio-${service}:dev$`, 'm'));
  }
  assert.match(verify, /docker image save .* short-drama-studio-minio:dev/);
  const playwright = readFileSync(resolve(root, 'apps/web/playwright.config.ts'), 'utf8');
  assert.match(playwright, /channel: process.env.PLAYWRIGHT_CHANNEL/);
});

test('CI prepares every Docker Hub base before using the native builder', () => {
  const read = file => readFileSync(resolve(__dirname, '..', file), 'utf8');
  const action = read('.github/actions/prepare-images/action.yml');
  const [, quick, verify] = read('.github/workflows/development.yml').split(/^  (?:quick|verify):\s*$/m);
  const prepare = 'uses: ./.github/actions/prepare-images';
  for (const job of [quick, verify]) {
    assert.doesNotMatch(job, /setup-buildx-action/);
    assert.ok(job.includes(prepare) && job.indexOf(prepare) < job.indexOf('docker/bake-action'));
  }
  assert.match(verify, /uses: \.\/\.github\/actions\/prepare-images\s+if: needs.scope.outputs.docs-only == 'false'/);
  includesAll(action, ['containerd-snapshotter', 'runner.arch', 'outputs.week', 'docker image save', 'docker image load']);
  assert.match(action, /timeout -k 5s 210s bash \.github\/ci\/pull-images\.sh/);
  assert.match(read('.github/ci/pull-images.sh'), /timeout 30s docker pull/);
  assert.match(action, /if docker image save -o "\$archive\.partial"[^\n]+then\s+mv "\$archive\.partial" "\$archive"/);
  const common = action.match(/images=\(([^)]+)\)/)[1].split(/\s+/);
  const sources = {
    python: common,
    web: verify.match(/pull-images\.sh (node:[^\s]+)/)[1].split(/\s+/),
    minio: verify.match(/pull-images\.sh ([^\r\n]+)\s+docker compose build minio/)[1].split(/\s+/),
  };
  for (const [name, prepared] of Object.entries(sources)) {
    const file = read(`infra/${name}.Dockerfile`);
    for (const [, image] of file.matchAll(/^FROM (\S+)/gm)) {
      if (!image.includes('/') && image.includes(':')) assert.ok(prepared.includes(image), image);
    }
  }
  for (const [, image] of read('compose.yaml').matchAll(/^    image: (postgres:\S+)/gm)) {
    assert.ok(common.includes(image) && quick.includes(image), image);
  }
});

test('local documentation links resolve after moving the workflow', () => {
  for (const file of ['AGENTS.md', ...roleGuides.map(file => `docs/${file}`), 'docs/production-flow.md', 'docs/product-design.md', 'docs/agent-management-design.md', 'docs/technical-design.md', 'docs/scheduler-integration.md']) {
    const path = resolve(__dirname, '..', file);
    const text = readFileSync(path, 'utf8');
    for (const [, target] of text.matchAll(/\[[^\]]+\]\(([^)]+)\)/g)) {
      if (/^https?:/.test(target)) continue;
      assert.ok(existsSync(resolve(dirname(path), target.split('#')[0])), `${file}: ${target}`);
    }
  }
});

test('technical design retains agreed generic lifecycle and equal-weight progress', () => {
  const text = readFileSync(resolve(__dirname, 'technical-design.md'), 'utf8');
  for (const term of ['BaseTask', 'on_processing()', 'on_init()', 'checkpoint', 'child_total', 'task_child_slots', 'task_waits', 'wait_for_children', 'next_step', 'definition_version']) {
    assert.ok(text.includes(term), term);
  }
  assert.ok(text.includes('所有已绑定子任务的 progress 之和 / child_total'));
  assert.ok(!text.includes('10% / 15% / 75%'));
  assert.ok(!text.includes('进度是待产品确认'));
  assert.ok(!text.includes('### 生产步骤与版本依赖'));
  assert.ok(text.includes('[生产流程](production-flow.md)'));
});

test('technical design closes the reviewed scheduling gaps', () => {
  const text = readFileSync(resolve(__dirname, 'technical-design.md'), 'utf8');
  for (const term of ['on_workflow_result(result)', '无副作用', 'max_attempts', 'retry_at', 'blocked_reason', '晚到收养', '原生执行器', 'FFmpeg', 'MinIO', '首版不做', 'child_output']) {
    assert.ok(text.includes(term), term);
  }
  assert.ok(!text.includes('失败或已超时的任务可重试'));
  assert.ok(!text.includes('联调必须验证所选存储的条件写入'));
  assert.ok(!text.includes('return self.finish()'));
});

test('product design exposes retry only when a blocked or timed-out task can retry', () => {
  const text = readFileSync(resolve(__dirname, 'product-design.md'), 'utf8');
  assert.match(text, /失败被阻塞或已超时且允许手动重试时显示「重试」/);
  assert.match(text, /等待供应商核查时显示「待核查供应商任务」/);
  assert.match(text, /等待供应商核查、正常等待、运行或完成的任务隐藏「重试」/);
  assert.match(text, /点击「重试」/);
  assert.ok(text.includes('自动重试'));
});
