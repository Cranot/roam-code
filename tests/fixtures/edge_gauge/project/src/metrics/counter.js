const counters = {};

export function get(name) {
  return counters[name] || 0;
}

export function log(name) {
  counters[name] = get(name) + 1;
}
