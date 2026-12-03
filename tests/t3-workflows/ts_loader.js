// Loads a workflow .ts file the way the tests need: types stripped by Node, imports turned into require(), run in a vm with the T3 globals the caller gives.
// The workflows import their shared seat reader as "../../.local/share/agent-harness/seats/<file>.ts", a path that only exists once deployed;
// here that import is served from the repo's own seats folder, so the tests run the real loader, not a stand-in.
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { stripTypeScriptTypes } = require('node:module');

const SEATS_DIR = path.resolve(__dirname, '../../dot_local/share/agent-harness/seats');

function loadTs(filePath, globals = {}) {
  const js = stripTypeScriptTypes(fs.readFileSync(filePath, 'utf8'))
    .replace(/^import \{([^}]+)\} from "[^"]*\/([\w-]+\.ts)";$/gm, (_m, names, file) => `const {${names}} = __loadSeatsFile(${JSON.stringify(file)});`)
    .replace(/^import \* as (\w+) from "([^"]+)";$/gm, 'const $1 = require("$2");')
    .replace(/^import \{([^}]+)\} from "([^"]+)";$/gm, 'const {$1} = require("$2");')
    .replace(/^export function (\w+)/gm, 'const $1 = exports.$1 = function $1');
  const mod = { exports: {} };
  const sandbox = {
    require, module: mod, exports: mod.exports, process, console, Buffer, Date, RegExp, JSON, Array, Object, String, Number, Boolean, Math,
    __loadSeatsFile: (file) => loadTs(path.join(SEATS_DIR, file), globals),
    ...globals,
  };
  vm.runInNewContext(js, sandbox, { filename: filePath });
  return mod.exports;
}

module.exports = { loadTs, SEATS_DIR };
