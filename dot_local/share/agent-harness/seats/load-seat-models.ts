// Reads ~/.config/agent-harness/seat-models.json, the one file that says which model each agent seat runs.
// The T3 workflows in ~/.t3/workflows take their models from it. Change a seat with `seat-models set <seat> ...`, or by hand; never here.
// chezmoi creates that file once, when it is missing, and never overwrites it. There is no fallback: a missing or invalid file fails closed.
// Personal profile only, like the workflows that import it. SEAT_MODELS_PATH points the reader at another file (tests do).
// `seat-models check` applies the same rules and prints the reason.
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";

// Same shape as T3's ProviderOptionSelection: an array of { id, value }.
export interface ProviderOption {
  id: string;
  value: string | boolean;
}
export interface SeatModel {
  label: string;
  instanceId: string;
  model: string;
  options: ProviderOption[];
}
export interface Reviewer extends SeatModel {
  name: string;
}
export interface SeatModels {
  version: number;
  main: SeatModel;
  coordinator: SeatModel;
  lead: SeatModel;
  planner: SeatModel;
  builder: SeatModel;
  builder_small: SeatModel;
  scout: SeatModel;
  computer: SeatModel;
  swarm_workers: SeatModel;
  swarm_synthesis: SeatModel;
  reviewers: Reviewer[];
}

const SEATS = [
  "main",
  "coordinator",
  "lead",
  "planner",
  "builder",
  "builder_small",
  "scout",
  "computer",
  "swarm_workers",
  "swarm_synthesis",
] as const;

export function seatModelsPath(): string {
  return process.env.SEAT_MODELS_PATH || path.join(os.homedir(), ".config/agent-harness/seat-models.json");
}

function text(v: unknown): boolean {
  return typeof v === "string" && v.trim().length > 0;
}

function checkSeat(where: string, seat: any): void {
  if (!seat || typeof seat !== "object" || !text(seat.label) || !text(seat.instanceId) || !text(seat.model)) {
    throw new Error(`${where} needs label, instanceId and model`);
  }
  if (!Array.isArray(seat.options)) throw new Error(`${where}.options must be an array of { id, value }`);
  for (const o of seat.options) {
    if (!o || !text(o.id) || !(typeof o.value === "boolean" || text(o.value))) {
      throw new Error(`${where}.options entry must be { id: text, value: text or boolean }, got ${JSON.stringify(o)}`);
    }
  }
}

// Throws with the file, the reason and the command that checks it. Callers fail closed on it.
export function loadSeatModels(): SeatModels {
  const file = seatModelsPath();
  const fail = (reason: string) => new Error(`seat models file ${file} is missing or invalid: ${reason}. Run: seat-models check`);
  let raw: any;
  try {
    raw = JSON.parse(fs.readFileSync(file, "utf8"));
  } catch (err) {
    throw fail(`cannot read or parse it (${String((err as Error).message ?? err)})`);
  }
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) throw fail("the top level must be an object");
  // seats.json is read once for the whole load. Every check below uses this one revision, so a change to the file mid-load cannot mix two.
  const policy = readPolicy();
  try {
    if (raw.version !== 1) throw new Error("version must be 1");
    if (raw.reviewer !== undefined) throw new Error("reviewer is not a key: list the reviewers in the reviewers array");
    for (const seat of SEATS) {
      checkSeat(seat, raw[seat]);
      checkInstance(policy, seat, raw[seat].instanceId, seat);
      checkEffort(policy, seat, raw[seat]);
      checkModel(policy, seat, raw[seat]);
    }
    if (!Array.isArray(raw.reviewers) || raw.reviewers.length === 0) throw new Error("reviewers must list at least one reviewer");
    const seen = new Set<string>();
    raw.reviewers.forEach((r: any, i: number) => {
      checkSeat(`reviewers[${i}]`, r);
      checkInstance(policy, `reviewers[${i}]`, r.instanceId, null);
      checkEffort(policy, `reviewers[${i}]`, r);
      checkModel(policy, `reviewers[${i}]`, r);
      if (!text(r.name) || !/^[a-z0-9-]+$/.test(r.name)) throw new Error(`reviewers[${i}].name must be lowercase letters, digits or dashes`);
      if (seen.has(r.name)) throw new Error(`reviewers[${i}].name ${r.name} is used twice`);
      seen.add(r.name);
    });
  } catch (err) {
    throw fail(String((err as Error).message));
  }
  return raw as SeatModels;
}

