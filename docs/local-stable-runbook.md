# Maintained local claude-mem — HAR-977

Baseline: upstream v13.24.1. Local release: 13.24.2-local.2. Runtime provider: Claude CLI/OAuth, Sonnet 4.5. Both Claude and Codex feed one shared worker on 127.0.0.1:37777. This background inference uses the Claude subscription, including when the foreground client is Codex.

The local release keeps durable memory-session foreign keys intact across SDK recycle/startup, and preserves work on startup failures. It restores evidence grounding and explicit observation skips, ignores init-only completion claims, removes model-based oversized-field condensation, and refreshes/ expires quota windows. Tool fields retain bounded head/tail excerpts with explicit elision; omitted text must not be inferred. Actual observation/summary inference still costs usage and real provider limits still pause capture.

## Installation identity and updates

The durable source is /home/sk/development/tools/claude-mem on local/stable. The installed marketplace and both plugin caches must match the deployment receipt in ~/.local/state/claude-mem-maintenance/deployment.json. Run `node scripts/audit-local-install.cjs` from the source checkout. The receipt records the source commit, worker hash, version, and installed paths; drift is a nonzero failure with an actionable message.

The daily systemd timer now audits only. It does not fetch, rebase, push, install, restart, or call a model. Its user units are tracked in `ops/local-maintenance/systemd/` (HAR-1310). The service runs node from the published runtime `~/.local/share/node-runtime/current/bin` (dotfiles `node-runtime.sh`), never a versioned `~/.nvm` path. Installing them is owner-run: copy both files to `~/.config/systemd/user/`, then `systemctl --user daemon-reload`. Take them from `origin/local/stable` (`git -C /home/sk/development/tools/claude-mem show origin/local/stable:<path>`), not from the working tree: the source checkout stays at the commit in the deployment receipt until the next deployment, and moving it alone makes the daily audit fail with `source Git commit mismatch`. The `--check` wrapper `~/.local/bin/claude-mem-local-maintain` is tracked as `ops/local-maintenance/claude-mem-local-maintain` and also runs the published runtime; HAR-1311 installs it over the untracked copy, which still names v24.13.0. It refuses every argument other than `--check` with exit 64. Unattended upstream updates are disabled. Do not run the old `claude-mem-local-maintain --apply` flow. The earlier deployed-commit marker alone was insufficient evidence: upstream overwrote the installed files while it still named the old personal commit.

Adopting upstream is an explicit maintenance task:

1. Create an isolated candidate from local/stable, select a released upstream tag, and reconcile source changes. Rebuild generated files after resolving source conflicts; do not resolve bundle conflicts by blindly choosing upstream bytes.
2. Run worker, SDK, provider, audit and integration tests; run root/viewer type checks; build. Review grounding, payload bounds, quota freshness and worker resolution together.
3. Give the local patch a coherent version in package/plugin/marketplace manifests. The hook resolver prefers a normal release over a prerelease at the same numeric version, so the first local patch uses 13.24.2-local.1 to outrank upstream 13.24.1. Codex build metadata is only a reinstall cachebuster.
4. Back up installation metadata/settings and the current receipt; use SQLite's backup API for a consistent database snapshot if needed. This upstream baseline holds its active observation queue in RAM: the legacy SQLite pending_messages table is not that queue. Normally wait for /api/processing-status queueDepth=0 before restarting. If a broken worker cannot drain, first preserve the original Claude/Codex transcripts and identify the pending interval for controlled recovery. A SQLite backup alone does not preserve in-flight work. Preserve quota cooldowns.
5. Install the reviewed build to the marketplace and Claude cache, reinstall Codex from its confirmed local marketplace, and ensure automatic upstream updates remain disabled. Check every installed worker hash and manifest before restart.
6. Restart through the worker API. Verify the new PID/version/readiness, successful post-deployment observation capture and retrieval, and no new condensation calls. Only then replace the deployment receipt and update HAR-977/provider records.

## Building and activating a local release (HAR-1320, 2026-12-06)

