// node --test tests/pi-patches/btw_pi_versions.test.mjs
// btw-native-session against real, published Pi packages (the anchors the other tests cannot fake), one run of every test per version in VERSIONS.
// Needs the network and npm for a version that is neither under NODE_PATH (scripts/ci-linux.sh installs 1.6.0 there for the SDK tests) nor in the
// cache folder. A failed install fails the tests; it is not skipped, so CI cannot pass without the real package.
// The ticket probes drive the patched hosted select/input/confirm paths and fail unless every dialog kind got its ticket,
// once through the unbundled interactive-mode.js and once through the bundle chunk the CLI runs (the 1.8.0 port initially
// lost the select ticket to a stale five-argument showExtensionSelector call, in both copies).
import { after, before, describe, test } from "node:test";
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { createHash } from "node:crypto";
import { cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, renameSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { homedir, tmpdir } from "node:os";
import { dirname, join, relative } from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "../..");
const PATCH = join(ROOT, "dot_local/share/pi-patches/btw-native-session/patch.mjs");

// The first version each payload here serves, and the Pi version in use. A new payload adds a row; a Pi update moves the last one.
const VERSIONS = [
	{ version: "1.6.0", payload: "patch.pi-1.6.0.mjs", edits: "edits.pi-1.6.0.json" },
	{ version: "1.8.0", payload: "patch.pi-1.8.mjs", edits: "edits.pi-1.8.0.json" },
	{ version: "1.10.0", payload: "patch.pi-1.8.mjs", edits: "edits.pi-1.8.0.json" },
];
const PATCHED_FILES = 21;   // the same files in every version above

const files = (dir) => readdirSync(dir, { withFileTypes: true }).flatMap((e) => (e.isDirectory() ? files(join(dir, e.name)) : [join(dir, e.name)]));
const tree = (dir) => Object.fromEntries(files(dir).map((f) => [relative(dir, f), createHash("sha256").update(readFileSync(f)).digest("hex")]));
const lastJson = (stdout) => JSON.parse(stdout.trim().split("\n").at(-1));
const run = (command, args, options = {}) => new Promise((resolve) => {
	execFile(command, args, { encoding: "utf8", ...options }, (error, stdout, stderr) => resolve({ status: error ? (error.code ?? error.signal) : 0, stdout, stderr }));
});

const packageIn = (modules) => join(modules, "@earendil-works/pi-coding-agent");
function hasVersion(modules, version) {
	try { return JSON.parse(readFileSync(join(packageIn(modules), "package.json"), "utf8")).version === version; } catch { return false; }
}

// Named apart from scripts/ci-linux.sh's pi-sdk-<version> folders, which hold a global install (lib/node_modules).
function cacheDir(version) {
	if (process.env.CI_OLD_SUITE === "1") return null;
	return join(process.env.XDG_CACHE_HOME || join(process.env.HOME || homedir(), ".cache"), "dotfiles-ci", `pi-local-${version}-node${process.version}`);
}

// Keep a finished install for the next run: copy beside the final name, then rename, so no run sees half a copy. Best effort.
function keep(prefix, cached) {
	let part;
	try {
		mkdirSync(dirname(cached), { recursive: true });
		part = mkdtempSync(join(dirname(cached), ".part-pi-local-"));
		cpSync(prefix, part, { recursive: true, verbatimSymlinks: true });
		renameSync(part, cached);
	} catch {
		if (part) rmSync(part, { recursive: true, force: true });
	}
}

// The folders that hold this version: the @earendil-works packages by name, and the other dependencies. Only read, never patched.
async function install(version, work) {
	const shared = (process.env.NODE_PATH || "").split(":").filter(Boolean).find((dir) => hasVersion(dir, version));
	if (shared) {   // a global install nests the dependencies inside the package
		const nested = join(packageIn(shared), "node_modules");
		return { agent: packageIn(shared), scope: join(nested, "@earendil-works"), deps: nested };
	}
	const cached = cacheDir(version);
	let modules = cached && join(cached, "node_modules");
	if (!modules || !hasVersion(modules, version)) {
		const r = await run("npm", ["install", "--ignore-scripts", "--no-audit", "--no-fund", "--prefix", work, `@earendil-works/pi-coding-agent@${version}`]);
		assert.equal(r.status, 0, `npm install failed:\n${r.stdout}${r.stderr}`);
		modules = join(work, "node_modules");
		if (cached) keep(work, cached);
	}
	return { agent: packageIn(modules), scope: join(modules, "@earendil-works"), deps: modules };
}

// A private copy laid out as a local install: the @earendil-works packages, which the patch edits, side by side, and links to the rest, which it does not.
function copyOf(from) {
	const dir = mkdtempSync(join(tmpdir(), "btw-pi-copy-"));
	const modules = join(dir, "node_modules");
	const scope = join(modules, "@earendil-works");
	const own = (root) => (src) => relative(root, src).split("/")[0] !== "node_modules";
	const packages = new Map([["pi-coding-agent", from.agent], ...readdirSync(from.scope).map((name) => [name, join(from.scope, name)])]);
	for (const [name, src] of packages) {
		cpSync(src, join(scope, name), { recursive: true, filter: own(src) });
		const nested = join(src, "node_modules");
		if (nested !== from.deps && existsSync(nested)) symlinkSync(nested, join(scope, name, "node_modules"));
	}
	for (const name of readdirSync(from.deps)) if (name !== "@earendil-works") symlinkSync(join(from.deps, name), join(modules, name));
	const root = join(scope, "pi-coding-agent");
	const patch = (profile, ...args) => run(process.execPath, [PATCH, ...args], {
		env: { PATH: dirname(process.execPath), HOME: dir, PI_ROOT: root, PI_CHEZMOI_PROFILE: profile },
	});
	return { dir, scope, root, patch, remove: () => rmSync(dir, { recursive: true, force: true }) };
}

