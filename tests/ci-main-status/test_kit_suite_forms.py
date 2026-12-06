"""Which kgate job commands count as the agent-kit whole-suite receipt (`kit_whole_suite` in ci-main-status). The gate end to end, for one widened
form and one refused form, is in test_kit_receipt.py (it needs that file's fixture)."""
import importlib.machinery
import importlib.util
import unittest
from pathlib import Path
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402

SCRIPT = Path(__file__).resolve().parents[2] / "dot_local/bin/executable_ci-main-status"
loader = importlib.machinery.SourceFileLoader("ci_main_status_forms", str(SCRIPT))
spec = importlib.util.spec_from_loader("ci_main_status_forms", loader)
cms = importlib.util.module_from_spec(spec)
loader.exec_module(cms)

ACCEPTED = {
    "the one command the gate prints": "sh -c 'npm ci && npm run typecheck && npm test'",
    "flags on npm ci": "sh -c 'npm ci --no-audit --no-fund && npm run typecheck && npm test'",
    "build before typecheck": "sh -c 'npm ci --no-audit --no-fund && npm run build && npm run typecheck && npm test'",
    "test first, ci last": "sh -c 'npm test && npm run typecheck && npm ci'",
    "build and smoke anywhere": "sh -c 'npm ci && npm run build && npm run typecheck && npm run smoke && npm test && npm run build'",
    "redirects on every part": "sh -c 'npm ci >/dev/null 2>&1 && npm run typecheck > /tmp/t.log 2>&1 && npm test 2>&1'",
    "redirect with >> and 2>": "sh -c 'npm ci >/dev/null && npm run typecheck >> /tmp/t.log && npm test 2>/tmp/e.log'",
    "quiet npm flags on every step": "sh -c 'npm ci --silent --no-audit --no-fund --prefer-offline && npm run typecheck --silent && npm test --loglevel=error'",
    "env before sh": "env VITEST_MAX_WORKERS=4 VITEST_TEST_TIMEOUT=30000 sh -c 'npm ci && npm run typecheck && npm test'",
    "a variable before npm test": "sh -c 'npm ci && npm run typecheck && VITEST_TEST_TIMEOUT=30000 npm test'",
    "bash instead of sh": "bash -c 'npm ci && npm run typecheck && npm test'",
    "set -e and ;": "sh -c 'set -e; npm ci --silent; npm run typecheck; npm test'",
    "export first": "sh -c 'export VITEST_MAX_WORKERS=4 VITEST_TEST_TIMEOUT=30000; npm ci && npm run typecheck && npm test'",
    "set -eu": "sh -c 'set -eu; npm ci; npm run typecheck; npm test'",
    "a pipe on build or smoke only": "sh -c 'npm ci && npm run typecheck && npm run build 2>&1 | tail -5 && npm test'",
    "a pipe on npm test with pipefail": "bash -c 'set -eo pipefail; npm ci; npm run typecheck; npm test 2>&1 | tail -40'",
    "npm run test": "sh -c 'npm ci && npm run typecheck && npm run test'",
}

