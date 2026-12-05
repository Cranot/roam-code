export function formatName(name) {
  return name.trim().toUpperCase();
}

export function compare(left, right) {
  return left.localeCompare(right);
}
