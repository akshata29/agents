import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { createServer } from 'node:net';
import path from 'node:path';
import test from 'node:test';
import { promisify } from 'node:util';

const exec = promisify(execFile);
const launcher = path.resolve('..', 'dev.ps1');

async function listen(port) {
  const server = createServer();
  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(port, '127.0.0.1', resolve);
  });
  return server;
}

test('occupied backend aborts the real launcher without forwarding credentials', async t => {
  let incumbent;
  try { incumbent = await listen(8000); } catch { t.skip('port 8000 already in use'); return; }
  let observed = '';
  incumbent.on('connection', socket => socket.on('data', data => { observed += data.toString(); }));
  try {
    await assert.rejects(
      exec('pwsh', ['-NoProfile', '-File', launcher], { timeout: 30000 }),
      error => /Port 8000 is already in use/.test(error.stderr),
    );
    assert.doesNotMatch(observed, /authorization|bearer/i);
  } finally {
    await new Promise(resolve => incumbent.close(resolve));
  }
});

test('failed backend startup never launches the frontend', async t => {
  const checks = [];
  try {
    for (const port of [8000, 8001, 5173]) checks.push(await listen(port));
  } catch {
    for (const server of checks) await new Promise(resolve => server.close(resolve));
    t.skip('a launcher port is already in use');
    return;
  }
  for (const server of checks) await new Promise(resolve => server.close(resolve));
  const script = `
    function Start-Process {
      param([Parameter(Position=0)][string]$FilePath,[string[]]$ArgumentList,[switch]$PassThru)
      if (($ArgumentList -join ' ') -notmatch 'backend\\\\start\\.ps1') { throw 'UNEXPECTED_FRONTEND_OR_MCP_START' }
      Microsoft.PowerShell.Management\\Start-Process pwsh -ArgumentList '-NoProfile','-Command','exit 42' -WindowStyle Hidden -PassThru
    }
    . '${launcher.replaceAll("'", "''")}'
  `;
  await assert.rejects(
    exec('pwsh', ['-NoProfile', '-Command', script], { timeout: 30000 }),
    error => /backend failed its per-launch identity/i.test(error.stderr) &&
      !/UNEXPECTED_FRONTEND_OR_MCP_START/.test(error.stderr),
  );
});
