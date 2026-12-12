import test from "node:test";
import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

const root = fileURLToPath(new URL("../", import.meta.url));

test("Codex session setup restores a clone once and preserves its selected runtime", (t) => {
  const dir = mkdtempSync(join(tmpdir(), "path session "));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const project = join(dir, "project");
  const home = join(dir, "home");
  const env = { ...process.env, HOME: home, USERPROFILE: home };
  delete env.GSD_PATH_CODEX_SETUP;
  execFileSync("git", ["init", "-q", project], { env });
  const hooks = JSON.parse(readFileSync(join(root, "hooks/hooks.json"), "utf8")).hooks;
  const command = hooks.SessionStart[0].hooks[0].command;
  const match = /^node "\$\{PLUGIN_ROOT\}\/(.+)"$/.exec(command);
  assert.ok(match);
  const script = match[1];
  const session = () => spawnSync(process.execPath, [join(root, script)],
    { cwd: project, env, encoding: "utf8" });
  const start = () => {
    const result = session();
    assert.equal(result.status, 0, result.stderr);
  };
  const path = (...parts) => join(project, ...parts);
  const declaration = path(".gsd-path/runtime.json");
  env.GSD_PATH_CODEX_SETUP = "1";
  start();
  delete env.GSD_PATH_CODEX_SETUP;
  assert.ok(!existsSync(declaration));
  execFileSync(process.execPath, [join(root, "scripts/install.mjs"), "--hooks-init", "--codex",
    "--project", project], { env });
  const before = readFileSync(declaration, "utf8");
  const runtime = join(home, ".gsd-path/runtimes", JSON.parse(before).digest);
  const settings = path(".codex/hooks.json");
  rmSync(runtime, { recursive: true });
  rmSync(settings);
  start();
  assert.ok(!existsSync(runtime));
  env.GSD_PATH_CODEX_SETUP = "1";
  start();
  start();
  assert.ok(existsSync(join(runtime, "pipeline_state.py")));
  assert.equal(JSON.parse(readFileSync(settings, "utf8")).hooks.PreToolUse.length, 1);
  assert.equal(readFileSync(declaration, "utf8"), before);
  assert.ok(!existsSync(path(".project")));
  writeFileSync(declaration, before.replace(JSON.parse(before).digest, "0".repeat(64)));
  assert.notEqual(session().status, 0);
  assert.equal(JSON.parse(readFileSync(declaration, "utf8")).digest, "0".repeat(64));
});
