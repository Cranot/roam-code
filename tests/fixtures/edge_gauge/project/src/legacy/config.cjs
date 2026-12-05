const strings = require('./strings.cjs');
const { pad: padText } = require('./strings.cjs');

function loadConfig(name) {
  return strings.pad(name, 8);
}

function describe(name) {
  return padText(name, 4);
}

module.exports = { loadConfig, describe };
