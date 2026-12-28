import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { execFile } from 'node:child_process';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { promisify } from 'node:util';
import { fileURLToPath } from 'node:url';

const run = promisify(execFile);
const HELPER = fileURLToPath(new URL('../canopy-web-mcp-headers.js', import.meta.url));

// This helper used to be a .sh, and `headersHelper` is ONE string for every platform —
// so on Windows, Claude Code handed it to cmd.exe, which cannot execute a .sh and
// returns EMPTY with EXIT 0. No auth header was sent, canopy-web correctly 401'd,
// Claude Code fell back to OAuth dynamic client registration, and the user was shown a
// Connect Labs 404 page that reads like a routing bug or an expired login. Six MCP logs
// on one Windows machine, the same failure in all six; the server had never connected
// there. These tests exercise the contract the MCP client actually depends on.

let dir: string;
let tokenPath: string;

beforeEach(async () => {
  dir = await mkdtemp(join(tmpdir(), 'canopy-mcp-headers-test-'));
  tokenPath = join(dir, 'workbench-token');
});

afterEach(async () => {
  await rm(dir, { recursive: true, force: true });
});

// The helper reads who is running from CANOPY_* and EMDASH_*, so inside an agent's own turn it
// would find that turn's real login and ids: the tests failed there, and the failure's diff
// printed them. Each test sets the ones it is about.
function machineEnv(): NodeJS.ProcessEnv {
  return Object.fromEntries(
    Object.entries(process.env).filter(([name]) => !/^(CANOPY|EMDASH)_/.test(name)),
  );
}

async function headers(env: NodeJS.ProcessEnv): Promise<{ stdout: string }> {
  // Isolated from the developer's own identity: the helper now also reads
  // CANOPY_WEB_PAT and ~/.<slug>/.env before the token file, and either would
  // otherwise leak into a test about the file.
  return run(process.execPath, [HELPER], {
    env: { ...machineEnv(), HOME: dir, CANOPY_WEB_PAT: '', CANOPY_TURN_AGENT_TOKEN: '0', ...env },
    cwd: dir,
  });
}

describe('canopy-web-mcp-headers', () => {
  it('emits a bearer header from the token file', async () => {
    await writeFile(tokenPath, 'sample-pat-value\n', 'utf8');
    const { stdout } = await headers({ CANOPY_WORKBENCH_TOKEN: tokenPath });
    expect(JSON.parse(stdout).Authorization).toBe('Bearer sample-pat-value');
    expect(JSON.parse(stdout)['X-Canopy-Client']).toMatch(/^canopy-mcp\//);
  });

  it('strips surrounding whitespace, not just the trailing newline', async () => {
    await writeFile(tokenPath, '  sample-pat-value \n\n', 'utf8');
    const { stdout } = await headers({ CANOPY_WORKBENCH_TOKEN: tokenPath });
    expect(JSON.parse(stdout).Authorization).toBe('Bearer sample-pat-value');
    expect(JSON.parse(stdout)['X-Canopy-Client']).toMatch(/^canopy-mcp\//);
  });

  it('emits {} when the token file is missing, and does NOT crash', async () => {
    // A crash here produces empty stdout — exactly the silent, success-shaped failure
    // the .sh version had on Windows. {} is the honest answer: canopy-web then 401s and
    // /mcp surfaces the server as needing auth, which is the cue to mint a PAT.
    const { stdout } = await headers({ CANOPY_WORKBENCH_TOKEN: join(dir, 'nope') });
    expect(JSON.parse(stdout)).toEqual({});
  });

  it('emits {} when the token file is empty', async () => {
    await writeFile(tokenPath, '\n', 'utf8');
    const { stdout } = await headers({ CANOPY_WORKBENCH_TOKEN: tokenPath });
    expect(JSON.parse(stdout)).toEqual({});
  });

  it('always emits parseable JSON on stdout and nothing else', async () => {
    await writeFile(tokenPath, 'sample-pat-value\n', 'utf8');
    const { stdout } = await headers({ CANOPY_WORKBENCH_TOKEN: tokenPath });
    expect(stdout.trim()).toBe(stdout);          // no stray newline/banner to confuse the client
    expect(() => JSON.parse(stdout)).not.toThrow();
  });

  describe('--archive (marketplace + archive downloads, canopy#851)', () => {
    async function archive(env: NodeJS.ProcessEnv, cwd = dir): Promise<{ stdout: string }> {
      return run(process.execPath, [HELPER, '--archive'], {
        env: { ...machineEnv(), HOME: dir, CANOPY_WEB_PAT: '', CANOPY_TURN_AGENT_TOKEN: '0', ...env },
        cwd,
      });
    }

    it('emits only the person\'s bearer — no provenance, no chat key', async () => {
      await writeFile(tokenPath, 'person-pat\n', 'utf8');
      const { stdout } = await archive({ CANOPY_WORKBENCH_TOKEN: tokenPath });
      expect(JSON.parse(stdout)).toEqual({ Authorization: 'Bearer person-pat' });
    });

    it('ignores a confined profile: a marketplace is the person\'s', async () => {
      await writeFile(tokenPath, 'person-pat\n', 'utf8');
      const { stdout } = await archive({
        CANOPY_WORKBENCH_TOKEN: tokenPath,
        CANOPY_PROFILE: join(dir, 'profile.json'),
      });
      expect(JSON.parse(stdout)).toEqual({ Authorization: 'Bearer person-pat' });
    });

    it('gives an agent\'s session nothing from the person\'s token file', async () => {
      await writeFile(tokenPath, 'person-pat\n', 'utf8');
      const { stdout } = await archive({ CANOPY_WORKBENCH_TOKEN: tokenPath, CANOPY_AGENT: 'ace' });
      expect(JSON.parse(stdout)).toEqual({});
    });

    it('emits {} with no token, and exits 0', async () => {
      const { stdout } = await archive({ CANOPY_WORKBENCH_TOKEN: join(dir, 'nope') });
      expect(JSON.parse(stdout)).toEqual({});
    });
  });
});
