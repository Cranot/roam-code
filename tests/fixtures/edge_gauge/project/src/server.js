import http from 'node:http';
import { createRouter } from './routes/users.js';
import * as logger from './util/logger.js';
import { logMessage, formatName } from './util/index.js';

export function startServer(port) {
  const router = createRouter();
  logger.log('listening on ' + port);
  logMessage(formatName('server'));
  const server = http.createServer(router.handle);
  server.listen(port);
  console.log('started');
  console.warn('no tls');
  return server;
}

export function withLogger(logger, message) {
  // The parameter shadows the `logger` namespace import: not a call into util/logger.js.
  logger.log(message);
}
