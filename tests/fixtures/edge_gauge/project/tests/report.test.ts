import { report } from '../src/ts/report';

test('sums areas', () => {
  expect(report([{ width: 2, height: 3 }])).toBe(6);
});
