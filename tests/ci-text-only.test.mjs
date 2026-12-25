import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import nodeTest from 'node:test';
import { parse } from 'yaml';

// `bash` on Windows may be the WSL launcher; the step is the same on every system.
const test = process.platform === 'win32' ? nodeTest.skip : nodeTest;
const { steps } = parse(fs.readFileSync(new URL('../.github/workflows/ci.yml', import.meta.url), 'utf8')).jobs.windows;
const scope = steps.find(step => step.id === 'scope');

// Run the workflow step on a merge commit that changes these files.
function textOnly(changes, event = 'pull_request') {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'ci-text-only-'));
  try {
    const git = (...args) => assert.equal(spawnSync('git',
      ['-c', 'user.name=t', '-c', 'user.email=t@example.invalid', ...args], { cwd: dir }).status, 0, args.join(' '));
    const write = (name, text) => {
      fs.mkdirSync(path.dirname(path.join(dir, name)), { recursive: true });
      fs.writeFileSync(path.join(dir, name), text);
    };
    git('init', '-q', '-b', 'main');
    write('scripts/tool.py', 'pass\n');
    git('add', '.');
    git('commit', '-qm', 'base');
    git('checkout', '-qb', 'topic');
    for (const [name, text] of Object.entries(changes)) {
      if (text === null) fs.rmSync(path.join(dir, name));
      else write(name, text);
    }
    git('add', '-A');
    git('commit', '-qm', 'change', '--allow-empty');
    git('checkout', '-q', 'main');
    git('merge', '-q', '--no-ff', '-m', 'merge', 'topic');
    const output = path.join(dir, '.git', 'output');
    fs.writeFileSync(output, '');
    const result = spawnSync('bash', ['--noprofile', '--norc', '-e', '-o', 'pipefail', '-c', scope.run], {
      cwd: dir, encoding: 'utf8', env: { ...process.env, GITHUB_EVENT_NAME: event, GITHUB_OUTPUT: output } });
    assert.equal(result.status, 0, result.stderr);
    return fs.readFileSync(output, 'utf8') === 'text_only=true\n';
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

test('only a pull request of text that no test reads skips the Windows tests', () => {
  const text = { 'CLAUDE.md': 'a\n', 'docs/adr/0009-new.md': 'a\n' };
  assert.equal(textOnly(text), true);
  assert.equal(textOnly(text, 'push'), false);
  assert.equal(textOnly({ ...text, 'scripts/tool.py': 'raise SystemExit(1)\n' }), false);
  assert.equal(textOnly({ 'README.md': 'a\n' }), false, 'tests read README.md');
  assert.equal(textOnly({ 'docs/adr/tool.py': 'pass\n', 'scripts/tool.py': null }), false, 'a moved script');
  assert.equal(textOnly({ 'docs/adr/tool.md': 'pass\n', 'scripts/tool.py': null }), false, 'a script renamed to text');
  assert.equal(textOnly({}), false, 'an empty change');
});

test('the Windows test step runs unless the change is only text', () => {
  const step = steps.find(item => item.run?.includes('tests.ci_shard'));
  assert.equal(step.if, "steps.scope.outputs.text_only != 'true'");
  assert.equal(step['continue-on-error'], undefined);
  assert.equal(scope['continue-on-error'], undefined);
});
