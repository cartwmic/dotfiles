import { channel } from "node:diagnostics_channel";
import { appendFileSync } from "node:fs";
import { beforeEach, afterEach } from "node:test";

const journal = process.env.CI_NIGHTLY_EVENTS;
const prefix = process.argv[1]?.endsWith("/pi-trim/runtime.test.mjs") ? "Terminal " : "Node ";
const worker = process.env.NODE_TEST_CONTEXT === "child-v8" ? process.ppid : process.pid;
const record = (t, step) => appendFileSync(journal, JSON.stringify([worker, prefix + (t.fullName ?? t.name), step]) + "\n");
beforeEach(t => record(t, "running Node test " + t.name));
channel("ci.test.step").subscribe(({ t, name }) => record(t, "running " + name));
afterEach(t => {
	if (t.error || t.passed === false) {
		const frame = (t.error?.cause ?? t.error)?.stack?.match(/([^/\s]+\.\w+:[0-9]+):[0-9]+/);
		record(t, frame?.[1] ?? "executing " + t.name);
	}
	record(t, null);
});
