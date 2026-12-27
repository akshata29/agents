import { Agent } from 'node:http';
import { createHmac, randomBytes, timingSafeEqual } from 'node:crypto';
import { connect } from 'node:net';

/**
 * Authenticate each backend TCP connection before Node can write the proxied
 * request (and its delegated bearer) to that same socket.
 */
export function createVerifiedBackendAgent(secret, port = 8000) {
  if (typeof secret !== 'string' || !/^[0-9a-f]{64}$/i.test(secret)) {
    throw new Error('Local backend identity is missing; start the stack with dev.ps1.');
  }
  if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error('Invalid local backend port');
  const key = Buffer.from(secret, 'hex');
  const agent = new Agent({ keepAlive: false });
  agent.createConnection = (options, callback) => {
    if (options.host !== '127.0.0.1' || Number(options.port) !== port) {
      callback(new Error('Local backend target is invalid'));
      return;
    }
    const socket = connect({ host: '127.0.0.1', port });
    const nonce = randomBytes(32).toString('hex');
    const expected = createHmac('sha256', key).update(`finagent-local-backend-v1:${nonce}`).digest();
    let data = Buffer.alloc(0);
    let finished = false;
    const fail = () => {
      if (finished) return;
      finished = true;
      socket.destroy();
      callback(new Error('Local backend identity verification failed'));
    };
    socket.setTimeout(3000, fail);
    socket.once('error', fail);
    socket.once('close', fail);
    socket.once('connect', () => {
      socket.write(
        `GET /_finagent/local-proof HTTP/1.1\r\nHost: 127.0.0.1:${port}\r\n` +
        `X-Finagent-Backend-Nonce: ${nonce}\r\nConnection: keep-alive\r\n\r\n`,
      );
    });
    const onData = chunk => {
      data = Buffer.concat([data, chunk]);
      if (data.length > 8192) return fail();
      const end = data.indexOf('\r\n\r\n');
      if (end < 0) return;
      const lines = data.subarray(0, end).toString('latin1').split('\r\n');
      if (!/^HTTP\/1\.[01] 200(?: |$)/.test(lines.shift() || '')) return fail();
      const headers = new Map();
      for (const line of lines) {
        const index = line.indexOf(':');
        if (index < 1) return fail();
        const name = line.slice(0, index).trim().toLowerCase();
        if (headers.has(name)) return fail();
        headers.set(name, line.slice(index + 1).trim().toLowerCase());
      }
      if (headers.get('content-length') !== '64' || headers.has('transfer-encoding') ||
          headers.get('connection') === 'close') return fail();
      const body = data.subarray(end + 4);
      if (body.length < 64) return;
      if (body.length !== 64 || !/^[0-9a-f]{64}$/.test(body.toString('ascii'))) return fail();
      const actual = Buffer.from(body.toString('ascii'), 'hex');
      if (!timingSafeEqual(actual, expected)) return fail();
      finished = true;
      socket.pause();
      socket.removeListener('data', onData);
      socket.removeListener('error', fail);
      socket.removeListener('close', fail);
      socket.setTimeout(0);
      callback(null, socket);
      socket.resume();
    };
    socket.on('data', onData);
  };
  return agent;
}
