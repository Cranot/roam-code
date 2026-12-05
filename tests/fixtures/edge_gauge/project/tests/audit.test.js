import { auditTrail } from '../src/admin/audit.js';

describe('audit trail', () => {
  it('counts truthy entries', () => {
    expect(auditTrail([1, 0, 2])).toBe(2);
  });
});
