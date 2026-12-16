// Loads a workflow .ts file the way the tests need: types stripped by Node, imports turned into require(), run in a vm with the T3 globals the caller gives.
// The workflows import their shared helpers as "../../.local/share/agent-harness/<folder>/<file>.ts" (the seat reader, the agent-check intent client),
// paths that only exist once deployed; here each import is served from the repo's own dot_local/share/agent-harness folder, so the tests run the
// real helpers, not stand-ins.
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { stripTypeScriptTypes } = require('node:module');

const HARNESS_DIR = path.resolve(__dirname, '../../dot_local/share/agent-harness');
const SEATS_DIR = path.join(HARNESS_DIR, 'seats');

// Stripping types is most of a load's cost; a process that loads the same file for many scenarios (node_worker.js) strips each text once. The vm context a
// load runs in is still new every time, so no scenario sees another's state.
const stripped = new Map();
function strip(text) {
  if (!stripped.has(text)) stripped.set(text, stripTypeScriptTypes(text));
  return stripped.get(text);
}

// The compiled vm.Script for a file is reused only when its path and its rewritten source are both the same as last time. Each load still runs that
// script in a new context, so no scenario sees another's globals, exports or state.
const compiled = new Map();
function compile(filePath, js) {
  const hit = compiled.get(filePath);
  if (hit && hit.js === js) return hit.script;
  const script = new vm.Script(js, { filename: filePath });
  compiled.set(filePath, { js, script });
  return script;
}

function rewriteBindings(names) {
  return names.replace(/\b(\w+)\s+as\s+(\w+)\b/g, '$1: $2');
}

function loadTs(filePath, globals = {}) {
  const js = strip(fs.readFileSync(filePath, 'utf8'))
    .replace(/^import \{([^}]+)\} from "[^"]*\.local\/share\/agent-harness\/([\w\/-]+\.ts)";$/gm, (_m, names, rel) => `const {${rewriteBindings(names)}} = __loadHarnessFile(${JSON.stringify(rel)});`)
    .replace(/^import \{([^}]+)\} from "(\.\.?\/[^"]+\.ts)";$/gm, (_m, names, rel) => `const {${rewriteBindings(names)}} = __loadRelativeTs(${JSON.stringify(rel)});`)
    .replace(/^import \* as (\w+) from "([^"]+)";$/gm, 'const $1 = require("$2");')
    .replace(/^import \{([^}]+)\} from "([^"]+)";$/gm, (_m, names, mod) => `const {${rewriteBindings(names)}} = require("${mod}");`)
    .replace(/^export function (\w+)/gm, 'const $1 = exports.$1 = function $1')
    .replace(/^export \{([^}]+)\};$/gm, (_m, names) => names.split(',').map((s) => s.trim()).filter(Boolean).map((s) => {
      const m = s.match(/^(\w+)\s+as\s+(\w+)$/);
      return m ? `exports.${m[2]} = ${m[1]};` : `exports.${s} = ${s};`;
    }).join(' '));
  const mod = { exports: {} };
  const sandbox = {
    require, module: mod, exports: mod.exports, process, console, Buffer, setTimeout, clearTimeout, Date, RegExp, JSON, Array, Object, String, Number, Boolean, Math,
    __loadHarnessFile: (rel) => loadTs(path.join(HARNESS_DIR, rel), globals),
    __loadRelativeTs: (rel) => loadTs(path.resolve(path.dirname(filePath), rel), globals),
    ...globals,
  };
  compile(filePath, js).runInContext(vm.createContext(sandbox));
  return mod.exports;
}

const inprocState = { gh: false, precheck: false, cs: false, vouch: false, intent: false, plane: false, kubectl: false, cost: false, t3: false, t3Written: false, churn: false, pubgh: false, vouchScripts: new Set() };

module.exports = { loadTs, SEATS_DIR, inprocState };