async function withCopy(from, body) {
	const copy = copyOf(from);
	try { await body(copy); } finally { copy.remove(); }
}

describe("btw-native-session on published Pi", { concurrency: VERSIONS.length }, () => {
	for (const { version, payload, edits } of VERSIONS) describe(`Pi ${version}`, () => {
		let work, from, original;
		before(async () => {
			work = mkdtempSync(join(tmpdir(), "btw-pi-install-"));
			from = await install(version, work);
			await withCopy(from, (s) => {
				// The package under test, wherever it came from: two versions can pick the same payload, so nothing else would show a wrong one.
				assert.equal(JSON.parse(readFileSync(join(s.root, "package.json"), "utf8")).version, version);
				original = tree(s.scope);
			});
		});
		after(() => rmSync(work, { recursive: true, force: true }));

		test("apply patches the real anchors, is idempotent, and rollback restores the pristine tree", () => withCopy(from, async (s) => {
			const check = await s.patch("personal", "--check");
			assert.equal(check.status, 0, check.stdout + check.stderr);
			assert.ok(check.stdout.includes(`payload ${payload}\n`), `the dispatcher picks ${payload}: ${check.stdout}`);
			assert.equal(lastJson(check.stdout).pendingFiles, PATCHED_FILES, "--check sees every file to patch");
			assert.deepEqual(tree(s.scope), original, "--check writes nothing");

			const applied = await s.patch("personal");
			assert.equal(applied.status, 0, applied.stdout + applied.stderr);
			const patched = tree(s.scope);
			const changed = Object.keys(patched).filter((f) => patched[f] !== original[f]);
			assert.equal(changed.length, PATCHED_FILES, `${PATCHED_FILES} files changed, got ${changed.length}`);
			for (const f of ["pi-tui/dist/tui.js", "pi-tui/dist/index.js", "pi-tui/dist/index.d.ts"]) {
				assert.ok(changed.includes(f), `the unbundled pi-tui file ${f} is patched (a port must not lose the pi-tui edits)`);
			}

			const again = await s.patch("personal");
			assert.equal(again.status, 0, again.stdout + again.stderr);
			assert.equal(lastJson(again.stdout).pendingFiles, 0, "second apply has nothing pending");
			assert.deepEqual(tree(s.scope), patched, "second apply changes nothing");

			const back = await s.patch("personal", "--rollback");
			assert.equal(back.status, 0, back.stdout + back.stderr);
			assert.deepEqual(tree(s.scope), original, "rollback restores the pristine tree byte for byte");
		}));

		test("select, input and confirm each hand their dialog a hosted-UI ticket", () => withCopy(from, async (s) => {
			const applied = await s.patch("personal");
			assert.equal(applied.status, 0, applied.stdout + applied.stderr);
			// Both copies must hand over the ticket: the unbundled interactive-mode.js (SDK use) and the
			// bundle chunk the CLI runs. The round-1 bug was a stale call in both; a probe on only one
			// copy would let the other regress with CI green.
			for (const probe of ["btw-ticket-probe.mjs", "btw-ticket-probe-bundle.mjs"]) {
				const r = await run(process.execPath, [join(ROOT, "tests/pi-patches/support", probe), s.root], { timeout: 30000 });
				assert.equal(r.status, 0, `${probe} failed: ${r.stdout}${r.stderr}`);
				const results = lastJson(r.stdout);
				for (const kind of ["select", "input", "confirm"]) {
					assert.equal(results[kind].ticketComponentSet, true, `${probe}: ${kind} dialog got its ticket.component`);
					assert.equal(results[kind].error, undefined, `${probe}: ${kind} dialog raised no error`);
				}
			}
		}));

		test("the work profile applies the same payload", () => withCopy(from, async (s) => {
			const r = await s.patch("axon-work-computer");
			assert.equal(r.status, 0, r.stdout + r.stderr);
			assert.notDeepEqual(tree(s.scope), original, "work profile patched the tree");
		}));

		test("one drifted anchor fails loudly and writes nothing", () => withCopy(from, async (s) => {
			const chunks = join(s.root, "dist/bundle/chunks");
			const edit = JSON.parse(readFileSync(join(dirname(PATCH), edits), "utf8")).find((e) => e.path.startsWith("dist/bundle/chunks/") && e.old.length > 40);
			const chunk = readdirSync(chunks).find((n) => n.endsWith(".js") && readFileSync(join(chunks, n), "utf8").includes(edit.old));
			assert.ok(chunk, `the anchor is in a bundle chunk of the real Pi ${version}`);
			const file = join(chunks, chunk);
			writeFileSync(file, readFileSync(file, "utf8").replace(edit.old, () => edit.old.slice(0, -3) + "XXX"));
			const drifted = tree(s.scope);
			const r = await s.patch("personal");
			assert.equal(r.status, 1, r.stdout + r.stderr);
			assert.match(r.stderr, /anchor drift|no files were changed/);
			assert.deepEqual(tree(s.scope), drifted, "nothing was written");
		}));
	});
});
