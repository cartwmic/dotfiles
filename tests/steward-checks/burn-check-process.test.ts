// burn-check.ts run as a real process, the way a steward runs it: a check input on stdin, a stand-in hub, a fake `op`, and a scratch HOME with scratch XDG folders.
// It reads the printed JSON, the steward-checks.jsonl row and the host config file. Nothing here touches the real home directory.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, beforeEach, describe, it } from "node:test";
import { fileURLToPath } from "node:url";
import { startHub, weekly } from "./hub.ts";
import type { Hub } from "./hub.ts";

const SCRIPT = fileURLToPath(new URL("../../dot_local/share/steward-checks/burn-check.ts", import.meta.url));
const KEY = "HUB-KEY-VALUE";
const REF = "op://some-vault/some-item/some-field";
const SERVICE_TOKEN = "SERVICE-TOKEN-VALUE";
const RESET = "2099-01-01T00:00:00.000Z";
// Keep migrated readings inside the process's 14-day history window.
const TWO_DAYS_AGO = new Date(Date.now() - 2 * 24 * 3_600_000).toISOString();
const INPUT = JSON.stringify({ v: 1, lead: { id: 0, name: "steward-token-burn-rate", type: "steward" }, schedule: "burn-rate", run: { id: 1764950400000, occurrence: "2026-12-05T16:00:00.000Z", attempt: 1, reason: "scheduled" }, options: {}, earlier: [] });

interface Done {
  code: number | null;
  stdout: string;
  stderr: string;
}