// The part T3's agent() takes as `model`.
export function modelOf(seat: SeatModel): { instanceId: string; model: string; options: ProviderOption[] } {
  return { instanceId: seat.instanceId, model: seat.model, options: seat.options };
}

// ---- t3_adapters (AGENT-41 run 3): the seat-file side of per-seat T3 instances --------------------------------------
// Reads seats.json, the seat file. One rule, stated once: loading never throws. A missing or unreadable policy file, or an
// instance id no rule maps, gives null (no harness, no effort option, no adapter). Only withEffort throws, so a fast reader
// with an effort value its harness does not allow is refused, never started. SEATS_POLICY_PATH points the reader at another file.
// loadSeatModels reads the policy once and uses that one revision for every check. Each exported helper reads it once per call.

export interface Adapter {
  enabled: boolean;
  driver: string | null;
  prefix: string | null;
  // A dedicated instance name with one {seat} (codex: seat-{seat}-codex), or null. Its legacy prefix (codex-seat-) is cleanup-only.
  instance_pattern?: string | null;
  legacy_prefix?: string | null;
  os: string[];
  seat_env: string | string[] | null;
  effort_values: string[];
  // Claude's values depend on the model, so a harness with this map is checked per model (withEffort reads the seat's model).
  // A model not in the map has no allowed values.
  effort_values_by_model?: Record<string, string[]>;
  fast_reader_effort: string | null;
  hidden_models: string[];
  // Codex only: the dedicated seats that get a Codex instance (["lead", "builder"]). Other harnesses have no such list.
  seats?: string[];
}

export function seatsPolicyPath(): string {
  return process.env.SEATS_POLICY_PATH || path.join(os.homedir(), ".local/share/agent-harness/seats/seats.json");
}

// One parsed seats.json, or null. The internal helpers take it as `policy`, so one load or one call never mixes two revisions.
type Policy = any;

function readPolicy(): Policy | null {
  try {
    const raw = JSON.parse(fs.readFileSync(seatsPolicyPath(), "utf8"));
    return raw && typeof raw === "object" && !Array.isArray(raw) ? raw : null;
  } catch {
    return null;
  }
}

// Hand-made instances (not generated by the T3 template), each with its harness. HandMadeAgreementTest (tests/seat-models) holds this equal
// to HAND_MADE in seats/seat_policy.py.
const HAND_MADE: Map<string, string> = new Map([
  ["claudeAgent", "claude"],
  ["claude-hub", "claude"],
  ["coordinator", "claude"],
  ["codex", "codex"],
  ["codex-hub", "codex"],
  ["pi", "pi"],
  ["antigravity", "antigravity"],
  ["cursor", "cursor"],
]);

export { HAND_MADE };

function adaptersOf(policy: Policy | null): Record<string, any> {
  const adapters = policy?.t3_adapters;
  return adapters && typeof adapters === "object" && !Array.isArray(adapters) ? adapters : {};
}

function adapterIn(policy: Policy | null, harness: string | null): Adapter | null {
  if (!harness) return null;
  const a = policy?.t3_adapters?.[harness];
  return a && typeof a === "object" ? (a as Adapter) : null;
}

// What a dedicated-shaped id is: the harness, the seat it names, and whether it is a route. A route is one the template generates (generatesIn).
// A legacy id (the retired legacy_prefix) and any other id of a dedicated pattern is matched too, and is not a route.
export interface Dedicated { harness: string; seat: string | null; route: boolean }

