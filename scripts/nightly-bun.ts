import { appendFileSync } from "node:fs";
import { test } from "bun:test";

export function nightlyTest(file: string) {
	const journal = process.env.CI_NIGHTLY_EVENTS;
	if (!journal) return test;
	return (name: string, body: () => unknown) => test(name, async () => {
		const record = (step: string | null) => appendFileSync(journal, JSON.stringify([process.pid, "Bun " + file + " " + name, step]) + "\n");
		record("running Bun test " + name);
		try {
			await body();
		} catch (error) {
			const frame = error instanceof Error && error.stack?.match(/([^/\s]+\.\w+:[0-9]+):[0-9]+/);
			record(frame ? frame[1] : "Bun test failed");
			throw error;
		} finally {
			record(null);
		}
	});
}
