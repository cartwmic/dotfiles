// Preload for `node --test-isolation=none --import ./scripts/node-test-leak-guard.mjs --test FILE...` (scripts/ci-linux.sh).
// With isolation off every test file runs in one process, so a test that leaves process-wide state changed would change the next file's result.
// This fails the test after the one that did it, by name, whatever order the files run in. The state is taken when the process starts,
// before any test file is loaded (the event listeners: when the first test starts), and compared before each top-level test and once more after the last one: the environment, the working
// folder, the global names, the timer, Date, fetch and console functions, stdout's write, the exit code and the process's event listeners
// must all be as they were. A test that changes one for its own length and puts it back (try/finally, t.after) passes. The same check
// fails a file with a top-level before/beforeEach/after/afterEach hook that changes one of these, since with isolation off such a hook
// runs for every file's tests. A file that must leave one changed belongs in the isolated runner (tests/node-no-leak/ proves each case).
import { after, afterEach, beforeEach } from "node:test";

const watched = () => ({
	env: JSON.stringify(Object.entries(process.env).sort()),
	cwd: process.cwd(),
	globals: Object.getOwnPropertyNames(globalThis).sort().join(" "),
	exitCode: String(process.exitCode),
	listeners: process.eventNames().map((name) => `${String(name)}=${process.listenerCount(name)}`).sort().join(" "),
	functions: Object.entries({
		setTimeout: globalThis.setTimeout, setInterval: globalThis.setInterval, clearTimeout: globalThis.clearTimeout, clearInterval: globalThis.clearInterval,
		setImmediate: globalThis.setImmediate, Date: globalThis.Date, fetch: globalThis.fetch, "console.log": globalThis.console.log,
		"process.stdout.write": process.stdout.write, "process.env": process.env,
	}),
});

let baseline = watched();
let started = false; // the listeners are read when the first test starts: loading the test files adds some (the Pi SDK's), and that is not a leak
let previous = "the file loading";
let running = 0; // tests started and not yet finished: a test inside a running one (a subtest) may hold state for its own length

function check(next) {
	const now = watched();
	const changed = [
		...Object.keys(baseline).filter((key) => key !== "functions" && baseline[key] !== now[key]),
		...baseline.functions.filter(([, fn], i) => fn !== now.functions[i][1]).map(([name]) => name),
	];
	baseline = now; // report a leak once, not on every test after it
	if (changed.length) throw new Error(`process state changed (${changed.join(", ")}) by "${previous}" or a hook after it (seen at ${next}). A file that does this cannot run with --test-isolation=none`);
}

beforeEach((t) => {
	const topLevel = running === 0;
	running += 1;
	if (!started) { started = true; baseline.listeners = watched().listeners; }
	if (topLevel) {
		try { check(`the start of "${t.name}"`); } finally { previous = t.name; }
	}
});
afterEach(() => { running -= 1; });
// A root `after` hook that throws is listed as a failure but leaves node's exit code at 0, so the exit code is set here.
after(() => {
	try { check("the end of the run"); } catch (error) { process.exitCode = 1; throw error; }
});