function dedicatedIn(policy: Policy | null, instanceId: string): Dedicated | null {
  for (const [harness, a] of Object.entries(adaptersOf(policy)) as [string, any][]) {
    const legacy = a?.legacy_prefix;
    if (typeof legacy === "string" && instanceId.startsWith(legacy) && instanceId.length > legacy.length) {
      return { harness, seat: instanceId.slice(legacy.length), route: false };
    }
    const pattern = a?.instance_pattern;
    const parts = typeof pattern === "string" ? pattern.split("{seat}") : [];
    if (parts.length !== 2) continue;
    const [head, tail] = parts;
    if (instanceId.startsWith(head) && instanceId.endsWith(tail) && instanceId.length > head.length + tail.length) {
      const seat = instanceId.slice(head.length, instanceId.length - tail.length);
      return { harness, seat, route: generatesIn(policy, harness, seat) };
    }
  }
  return null;
}

export function dedicatedOf(instanceId: string): Dedicated | null {
  return dedicatedIn(readPolicy(), instanceId);
}

// The seats that have a Claude Code seat file: the only names a seat-<name> instance may use. A missing policy gives none. Mirrors claude_seat_names.
function claudeSeatNamesIn(policy: Policy | null): string[] {
  const seats = policy?.seats;
  if (!seats || typeof seats !== "object") return [];
  return Object.entries(seats)
    .filter(([, d]: [string, any]) => !!d && typeof d === "object" && !("variant_of" in d) && (d.harnesses?.claude?.seat_file ?? true) !== false)
    .map(([name]) => name);
}

// A harness's os list must name this platform. An empty list names none, so nothing is generated for it. process.platform is the same string
// as sys.platform (linux, darwin, win32). Mirrors platform_ok.
function platformOkIn(policy: Policy | null, harness: string): boolean {
  const names = adapterIn(policy, harness)?.os;
  return Array.isArray(names) && names.includes(process.platform);
}

// The seat capabilities the T3 template generates a prefix instance for. A variant never gets one. Mirrors GENERATED_CAPABILITIES in seat_policy.py.
const GENERATED_CAPABILITIES = ["lead", "worker", "read-only"];
const NOT_A_ROUTE = "which is not a route (retired, its harness is disabled, or its seat is not listed)";

// The seats a generated instance is made for. Mirrors generated_seat_names.
function generatedSeatNamesIn(policy: Policy | null): string[] {
  const seats = policy?.seats;
  if (!seats || typeof seats !== "object") return [];
  return Object.entries(seats)
    .filter(([name, d]: [string, any]) => !!d && typeof d === "object" && !("variant_of" in d)
      && GENERATED_CAPABILITIES.includes(d.capability) && (name !== "computer" || process.platform === "darwin" || process.platform === "linux"))
    .map(([name]) => name);
}

// The template wants an instance only where seat_env is T3_SEAT, a launch flag (text that starts with --), or a list that names COORDINATOR_SEAT.
// Mirrors seat_env_ok.
function seatEnvOk(seatEnv: unknown): boolean {
  if (seatEnv === "T3_SEAT" || (typeof seatEnv === "string" && seatEnv.startsWith("--"))) return true;
  return Array.isArray(seatEnv) && seatEnv.includes("COORDINATOR_SEAT");
}

// True when the template generates this harness's instance for this seat, before the platform check: not claude, enabled, a driver, a prefix
// or instance_pattern, a non-empty os list, a seat_env the template wants, a generated seat, and in the harness's seats list when it has one.
// Mirrors generates in seats/seat_policy.py.
function generatesIn(policy: Policy | null, harness: string, seat: string): boolean {
  const a = adapterIn(policy, harness) as any;
  if (harness === "claude" || !a || a.enabled !== true || !a.driver) return false;
  if (typeof a.prefix !== "string" && typeof a.instance_pattern !== "string") return false;
  if (!Array.isArray(a.os) || a.os.length === 0 || !seatEnvOk(a.seat_env)) return false;
  if (!generatedSeatNamesIn(policy).includes(seat)) return false;
  return !("seats" in a) || (Array.isArray(a.seats) && a.seats.includes(seat));
}

