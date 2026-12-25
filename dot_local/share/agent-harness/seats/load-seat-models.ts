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
export interface LeadRotationEntry extends Reviewer {
  tags?: string[];
}
export interface SeatModels {
  version: number;
  main: SeatModel;
  coordinator: SeatModel;
  lead: SeatModel;
  builder: SeatModel;
  scout: SeatModel;
  computer: SeatModel;
  words_reader?: SeatModel;
  reviewers: Reviewer[];
  lead_rotation?: LeadRotationEntry[];
}

const SEATS = [
  "main",
  "coordinator",
  "lead",
  "builder",
  "scout",
  "computer",
] as const;

const OPTIONAL_SEATS = [
  "words_reader",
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
      checkInstance(seat, raw[seat].instanceId, seat);
      checkEffort(policy, seat, raw[seat]);
      checkModel(policy, seat, raw[seat]);
    }
    for (const seat of OPTIONAL_SEATS) {
      if (raw[seat] !== undefined) {
        checkSeat(seat, raw[seat]);
        checkInstance(seat, raw[seat].instanceId, seat);
        checkEffort(policy, seat, raw[seat]);
        checkModel(policy, seat, raw[seat]);
      }
    }
    if (!Array.isArray(raw.reviewers) || raw.reviewers.length === 0) throw new Error("reviewers must list at least one reviewer");
    const seen = new Set<string>();
    raw.reviewers.forEach((r: any, i: number) => {
      checkSeat(`reviewers[${i}]`, r);
      checkInstance(`reviewers[${i}]`, r.instanceId, null);
      checkEffort(policy, `reviewers[${i}]`, r);
      checkModel(policy, `reviewers[${i}]`, r);
      if (!text(r.name) || !/^[a-z0-9-]+$/.test(r.name)) throw new Error(`reviewers[${i}].name must be lowercase letters, digits or dashes`);
      if (seen.has(r.name)) throw new Error(`reviewers[${i}].name ${r.name} is used twice`);
      seen.add(r.name);
    });
    if (raw.lead_rotation !== undefined) {
      if (!Array.isArray(raw.lead_rotation) || raw.lead_rotation.length === 0) throw new Error("lead_rotation must list at least one entry");
      const seenRotation = new Set<string>();
      raw.lead_rotation.forEach((r: any, i: number) => {
        checkSeat(`lead_rotation[${i}]`, r);
        checkInstance(`lead_rotation[${i}]`, r.instanceId, null);
        checkEffort(policy, `lead_rotation[${i}]`, r);
        checkModel(policy, `lead_rotation[${i}]`, r);
        if (!text(r.name) || !/^[a-z0-9-]+$/.test(r.name)) throw new Error(`lead_rotation[${i}].name must be lowercase letters, digits or dashes`);
        if (seenRotation.has(r.name)) throw new Error(`lead_rotation[${i}].name ${r.name} is used twice`);
        seenRotation.add(r.name);
        if (r.tags !== undefined) {
          if (!Array.isArray(r.tags)) throw new Error(`lead_rotation[${i}].tags must be an array of tags`);
          for (const tag of r.tags) {
            if (!text(tag) || !/^[a-z0-9-]+$/.test(tag)) throw new Error(`lead_rotation[${i}].tags entry must be lowercase letters, digits or dashes`);
          }
        }
      });
    }
  } catch (err) {
    throw fail(String((err as Error).message));
  }
  return raw as SeatModels;
}

// The part T3's agent() takes as `model`.
export function modelOf(seat: SeatModel): { instanceId: string; model: string; options: ProviderOption[] } {
  return { instanceId: seat.instanceId, model: seat.model, options: seat.options };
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

/** Whether a scheduled job runs as a lead (`lead_jobs` in seats.json, which hooks/caller_limits.py reads too). Every other steward is read-only. */
export function isLeadJob(workflow: string): boolean {
  const jobs = readPolicy()?.lead_jobs;
  return Array.isArray(jobs) && jobs.includes(workflow);
}

// HandMadeAgreementTest keeps the supported instances in sync with the command.
const HAND_MADE: Map<string, string> = new Map([
  ["claudeAgent", "claude"],
  ["codex", "codex"],
  ["codex-hub", "codex"],
  ["pi", "pi"],
  ["antigravity", "antigravity"],
  ["cursor", "cursor"],
]);

export { HAND_MADE };

export function harnessOfInstance(instanceId: string): string | null {
  return HAND_MADE.get(instanceId) ?? null;
}

function checkInstance(where: string, instanceId: string, ownSeat: string | null): void {
  if (instanceId === "cursor" && ownSeat !== "builder") {
    throw new Error(`${where} points to ${instanceId}, the ordinary Cursor instance, which only builder may use`);
  }
  if (!HAND_MADE.has(instanceId)) throw new Error(`${where} points to ${instanceId}, which is not a known instance`);
  if (ownSeat === "words_reader" && instanceId !== "claudeAgent") {
    throw new Error(`${where} points to ${instanceId}, which words_reader cannot use (must be claudeAgent)`);
  }
}

// Mirrors allowed_efforts in seat-models.
function allowedEffortsIn(policy: Policy | null, harness: string, model: string): { allowed: string[]; label: string } {
  const settings = policy?.harnesses?.[harness];
  let values = settings?.effort_values;
  const byModel = settings?.effort_values_by_model;
  let label = harness;
  if (byModel && typeof byModel === "object" && !Array.isArray(byModel)) {
    if (Object.prototype.hasOwnProperty.call(byModel, model)) values = byModel[model];
    label = `${harness} model ${model}`;
  }
  return { allowed: Array.isArray(values) ? values : [], label };
}

// Mirrors check_effort in the command. Ordinary Cursor carries no provider options.
function checkEffort(policy: Policy | null, where: string, seat: any): void {
  const harness = harnessOfInstance(seat.instanceId);
  if (harness === "cursor") {
    if (policy?.harnesses?.cursor?.effort_option !== null) throw new Error(`${where} needs the Cursor policy with no effort option`);
    if (seat.options.length !== 0) throw new Error(`${where} needs empty options for Cursor`);
    return;
  }
  const option = effortOptionIn(policy, harness);
  if (!harness || !option) throw new Error(`${where} needs the ${harness} effort policy`);
  const given = seat.options.find((o: any) => o.id === option);
  if (!given) throw new Error(`${where} needs the ${option} option`);
  const { allowed, label } = allowedEffortsIn(policy, harness, seat.model);
  if (!allowed.includes(given.value)) {
    throw new Error(`${where} effort ${JSON.stringify(given.value)} is not allowed on ${label} (allowed: ${allowed.length ? allowed.join(", ") : "none"})`);
  }
}

// Check the driver list after the effort option and its value, as the command does.
function checkModel(policy: Policy | null, where: string, seat: SeatModel): void {
  if (harnessOfInstance(seat.instanceId) !== "codex") return;
  const listed = policy?.harnesses?.codex?.models;
  if (!Array.isArray(listed) || !listed.includes(seat.model)) {
    throw new Error(`${where} model ${seat.model} is not a current codex model`);
  }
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

// The seat with its harness's own effort option set to `value`. Throws when the instance has no harness, the harness has
// no effort option, or the value is not allowed for the model that runs.
export function withEffort(seat: SeatModel, value: string): SeatModel {
  const policy = readPolicy();
  const harness = harnessOfInstance(seat.instanceId);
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
