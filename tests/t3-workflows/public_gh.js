// The stand-in `gh` for test_merge_gate_public_patch.py. It is put first on PATH through a shell wrapper, and answers three routes from the JSON config the test writes to PUB_GH_CFG:
//   repos/O/R                 -> cfg.repos["O/R"] as JSON; "error", or a repository the config does not name, exits 1
//   repos/O/R/compare/B...H   -> JSON {status, merge_base_commit: {sha: cfg.mergeBase}}; with `-H Accept: application/vnd.github.diff` it prints cfg.patch exactly (exit 1 when cfg.patch is not a string).
//                                cfg.moveHead and cfg.moveBase first move the PR's head or base tip in the shared stand-in's state (GH_FAKE_STATE), as a push during the read would.
// Every call is appended to PUB_GH_CALLS. Any other call goes to the shared stand-in gh (PUB_GH_NEXT), which answers the PR's own reads.
'use strict';
const fs = require('fs');
const { spawnSync } = require('child_process');

const args = process.argv.slice(2);
fs.appendFileSync(process.env.PUB_GH_CALLS, JSON.stringify(args) + '\n');
const cfg = JSON.parse(fs.readFileSync(process.env.PUB_GH_CFG, 'utf8'));
const route = args.find((x) => x.startsWith('repos/')) || '';
const repo = /^repos\/([^/]+\/[^/]+)$/.exec(route);
const compare = /^repos\/[^/]+\/[^/]+\/compare\/[0-9a-f]{40}\.\.\.[0-9a-f]{40}$/.test(route);

if (args[0] === 'api' && repo) {
  const answer = (cfg.repos || {})[repo[1]];
  if (answer === undefined || answer === 'error') process.exitCode = 1;
  else console.log(JSON.stringify(answer));
} else if (args[0] === 'api' && compare) {
  if (args.includes('Accept: application/vnd.github.diff')) {
    if (cfg.moveHead || cfg.moveBase) {
      const st = JSON.parse(fs.readFileSync(process.env.GH_FAKE_STATE, 'utf8'));
      if (cfg.moveHead) st.pr.headRefOid = cfg.moveHead;
      if (cfg.moveBase) st.pr.baseRefOid = cfg.moveBase;
      fs.writeFileSync(process.env.GH_FAKE_STATE, JSON.stringify(st));
    }
    if (typeof cfg.patch !== 'string') process.exitCode = 1;
    else process.stdout.write(cfg.patch);
  } else {
    console.log(JSON.stringify({ status: 'ahead', merge_base_commit: { sha: cfg.mergeBase } }));
  }
} else {
  const next = spawnSync(process.env.PUB_GH_NEXT, args, { encoding: 'utf8' });
  process.stdout.write(next.stdout || '');
  process.stderr.write(next.stderr || '');
  process.exitCode = next.status === null ? 1 : next.status;
}
