import { afterEach, describe, expect, it } from 'bun:test';
import { spawnSync } from 'child_process';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from 'fs';
import { tmpdir } from 'os';
import { join } from 'path';

// ops/local-maintenance/claude-mem-activate-release.py against a throwaway HOME:
// a bare "origin", a source and a marketplace clone, two installed roots, a
// receipt and a stub worker API. Only --check, --stage and the --apply refusals
// run here; the restart itself needs systemd and a real worker.
const SCRIPT = join(import.meta.dir, '..', '..', 'ops', 'local-maintenance', 'claude-mem-activate-release.py');
const OLD = '1.0.0-local.1';
const NEW = '1.0.0-local.2';

const cleanups: Array<() => void> = [];
afterEach(() => {
  for (const fn of cleanups.splice(0)) fn();
});

function sh(cwd: string, ...args: string[]): string {
  const r = spawnSync(args[0], args.slice(1), { cwd, encoding: 'utf8' });
  if (r.status !== 0) throw new Error(`${args.join(' ')}: ${r.stderr}`);
  return r.stdout.trim();
}

function writeTree(root: string, version: string, worker: string): void {
  mkdirSync(join(root, 'plugin', 'scripts'), { recursive: true });
  mkdirSync(join(root, 'plugin', 'hooks'), { recursive: true });
  writeFileSync(join(root, 'package.json'), JSON.stringify({ version }));
  writeFileSync(join(root, 'plugin', 'package.json'), JSON.stringify({ version, dependencies: { dep: '1' } }));
  writeFileSync(join(root, 'plugin', 'scripts', 'worker-service.cjs'), worker);
  writeFileSync(join(root, 'plugin', 'scripts', 'context-generator.cjs'), 'ctx');
  writeFileSync(join(root, 'plugin', 'hooks', 'codex-hooks.json'), '{}');
}

interface Fixture {
  home: string;
  commit: string;
  oldCommit: string;
  claudeRoot: string;
  queue: { queueDepth: number; isProcessing: boolean; parkedSessions: number };
  run: (...args: string[]) => { status: number | null; out: string };
}

function fixture(): Fixture {
  const home = mkdtempSync(join(tmpdir(), 'claude-mem-activate-'));
  const origin = join(home, 'origin.git');
  const src = join(home, 'src');
  const market = join(home, '.claude/plugins/marketplaces/thedotmack');
  sh(home, 'git', 'init', '-q', '--bare', '-b', 'local/stable', origin);
  sh(home, 'git', 'clone', '-q', origin, src);
  const g = (...a: string[]) => sh(src, 'git', '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', ...a);
  g('checkout', '-q', '-b', 'local/stable');
  writeTree(src, OLD, 'old worker');
  g('add', '-A');
  g('commit', '-q', '-m', 'old');
  g('push', '-q', 'origin', 'local/stable');
  const oldCommit = g('rev-parse', 'HEAD');
  mkdirSync(join(home, '.claude/plugins/marketplaces'), { recursive: true });
  sh(home, 'git', 'clone', '-q', '-b', 'local/stable', origin, market);

  // The release lands on origin only: the source checkout stays on the receipt commit.
  const work = join(home, 'work');
  sh(home, 'git', 'clone', '-q', '-b', 'local/stable', origin, work);
  writeTree(work, NEW, 'new worker');
  const w = (...a: string[]) => sh(work, 'git', '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', ...a);
  w('commit', '-q', '-am', 'release');
  w('push', '-q', 'origin', 'local/stable');
  const commit = w('rev-parse', 'HEAD');

  const claudeRoot = join(home, '.claude/plugins/cache/thedotmack/claude-mem', OLD);
  const codexRoot = join(home, '.codex/plugins/cache/claude-mem-local/claude-mem', OLD);
  for (const root of [claudeRoot, codexRoot]) {
    mkdirSync(join(root, 'node_modules', 'dep'), { recursive: true });
    sh(home, 'cp', '-a', join(src, 'plugin') + '/.', root);
  }
  const state = join(home, '.local/state/claude-mem-maintenance');
  mkdirSync(join(state, 'backups'), { recursive: true });
  mkdirSync(join(home, '.claude-mem'), { recursive: true });
  writeFileSync(join(home, '.claude-mem/settings.json'), JSON.stringify({ CLAUDE_MEM_QUOTA_THRESHOLD_SEVEN_DAY: '0.95' }));
  writeFileSync(join(home, '.claude-mem/PROVIDER-STATE.md'), '# state\n');
  writeFileSync(join(home, '.claude/plugins/known_marketplaces.json'), JSON.stringify({ thedotmack: { autoUpdate: false } }));
  writeFileSync(join(home, '.claude/plugins/installed_plugins.json'), JSON.stringify({ plugins: { 'claude-mem@thedotmack': [{ scope: 'user', installPath: claudeRoot, version: OLD }] } }));
  writeFileSync(join(state, 'deployment.json'), JSON.stringify({
    version: OLD, commit: oldCommit, workerPid: 4242, sourceRoot: src,
    installationRoots: { claude: claudeRoot, codex: codexRoot, marketplace: join(market, 'plugin') },
  }));

  const queue = { queueDepth: 0, isProcessing: false, parkedSessions: 0 };
  cleanups.push(() => rmSync(home, { recursive: true, force: true }));
  return withStubWorker({ home, commit, oldCommit, claudeRoot, queue, run: () => ({ status: null, out: '' }) });
}

