import { execFile } from 'node:child_process';
import { randomBytes, timingSafeEqual } from 'node:crypto';
import { readFileSync } from 'node:fs';
import path from 'node:path';

const CLIENT_ID = '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}';
const SCOPE_PATTERN = new RegExp(`^api://${CLIENT_ID}/[a-z0-9._-]+$`, 'i');
const LOOPBACK = new Set(['127.0.0.1', '::1', '::ffff:127.0.0.1']);

export function resolveLocalScope(backendEnvPath, environment = process.env) {
  if (environment.FINAGENT_LOCAL_AUTH_SCOPE) {
    return environment.FINAGENT_LOCAL_AUTH_SCOPE.trim();
  }

  let clientId = environment.AZURE_AUTH_CLIENT_ID;
  if (clientId === undefined) {
    try {
      const contents = readFileSync(backendEnvPath, 'utf8');
      const match = contents.match(
        /^\s*(?:export\s+)?AZURE_AUTH_CLIENT_ID\s*=\s*(?:"([^"]*)"|'([^']*)'|([^#\r\n]*))/m,
      );
      clientId = match?.[1] ?? match?.[2] ?? match?.[3];
    } catch {
      return '';
    }
  }
  clientId = clientId?.trim();
  return clientId ? `api://${clientId}/access_as_user` : '';
}

function requestAzureCliToken(scope) {
  return new Promise((resolve, reject) => {
    const isWindows = process.platform === 'win32';
    const executable = isWindows ? (process.env.ComSpec || 'cmd.exe') : 'az';
    const args = isWindows
      ? ['/d', '/s', '/c', `az.cmd account get-access-token --scope ${scope} --output json`]
      : ['account', 'get-access-token', '--scope', scope, '--output', 'json'];
    execFile(executable, args, { timeout: 30000, maxBuffer: 131072, windowsHide: true }, (error, stdout) => {
      if (error) {
        reject(new Error('Azure CLI token acquisition failed'));
        return;
      }
      try {
        const result = JSON.parse(stdout);
        resolve({ token: result.accessToken, expiresAt: Number(result.expires_on) * 1000 });
      } catch {
        reject(new Error('Azure CLI token response was invalid'));
      }
    });
  });
}

export function createLocalTokenProvider(scope, obtainToken = requestAzureCliToken, now = Date.now) {
  let cached;
  let pending;
  return async () => {
    if (!SCOPE_PATTERN.test(scope)) {
      throw new Error('Local delegated scope is not configured');
    }
    if (cached && cached.expiresAt > now() + 60000) {
      return cached.token;
    }
    if (!pending) {
      pending = Promise.resolve().then(() => obtainToken(scope)).then(result => {
        if (typeof result?.token !== 'string' || !result.token || !Number.isFinite(result.expiresAt)
            || result.expiresAt <= now()) {
          throw new Error('Azure CLI token response was invalid');
        }
        cached = result;
        return result.token;
      }).finally(() => {
        pending = undefined;
      });
    }
    return pending;
  };
}

export function isTrustedLocalRequest(request, port, sessionSecret) {
  const { headers, socket } = request;
  const host = headers.host;
  const supplied = headers['x-finagent-local-session'];
  const validSession = typeof supplied === 'string'
    && typeof sessionSecret === 'string'
    && /^[A-Za-z0-9_-]{43}$/.test(supplied)
    && supplied.length === sessionSecret.length
    && timingSafeEqual(Buffer.from(supplied), Buffer.from(sessionSecret));
  return Boolean(
    Number.isInteger(port)
    && LOOPBACK.has(socket.remoteAddress)
    && LOOPBACK.has(socket.localAddress)
    && (host === `localhost:${port}` || host === `127.0.0.1:${port}`)
    && (!headers.origin || headers.origin === `http://${host}`)
    && headers['sec-fetch-site'] === 'same-origin'
    && headers['x-finagent-local-client'] === '1'
    && validSession,
  );
}

export function createLocalAuthMiddleware(getToken, getPort, sessionSecret) {
  return async (request, response, next) => {
    if (!/^\/api(?:\/|\?|$)/.test(request.url || '')) {
      next();
      return;
    }
    response.setHeader('Cache-Control', 'no-store');
    response.setHeader('X-Content-Type-Options', 'nosniff');
    if (!isTrustedLocalRequest(request, getPort(), sessionSecret)) {
      response.writeHead(403, { 'Content-Type': 'application/json' });
      response.end(JSON.stringify({ detail: 'Local sign-in only accepts same-origin loopback requests.' }));
      return;
    }
    try {
      request.headers.authorization = `Bearer ${await getToken()}`;
      next();
    } catch {
      response.writeHead(503, { 'Content-Type': 'application/json' });
      response.end(JSON.stringify({
        detail: 'Local Entra sign-in is unavailable. Check Azure CLI login and the configured API audience.',
      }));
    }
  };
}

export function localCliAuthPlugin(frontendRoot, tokenProvider) {
  const scope = resolveLocalScope(path.resolve(frontendRoot, '..', 'backend', '.env'));
  const getToken = tokenProvider || createLocalTokenProvider(scope);
  const sessionSecret = randomBytes(32).toString('base64url');
  return {
    name: 'finagent-local-cli-auth',
    apply: 'serve',
    configureServer(server) {
      server.middlewares.use(createLocalAuthMiddleware(getToken, () => {
        const address = server.httpServer?.address();
        return address && typeof address !== 'string' ? address.port : undefined;
      }, sessionSecret));
      server.httpServer?.once('listening', () => {
        if (process.env.FINAGENT_OPEN_BROWSER === '0' || process.env.BROWSER === 'none') return;
        setTimeout(() => {
          const previous = server.config.server.open;
          server.config.server.open = `/#finagent-local-session=${sessionSecret}`;
          try {
            server.openBrowser();
          } finally {
            server.config.server.open = previous;
          }
        }, 0);
      });
    },
  };
}
