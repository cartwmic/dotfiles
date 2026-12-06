// The check input a steward gives a check (one JSON object on stdin) and the output the check prints (one JSON object on stdout). Only the fields a check reads.
export type JsonValue = null | boolean | number | string | JsonValue[] | { [key: string]: JsonValue };

export interface CheckInput {
  v: 1;
  lead: { id: number; name: string; type: string };
  schedule: string;
  run: { id: number; occurrence: string; attempt: number; reason: string };
  options: Record<string, boolean>;
  earlier: unknown[];
}

export interface CheckOutput {
  wake: boolean;
  text: string;
  result: JsonValue;
  error?: string;
}

/** The check input, checked: only the fields a check reads. Throws a sentence that names what is wrong. */
export function parseCheckInput(text: string): CheckInput {
  let value: unknown;
  try {
    value = JSON.parse(text);
  } catch {
    throw new Error("stdin is not JSON");
  }
  const o = value as Partial<CheckInput> | null;
  const run = o?.run as Partial<CheckInput["run"]> | undefined;
  if (typeof o !== "object" || o === null || o.v !== 1 || typeof o.lead !== "object" || o.lead === null || typeof o.schedule !== "string") {
    throw new Error("stdin is not a check input (v 1 with lead and schedule)");
  }
  if (typeof run !== "object" || run === null || typeof run.id !== "number" || typeof run.occurrence !== "string" || typeof run.attempt !== "number" || typeof run.reason !== "string") {
    throw new Error("stdin is not a check input (run needs id, occurrence, attempt and reason)");
  }
  if (typeof o.options !== "object" || o.options === null || Array.isArray(o.options)) throw new Error("stdin is not a check input (options must be an object)");
  if (!Array.isArray(o.earlier)) throw new Error("stdin is not a check input (earlier must be a list)");
  return value as CheckInput;
}