function snapshot(f: Fixture): string {
  return [
    readFileSync(join(f.home, '.claude/plugins/installed_plugins.json'), 'utf8'),
    readFileSync(join(f.home, '.local/state/claude-mem-maintenance/deployment.json'), 'utf8'),
    readdirSync(join(f.home, '.claude/plugins/cache/thedotmack/claude-mem')).join(','),
    sh(join(f.home, 'src'), 'git', 'rev-parse', 'HEAD'),
  ].join('\n');
}

// The worker API stub runs as a child process: spawnSync blocks this process's event loop.
function withStubWorker(f: Fixture): Fixture {
  const stub = join(f.home, 'stub.py');
  const state = join(f.home, 'queue.json');
  writeFileSync(state, JSON.stringify(f.queue));
  writeFileSync(stub, [
    'import http.server, json, sys',
    'class H(http.server.BaseHTTPRequestHandler):',
    '    def log_message(self, *a): pass',
    '    def do_GET(self):',
    `        body = json.dumps({"status": "ok", "version": "${OLD}", "pid": 4242}) if self.path == "/api/health" else open(sys.argv[1]).read()`,
    '        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(body.encode())',
    's = http.server.HTTPServer(("127.0.0.1", 0), H)',
    'print(s.server_address[1], flush=True)',
    's.serve_forever()',
  ].join('\n'));
  const child = Bun.spawn(['python3', stub, state], { stdout: 'pipe' });
  cleanups.unshift(() => child.kill());
  const port = spawnSync('sh', ['-c', `for i in $(seq 50); do p=$(ss -ltnpH 2>/dev/null | grep "pid=${child.pid}," | awk '{print $4}' | sed 's/.*://'); [ -n "$p" ] && echo $p && exit 0; sleep 0.1; done; exit 1`], { encoding: 'utf8' }).stdout.trim();
  const run = (...args: string[]) => {
    writeFileSync(state, JSON.stringify(f.queue));
    const p = spawnSync('python3', [SCRIPT, ...args], {
      encoding: 'utf8',
      env: { ...process.env, HOME: f.home, CLAUDE_MEM_WORKER_URL: `http://127.0.0.1:${port}` },
    });
    return { status: p.status, out: p.stdout + p.stderr };
  };
  return { ...f, run };
}