// What a prefix-shaped id (antigravity agy-seat-, pi pi-seat-) is: null when no adapter's prefix matches. It is a route only when the template
// generates it and the harness runs on this platform. Mirrors prefix_route.
export interface PrefixRoute { harness: string; seat: string; route: boolean }
function prefixRouteIn(policy: Policy | null, instanceId: string): PrefixRoute | null {
  for (const [harness, a] of Object.entries(adaptersOf(policy)) as [string, any][]) {
    const prefix = a?.prefix;
    if (typeof prefix !== "string" || !instanceId.startsWith(prefix) || instanceId.length <= prefix.length) continue;
    const seat = instanceId.slice(prefix.length);
    return { harness, seat, route: generatesIn(policy, harness, seat) && platformOkIn(policy, harness) };
  }
  return null;
}

// The harness an instance id runs, or null when no rule admits it. A dedicated-shaped id is checked first: only an exact, listed, enabled
// route for this platform reads as its harness; any other dedicated-shaped id is unrouteable, never Claude. Mirrors instance_harness.
function harnessOfInstanceIn(policy: Policy | null, instanceId: string): string | null {
  const dedicated = dedicatedIn(policy, instanceId);
  if (dedicated) return dedicated.route && platformOkIn(policy, dedicated.harness) ? dedicated.harness : null;
  if (instanceId.startsWith("seat-") && claudeSeatNamesIn(policy).includes(instanceId.slice("seat-".length))) return "claude";
  const hand = HAND_MADE.get(instanceId);
  if (hand) return hand;
  const prefixed = prefixRouteIn(policy, instanceId);
  return prefixed && prefixed.route ? prefixed.harness : null;
}

export function harnessOfInstance(instanceId: string): string | null {
  return harnessOfInstanceIn(readPolicy(), instanceId);
}

// Why an instance id may not sit on a seat, as the words after "<where> points to <id>, ", or null when it may. ownSeat is null for a
// reviewer, which never owns a dedicated route. Mirrors instance_problem in seats/seat_policy.py; the two give the same text.
function instanceProblemIn(policy: Policy | null, instanceId: string, ownSeat: string | null): string | null {
  if (instanceId === "cursor" && ownSeat !== "builder") return "the ordinary Cursor instance, which only builder may use";
  const dedicated = dedicatedIn(policy, instanceId);
  if (dedicated) {
    if (!dedicated.route) return NOT_A_ROUTE;
    if (ownSeat === null || dedicated.seat !== ownSeat) return `the dedicated ${dedicated.seat} route; only ${dedicated.seat} may use it`;
    if (!platformOkIn(policy, dedicated.harness)) return `which does not run on ${process.platform} (its harness runs on ${(adapterIn(policy, dedicated.harness)?.os ?? []).join(", ")})`;
    return null;
  }
  const prefixed = prefixRouteIn(policy, instanceId);
  if (prefixed && !prefixed.route) return NOT_A_ROUTE;
  return harnessOfInstanceIn(policy, instanceId) === null ? "which is not a known instance" : null;
}

function checkInstance(policy: Policy | null, where: string, instanceId: string, ownSeat: string | null): void {
  const why = instanceProblemIn(policy, instanceId, ownSeat);
  if (why !== null) throw new Error(`${where} points to ${instanceId}, ${why}`);
}

// The values a harness's model allows, and the label a refusal names: the model's entry in effort_values_by_model when the harness has that
// map (a model not in it allows nothing), else effort_values. Mirrors allowed_efforts in seats/seat_policy.py.
function allowedEffortsIn(policy: Policy | null, harness: string, model: string): { allowed: string[]; label: string } {
  const adapter = adapterIn(policy, harness);
  const byModel = adapter?.effort_values_by_model;
  if (byModel && typeof byModel === "object") {
    const allowed = Object.prototype.hasOwnProperty.call(byModel, model) ? byModel[model] : [];
    return { allowed: Array.isArray(allowed) ? allowed : [], label: `${harness} model ${model}` };
  }
  const values = adapter?.effort_values;
  return { allowed: Array.isArray(values) ? values : [], label: harness };
}