describe("burn-check.ts as a process", () => {
  let hub: Hub;
  let home: string;
  beforeEach(async () => {
    hub = await startHub({ key: KEY });
    hub.setAccounts([{ auth_index: "c", provider: "claude", email: "c@example.test", usage: weekly(33, RESET) }]);
    home = mkdtempSync(join(tmpdir(), "burn-process-"));
    // The fake op the shim path points at: it answers the hub key, or fails and prints the token and the reference, as a bad op might.
    mkdirSync(join(home, ".local/share/op-shim"), { recursive: true });
    writeFileSync(
      join(home, ".local/share/op-shim/op"),
      `#!/bin/sh\necho "$* token=$OP_SERVICE_ACCOUNT_TOKEN cwd=$(pwd)" >> "$HOME/op-calls.log"\nif [ -f "$HOME/op-fails" ]; then echo "cannot read $2 with $OP_SERVICE_ACCOUNT_TOKEN" >&2; exit 1; fi\necho ${KEY}\n`,
    );
    chmodSync(join(home, ".local/share/op-shim/op"), 0o755);
    mkdirSync(join(home, ".config/agent-harness"), { recursive: true });
    writeFileSync(join(home, ".config/agent-harness/op-service-token"), `${SERVICE_TOKEN}\n`);
  });
  afterEach(async () => {
    await hub.stop();
    rmSync(home, { recursive: true, force: true });
  });

  const hostFile = (): string => join(home, ".config/agent-harness/token-burn.json");
  const logFile = (): string => join(home, "state/agent-ops/steward-checks.jsonl");
  const legacyDir = (): string => join(home, ".local/share/coordinator");
  const writeHost = (config: unknown): void => writeFileSync(hostFile(), typeof config === "string" ? config : JSON.stringify(config), { mode: 0o600 });
  const config = (): Record<string, unknown> => ({ limits_hub_url: hub.url, limits_hub_key: REF });
  const rows = (): Array<Record<string, unknown>> => readFileSync(logFile(), "utf8").trim().split("\n").map((l) => JSON.parse(l) as Record<string, unknown>);

  function run(args: string[] = ["--always"], input = INPUT, extraEnv: Record<string, string> = {}): Promise<Done> {
    // The environment is built from scratch: no COORDINATOR_STATE_DIR or XDG variable of the machine leaks in.
    const env = { PATH: process.env.PATH ?? "/usr/bin:/bin", HOME: home, XDG_CONFIG_HOME: join(home, ".config"), XDG_STATE_HOME: join(home, "state"), ...extraEnv };
    return new Promise((resolve, reject) => {
      const child = spawn(process.execPath, ["--experimental-strip-types", "--disable-warning=ExperimentalWarning", SCRIPT, ...args], { env, cwd: home });
      let stdout = "";
      let stderr = "";
      child.stdout.on("data", (d: Buffer) => (stdout += d));
      child.stderr.on("data", (d: Buffer) => (stderr += d));
      child.on("error", reject);
      child.on("close", (code) => resolve({ code, stdout, stderr }));
      child.stdin.end(input);
    });
  }
  const printed = (done: Done): { wake: boolean; text: string; result: Record<string, unknown>; error?: string } => JSON.parse(done.stdout.trim().split("\n").pop()!);
  const noSecrets = (...texts: string[]): void => {
    for (const text of texts) {
      for (const secret of [KEY, SERVICE_TOKEN, "op://", "some-vault"]) assert.ok(!text.includes(secret), `a secret (${secret === KEY ? "the hub key" : secret}) leaked`);
    }
  };

  it("with the host config: prints the check output, logs one row of the schema, matches the stdin run id, and leaks nothing", async () => {
    writeHost(config());
    const done = await run();
    assert.equal(done.code, 0, done.stderr);
    const out = printed(done);
    assert.equal(out.wake, true);
    assert.ok(out.text.includes("Daily weekly-limit reading"));
    assert.ok(out.text.includes("c@example.test: 67% left."));
    assert.ok(!out.text.includes("ledger bearings"), "the text no longer points at the coordinator ledger");
    assert.deepEqual(Object.keys(out).sort(), ["result", "text", "wake"]);

    const [row, ...rest] = rows();
    assert.equal(rest.length, 0);
    assert.deepEqual(Object.keys(row!), ["ts", "run_id", "schedule", "check", "mode", "outcome", "duration_ms", "hub", "config_source"]);
    assert.equal(row!.run_id, 1764950400000, "the row carries the run id the steward gave");
    assert.deepEqual([row!.schedule, row!.check, row!.mode, row!.outcome, row!.hub, row!.config_source], ["burn-rate", "burn", "always", "wake", "read", "host"]);
    assert.equal(typeof row!.duration_ms, "number");
    assert.ok(!Number.isNaN(Date.parse(String(row!.ts))));
    noSecrets(done.stdout, done.stderr, readFileSync(logFile(), "utf8"));

    const op = readFileSync(join(home, "op-calls.log"), "utf8");
    assert.ok(op.startsWith(`read ${REF} token=${SERVICE_TOKEN} cwd=`), "op ran as `op read <ref>` under the service token");
    assert.ok(op.trim().endsWith(home.split("/").pop()!), "op ran from the home directory");
    assert.ok(existsSync(join(home, "state/steward-checks/burn-rate/latest.json")), "state is under the steward-checks state folder");
  });

  it("without --always and without a gap it is quiet, and the row says so", async () => {
    writeHost(config());
    const done = await run([]);
    assert.equal(printed(done).wake, false);
    const row = rows()[0]!;
    assert.deepEqual([row.outcome, row.mode], ["quiet", "default"]);
  });

  it("neither config file: prints the error the steward turns into precheck-failed, and logs config_source missing", async () => {
    const done = await run();
    assert.equal(done.code, 0);
    const out = printed(done);
    assert.equal(out.wake, false);
    assert.equal(out.error, "burn: token-burn.json not set");
    const row = rows()[0]!;
    assert.deepEqual([row.outcome, row.hub, row.config_source], ["error", "not-configured", "missing"]);
  });

  it("a malformed host file is an error, never a fall back to the old config, and the file is left as it was", async () => {
    mkdirSync(legacyDir(), { recursive: true });
    writeFileSync(join(legacyDir(), "config.json"), JSON.stringify(config()));
    writeHost("{ not json");
    const done = await run();
    assert.equal(printed(done).error, "burn: token-burn.json is not valid JSON");
    assert.equal(readFileSync(hostFile(), "utf8"), "{ not json");
    assert.equal(rows()[0]!.config_source, "host");
    assert.equal(rows()[0]!.outcome, "error");
  });

  // FALLBACK-REMOVE: the next three cases test legacy-coordinator.ts and go with it.
  it("falls back to the old coordinator config, seeds the host file with only the three keys (mode 0600), and never uses the old op_command", async () => {
    mkdirSync(legacyDir(), { recursive: true });
    writeFileSync(join(home, "legacy-op-ran"), "");
    writeFileSync(join(home, "legacy-op"), `#!/bin/sh\necho ran > "$HOME/legacy-op-ran"\necho ${KEY}\n`);
    chmodSync(join(home, "legacy-op"), 0o755);
    writeFileSync(join(legacyDir(), "config.json"), JSON.stringify({ ...config(), burn_accounts: ["c@example.test"], op_command: join(home, "legacy-op"), op_token_file: "/elsewhere", other: "x" }));
    const first = await run();
    assert.equal(first.code, 0, first.stderr);
    assert.equal(printed(first).wake, true);
    assert.equal(rows()[0]!.config_source, "seeded");
    assert.deepEqual(JSON.parse(readFileSync(hostFile(), "utf8")), { limits_hub_url: hub.url, limits_hub_key: REF, burn_accounts: ["c@example.test"] });
    assert.equal(statSync(hostFile()).mode & 0o777, 0o600);
    assert.equal(readFileSync(join(home, "legacy-op-ran"), "utf8"), "", "the old op_command was never run");
    const second = await run();
    assert.equal(printed(second).wake, true);
    assert.equal(rows()[1]!.config_source, "host", "the next call finds the seeded file");
    noSecrets(first.stdout, first.stderr, second.stdout, second.stderr, readFileSync(logFile(), "utf8"));
  });

  it("an old config without a hub url and key seeds nothing", async () => {
    mkdirSync(legacyDir(), { recursive: true });
    writeFileSync(join(legacyDir(), "config.json"), JSON.stringify({ limits_hub_url: hub.url, op_command: "x" }));
    const done = await run();
    assert.match(printed(done).error ?? "", /limits_hub_url or limits_hub_key is not set/);
    assert.ok(!existsSync(hostFile()));
    assert.equal(rows()[0]!.config_source, "coordinator-fallback");
  });

  it("copies the old burn history once, never over a file that is already there, and leaves the old files in place", async () => {
    writeHost(config());
    mkdirSync(join(legacyDir(), "burn-rate"), { recursive: true });
    const oldHistory = `${JSON.stringify({ at: TWO_DAYS_AGO, account: "c@example.test", usedPercent: 20, resetsAt: RESET })}\n`;
    writeFileSync(join(legacyDir(), "burn-rate/history.jsonl"), oldHistory);
    writeFileSync(join(legacyDir(), "burn-rate/woke.json"), JSON.stringify({ key: "burn-gap:old", at: TWO_DAYS_AGO }));
    const first = await run();
    assert.equal(first.code, 0, first.stderr);
    const burn = join(home, "state/steward-checks/burn-rate");
    assert.ok(readFileSync(join(burn, "history.jsonl"), "utf8").startsWith(oldHistory), "the old history is the start of the new one");
    assert.deepEqual(JSON.parse(readFileSync(join(burn, "woke.json"), "utf8")), { key: "burn-gap:old", at: TWO_DAYS_AGO });
    assert.deepEqual(rows()[0]!.state_migrated, ["history.jsonl", "woke.json"]);
    assert.equal(readFileSync(join(legacyDir(), "burn-rate/history.jsonl"), "utf8"), oldHistory, "copy, not move");
    // A second call copies nothing, and a history that is already there is not replaced.
    writeFileSync(join(legacyDir(), "burn-rate/history.jsonl"), "replaced\n");
    await run();
    assert.ok(!("state_migrated" in rows()[1]!));
    assert.ok(readFileSync(join(burn, "history.jsonl"), "utf8").startsWith(oldHistory));
  });

  it("COORDINATOR_STATE_DIR moves the old folder, as the coordinator read it", async () => {
    writeHost(config());
    const other = join(home, "other-state");
    mkdirSync(join(other, "burn-rate"), { recursive: true });
    writeFileSync(join(other, "burn-rate/woke.json"), JSON.stringify({ key: "burn-gap:other", at: TWO_DAYS_AGO }));
    await run(["--always"], INPUT, { COORDINATOR_STATE_DIR: other });
    assert.deepEqual(rows()[0]!.state_migrated, ["woke.json"]);
  });

  it("an op that fails and prints the token and the reference: the check is op-failed, quiet, and leaks neither into stdout, stderr or the log", async () => {
    writeHost(config());
    writeFileSync(join(home, "op-fails"), "");
    const done = await run([]);
    assert.equal(done.code, 0, done.stderr);
    assert.equal(printed(done).wake, false);
    assert.equal(rows()[0]!.hub, "op-failed");
    noSecrets(done.stdout, done.stderr, readFileSync(logFile(), "utf8"));
  });

  it("a hub that is down does not wake without --always, and the row says down", async () => {
    writeHost(config());
    hub.failAll(500);
    const done = await run([]);
    assert.equal(printed(done).wake, false);
    assert.deepEqual([rows()[0]!.hub, rows()[0]!.outcome], ["down", "quiet"]);
    const daily = await run();
    assert.equal(printed(daily).wake, true);
    assert.ok(printed(daily).text.includes("The limits hub could not be read"));
  });

  it("a stdin that is not a check input exits 1 with a sentence on stderr, and logs an error row with no run id", async () => {
    writeHost(config());
    const done = await run([], "not json");
    assert.equal(done.code, 1);
    assert.match(done.stderr, /burn check: stdin is not JSON/);
    const row = rows()[0]!;
    assert.deepEqual([row.outcome, row.run_id, row.schedule], ["error", null, null]);
  });
});
