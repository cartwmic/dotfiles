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

// Cache only code. A fresh scenario realm holds its own globals, and every
// module runs in a new function with private bindings and exports.
const compiled = new Map();
function compile(filePath) {
  const text = fs.readFileSync(filePath, 'utf8');
  const hit = compiled.get(filePath);
  if (hit && hit.text === text) return hit.script;
  const js = rewrite(stripTypeScriptTypes(text));
  const script = new vm.Script(`(function(module, exports, __loadHarnessFile, __loadRelativeTs) {
${js}
})`,
    { filename: filePath, lineOffset: -1 });
  compiled.set(filePath, { text, script });
  return script;
}

function rewriteBindings(names) {
  return names.replace(/\b(\w+)\s+as\s+(\w+)\b/g, '$1: $2');
}

function rewrite(js) {
  return js
    .replace(/^import \{([^}]+)\} from "[^"]*\.local\/share\/agent-harness\/([\w\/-]+\.ts)";$/gm, (_m, names, rel) => `const {${rewriteBindings(names)}} = __loadHarnessFile(${JSON.stringify(rel)});`)
    .replace(/^import \{([^}]+)\} from "(\.\.?\/[^"]+\.ts)";$/gm, (_m, names, rel) => `const {${rewriteBindings(names)}} = __loadRelativeTs(${JSON.stringify(rel)});`)
    .replace(/^import \* as (\w+) from "([^"]+)";$/gm, 'const $1 = require("$2");')
    .replace(/^import \{([^}]+)\} from "([^"]+)";$/gm, (_m, names, mod) => `const {${rewriteBindings(names)}} = require("${mod}");`)
    .replace(/^export function (\w+)/gm, 'const $1 = exports.$1 = function $1')
    .replace(/^export \{([^}]+)\};$/gm, (_m, names) => names.split(',').map((s) => s.trim()).filter(Boolean).map((s) => {
      const m = s.match(/^(\w+)\s+as\s+(\w+)$/);
      return m ? `exports.${m[2]} = ${m[1]};` : `exports.${s} = ${s};`;
    }).join(' '));
}

function scenarioLoader(globals = {}) {
  const context = vm.createContext({
    require, process, console, Buffer, setTimeout, clearTimeout, Date, RegExp, JSON, Array, Object, String, Number, Boolean, Math,
    ...globals,
  });
  return function load(filePath, overrides = globals) {
    const mod = { exports: {} };
    const harness = overrides.__loadHarnessFile ?? (rel => load(path.join(HARNESS_DIR, rel)));
    const relative = overrides.__loadRelativeTs ?? (rel => load(path.resolve(path.dirname(filePath), rel)));
    compile(filePath).runInContext(context)(mod, mod.exports, harness, relative);
    return mod.exports;
  };
}

function loadTs(filePath, globals) {
  return scenarioLoader(globals)(filePath);
}

const inprocState = { gh: false, precheck: false, cs: false, vouch: false, intent: false, plane: false, kubectl: false, cost: false, t3: false, t3Written: false, churn: false, pubgh: false, vouchScripts: new Set() };

module.exports = { loadTs, scenarioLoader, SEATS_DIR, inprocState };
