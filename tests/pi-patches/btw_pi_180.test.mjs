// node --test tests/pi-patches/btw_pi_180.test.mjs
// btw-native-session against the real, published Pi 1.8.0 package (the one anchor set the other tests cannot fake).
// Needs the network and npm: it installs @earendil-works/pi-coding-agent@1.8.0 into a temp dir, then copies the tree before each patch run.
// A failed install fails the test; it is not skipped, so CI cannot pass without the real package.
// The ticket probes drive the patched hosted select/input/confirm paths and fail unless every dialog kind got its ticket,
// once through the unbundled interactive-mode.js and once through the bundle chunk the CLI runs (the 1.8.0 port initially
// lost the select ticket to a stale five-argument showExtensionSelector call, in both copies).
import test, { before, after } from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { cpSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, renameSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { homedir, tmpdir } from "node:os";
import { dirname, join, relative } from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "../..");
const PATCH = join(ROOT, "dot_local/share/pi-patches/btw-native-session/patch.mjs");
const PI_VERSION = "1.8.0";

let work, installedPrefix, pristine, original;
const files = (dir) => readdirSync(dir, { withFileTypes: true }).flatMap((e) => (e.isDirectory() ? files(join(dir, e.name)) : [join(dir, e.name)]));
const tree = (dir) => Object.fromEntries(files(dir).map((f) => [relative(dir, f), createHash("sha256").update(readFileSync(f)).digest("hex")]));

function cacheDir() {
	if (process.env.CI_OLD_SUITE === "1") return null;
	const base = process.env.XDG_CACHE_HOME || (process.env.HOME ? join(process.env.HOME, ".cache") : join(homedir(), ".cache"));
	return base ? join(base, "dotfiles-ci", `pi-sdk-${PI_VERSION}-node${process.version}`) : null;
}

function hasVersion(prefix) {
	try {
		return JSON.parse(readFileSync(join(prefix, "node_modules/@earendil-works/pi-coding-agent/package.json"), "utf8")).version === PI_VERSION;
	} catch { return false; }
}

before(() => {
	const cached = cacheDir();
	if (cached && hasVersion(cached)) {
		installedPrefix = cached;
	} else {
		work = mkdtempSync(join(tmpdir(), "btw-pi-180-"));
		const r = spawnSync("npm", ["install", "--ignore-scripts", "--no-audit", "--no-fund", "--prefix", work, `@earendil-works/pi-coding-agent@${PI_VERSION}`], { encoding: "utf8" });
		assert.equal(r.status, 0, `npm install failed:\n${r.stdout}${r.stderr}`);
		installedPrefix = work;
		if (cached) {
			let part;
			try {
				mkdirSync(dirname(cached), { recursive: true });
				part = mkdtempSync(join(dirname(cached), ".part-pi180-"));
				cpSync(work, part, { recursive: true });
				try {
					renameSync(part, cached);
					part = null;
					installedPrefix = cached;
				} catch {
					rmSync(part, { recursive: true, force: true });
					part = null;
					if (hasVersion(cached)) installedPrefix = cached;
				}
			} catch {
				if (part) rmSync(part, { recursive: true, force: true });
			}
		}
	}
	pristine = join(installedPrefix, "node_modules/@earendil-works");
	const version = JSON.parse(readFileSync(join(pristine, "pi-coding-agent/package.json"), "utf8")).version;
	assert.equal(version, PI_VERSION);
	original = tree(pristine);
});
after(() => { if (work) rmSync(work, { recursive: true, force: true }); });

// Patches a private copy; the pristine install is never written. Only the @earendil-works scope is copied (the patch reads nothing else).
function copy() {
	const dir = mkdtempSync(join(tmpdir(), "btw-pi-180-copy-"));
	const scope = join(dir, "node_modules/@earendil-works");
	cpSync(pristine, scope, { recursive: true });
	const run = (profile, ...args) => spawnSync(process.execPath, [PATCH, ...args], {
		encoding: "utf8", env: { PATH: dirname(process.execPath), HOME: dir, PI_ROOT: join(scope, "pi-coding-agent"), PI_CHEZMOI_PROFILE: profile },
	});
	return { dir, scope, run };
}

test("Pi 1.8.0: apply patches the real anchors, is idempotent, and rollback restores the pristine tree", () => {
	const s = copy();
	try {
		const check = s.run("personal", "--check");
		assert.equal(check.status, 0, check.stdout + check.stderr);
		assert.match(check.stdout, /payload patch\.pi-1\.8\.mjs/, "the dispatcher picks the 1.8 payload");
		assert.equal(JSON.parse(check.stdout.trim().split("\n").at(-1)).pendingFiles, 21, "--check sees the 21 files 1.6.0 also patched");
		assert.deepEqual(tree(s.scope), original, "--check writes nothing");

		const applied = s.run("personal");
		assert.equal(applied.status, 0, applied.stdout + applied.stderr);
		const patched = tree(s.scope);
		const changed = Object.keys(patched).filter((f) => patched[f] !== original[f]);
		assert.equal(changed.length, 21, `21 files changed, got ${changed.length}`);
		for (const f of ["pi-tui/dist/tui.js", "pi-tui/dist/index.js", "pi-tui/dist/index.d.ts"]) {
			assert.ok(changed.includes(f), `the unbundled pi-tui file ${f} is patched (the five 1.6.0 pi-tui edits must survive the 1.8.0 port)`);
		}

		const again = s.run("personal");
		assert.equal(again.status, 0, again.stdout + again.stderr);
		assert.equal(JSON.parse(again.stdout.trim().split("\n").at(-1)).pendingFiles, 0, "second apply has nothing pending");
		assert.deepEqual(tree(s.scope), patched, "second apply changes nothing");

		const back = s.run("personal", "--rollback");
		assert.equal(back.status, 0, back.stdout + back.stderr);
		assert.deepEqual(tree(s.scope), original, "rollback restores the pristine tree byte for byte");
	} finally { rmSync(s.dir, { recursive: true, force: true }); }
});

