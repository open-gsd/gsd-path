// The plugin can be enabled globally. Only restore an explicitly selected
// project runtime, and let the existing installer own the guard and Git hooks.
import { execFileSync } from "node:child_process";
import { existsSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

const project = process.cwd();
if (process.env.GSD_PATH_CODEX_SETUP === "1" && existsSync(join(project, ".gsd-path/runtime.json"))) {
  const installer = fileURLToPath(new URL("./install.mjs", import.meta.url));
  for (const args of [["--runtime-restore"], ["--hooks-init", "--codex"]]) {
    execFileSync(process.execPath, [installer, ...args, "--project", project], {
      stdio: ["ignore", "ignore", "inherit"],
    });
  }
}
