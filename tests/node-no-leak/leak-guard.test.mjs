// node --test tests/node-no-leak/leak-guard.test.mjs
// scripts/node-test-leak-guard.mjs is what lets scripts/ci-linux.sh run most Pi extension tests in one process (--test-isolation=none). These tests
// run the guard over fixtures: state put back is let through, and each planted leak (an env variable, a global and Date, a top-level hook, the last test
// of the run) fails the test after it, naming the test that did it. Without the guard the same fixtures pass: the guard is what catches them.
import test from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const GUARD = join(HERE, "../../scripts/node-test-leak-guard.mjs");
const fixture = (name) => join(HERE, "fixtures", `${name}.fixture.mjs`);
const run = (guard, names) => {
	const r = spawnSync(process.execPath, ["--test-isolation=none", ...(guard ? ["--import", GUARD] : []), "--test", ...names.map(fixture)], { encoding: "utf8", env: { PATH: process.env.PATH } });
	return { status: r.status, out: r.stdout + r.stderr };
};
const LEAKS = ["leak-env", "leak-global", "leak-last"];

test("state that a test changes and puts back is let through, in every way the Pi extension tests do it", () => {
	const r = run(true, ["clean"]);
	assert.equal(r.status, 0, r.out);
	assert.match(r.out, /pass 6/);
});

test("each planted leak fails the next test and names the test that did it; a leak in the last test fails the run", () => {
	const r = run(true, LEAKS);
	assert.equal(r.status, 1, r.out);
	assert.match(r.out, /process state changed \(env\) by "planted: sets an environment variable and keeps it"/);
	assert.match(r.out, /process state changed \(globals, Date\) by "planted: replaces Date and adds a global and keeps both"/);
	assert.match(r.out, /process state changed \(setInterval\) by "planted: the last test replaces a timer" or a hook after it \(seen at the end of the run\)/);
});

// Nothing starts after the last test, so only the check at the end of the run sees its leak; node lists that check's failure but would exit 0 without it.
test("a leak in the last test of the run fails the run, with a non-zero exit", () => {
	const r = run(true, ["leak-last"]);
	assert.equal(r.status, 1, r.out);
	assert.match(r.out, /process state changed \(setInterval\) by "planted: the last test replaces a timer"/);
});

// A top-level hook runs before every test of every file when isolation is off, so it is run on its own: otherwise its change is also seen as the other fixtures'.
test("a top-level hook that changes state fails the test after the first one that ran it", () => {
	const r = run(true, ["leak-hook"]);
	assert.equal(r.status, 1, r.out);
	assert.match(r.out, /process state changed \(cwd\) by "planted: a top-level beforeEach that changes the folder"/);
});

test("without the guard the same planted leaks pass: nothing else in a one-process run would notice them", () => {
	const r = run(false, ["leak-env", "leak-global", "leak-hook", "leak-last"]);
	assert.equal(r.status, 0, r.out);
});
