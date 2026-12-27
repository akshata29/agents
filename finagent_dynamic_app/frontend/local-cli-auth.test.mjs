import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import test from 'node:test';
import {
  createLocalAuthMiddleware,
  createLocalTokenProvider,
  isTrustedLocalRequest,
  localCliAuthPlugin,
  resolveLocalScope,
} from './local-cli-auth.mjs';

const clientId = '11111111-1111-1111-1111-111111111111';
const scope = `api://${clientId}/access_as_user`;
const sessionSecret = 'A'.repeat(43);

function request(overrides = {}) {
  return {
    url: '/api/tasks',
    headers: {
      host: '127.0.0.1:5173',
      origin: 'http://127.0.0.1:5173',
      'sec-fetch-site': 'same-origin',
      'x-finagent-local-client': '1',
      'x-finagent-local-session': sessionSecret,
      ...overrides.headers,
    },
    socket: { remoteAddress: '127.0.0.1', localAddress: '127.0.0.1', ...overrides.socket },
    ...Object.fromEntries(Object.entries(overrides).filter(([key]) => !['headers', 'socket'].includes(key))),
  };
}

function response() {
  return {
    headers: {},
    setHeader(name, value) { this.headers[name] = value; },
    writeHead(status) { this.status = status; },
    end(body) { this.body = body; },
  };
}

test('scope comes from the configured API identity, not an application secret', () => {
  assert.equal(resolveLocalScope('unused', { AZURE_AUTH_CLIENT_ID: clientId }), scope);
  assert.equal(resolveLocalScope('unused', { FINAGENT_LOCAL_AUTH_SCOPE: scope }), scope);
});

test('only the same-origin loopback frontend may use the local identity', () => {
  assert.equal(isTrustedLocalRequest(request(), 5173, sessionSecret), true);
  for (const bad of [
    { socket: { remoteAddress: '10.0.0.5' } },
    { socket: { localAddress: '10.0.0.5' } },
    { headers: { host: 'attacker.example:5173' } },
    { headers: { origin: 'https://attacker.example' } },
    { headers: { 'sec-fetch-site': 'cross-site' } },
    { headers: { 'x-finagent-local-client': undefined } },
    { headers: { 'x-finagent-local-session': undefined } },
    { headers: { 'x-finagent-local-session': 'B'.repeat(43) } },
    { headers: { 'x-finagent-local-session': 'é'.repeat(43) } },
  ]) {
    assert.equal(isTrustedLocalRequest(request(bad), 5173, sessionSecret), false);
  }
});

test('tokens are cached in memory, refreshed, and never requested for an invalid scope', async () => {
  let time = 100000;
  let calls = 0;
  const provider = createLocalTokenProvider(scope, async () => {
    calls += 1;
    return { token: `synthetic-${calls}`, expiresAt: time + 120000 };
  }, () => time);

  assert.deepEqual(await Promise.all([provider(), provider()]), ['synthetic-1', 'synthetic-1']);
  assert.equal(calls, 1);
  time += 61000;
  assert.equal(await provider(), 'synthetic-2');

  const invalid = createLocalTokenProvider(`${scope}&unexpected`, async () => {
    throw new Error('must not execute');
  });
  await assert.rejects(invalid(), /scope is not configured/);
});

test('the bridge injects a token only into trusted proxied requests', async () => {
  let calls = 0;
  const middleware = createLocalAuthMiddleware(async () => {
    calls += 1;
    return 'synthetic-token';
  }, () => 5173, sessionSecret);
  const trusted = request();
  const allowedResponse = response();
  let forwarded = false;
  await middleware(trusted, allowedResponse, () => { forwarded = true; });
  assert.equal(forwarded, true);
  assert.equal(trusted.headers.authorization, 'Bearer synthetic-token');
  assert.equal(allowedResponse.body, undefined);
  assert.equal(allowedResponse.headers['Cache-Control'], 'no-store');

  const denied = request({ headers: { 'sec-fetch-site': 'cross-site' } });
  const deniedResponse = response();
  await middleware(denied, deniedResponse, () => assert.fail('must not forward'));
  assert.equal(deniedResponse.status, 403);
  assert.equal(denied.headers.authorization, undefined);
  assert.equal(calls, 1);
});

test('credential failures return a generic error without leaking details', async () => {
  const middleware = createLocalAuthMiddleware(async () => {
    throw new Error('sensitive diagnostic');
  }, () => 5173, sessionSecret);
  const output = response();
  await middleware(request(), output, () => assert.fail('must not forward'));
  assert.equal(output.status, 503);
  assert.doesNotMatch(output.body, /sensitive diagnostic/);
});

test('each local launch opens a capability-bound session and rejects a plain local request', async () => {
  const previousOpen = process.env.FINAGENT_OPEN_BROWSER;
  const previousBrowser = process.env.BROWSER;
  delete process.env.FINAGENT_OPEN_BROWSER;
  delete process.env.BROWSER;
  try {
    const httpServer = new EventEmitter();
    httpServer.address = () => ({ port: 5173 });
    let middleware;
    let openedPath;
    const server = {
      httpServer,
      middlewares: { use(value) { middleware = value; } },
      config: { server: { open: false } },
      openBrowser() { openedPath = this.config.server.open; },
    };
    localCliAuthPlugin('nonexistent-test-root').configureServer(server);
    httpServer.emit('listening');
    await new Promise(resolve => setTimeout(resolve, 20));
    const capability = new URL(openedPath, 'http://127.0.0.1:5173').hash.split('=')[1];
    assert.match(capability, /^[A-Za-z0-9_-]{43}$/);
    assert.equal(server.config.server.open, false);

    const output = response();
    await middleware(request({ headers: { 'x-finagent-local-session': undefined } }), output, () => {
      assert.fail('plain local requests must not receive the CLI identity');
    });
    assert.equal(output.status, 403);
  } finally {
    if (previousOpen === undefined) delete process.env.FINAGENT_OPEN_BROWSER;
    else process.env.FINAGENT_OPEN_BROWSER = previousOpen;
    if (previousBrowser === undefined) delete process.env.BROWSER;
    else process.env.BROWSER = previousBrowser;
  }
});
