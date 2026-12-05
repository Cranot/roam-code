import * as users from '../src/routes/users.js';

test('lists nobody by default', () => {
  expect(users.listUsers({ query: {} })).toEqual([]);
});
