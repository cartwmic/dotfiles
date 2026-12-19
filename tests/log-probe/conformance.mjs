// Called once by test_actionlog.py, including the byte comparison across runtimes.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { appendAction, formatAction, validateAction } from "../../dot_local/share/agent-harness/change/actionlog.ts";

const {valid, invalid, missing, invalidValues} = JSON.parse(readFileSync(new URL("actions.json", import.meta.url), "utf8"));
const [base] = valid;
for (const key of missing) {
  const partial = {...base};
  delete partial[key];
  invalid.push(partial);
}
for (const [key, values] of Object.entries(invalidValues)) {
  for (const value of values) invalid.push({...base, [key]: value});
}
for (const value of [Infinity, NaN]) {
  invalid.push({...base, duration_ms: value}, {...base, details: {cost: value}});
}
for (const record of invalid) {
  assert.throws(() => validateAction(record), TypeError);
  assert.throws(() => formatAction(record), TypeError);
  assert.throws(() => appendAction(record), TypeError);
}
for (const record of valid) {
  validateAction(record);
  assert.deepEqual(JSON.parse(formatAction(record)), record);
  appendAction(record);
  appendAction(record, process.argv[2]);
}
