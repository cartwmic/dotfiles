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
  try {
    for (const seat of SEATS) checkSeat(seat, raw[seat]);
    if (!Array.isArray(raw.reviewers) || raw.reviewers.length === 0) throw new Error("reviewers must list at least one reviewer");
    const seen = new Set<string>();
    raw.reviewers.forEach((r: any, i: number) => {
      checkSeat(`reviewers[${i}]`, r);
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

export interface Adapter {
  enabled: boolean;
  driver: string | null;
  prefix: string | null;
  os: string[];
  seat_env: string | null;
  effort_values: string[];
  // Claude's values depend on the model, so a harness with this map is checked per model (withEffort reads the seat's model).
  // A model not in the map has no allowed values.
  effort_values_by_model?: Record<string, string[]>;
  fast_reader_effort: string | null;
  hidden_models: string[];
}

export function seatsPolicyPath(): string {
  return process.env.SEATS_POLICY_PATH || path.join(os.homedir(), ".local/share/agent-harness/seats/seats.json");
}

function readPolicy(): any | null {
  try {
    const raw = JSON.parse(fs.readFileSync(seatsPolicyPath(), "utf8"));
    return raw && typeof raw === "object" && !Array.isArray(raw) ? raw : null;
  } catch {
    return null;
  }
}

// Hand-made instances (not generated by the T3 template), each with its harness.
const HAND_MADE: Map<string, string> = new Map([
  ["claudeAgent", "claude"],
  ["claude-hub", "claude"],
  ["coordinator", "claude"],
  ["codex", "codex"],
  ["codex-hub", "codex"],
  ["pi", "pi"],
  ["antigravity", "antigravity"],
]);

// The harness an instance id runs, or null when no rule maps it.
export function harnessOfInstance(instanceId: string): string | null {
  if (instanceId.startsWith("seat-") && instanceId.length > "seat-".length) return "claude";
  const hand = HAND_MADE.get(instanceId);
  if (hand) return hand;
  const adapters = readPolicy()?.t3_adapters;
  if (adapters && typeof adapters === "object") {
    for (const [harness, a] of Object.entries(adapters) as [string, any][]) {
      if (typeof a?.prefix === "string" && instanceId.startsWith(a.prefix) && instanceId.length > a.prefix.length) return harness;
    }
  }
  return null;
}

// The name of a harness's effort option (Claude `effort`, Antigravity `thought_level`, ...), or null.
export function effortOptionOf(harness: string | null): string | null {
  if (!harness) return null;
  const option = readPolicy()?.harnesses?.[harness]?.effort_option;
  return typeof option === "string" && option.trim().length > 0 ? option : null;
}

// The harness's adapter entry from t3_adapters, or null.
export function adapterOf(harness: string | null): Adapter | null {
  if (!harness) return null;
  const a = readPolicy()?.t3_adapters?.[harness];
  return a && typeof a === "object" ? (a as Adapter) : null;
}

// The seat with its harness's own effort option set to `value`. Throws when the instance has no harness, the harness has
// no effort option, or the value is not allowed for the model that runs: the model's entry in effort_values_by_model when the
// harness has that map (a model not in it allows nothing), else the harness's effort_values.
export function withEffort(seat: SeatModel, value: string): SeatModel {
  const harness = harnessOfInstance(seat.instanceId);
  const option = effortOptionOf(harness);
  if (!harness || !option) {
    throw new Error(`${seat.instanceId} runs on ${harness ?? "no known harness"}, which has no effort option`);
  }
  const adapter = adapterOf(harness);
  const byModel = adapter?.effort_values_by_model;
  const perModel = byModel && typeof byModel === "object";
  const known = perModel && Object.prototype.hasOwnProperty.call(byModel, seat.model);
  const allowed = perModel ? (known ? byModel[seat.model] : []) : adapter?.effort_values;
  if (!Array.isArray(allowed) || !allowed.includes(value)) {
    const where = perModel ? `${harness} model ${seat.model}` : harness;
    throw new Error(`effort ${value} is not allowed on ${where} (allowed: ${Array.isArray(allowed) && allowed.length ? allowed.join(", ") : "none"})`);
  }
  const found = seat.options.some((o) => o.id === option);
  const options = found
    ? seat.options.map((o) => (o.id === option ? { id: option, value } : o))
    : [...seat.options, { id: option, value }];
  return { ...seat, options };
}
