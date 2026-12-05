import { afterEach, describe, expect, it } from 'bun:test';
import { spawnSync } from 'child_process';
import { chmodSync, existsSync, mkdtempSync, readFileSync, readdirSync, rmSync, statSync, writeFileSync } from 'fs';
import { tmpdir } from 'os';
import { join } from 'path';

// ~/.local/bin/claude-mem-local-maintain, the --check audit wrapper, tracked
// here so the copy HAR-1311 installs cannot drift from a reviewed source.
const OPS = join(import.meta.dir, '..', '..', 'ops', 'local-maintenance');
const WRAPPER = join(OPS, 'claude-mem-local-maintain');
const PUBLISHED_NODE = '/home/sk/.local/share/node-runtime/current/bin/node';
const AUDIT = '/home/sk/development/tools/claude-mem/scripts/audit-local-install.cjs';
const VERSIONED_NVM = /\.nvm\/versions\/node\/v\d/;

const roots: string[] = [];

afterEach(() => {
  for (const root of roots.splice(0)) rmSync(root, { recursive: true, force: true });
});

// A copy of the wrapper whose published-node path points at a stub that
// records its arguments, so the exec target is observable without a real node.
function stubbedWrapper(): { wrapper: string; record: string } {
  const root = mkdtempSync(join(tmpdir(), 'claude-mem-local-maintain-'));
  roots.push(root);
  const record = join(root, 'argv');
  const stub = join(root, 'node');
  writeFileSync(stub, `#!/bin/sh\nprintf '%s\\n' "$@" > '${record}'\n`);
  chmodSync(stub, 0o755);
  const text = readFileSync(WRAPPER, 'utf8');
  expect(text.split(PUBLISHED_NODE).length - 1).toBe(1);
  const wrapper = join(root, 'claude-mem-local-maintain');
  writeFileSync(wrapper, text.replace(PUBLISHED_NODE, stub));
  chmodSync(wrapper, 0o755);
  return { wrapper, record };
}

describe('claude-mem-local-maintain wrapper', () => {
  it('is tracked as an executable bash script that parses', () => {
    expect(existsSync(WRAPPER)).toBe(true);
    expect(statSync(WRAPPER).mode & 0o111).toBe(0o111);
    expect(readFileSync(WRAPPER, 'utf8').startsWith('#!/usr/bin/env bash\n')).toBe(true);
    expect(spawnSync('bash', ['-n', WRAPPER]).status).toBe(0);
  });

  it('runs the audit with the published Node runtime', () => {
    const text = readFileSync(WRAPPER, 'utf8');
    expect(text).toContain(`exec ${PUBLISHED_NODE} \\\n  ${AUDIT}\n`);
  });

  it('names no versioned nvm directory anywhere under ops/local-maintenance', () => {
    const offenders: string[] = [];
    const walk = (dir: string): void => {
      for (const entry of readdirSync(dir, { withFileTypes: true })) {
        const path = join(dir, entry.name);
        if (entry.isDirectory()) walk(path);
        else if (VERSIONED_NVM.test(readFileSync(path, 'utf8'))) offenders.push(path);
      }
    };
    walk(OPS);
    expect(offenders).toEqual([]);
  });

  it('execs node with only the audit script for --check and for no argument', () => {
    for (const args of [['--check'], []]) {
      const { wrapper, record } = stubbedWrapper();
      const result = spawnSync(wrapper, args, { encoding: 'utf8' });
      expect(result.status).toBe(0);
      expect(readFileSync(record, 'utf8')).toBe(`${AUDIT}\n`);
    }
  });

  it('refuses every other invocation with exit 64 and runs nothing', () => {
    for (const args of [['--apply'], ['--check', '--apply'], ['check']]) {
      const { wrapper, record } = stubbedWrapper();
      const result = spawnSync(wrapper, args, { encoding: 'utf8' });
      expect(result.status).toBe(64);
      expect(result.stderr).toContain('Automatic claude-mem updates are disabled.');
      expect(existsSync(record)).toBe(false);
    }
  });
});
