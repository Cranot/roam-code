export function auditTrail(entries) {
  return entries.filter(Boolean).length;
}
