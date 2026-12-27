import assert from 'node:assert/strict';
import { createServer as createHttpServer, request } from 'node:http';
import { createHmac } from 'node:crypto';
import test from 'node:test';
import { createServer as createViteServer, loadConfigFromFile } from 'vite';
import path from 'node:path';
import { localCliAuthPlugin } from './local-cli-auth.mjs';
import { createVerifiedBackendAgent } from './verified-backend-agent.mjs';

const backendSecret = 'a'.repeat(64);

function proof(nonce) {
  return createHmac('sha256', Buffer.from(backendSecret, 'hex'))
    .update(`finagent-local-backend-v1:${nonce}`).digest('hex');
}

function call(port, headers) {
  return new Promise((resolve, reject) => {
    const req = request({ host: '127.0.0.1', port, path: '/api/probe', headers }, res => {
      let body = '';
      res.on('data', chunk => { body += chunk; });
      res.on('end', () => resolve({ status: res.statusCode, body }));
    });
    req.on('error', reject);
    req.end();
  });
}

test('default local-cli configuration requires and installs the verified backend agent', async () => {
  assert.throws(() => createVerifiedBackendAgent(undefined), /identity is missing/);
  const priorSecret = process.env.FINAGENT_LOCAL_BACKEND_SECRET;
  const priorClient = process.env.AZURE_AUTH_CLIENT_ID;
  process.env.FINAGENT_LOCAL_BACKEND_SECRET = backendSecret;
  process.env.AZURE_AUTH_CLIENT_ID = '11111111-1111-1111-1111-111111111111';
  try {
    const loaded = await loadConfigFromFile({ command: 'serve', mode: 'local-cli' }, path.resolve('vite.config.ts'));
    assert.ok(loaded.config.server.proxy['/api'].agent);
    assert.ok(loaded.config.server.proxy['/health'].agent);
  } finally {
    if (priorSecret === undefined) delete process.env.FINAGENT_LOCAL_BACKEND_SECRET;
    else process.env.FINAGENT_LOCAL_BACKEND_SECRET = priorSecret;
    if (priorClient === undefined) delete process.env.AZURE_AUTH_CLIENT_ID;
    else process.env.AZURE_AUTH_CLIENT_ID = priorClient;
  }
});

test('real Vite middleware forwards only a capability-bound same-origin request', async () => {
  const previousOpen = process.env.FINAGENT_OPEN_BROWSER;
  const previousBrowser = process.env.BROWSER;
  delete process.env.FINAGENT_OPEN_BROWSER;
  delete process.env.BROWSER;
  let requests = 0;
  const verifiedSockets = new WeakSet();
  const backend = createHttpServer((req, res) => {
    if (req.url === '/_finagent/local-proof') {
      verifiedSockets.add(req.socket);
      res.end(proof(req.headers['x-finagent-backend-nonce']));
      return;
    }
    requests += 1;
    res.end(JSON.stringify({
      authenticated: req.headers.authorization === 'Bearer synthetic-token',
      sameVerifiedConnection: verifiedSockets.has(req.socket),
    }));
  });
  await new Promise(resolve => backend.listen(0, '127.0.0.1', resolve));
  const backendPort = backend.address().port;
  const vite = await createViteServer({
    configFile: false,
    logLevel: 'silent',
    plugins: [localCliAuthPlugin(process.cwd(), async () => 'synthetic-token')],
    server: {
      host: '127.0.0.1', port: 0, cors: false,
      proxy: { '/api': { target: `http://127.0.0.1:${backendPort}`, agent: createVerifiedBackendAgent(backendSecret, backendPort) } },
    },
  });

  let openedPath;
  let browserUrlAvailable = false;
  let opened;
  const openPromise = new Promise(resolve => { opened = resolve; });
  vite.openBrowser = () => {
    openedPath = vite.config.server.open;
    browserUrlAvailable = Boolean(vite.resolvedUrls?.local?.length);
    opened();
  };
  try {
    await vite.listen();
    await openPromise;
    assert.equal(browserUrlAvailable, true);
    const port = vite.httpServer.address().port;
    const capability = new URL(openedPath, `http://127.0.0.1:${port}`).hash.split('=')[1];
    const baseHeaders = {
      host: `127.0.0.1:${port}`,
      origin: `http://127.0.0.1:${port}`,
      'sec-fetch-site': 'same-origin',
      'x-finagent-local-client': '1',
    };
    assert.equal((await call(port, baseHeaders)).status, 403);
    const allowed = await call(port, { ...baseHeaders, 'x-finagent-local-session': capability });
    assert.equal(allowed.status, 200);
    assert.equal(JSON.parse(allowed.body).authenticated, true);
    assert.equal(JSON.parse(allowed.body).sameVerifiedConnection, true);
    assert.equal((await call(port, {
      ...baseHeaders, origin: 'https://example.invalid', 'x-finagent-local-session': capability,
    })).status, 403);
    assert.equal(requests, 1);
  } finally {
    await vite.close();
    await new Promise(resolve => backend.close(resolve));
    if (previousOpen === undefined) delete process.env.FINAGENT_OPEN_BROWSER;
    else process.env.FINAGENT_OPEN_BROWSER = previousOpen;
    if (previousBrowser === undefined) delete process.env.BROWSER;
    else process.env.BROWSER = previousBrowser;
  }
});