REFUSED = {
    "no typecheck": "sh -c 'npm ci && npm test'",
    "no ci": "sh -c 'npm run typecheck && npm test'",
    "no test": "sh -c 'npm ci && npm run typecheck && npm run build'",
    "not one sh -c job": "npm ci && npm run typecheck && npm test",
    "a filtered test, after --": "sh -c 'npm ci && npm run typecheck && npm test -- src/workflows'",
    "a filtered test, a path word": "sh -c 'npm ci && npm run typecheck && npm test src/workflows'",
    "a filtered test, vitest run <path>": "sh -c 'npm ci && npm run typecheck && npx vitest run src/workflows'",
    "a vitest path run beside the real one": "sh -c 'npm ci && npm run typecheck && npx vitest run src/vouch && npm test'",
    "--if-present, which skips a missing script": "sh -c 'npm ci && npm run typecheck && npm test --if-present'",
    "--dry-run on npm ci": "sh -c 'npm ci --dry-run && npm run typecheck && npm test'",
    "--ignore-scripts on typecheck": "sh -c 'npm ci && npm run typecheck --ignore-scripts && npm test'",
    "--grep": "sh -c 'npm ci && npm run typecheck && npm test --grep=x'",
    "--workspace that narrows the run": "sh -c 'npm ci && npm run typecheck && npm test --workspace=a'",
    "&> in sh is a background run plus a redirect (npm test failure hidden)": "sh -c 'npm ci && npm run typecheck && npm test &>/dev/null'",
    "&> on npm ci": "sh -c 'npm ci &>/dev/null && npm run typecheck && npm test'",
    "&> under bash is not accepted either": "bash -c 'npm ci && npm run typecheck && npm test &> /tmp/t.log'",
    "set -n reads the script and runs nothing": "sh -c 'set -n && npm ci && npm run typecheck && npm test'",
    "set -n with ;": "sh -c 'set -en; npm ci; npm run typecheck; npm test'",
    "set +e": "sh -c 'set +e; npm ci; npm run typecheck; npm test'",
    "set -o pipefail alone does not allow ;": "bash -c 'set -o pipefail; npm ci; npm run typecheck; npm test'",
    "npm_config_dry_run makes npm ci install nothing": "sh -c 'npm_config_dry_run=true npm ci && npm run typecheck && npm test'",
    "npm_config_ignore_scripts": "sh -c 'npm ci && npm run typecheck && npm_config_ignore_scripts=true npm test'",
    "npm_config_if_present": "sh -c 'npm ci && npm run typecheck && npm_config_if_present=true npm test'",
    "SHELLOPTS in env": "env SHELLOPTS=noexec bash -c 'npm ci && npm run typecheck && npm test'",
    "BASH_ENV in env": "env BASH_ENV=/tmp/x bash -c 'npm ci && npm run typecheck && npm test'",
    "export PATH": "sh -c 'export PATH=/tmp; npm ci && npm run typecheck && npm test'",
    "a variable that is not on the list": "sh -c 'npm ci && npm run typecheck && KIT_TEST_FILTER=x npm test'",
    "--shard alone": "sh -c 'npm ci && npm run typecheck && npm test --shard=1/3'",
    "--filter": "sh -c 'npm ci && npm run typecheck && npm test --filter=x'",
    "a pipe that hides the exit of npm test": "sh -c 'npm ci && npm run typecheck && npm test 2>&1 | tail -40'",
    "a pipe that hides the exit of typecheck": "sh -c 'npm ci && npm run typecheck | tail -5 && npm test'",
    "a pipe on npm test with set -e but no pipefail": "sh -c 'set -e; npm ci; npm run typecheck; npm test 2>&1 | tail -40'",
    "a pipe into grep": "bash -c 'set -eo pipefail; npm ci; npm run typecheck; npm test 2>&1 | grep Tests'",
    ";-joined with no set -e": "sh -c 'npm ci; npm run typecheck; npm test'",
    "&& and ; mixed under set -e": "sh -c 'set -e; npm ci && npm run typecheck; npm test'",
    "|| after a step": "sh -c 'npm ci && npm run typecheck && npm test || true'",
    "|| with a handler": "sh -c 'npm ci && npm run typecheck || { tail x; exit 1; }; npm test'",
    "the exit code kept in a variable": "sh -c 'npm ci && npm run typecheck && npm test > /tmp/o 2>&1; code=$?; tail /tmp/o; exit $code'",
    "a command substitution": "sh -c 'npm ci && npm run typecheck && npm test && echo $(date)'",
    "an echo that hides nothing but is not a step": "sh -c 'npm ci && npm run typecheck && echo ok && npm test'",
    "a background step": "sh -c 'npm ci && npm run typecheck && npm test &'",
    "a double-quoted word": "sh -c 'npm ci && npm run typecheck && npm test \"x\"'",
    "a single quote inside": "sh -c 'npm ci && npm run typecheck && echo '\"'\"'x'\"'\"' && npm test'",
    "a script that is only set": "sh -c 'set -e'",
    "no command at all": "",
    "not a string": None,
}


class KitSuiteForms(unittest.TestCase):
    def test_accepts_every_form_that_runs_the_whole_suite_and_exits_with_it(self):
        for name, cmd in ACCEPTED.items():
            with self.subTest(name):
                self.assertTrue(cms.kit_whole_suite(cmd), cmd)

    def test_refuses_every_form_that_filters_hides_an_exit_or_leaves_a_step_out(self):
        for name, cmd in REFUSED.items():
            with self.subTest(name):
                self.assertFalse(cms.kit_whole_suite(cmd), cmd)


if __name__ == "__main__":
    unittest.main()
