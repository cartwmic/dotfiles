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