// Linux only: the script drives systemd, rsync and /proc on the deployment host.
describe.skipIf(process.platform !== 'linux')('claude-mem-activate-release', () => {
  it('--check passes on a consistent install and names the stage and decision gaps without writing', () => {
    const f = fixture();
    const before = snapshot(f);
    const r = f.run('--check', '--version', NEW, '--commit', f.commit);
    expect(r.out).toContain('PASS live-worker');
    expect(r.out).toContain('PASS remote-tip');
    expect(r.out).toContain('INFO staged-archive');
    expect(r.out).toContain('INFO restart-decision');
    expect(r.status).toBe(0);
    expect(snapshot(f)).toBe(before);
    expect(readdirSync(join(f.home, '.local/state/claude-mem-maintenance/backups'))).toEqual([]);
  });

  it('--check fails when the remote tip is not the named commit', () => {
    const f = fixture();
    const r = f.run('--check', '--version', NEW, '--commit', f.oldCommit);
    expect(r.out).toContain('FAIL remote-tip');
    expect(r.status).toBe(1);
  });

  it('--stage builds both roots from the release commit and leaves the live install alone', () => {
    const f = fixture();
    const before = snapshot(f);
    const r = f.run('--stage', '--version', NEW, '--commit', f.commit);
    expect(r.out).toContain('staged and verified');
    expect(r.status).toBe(0);
    const backups = join(f.home, '.local/state/claude-mem-maintenance/backups');
    const [archive] = readdirSync(backups);
    for (const kind of ['claude', 'codex']) {
      const stage = join(backups, archive, `${kind}-stage`);
      expect(readFileSync(join(stage, 'scripts/worker-service.cjs'), 'utf8')).toBe('new worker');
      expect(JSON.parse(readFileSync(join(stage, 'package.json'), 'utf8')).version).toBe(NEW);
      expect(existsSync(join(stage, 'node_modules/dep'))).toBe(true);
    }
    expect(readFileSync(join(f.claudeRoot, 'scripts/worker-service.cjs'), 'utf8')).toBe('old worker');
    expect(snapshot(f)).toBe(before);
    // --apply fast-forwards the marketplace clone, so --stage must have fetched the commit into it
    // without moving its HEAD (2026-12-06: the first live --apply rolled back on a missing object).
    const market = join(f.home, '.claude/plugins/marketplaces/thedotmack');
    expect(spawnSync('git', ['-C', market, 'merge-base', '--is-ancestor', 'HEAD', f.commit]).status).toBe(0);
    expect(sh(market, 'git', 'rev-parse', 'HEAD')).not.toBe(f.commit);
    // A second run reuses the archive instead of staging again.
    expect(f.run('--stage', '--version', NEW, '--commit', f.commit).out).toContain('already staged');
    expect(readdirSync(backups).length).toBe(1);
  });

  it('--apply refuses without a recorded restart decision and changes nothing', () => {
    const f = fixture();
    f.run('--stage', '--version', NEW, '--commit', f.commit);
    const before = snapshot(f);
    const r = f.run('--apply', '--version', NEW, '--commit', f.commit);
    expect(r.out).toContain('FAIL restart-decision');
    expect(r.status).toBe(1);
    expect(snapshot(f)).toBe(before);
  });

  it('--apply with a decision still refuses while the queue is busy, and changes nothing', () => {
    const f = fixture();
    f.run('--stage', '--version', NEW, '--commit', f.commit);
    writeFileSync(join(f.home, '.claude-mem/PROVIDER-STATE.md'), `## 2026-01-01 — ${NEW} restart decision (test)\n`);
    f.queue.queueDepth = 7;
    const before = snapshot(f);
    const r = f.run('--apply', '--version', NEW, '--commit', f.commit);
    expect(r.out).toContain('PASS restart-decision');
    expect(r.out).toContain('queue not idle');
    expect(r.status).toBe(3);
    expect(snapshot(f)).toBe(before);
  });
});
