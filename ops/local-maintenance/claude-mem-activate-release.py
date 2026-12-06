#!/usr/bin/env python3
"""claude-mem-activate-release.py — activate a merged local/stable release on this host.

Generalises the one-off script that activated 13.32.1-local.2 (2026-11-19). The
release commit must already be the tip of origin/local/stable, with its bundles
and version committed.

  --check     read-only. Prints PASS/FAIL for every precondition. Writes nothing.
  --stage     prepares, without touching the live installation: fetches the
              commit, archives the receipt/settings/registries, and builds both
              new plugin roots inside the archive directory. Safe to repeat.
  --apply     the restart window. Needs a staged archive, a recorded decision in
              PROVIDER-STATE.md and an idle queue. Snapshots the database, moves
              the roots into place, advances the marketplace and source
              checkouts, stops the old worker through its API, starts the new
              one and writes a pending receipt. Rolls back on failure.
  --finalize  after the new worker has captured something: verifies capture and
              the Codex hooks, installs the receipt, runs the audit and records
              the deployment in PROVIDER-STATE.md.

  --version V --commit SHA   required with every mode.
  --queue-wait-min N         --apply only: wait up to N minutes for an idle
                             queue (default 0: refuse at once if not idle).

The decision gate: --apply refuses unless PROVIDER-STATE.md has a heading line
that contains the version and the words "restart decision", for example
  ## 2026-12-06 — 13.32.1-local.3 restart decision (HAR-1320)
Exit codes: 0 ok, 1 a precondition or step failed, 2 usage, 3 not ready yet.
"""
import argparse, datetime, fcntl, hashlib, json, os, re, shutil, sqlite3, subprocess, sys, time, urllib.request
from pathlib import Path

HOME = Path.home()
STATE = HOME / '.local/state/claude-mem-maintenance'
RECEIPT = STATE / 'deployment.json'
DATA = HOME / '.claude-mem'
SETTINGS = DATA / 'settings.json'
DB = DATA / 'claude-mem.db'
PROVIDER_STATE = DATA / 'PROVIDER-STATE.md'
REGISTRY = HOME / '.claude/plugins/installed_plugins.json'
KNOWN = HOME / '.claude/plugins/known_marketplaces.json'
CLAUDE_SETTINGS = HOME / '.claude/settings.json'
CODEX_CONFIG = HOME / '.codex/config.toml'
API = os.environ.get('CLAUDE_MEM_WORKER_URL', 'http://127.0.0.1:37777').rstrip('/') + '/api/'
THRESHOLD_KEY, THRESHOLD_VALUE = 'CLAUDE_MEM_QUOTA_THRESHOLD_SEVEN_DAY', 0.95
VERIFIED_FILES = ('scripts/worker-service.cjs', 'scripts/context-generator.cjs', 'hooks/codex-hooks.json')


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def say(msg):
    print(msg, flush=True)


def run(*args, **kw):
    return subprocess.check_output(args, **kw).decode().strip()


def git(repo, *args):
    return run('git', '-C', str(repo), *args)


def blob(src, commit, rel):
    return subprocess.check_output(['git', '-C', str(src), 'show', f'{commit}:{rel}'])


def sha(data):
    return hashlib.sha256(data).hexdigest()


def api_get(route, timeout=6):
    with urllib.request.urlopen(API + route, timeout=timeout) as r:
        return json.load(r)


def queue():
    q = api_get('processing-status')
    return q, (q.get('queueDepth') == 0 and not q.get('isProcessing') and not q.get('parkedSessions'))


def write_json(path, data, mode=None):
    tmp = path.with_name(path.name + f'.tmp.{os.getpid()}')
    tmp.write_text(json.dumps(data, indent=2) + '\n')
    os.chmod(tmp, mode if mode is not None else (path.stat().st_mode & 0o777 if path.exists() else 0o600))
    os.replace(tmp, path)


def decision_recorded(version):
    if not PROVIDER_STATE.exists():
        return False
    pat = re.compile(r'^## .*' + re.escape(version) + r'.*restart decision', re.I)
    return any(pat.search(line) for line in PROVIDER_STATE.read_text().splitlines())


