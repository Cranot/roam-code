export function log(message) {
  console.log(format(message));
}

export function warn(message) {
  console.warn(format(message));
}

function format(message) {
  return '[app] ' + message;
}