test('wrong, replaced, and missing backends never receive the synthetic bearer', async () => {
  const previousOpen = process.env.FINAGENT_OPEN_BROWSER;
  const previousBrowser = process.env.BROWSER;
  delete process.env.FINAGENT_OPEN_BROWSER;
  delete process.env.BROWSER;
  let leaked = false;
  let impostor = createHttpServer((req, res) => {
    leaked ||= Boolean(req.headers.authorization);
    res.end('0'.repeat(64));
  });
  impostor.on('connection', socket => socket.on('data', chunk => {
    leaked ||= chunk.includes(Buffer.from('synthetic-token'));
  }));
  await new Promise(resolve => impostor.listen(0, '127.0.0.1', resolve));
  const backendPort = impostor.address().port;
  let secretRequests = 0;
  let good;
  const vite = await createViteServer({
    configFile: false, logLevel: 'silent',
    plugins: [localCliAuthPlugin(process.cwd(), async () => 'synthetic-token')],
    server: {
      host: '127.0.0.1', port: 0, cors: false,
      proxy: { '/api': { target: `http://127.0.0.1:${backendPort}`, agent: createVerifiedBackendAgent(backendSecret, backendPort) } },
    },
  });
  let openedPath;
  let opened;
  const openedPromise = new Promise(resolve => { opened = resolve; });
  vite.openBrowser = () => { openedPath = vite.config.server.open; opened(); };
  try {
    await vite.listen();
    await openedPromise;
    const port = vite.httpServer.address().port;
    const capability = new URL(openedPath, `http://127.0.0.1:${port}`).hash.split('=')[1];
    const headers = {
      host: `127.0.0.1:${port}`, origin: `http://127.0.0.1:${port}`, 'sec-fetch-site': 'same-origin',
      'x-finagent-local-client': '1', 'x-finagent-local-session': capability,
    };
    assert.notEqual((await call(port, headers)).status, 200);
    assert.equal(leaked, false);
    await new Promise(resolve => impostor.close(resolve));
    impostor = undefined;
    good = createHttpServer((req, res) => {
      if (req.url === '/_finagent/local-proof') return res.end(proof(req.headers['x-finagent-backend-nonce']));
      if (req.headers.authorization === 'Bearer synthetic-token') secretRequests += 1;
      res.end('ok');
    });
    await new Promise(resolve => good.listen(backendPort, '127.0.0.1', resolve));
    assert.equal((await call(port, headers)).status, 200);
    assert.equal(secretRequests, 1);
    await new Promise(resolve => good.close(resolve));
    good = undefined;
    impostor = createHttpServer((req, res) => {
      leaked ||= Boolean(req.headers.authorization);
      res.end('0'.repeat(64));
    });
    impostor.on('connection', socket => socket.on('data', chunk => {
      leaked ||= chunk.includes(Buffer.from('synthetic-token'));
    }));
    await new Promise(resolve => impostor.listen(backendPort, '127.0.0.1', resolve));
    assert.notEqual((await call(port, headers)).status, 200);
    assert.equal(leaked, false);
    await new Promise(resolve => impostor.close(resolve));
    impostor = undefined;
    assert.notEqual((await call(port, headers)).status, 200);
  } finally {
    await vite.close();
    if (impostor?.listening) await new Promise(resolve => impostor.close(resolve));
    if (good?.listening) await new Promise(resolve => good.close(resolve));
    if (previousOpen === undefined) delete process.env.FINAGENT_OPEN_BROWSER;
    else process.env.FINAGENT_OPEN_BROWSER = previousOpen;
    if (previousBrowser === undefined) delete process.env.BROWSER;
    else process.env.BROWSER = previousBrowser;
  }
});