class Release:
    def __init__(self, version, commit):
        self.version, self.commit = version, commit
        self.old = json.loads(RECEIPT.read_text())
        self.src = Path(self.old['sourceRoot'])
        self.roots = {k: Path(p) for k, p in self.old['installationRoots'].items()}
        self.market = self.roots['marketplace'].parent
        self.new = {k: self.roots[k].parent / version for k in ('claude', 'codex')}
        self.archive_glob = f'release-{version}-*'

    def archive(self):
        found = sorted(p for p in (STATE / 'backups').glob(self.archive_glob) if (p / 'manifest.json').exists())
        for p in reversed(found):
            m = json.loads((p / 'manifest.json').read_text())
            if m.get('commit') == self.commit and m.get('status') in ('staged', 'applied'):
                return p, m
        return None, None

    def has_commit(self, repo=None):
        return subprocess.call(['git', '-C', str(repo or self.src), 'cat-file', '-e', self.commit + '^{commit}'],
                               stderr=subprocess.DEVNULL) == 0

    def can_fast_forward(self, repo):
        return self.has_commit(repo) and subprocess.call(
            ['git', '-C', str(repo), 'merge-base', '--is-ancestor', 'HEAD', self.commit], stderr=subprocess.DEVNULL) == 0

    # ---- preconditions ------------------------------------------------------
    def check(self, for_apply=False):
        fails = []

        def row(ok, name, detail, required=True):
            say(f"{'PASS' if ok else ('FAIL' if required else 'INFO')} {name:<24} {detail}")
            if not ok and required:
                fails.append(name)

        old = self.old
        try:
            h = api_get('health')
            row(h.get('status') == 'ok' and h.get('version') == old['version'] and h.get('pid') == old.get('workerPid'),
                'live-worker', f"status={h.get('status')} version={h.get('version')} pid={h.get('pid')} receipt={old['version']}/{old.get('workerPid')}")
        except OSError as e:
            row(False, 'live-worker', f'unreachable: {e}')
        for name, repo in (('source-checkout', self.src), ('marketplace-checkout', self.market)):
            head, dirty = git(repo, 'rev-parse', 'HEAD'), git(repo, 'status', '--porcelain')
            row(head == old['commit'] and not dirty, name, f"HEAD {head[:9]} receipt {old['commit'][:9]} dirty={bool(dirty)}")
        remote = run('git', '-C', str(self.src), 'ls-remote', 'origin', 'refs/heads/local/stable').split()[0]
        row(remote == self.commit, 'remote-tip', f'origin/local/stable {remote[:9]} expected {self.commit[:9]}')
        if self.has_commit():
            v = json.loads(blob(self.src, self.commit, 'package.json'))['version']
            pv = json.loads(blob(self.src, self.commit, 'plugin/package.json'))
            ov = json.loads(blob(self.src, old['commit'], 'plugin/package.json'))
            row(v == self.version and pv['version'] == self.version, 'release-version', f"package.json {v}, plugin {pv['version']}")
            row(pv.get('dependencies') == ov.get('dependencies'), 'plugin-dependencies',
                'unchanged, so the installed node_modules carry over' if pv.get('dependencies') == ov.get('dependencies')
                else 'changed: this script copies node_modules and cannot install new ones')
        else:
            row(False, 'release-version', f'commit {self.commit[:9]} not fetched yet; --stage fetches it', required=for_apply)
        # --apply fast-forwards both checkouts; each needs the commit in its own object store.
        for name, repo in (('source-fast-forward', self.src), ('marketplace-fast-forward', self.market)):
            ok = self.can_fast_forward(repo)
            row(ok, name, f'HEAD can fast-forward to {self.commit[:9]}' if ok
                else f'commit {self.commit[:9]} missing or not ahead of HEAD; --stage fetches it', required=for_apply)
        for kind, final in self.new.items():
            row(not final.exists(), f'new-{kind}-root-free', str(final))
        try:
            s = json.loads(SETTINGS.read_text())
            thr = s.get(THRESHOLD_KEY, (s.get('env') or {}).get(THRESHOLD_KEY))
            row(thr is not None and float(thr) == THRESHOLD_VALUE, 'settings-threshold', f'{THRESHOLD_KEY}={thr}')
        except (OSError, ValueError) as e:
            row(False, 'settings-threshold', f'settings unreadable: {e}')
        try:
            au = json.loads(KNOWN.read_text()).get('thedotmack', {}).get('autoUpdate')
            row(au is False, 'marketplace-autoupdate', f'known_marketplaces thedotmack.autoUpdate={au}')
        except (OSError, ValueError) as e:
            row(False, 'marketplace-autoupdate', f'unreadable: {e}')
        need = DB.stat().st_size * 2 if DB.exists() else 0
        free = shutil.disk_usage(STATE).free
        row(free > need, 'backup-headroom', f'need {need >> 20} MiB, free {free >> 20} MiB')
        archive, _ = self.archive()
        row(archive is not None, 'staged-archive', str(archive) if archive else 'none; run --stage', required=for_apply)
        row(decision_recorded(self.version), 'restart-decision',
            'recorded in PROVIDER-STATE.md' if decision_recorded(self.version)
            else f'no "## … {self.version} … restart decision" heading in {PROVIDER_STATE}', required=for_apply)
        try:
            q, idle = queue()
            row(idle, 'queue-idle', json.dumps(q), required=False)
        except OSError as e:
            row(False, 'queue-idle', f'unreachable: {e}', required=False)
        say('')
        say('check: all required preconditions hold' if not fails else f"check: {len(fails)} failed: {' '.join(fails)}")
        return not fails

    # ---- stage --------------------------------------------------------------
    def stage(self):
        # Fetch only: no checkout moves here. The marketplace clone has its own object store.
        for repo in (self.src, self.market):
            if not self.has_commit(repo):
                git(repo, 'fetch', '--no-tags', 'origin', 'local/stable')
        archive, _ = self.archive()
        if archive:
            self.verify_stage(archive)
            say(f'already staged and verified: {archive}')
            return archive
        git(self.src, 'fetch', '--no-tags', 'origin', 'local/stable')
        if git(self.src, 'rev-parse', 'origin/local/stable') != self.commit:
            raise SystemExit(f'origin/local/stable is not {self.commit}')
        old, oldtip = self.old, self.old['commit']
        pkgs = [json.loads(blob(self.src, rev, 'plugin/package.json')) for rev in (oldtip, self.commit)]
        if pkgs[0].get('dependencies') != pkgs[1].get('dependencies') or pkgs[1]['version'] != self.version:
            raise SystemExit('plugin dependencies changed or version mismatch; see --check')
        archive = STATE / 'backups' / f"release-{self.version}-{datetime.datetime.now(datetime.timezone.utc):%Y%m%dT%H%M%SZ}"
        archive.mkdir(mode=0o700, parents=True)
        for f in (RECEIPT, SETTINGS, REGISTRY, KNOWN, CODEX_CONFIG, CLAUDE_SETTINGS, DATA / 'quota-cooldown.json'):
            if f.exists():
                shutil.copy2(f, archive / (f.parent.name + '--' + f.name))
        status = git(self.src, 'diff', '--name-status', '--no-renames', oldtip, self.commit, '--', 'plugin').splitlines()
        for kind in ('claude', 'codex'):
            stage = archive / f'{kind}-stage'
            subprocess.run(['rsync', '-a', '--exclude=/.in_use', '--exclude=/.orphaned_at', f'{self.roots[kind]}/', f'{stage}/'], check=True)
            for line in status:
                st, rel = line.split('\t', 1)
                p = stage / Path(rel).relative_to('plugin')
                if st == 'D':
                    p.unlink(missing_ok=True)
                    continue
                if p.is_symlink():
                    raise SystemExit(f'{p} is a symlink in the installed root')
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(blob(self.src, self.commit, rel))
                mode = git(self.src, 'ls-tree', self.commit, rel).split()[0]
                os.chmod(p, 0o755 if mode == '100755' else 0o644)
        write_json(archive / 'manifest.json', {'status': 'staged', 'version': self.version, 'commit': self.commit,
                                               'oldVersion': old['version'], 'oldCommit': oldtip, 'stagedAt': now(),
                                               'changedPluginFiles': status}, 0o600)
        self.verify_stage(archive)
        say(f'staged and verified: {archive}')
        return archive

    def verify_stage(self, archive):
        deps = json.loads(blob(self.src, self.commit, 'plugin/package.json')).get('dependencies', {})
        for kind in ('claude', 'codex'):
            stage = archive / f'{kind}-stage'
            if json.loads((stage / 'package.json').read_text())['version'] != self.version:
                raise SystemExit(f'{stage}: wrong version')
            missing = [d for d in deps if not (stage / 'node_modules' / d).exists()]
            if missing:
                raise SystemExit(f'{stage}: missing dependencies {missing}')
            for rel in VERIFIED_FILES:
                if sha((stage / rel).read_bytes()) != sha(blob(self.src, self.commit, 'plugin/' + rel)):
                    raise SystemExit(f'{stage}/{rel}: bytes differ from the release commit')
            if os.stat(stage).st_dev != os.stat(self.new[kind].parent).st_dev:
                raise SystemExit(f'{stage} is on another filesystem than {self.new[kind].parent}; rename would not be atomic')
        if any(p.is_symlink() for p in (archive / 'codex-stage').rglob('*') if 'node_modules' not in p.parts):
            raise SystemExit('codex stage contains a symlink outside node_modules')

    # ---- apply --------------------------------------------------------------
    def apply(self, wait_min):
        if not self.check(for_apply=True):
            return 1
        archive, manifest = self.archive()
        if manifest['status'] != 'staged':
            raise SystemExit(f"archive {archive} has status {manifest['status']}; nothing to apply")
        self.verify_stage(archive)
        lock = (STATE / 'maintenance.lock').open('a')
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        deadline = time.time() + wait_min * 60
        while True:
            q, idle = queue()
            if idle:
                break
            if time.time() >= deadline:
                say(f'queue not idle ({json.dumps(q)}); nothing was changed')
                return 3
            time.sleep(15)
        say('queue idle; snapshotting the database')
        snap = archive / 'claude-mem.db'
        with sqlite3.connect(f'file:{DB}?mode=ro', uri=True) as srcdb, sqlite3.connect(snap) as dst:
            srcdb.backup(dst)
            if dst.execute('pragma quick_check').fetchone()[0] != 'ok':
                raise SystemExit('snapshot quick_check failed; nothing was changed')
            baseline = dst.execute('select max(id) from observations').fetchone()[0]
        prev = api_get('health')
        old, oldtip, moved = self.old, self.old['commit'], []
        try:
            for kind, final in self.new.items():
                (archive / f'{kind}-stage').rename(final)
                moved.append(('root', kind))
            for repo in (self.market, self.src):
                git(repo, 'merge', '--ff-only', self.commit)
                moved.append(('repo', repo))
            reg = json.loads(REGISTRY.read_text())
            entry = next(x for x in reg['plugins']['claude-mem@thedotmack'] if x['scope'] == 'user')
            if Path(entry['installPath']) != self.roots['claude']:
                raise RuntimeError(f"registry installPath is {entry['installPath']}, not the receipt's Claude root")
            entry.update(installPath=str(self.new['claude']), version=self.version, gitCommitSha=self.commit, lastUpdated=now())
            write_json(REGISTRY, reg)
            moved.append(('registry', None))
            say('release registered; waiting for an idle queue before the stop')
            for _ in range(120):
                q, idle = queue()
                if idle:
                    break
                time.sleep(2)
            else:
                raise RuntimeError(f'queue refilled and did not settle in 4 minutes: {json.dumps(q)}')
            boundary = now()
            with urllib.request.urlopen(urllib.request.Request(API + 'admin/shutdown', method='POST', data=b''), timeout=10) as r:
                if r.status not in (200, 202):
                    raise RuntimeError(f'shutdown returned {r.status}')
            moved.append(('worker', None))
            for _ in range(90):
                if not Path('/proc', str(prev['pid'])).exists():
                    break
                time.sleep(1)
            else:
                raise RuntimeError(f"old worker PID {prev['pid']} did not exit")
            health = self.start_worker(self.new['claude'], self.version)
            if health['pid'] == prev['pid'] or Path(health['workerPath']) != self.new['claude'] / 'scripts/worker-service.cjs':
                raise RuntimeError(f'unexpected new worker identity: {health}')
        except Exception as e:  # noqa: BLE001 - every failure after the first rename rolls back
            self.rollback(archive, moved, prev, str(e))
            return 1
        rec = dict(old)
        newroots = {**{k: str(p) for k, p in self.roots.items()}, **{k: str(p) for k, p in self.new.items()}}
        rec.update(version=self.version, commit=self.commit, activatedAt=boundary, workerPid=health['pid'],
                   previousWorkerPid=prev['pid'], workerPidObservedAt=now(), installationRoots=newroots,
                   workerSha256=sha((self.new['claude'] / 'scripts/worker-service.cjs').read_bytes()),
                   contextGeneratorSha256=sha((self.new['claude'] / 'scripts/context-generator.cjs').read_bytes()),
                   rollbackArchive=str(archive), previousReceipt=str(archive / (RECEIPT.parent.name + '--' + RECEIPT.name)),
                   recovery={'status': 'queue-drained-at-boundary', 'queueDepthAtShutdown': 0, 'boundary': boundary},
                   verification={'at': now(), 'health': health, 'captureVerified': False, 'preShutdownMaxObservationId': baseline})
        rec['workerPidHistory'] = [*old.get('workerPidHistory', []), {'pid': prev['pid'], 'endedBy': f'API shutdown for {self.version} deployment', 'endedAt': boundary}]
        write_json(archive / 'pending-receipt.json', rec, 0o600)
        manifest.update(status='applied', appliedAt=boundary, newWorkerPid=health['pid'], baselineObservationId=baseline)
        write_json(archive / 'manifest.json', manifest, 0o600)
        say(f"new worker ready: pid {health['pid']} version {health['version']}; last observation before the stop {baseline}")
        say('run --finalize once a new observation has been captured')
        return 0

    def start_worker(self, root, version):
        env = dict(os.environ, PATH=f"{HOME}/.bun/bin:{HOME}/.local/bin:" + os.environ.get('PATH', ''))
        unit = 'claude-mem-worker-' + re.sub(r'[^A-Za-z0-9]', '', version) + f'-{os.getpid()}-{int(time.time())}'
        subprocess.run(['systemd-run', '--user', '--scope', '--collect', f'--unit={unit}',
                        shutil.which('bun', path=env['PATH']), str(root / 'scripts/worker-service.cjs'), 'start'],
                       env=env, timeout=90, check=True)
        for _ in range(100):
            try:
                h = api_get('health')
                if h.get('version') == version and h.get('initialized') and h.get('mcpReady') and h.get('status') == 'ok':
                    return h
            except OSError:
                pass
            time.sleep(1)
        raise RuntimeError(f'worker from {root} did not become ready as {version}')

    def rollback(self, archive, moved, prev, why):
        say(f'ROLLBACK: {why}')
        old = self.old
        if ('worker', None) in moved:
            try:
                urllib.request.urlopen(urllib.request.Request(API + 'admin/shutdown', method='POST', data=b''), timeout=10)
                time.sleep(5)
            except OSError:
                pass
        if ('registry', None) in moved:
            shutil.copy2(archive / (REGISTRY.parent.name + '--' + REGISTRY.name), REGISTRY)
            say('restored installed_plugins.json')
        for what, item in moved:
            if what == 'repo':
                git(item, 'reset', '-q', '--hard', old['commit'])
                say(f"reset {item} to {old['commit'][:9]}")
        for what, kind in moved:
            if what == 'root' and self.new[kind].exists():
                self.new[kind].rename(archive / f'{kind}-failed')
                say(f'moved the new {kind} root to {archive}/{kind}-failed')
        if ('worker', None) in moved:
            try:
                h = self.start_worker(self.roots['claude'], old['version'])
                say(f"old worker restarted: pid {h['pid']} version {h['version']}")
            except Exception as e:  # noqa: BLE001
                say(f"OLD WORKER DID NOT RESTART ({e}); start it by hand: bun {self.roots['claude']}/scripts/worker-service.cjs start")
        m = json.loads((archive / 'manifest.json').read_text())
        m.update(status='rolled-back', rollbackReason=why, rolledBackAt=now())
        write_json(archive / 'manifest.json', m, 0o600)
        say(f'rolled back; the receipt was not changed. Archive: {archive}')

    # ---- finalize -----------------------------------------------------------
    def finalize(self):
        archive, manifest = self.archive()
        if not archive or manifest['status'] != 'applied':
            raise SystemExit('no applied archive for this release')
        pending = json.loads((archive / 'pending-receipt.json').read_text())
        h = api_get('health')
        if h.get('version') != self.version or h.get('status') != 'ok':
            raise SystemExit(f'live worker is not a healthy {self.version}: {h.get("version")} {h.get("status")}')
        with sqlite3.connect(f'file:{DB}?mode=ro', uri=True) as db:
            newest = db.execute('select max(id) from observations').fetchone()[0]
        if not newest or newest <= manifest['baselineObservationId']:
            say(f"no observation newer than {manifest['baselineObservationId']} yet; retry later")
            return 3
        say(f"capture verified: observation {newest} > {manifest['baselineObservationId']}")
        hooks = self.codex_hooks(Path(pending['installationRoots']['codex']))
        pending['workerPid'], pending['workerPidObservedAt'] = h['pid'], now()
        pending['verification'].update(captureVerified=True, firstNewObservationId=newest, codexHooks=hooks, finalizedAt=now())
        write_json(RECEIPT, pending)
        audit = subprocess.run(['node', str(self.src / 'scripts/audit-local-install.cjs')], capture_output=True, text=True)
        say((audit.stdout + audit.stderr).strip()[-600:])
        if audit.returncode != 0:
            say('AUDIT FAILED: the receipt is installed; fix the reported drift before recording the deployment')
            return 1
        entry = (f"## {datetime.datetime.now().astimezone():%Y-%m-%d %H:%M %Z} — {self.version} deployed\n\n"
                 f"Activated commit {self.commit} with the live queue drained. Worker {pending['previousWorkerPid']} handed over to {h['pid']}. "
                 f"Observation #{newest} was saved after the restart. Codex hooks: {hooks}. The installation audit passed. "
                 f"Rollback archive: {archive}.\n\n---\n\n")
        tmp = PROVIDER_STATE.with_name(PROVIDER_STATE.name + f'.tmp.{os.getpid()}')
        tmp.write_text(entry + PROVIDER_STATE.read_text())
        os.chmod(tmp, PROVIDER_STATE.stat().st_mode & 0o777)
        os.replace(tmp, PROVIDER_STATE)
        manifest.update(status='finalized', finalizedAt=now())
        write_json(archive / 'manifest.json', manifest, 0o600)
        say('receipt installed, audit passed, PROVIDER-STATE.md updated')
        return 0

    def codex_hooks(self, root):
        """Read-only: the claude-mem Codex hooks must be enabled, trusted and served from the new root."""
        p = subprocess.Popen(['codex', 'app-server'], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)

        def rpc(i, method, params):
            p.stdin.write(json.dumps({'id': i, 'method': method, 'params': params}) + '\n')
            p.stdin.flush()
            for line in p.stdout:
                d = json.loads(line)
                if d.get('id') == i:
                    if 'error' in d:
                        raise RuntimeError(str(d['error']))
                    return d['result']
            raise RuntimeError('codex app-server closed its output')
        try:
            rpc(1, 'initialize', {'clientInfo': {'name': 'deployment-audit', 'version': '1'}, 'capabilities': {'experimentalApi': True}})
            p.stdin.write(json.dumps({'method': 'initialized'}) + '\n')
            p.stdin.flush()
            data = rpc(2, 'hooks/list', {'cwds': [str(self.src)]})['data'][0]
        finally:
            p.terminate()
            p.wait(timeout=5)
        hooks = [x for x in data['hooks'] if x.get('pluginId') == 'claude-mem@claude-mem-local']
        bad = [x['key'] for x in hooks if not x['enabled'] or x['trustStatus'] != 'trusted' or not Path(x['sourcePath']).is_relative_to(root)]
        if data.get('errors') or not hooks or bad:
            raise SystemExit(f"Codex hooks need attention before finalizing: errors={data.get('errors')} count={len(hooks)} not-ok={bad}. "
                             'Open Codex, review and trust the claude-mem hooks, then rerun --finalize.')
        return f'{len(hooks)} enabled and trusted from {root}'


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    for m in ('check', 'stage', 'apply', 'finalize'):
        mode.add_argument('--' + m, action='store_true')
    ap.add_argument('--version', required=True)
    ap.add_argument('--commit', required=True)
    ap.add_argument('--queue-wait-min', type=int, default=0)
    a = ap.parse_args()
    if not re.fullmatch(r'[0-9a-f]{40}', a.commit):
        ap.error('--commit must be a full 40-character SHA')
    if not RECEIPT.exists():
        say(f'no deployment receipt at {RECEIPT}')
        return 1
    rel = Release(a.version, a.commit)
    if a.check:
        return 0 if rel.check() else 1
    if a.stage:
        rel.stage()
        return 0
    if a.apply:
        return rel.apply(a.queue_wait_min)
    return rel.finalize()


if __name__ == '__main__':
    sys.exit(main())