// Mirrors check_effort in the command. Ordinary Cursor carries no provider options.
function checkEffort(policy: Policy | null, where: string, seat: any): void {
  const harness = harnessOfInstanceIn(policy, seat.instanceId);
  const option = harness ? effortOptionIn(policy, harness) : null;
  if (harness === "cursor" && policy?.harnesses?.cursor?.effort_option !== null) {
    throw new Error(`${where} needs the Cursor policy with no effort option`);
  }
  if (harness === "cursor" && seat.options.length !== 0) throw new Error(`${where} needs empty options for Cursor`);
  if (!harness || !option) return;
  const given = seat.options.find((o: any) => o.id === option);
  if (!given) throw new Error(`${where} needs the ${option} option`);
  const { allowed, label } = allowedEffortsIn(policy, harness, seat.model);
  if (!allowed.includes(given.value)) {
    throw new Error(`${where} effort ${JSON.stringify(given.value)} is not allowed on ${label} (allowed: ${allowed.length ? allowed.join(", ") : "none"})`);
  }
}

// True when the id is a Codex route and the model is not one the Codex driver lists: the codex adapter's hidden_models, which for codex is the
// driver's full model list. Mirrors stale_model in seats/seat_policy.py.
function staleModelIn(policy: Policy | null, instanceId: string, model: string): boolean {
  if (harnessOfInstanceIn(policy, instanceId) !== "codex") return false;
  const listed = adapterIn(policy, "codex")?.hidden_models;
  return !(Array.isArray(listed) && listed.includes(model));
}

// A Codex route's model must be one the Codex driver lists. Checked after the option and its value, as the command does (check_model).
function checkModel(policy: Policy | null, where: string, seat: any): void {
  if (staleModelIn(policy, seat.instanceId, seat.model)) throw new Error(`${where} model ${seat.model} is not a current codex model`);
}

// The name of a harness's effort option (Claude `effort`, Antigravity `thought_level`, ...), or null.
function effortOptionIn(policy: Policy | null, harness: string | null): string | null {
  if (!harness) return null;
  const option = policy?.harnesses?.[harness]?.effort_option;
  return typeof option === "string" && option.trim().length > 0 ? option : null;
}

export function effortOptionOf(harness: string | null): string | null {
  return effortOptionIn(readPolicy(), harness);
}

// The harness's adapter entry from t3_adapters, or null.
export function adapterOf(harness: string | null): Adapter | null {
  return adapterIn(readPolicy(), harness);
}

// The seat with its harness's own effort option set to `value`. Throws when the instance has no harness, the harness has
// no effort option, or the value is not allowed for the model that runs: the model's entry in effort_values_by_model when the
// harness has that map (a model not in it allows nothing), else the harness's effort_values.
export function withEffort(seat: SeatModel, value: string): SeatModel {
  const policy = readPolicy();
  const harness = harnessOfInstanceIn(policy, seat.instanceId);
  const option = effortOptionIn(policy, harness);
  if (!harness || !option) {
    throw new Error(`${seat.instanceId} runs on ${harness ?? "no known harness"}, which has no effort option`);
  }
  const { allowed, label } = allowedEffortsIn(policy, harness, seat.model);
  if (!allowed.includes(value)) {
    throw new Error(`effort ${value} is not allowed on ${label} (allowed: ${allowed.length ? allowed.join(", ") : "none"})`);
  }
  const found = seat.options.some((o) => o.id === option);
  const options = found
    ? seat.options.map((o) => (o.id === option ? { id: option, value } : o))
    : [...seat.options, { id: option, value }];
  return { ...seat, options };
}
