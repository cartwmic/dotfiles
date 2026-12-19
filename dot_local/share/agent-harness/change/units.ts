export type Hunk = { id: string; text: string };

// Include file headers with each hunk. A mode change, rename or binary-only
// file is itself a unit, even when git emits no @@ header.
export function hunks(diff: string): Hunk[] {
  if (!diff.startsWith("diff --git ")) throw Error("Expected a nonempty git diff");
  const result: Hunk[] = [];
  for (const file of diff.split(/(?=^diff --git )/m)) {
    const [header, ...parts] = file.split(/(?=^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@)/m);
    for (const part of parts.length ? parts : [""]) {
      result.push({ id: "H" + (result.length + 1), text: header + part });
    }
  }
  return result;
}

export function sameDiff(before: Uint8Array, after: Uint8Array): boolean {
  return before.length === after.length && before.every((byte, i) => byte === after[i]);
}

// A UTF-8 byte is a conservative upper bound for a byte-fallback tokenizer.
// Count the entire serialized input including intent and per-unit labels.
export function chunks(units: Hunk[], prefix: string, context_length: number) {
  if (!Number.isSafeInteger(context_length) || context_length <= 0) throw Error("Missing model context_length");
  const batches: Hunk[][] = [];
  const oversized: string[] = [];
  let size = Buffer.byteLength(prefix);
  let batch: Hunk[] = [];
  for (const unit of units) {
    const cost = Buffer.byteLength(unitText(unit));
    if (size + cost > context_length && batch.length) {
      batches.push(batch);
      batch = [];
      size = Buffer.byteLength(prefix);
    }
    if (size + cost > context_length) oversized.push(unit.id);
    else {
      size += cost;
      batch.push(unit);
    }
  }
  if (batch.length) batches.push(batch);
  return { batches, oversized };
}

export function unitText(hunk: Hunk): string {
  return "\n" + hunk.id + "\n" + hunk.text;
}
