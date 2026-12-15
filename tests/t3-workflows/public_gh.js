// The stand-in `gh` for test_merge_gate_public_patch.py. It is put first on PATH through a shell wrapper, and answers three routes from the JSON config the test writes to PUB_GH_CFG:
//   repos/O/R                 -> cfg.repos["O/R"] as JSON; "error", or a repository the config does not name, exits 1
//   repos/O/R/compare/B...H   -> JSON {status, merge_base_commit: {sha: cfg.mergeBase}}; with `-H Accept: application/vnd.github.diff` it prints cfg.patch exactly (exit 1 when cfg.patch is not a string).
//                                cfg.moveHead and cfg.moveBase first move the PR's head or base tip in the shared stand-in's state (GH_FAKE_STATE), as a push during the read would.
// Every call is appended to PUB_GH_CALLS. Any other call goes to the shared stand-in gh (PUB_GH_NEXT), which answers the PR's own reads.
// The harness (harness_lib.py) calls routeOf and answer in-process for the three routes after one real launch per worker. Only the CLI block below runs a process.
'use strict';
const fs = require('fs');
const { spawnSync } = require('child_process');

// Which route a call takes: 'repo', 'compare-diff', 'compare', or null (not one of the three; the shared stand-in answers it). Reads and writes no file.
function routeOf(args) {
  if (!Array.isArray(args) || args[0] !== 'api') return null;
  const route = args.find((x) => typeof x === 'string' && x.startsWith('repos/')) || '';
  if (/^repos\/([^/]+\/[^/]+)$/.test(route)) return 'repo';
  if (/^repos\/[^/]+\/[^/]+\/compare\/[0-9a-f]{40}\.\.\.[0-9a-f]{40}$/.test(route)) return args.includes('Accept: application/vnd.github.diff') ? 'compare-diff' : 'compare';
  return null;
}

// The answer as {code, stdout, stderr}, or null for a call that is not routed. It reads the config from env.PUB_GH_CFG (as the CLI always did) and, for a
// moved tip on the diff route, writes env.GH_FAKE_STATE. The caller logs the call to PUB_GH_CALLS before it asks.
function answer(args, env) {
  const cfg = JSON.parse(fs.readFileSync(env.PUB_GH_CFG, 'utf8'));
  const kind = routeOf(args);
  const route = (Array.isArray(args) && args.find((x) => typeof x === 'string' && x.startsWith('repos/'))) || '';
  if (kind === 'repo') {
    const value = (cfg.repos || {})[/^repos\/([^/]+\/[^/]+)$/.exec(route)[1]];
    if (value === undefined || value === 'error') return { code: 1, stdout: '', stderr: '' };
    return { code: 0, stdout: JSON.stringify(value) + '\n', stderr: '' };
  }
  if (kind === 'compare-diff') {
    if (cfg.moveHead || cfg.moveBase) {
      const st = JSON.parse(fs.readFileSync(env.GH_FAKE_STATE, 'utf8'));
      if (cfg.moveHead) st.pr.headRefOid = cfg.moveHead;
      if (cfg.moveBase) st.pr.baseRefOid = cfg.moveBase;
      fs.writeFileSync(env.GH_FAKE_STATE, JSON.stringify(st));
    }
    if (typeof cfg.patch !== 'string') return { code: 1, stdout: '', stderr: '' };
    return { code: 0, stdout: cfg.patch, stderr: '' };
  }
  if (kind === 'compare') return { code: 0, stdout: JSON.stringify({ status: 'ahead', merge_base_commit: { sha: cfg.mergeBase } }) + '\n', stderr: '' };
  return null;
}

if (require.main === module) {
  const args = process.argv.slice(2);
  fs.appendFileSync(process.env.PUB_GH_CALLS, JSON.stringify(args) + '\n');
  const ans = answer(args, process.env);
  if (ans) {
    process.stdout.write(ans.stdout);
    process.stderr.write(ans.stderr);
    process.exitCode = ans.code;
  } else {
    const next = spawnSync(process.env.PUB_GH_NEXT, args, { encoding: 'utf8' });
    process.stdout.write(next.stdout || '');
    process.stderr.write(next.stderr || '');
    process.exitCode = next.status === null ? 1 : next.status;
  }
}

module.exports = { routeOf, answer };