test("Pi 1.8.0: select, input and confirm each hand their dialog a hosted-UI ticket", () => {
	// Needs hoisted dependencies alongside @earendil-works: the probe imports the unbundled
	// interactive-mode.js, which pulls pi-ai and its hoisted dependencies.
	const dir = mkdtempSync(join(tmpdir(), "btw-pi-180-probe-"));
	try {
		if (process.env.CI_OLD_SUITE === "1") {
			const install = spawnSync("npm", ["install", "--ignore-scripts", "--no-audit", "--no-fund", "--prefix", dir, `@earendil-works/pi-coding-agent@1.8.0`], { encoding: "utf8" });
			assert.equal(install.status, 0, `npm install failed:\n${install.stdout}${install.stderr}`);
		} else {
			// Copy only @earendil-works (what patch.mjs mutates) and symlink hoisted dependencies from the cached prefix.
			const srcNm = join(installedPrefix, "node_modules");
			const dstNm = join(dir, "node_modules");
			mkdirSync(dstNm, { recursive: true });
			for (const entry of readdirSync(srcNm)) {
				if (entry === "@earendil-works") {
					cpSync(join(srcNm, entry), join(dstNm, entry), { recursive: true });
				} else {
					symlinkSync(join(srcNm, entry), join(dstNm, entry));
				}
			}
		}
		const root = join(dir, "node_modules/@earendil-works/pi-coding-agent");
		const run = (...args) => spawnSync(process.execPath, [PATCH, ...args], {
			encoding: "utf8", env: { PATH: dirname(process.execPath), HOME: dir, PI_ROOT: root, PI_CHEZMOI_PROFILE: "personal" },
		});
		const applied = run();
		assert.equal(applied.status, 0, applied.stdout + applied.stderr);
		// Both copies must hand over the ticket: the unbundled interactive-mode.js (SDK use) and the
		// bundle chunk the CLI runs. The round-1 bug was a stale call in both; a probe on only one
		// copy would let the other regress with CI green.
		for (const probe of ["btw-ticket-probe.mjs", "btw-ticket-probe-bundle.mjs"]) {
			const r = spawnSync(process.execPath, [join(ROOT, "tests/pi-patches/support", probe), root], { encoding: "utf8", timeout: 30000 });
			assert.equal(r.status, 0, probe + " failed: " + r.stdout + r.stderr);
			const results = JSON.parse(r.stdout.trim().split("\n").at(-1));
			for (const kind of ["select", "input", "confirm"]) {
				assert.equal(results[kind].ticketComponentSet, true, `${probe}: ${kind} dialog got its ticket.component`);
				assert.equal(results[kind].error, undefined, `${probe}: ${kind} dialog raised no error`);
			}
		}
	} finally { rmSync(dir, { recursive: true, force: true }); }
});

test("Pi 1.8.0: the work profile applies the same payload", () => {
	const s = copy();
	try {
		const r = s.run("axon-work-computer");
		assert.equal(r.status, 0, r.stdout + r.stderr);
		assert.notDeepEqual(tree(s.scope), original, "work profile patched the tree");
	} finally { rmSync(s.dir, { recursive: true, force: true }); }
});

test("Pi 1.8.0: one drifted anchor fails loudly and writes nothing", () => {
	const s = copy();
	try {
		const chunks = join(s.scope, "pi-coding-agent/dist/bundle/chunks");
		const edits = JSON.parse(readFileSync(join(dirname(PATCH), "edits.pi-1.8.0.json"), "utf8"));
		const edit = edits.find((e) => e.path.startsWith("dist/bundle/chunks/") && e.old.length > 40);
		const chunk = readdirSync(chunks).find((n) => n.endsWith(".js") && readFileSync(join(chunks, n), "utf8").includes(edit.old));
		assert.ok(chunk, "the anchor is in a bundle chunk of the real Pi 1.8.0");
		const file = join(chunks, chunk);
		writeFileSync(file, readFileSync(file, "utf8").replace(edit.old, () => edit.old.slice(0, -3) + "XXX"));
		const drifted = tree(s.scope);
		const r = s.run("personal");
		assert.equal(r.status, 1, r.stdout + r.stderr);
		assert.match(r.stderr, /anchor drift|no files were changed/);
		assert.deepEqual(tree(s.scope), drifted, "nothing was written");
	} finally { rmSync(s.dir, { recursive: true, force: true }); }
});
