import { createRouter, findUser } from '../src/routes/users.js';

test('router exposes a handler', () => {
  const router = createRouter();
  expect(typeof router.handle).toBe('function');
});

test('unknown user is undefined', () => {
  expect(findUser(1)).toBeUndefined();
});
