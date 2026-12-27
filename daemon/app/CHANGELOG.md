# Changelog: OpenGSD Path app

Changes to the desktop app in `daemon/app` and the monitor daemon it bundles.
The app has its own version and `app-v<version>` tags, separate from the
[npm package](../../CHANGELOG.md). Newest first.

## [Unreleased]

### Fixed
- Read the gsd-pi lock heartbeat beside linked project state and match Claude transcript usage to a recorded unit using the last line of each message.

## [0.1.4] - 2026-12-26

### Fixed
- Updated desktop app dependencies with security fixes.
- The app ships daemon 0.2.3 and replaces an older running daemon on startup.
- Re-probe a project after a commit, a worktree edit, a push of its bound branch, or a fetch of origin's default branch. The card cache used to watch only `.project` and `.gsd-path` mtimes, so a shipped milestone stayed on the pre-ship snapshot, including Refresh.
- Project polling no longer takes Git's optional index lock, so it cannot make an agent's `git add` or `git commit` fail with "index.lock: File exists".
- Report a runtime status that exceeds the probe timeout as "runtime status timed out after 10 s" instead of the generic unavailable reason, so a verified shipped milestone is no longer indistinguishable from a broken runtime.
- Release and framework update checks work when the daemon runs under a
  python.org macOS Python with no CA certificates installed. The daemon then
  also trusts the macOS system roots (`/etc/ssl/cert.pem`), unless
  `SSL_CERT_FILE` or `SSL_CERT_DIR` is set; certificate checks stay on.

## [0.1.3] - 2026-10-31

### Added
- The Projects board shows multi-repo projects. A coordinator card shows how
  many members it has and lists each member under it, with its marker and
  member-hook state and a link to its own card when its folder is watched. A
  watched member card shows which coordinator it belongs to. A members file
  that does not validate shows "Coordinator · members invalid", with the
  error on hover.
- A multi-repo project page has a "Repositories" section for the current
  milestone: tasks done per repository, each member's locked branch and
  base, and during ship each member's close state (Closing, or Integrated
  with its merge and tag). It is read-only.
- "Add member" on the project page joins a repository to the project as a
  multi-repo member: an existing checkout, or a new GitHub repository that
  the app creates and clones (private by default). "Browse…" picks the
  folder with the system dialog: the checkout itself, or for a new
  repository the parent folder to clone into. The confirm step says
  what is written, and for a new repository that the app cannot delete it.
  `members.py add` checks every rule, for example that members change only
  between milestones.
- Each member row on the project page has an integration selector and a
  Remove action. A mode change runs at once; Remove asks first and says
  what it deletes (the member marker and member hooks) and what stays
  (Path branches, tags, and finished milestones). `members.py` checks every
  rule.
- The Projects board lists gsd-pi (`.gsd/`) and gsd-core (`.planning/`)
  projects. A folder with more than one framework shows one card per
  framework, with a framework badge. These cards are read-only.
- gsd-core cards show their milestone, phase step (discuss, research, plan,
  execute, verify), plans as tasks, phases as waves, the milestone timeline,
  VERIFICATION and UAT results, and STATE.md concerns (amber).
- gsd-pi cards show their milestone, phase step, slices as waves, tasks,
  every milestone, assessments, the verification ledger, STATE.md blockers and
  the next command. They read `gsd.db` read-only, with a fallback to the older
  markdown layout.
- **History & files** lists `.planning` and `.gsd` records and opens a gsd-pi
  or gsd-core card at its own `STATE.md`. A `.gsd` folder that links into
  `~/.gsd/projects/` is followed; every other link is still refused.
- Cards that share a folder name their framework in the tray and the Stats
  scope list, and Stats keeps each card's time per phase apart. The phase chart
  of a gsd-pi or gsd-core card follows its own steps.
- The Skills page lists gsd-pi and gsd-core with their installed versions
  (gsd-core per agent host) and the latest release. **Check for updates** reads
  them too (a failed check shows its error next to the framework), the update
  banner names any that are behind, and **Update…** shows
  the commands and then runs each framework's own update.
- Settings → App has a **Language** choice next to Appearance: System,
  English, or Simplified Chinese. System follows the OS language (zh, zh-CN,
  zh-SG, zh-MY, and zh-Hans pick Simplified Chinese; zh-TW and zh-HK stay
  English). The tray popover follows the choice. Project content (artifact
  text, phase names, file paths, command output), the native tray menu, and
  the browser dashboard at :8765 stay in English.

### Fixed
- When the installer refuses a request (exit 2), the failure card says
  "installer refused the request" and "Nothing was changed." It no longer says
  "partial install" and "Some folders were changed", because the installer
  refuses before it writes anything.
- On macOS and Linux, when the app or `gsd-path-daemon install` finds a
  `~/.gsd-path/venv` made by another Python, it rebuilds the venv for the
  current Python. Before, the venv mixed two Pythons: each launch reinstalled
  the daemon but still ran the old one.
- The Tasks table no longer squeezes short columns, such as task ID and
  wave, to one character per line. Task file paths wrap at `/`.
- The app ships daemon 0.2.2, so it replaces an older running daemon
  when it starts.

## [0.1.2] - 2026-10-03

### Fixed
- Guard hooks **Refresh** and **Add guards** work on a project with the old
  runtime layout (`.gsd-path/runtime/`). The app migrates the runtime first, in
  the same click, in place of the error "legacy runtime requires
  --runtime-migrate before refresh". Migration changes only `.gsd-path` files
  and leaves them as an unstaged Git change to review.
- **Add guards** adds the guards for the agents that have GSD Path skills
  installed on this computer. With no agent installed, it changes nothing and
  tells you to install the skills for an agent first.

## [0.1.1] - 2026-10-03

### Changed
- macOS builds are signed with a Developer ID certificate and notarized by
  Apple, so macOS no longer shows "Apple could not verify OpenGSD Path". The
  app opens without an approval in Privacy & Security.

## [0.1.0] - 2026-10-02

First tester pre-release. Builds have no OS code signature.

### Added
- One app for macOS (Apple Silicon and Intel), Windows, and Linux, with a tray
  icon and a tray popover.
- Setup: checks for Python 3.9+ and Git and shows the fix when one is missing;
  picks coding agents, installs skills, and chooses watched folders.
- Move from the old tray apps: the first launch removes the old LaunchAgent,
  Startup shortcut, systemd unit, and Swift login item, and turns on launch at
  login only when each one is gone.
- Projects board and project page: phases, milestones, tasks, reviews, verify
  history, usage, files at any Git version, and full recorded evidence.
- Skills page: installed and latest version per agent, release picker,
  preview, install, update, and uninstall with a plan.
- Project setup: runtime update and restore, guard hooks, health check, member
  hooks, and member marker repair.
- Settings: updates, Path settings, monitoring, usage and prices, launch at
  login, appearance, logs, and a diagnostics report.
- Stats: tokens and cost per day, time per phase, tasks per wave, and verify
  history.
- Environment editor for a project's `.env` files: values masked, one value
  shown on request, and a diff before each save.
- Signed self-update: the app asks before it installs and refuses an update
  whose signature does not match.

### Security
- The monitor the app starts accepts changes only with a local token that
  never enters the app's web view.
- Skills install from the npm release only after its sha512 matches the
  registry.

### Known limits
- No coordinator and member rows on the projects board.
- "Add project", "Open in agent", and "Remove everything" are not built.
- The Swift menu-bar app and the browser dashboard still exist beside the app.
