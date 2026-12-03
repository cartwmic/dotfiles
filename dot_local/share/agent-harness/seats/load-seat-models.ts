// Reads seats/models.json, the machine-readable seat table that the T3 workflows in ~/.t3/workflows take their models from.
// The prose seat table in ~/.claude/CLAUDE.md is for people; this file is what code reads. Change a seat's model here, not in a workflow.
// Personal profile only, like the workflows that import it. SEAT_MODELS_PATH points the reader at another file (tests do).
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
  coordinator: SeatModel;
  lead: SeatModel;
  planner: SeatModel;
  builder: SeatModel;
  builder_small: SeatModel;
  scout: SeatModel;
  reviewers: Reviewer[];
}

const SEATS = ["coordinator", "lead", "planner", "builder", "builder_small", "scout"] as const;

export function seatModelsPath(): string {
  return process.env.SEAT_MODELS_PATH || path.join(os.homedir(), ".local/share/agent-harness/seats/models.json");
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

// Throws with a plain reason when the file is missing or wrong. Callers fail closed on it.
export function loadSeatModels(): SeatModels {
  const file = seatModelsPath();
  let raw: any;
  try {
    raw = JSON.parse(fs.readFileSync(file, "utf8"));
  } catch (err) {
    throw new Error(`cannot read seat models ${file}: ${String((err as Error).message ?? err)}`);
  }
  for (const seat of SEATS) checkSeat(seat, raw?.[seat]);
  if (!Array.isArray(raw.reviewers) || raw.reviewers.length === 0) throw new Error("reviewers must list at least one reviewer");
  const seen = new Set<string>();
  raw.reviewers.forEach((r: any, i: number) => {
    checkSeat(`reviewers[${i}]`, r);
    if (!text(r.name) || !/^[a-z0-9-]+$/.test(r.name)) throw new Error(`reviewers[${i}].name must be lowercase letters, digits or dashes`);
    if (seen.has(r.name)) throw new Error(`reviewers[${i}].name ${r.name} is used twice`);
    seen.add(r.name);
  });
  return raw as SeatModels;
}

// The part T3's agent() takes as `model`.
export function modelOf(seat: SeatModel): { instanceId: string; model: string; options: ProviderOption[] } {
  return { instanceId: seat.instanceId, model: seat.model, options: seat.options };
}