The repository has no root lockfile, so a plain `npm install` resolves whatever is newest and the bundles change with it. The committed bundles of 13.32.1-local.1 and local.2 were built on the dependency set of 2026-10-06 (`@anthropic-ai/claude-agent-sdk` 0.3.291, `posthog-node` 5.55.0). To change only what the source changes:

1. In a worktree of `origin/local/stable`, run `npm install --no-audit --no-fund --before=2026-10-06T12:00:00Z`.
2. Control first: at the commit in the deployment receipt, `npm run build` must reproduce the committed `plugin/scripts/worker-service.cjs` byte for byte. On 2026-12-06 it did (sha256 `d533fa74…`); an install without `--before` did not (3.60 MB against 3.34 MB).
3. Set the new version in `package.json`, `.claude-plugin/marketplace.json`, `.grok-plugin/plugin.json` and `openclaw/openclaw.plugin.json`; `npm run build` syncs the other manifests. Commit source, manifests and bundles through a pull request.
4. Moving to a newer dependency set is its own reviewed change, not a side effect of a release.

Activation uses `ops/local-maintenance/claude-mem-activate-release.py --version V --commit <full SHA of origin/local/stable>`:

- `--check` is read-only and prints every precondition.
- `--stage` fetches the commit, archives the receipt, settings and registries, and builds both new plugin roots inside `~/.local/state/claude-mem-maintenance/backups/release-V-<time>/`. It does not touch the live installation.
- `--apply` is the restart window. It refuses unless `PROVIDER-STATE.md` has a heading with the version and the words "restart decision", and unless the queue is idle (`queueDepth` 0, not processing, no parked sessions). It snapshots the database, moves the roots into place, advances the marketplace and source checkouts, stops the old worker through its API and starts the new one. A failure after the first move rolls back and restarts the old worker.
- `--finalize` runs after the new worker has saved an observation: it checks capture and the Codex hooks, installs the receipt, runs the audit and records the deployment.

`claude-mem-adopt-candidate.sh` remains the record of the 13.32.1-local.1 upstream adoption; its branch and version names are specific to that run.

## Settings the install must carry

Upstream made the quota guard's per-window thresholds settings (#4396) and ships `CLAUDE_MEM_QUOTA_THRESHOLD_SEVEN_DAY` at `0.93`. The local contract is a 95% weekly reserve, so the host's `~/.claude-mem/settings.json` must set `CLAUDE_MEM_QUOTA_THRESHOLD_SEVEN_DAY=0.95` at install time, as a string or a JSON number. The source no longer overrides the default: it is configuration, read on every guard decision, and a fresh install or a settings reset silently drops back to 93%. Verify with `shouldAbortForQuota` on a 94% weekly reading (it must continue) and check the setting after every deployment, next to the receipt audit.

## Rollback

Keep the prior reviewed source commit and deployment receipt. Restore its generated plugin bytes and matching installation manifests through the same installation procedure, then restart. Restore installation metadata from the saved backup only when paths and bytes have also been restored. Do not restore an old database over new observations or clear the queue to make health look green. The original upstream 13.24.1 cache is a diagnostic fallback and still contains the quota/condensation defects; prefer a prior verified local stable release once one exists.

## Operational checks

`GET /api/health` must report the receipt's version and one initialized worker. `/api/processing-status` describes the active RAM queue; SQLite pending_messages rows are legacy work and must not be reported as the current buffer. A successful HTTP health response alone does not prove memory capture: check a new observation row and retrieve it through search. Generic stream failures pause with buffered work retained during the process lifetime; there is no automatic retry loop. The next normal ingest may resume it.

For quota pauses compare the newest unified windows and timestamps, rather than an old isolated utilization reading. Real exhaustion requires waiting for reset; restarting is not a way to bypass it. The stale snapshot defect fixed here was different: its expired window continued to block healthy usage. Persisted cooldown state is preserved during deployment.

Code/tests and a short live canary establish the repaired behavior; they do not prove multi-day reliability or an exact subscription savings percentage. Continue checking the read-only audit and useful observation output during ordinary use.
