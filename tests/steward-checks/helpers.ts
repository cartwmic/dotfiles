// Small assertion helpers for the steward-checks tests (node:test has no toMatchObject or toBeCloseTo).
import assert from "node:assert/strict";

/** `actual` holds every key of `expected` (recursively); lists must match one for one. Extra keys in `actual` are fine. */
export function match(actual: unknown, expected: unknown, path = "value"): void {
  if (Array.isArray(expected)) {
    assert.ok(Array.isArray(actual), `${path} is not a list`);
    assert.equal(actual.length, expected.length, `${path} has ${actual.length} items, not ${expected.length}`);
    expected.forEach((item, i) => match(actual[i], item, `${path}[${i}]`));
  } else if (typeof expected === "object" && expected !== null) {
    assert.ok(typeof actual === "object" && actual !== null, `${path} is not an object`);
    for (const [key, value] of Object.entries(expected)) match((actual as Record<string, unknown>)[key], value, `${path}.${key}`);
  } else {
    assert.deepStrictEqual(actual, expected, path);
  }
}

/** `actual` is within half a unit of the last of `places` decimals of `expected`. */
export function close(actual: unknown, expected: number, places: number): void {
  assert.equal(typeof actual, "number", "not a number");
  assert.ok(Math.abs((actual as number) - expected) < 10 ** -places / 2, `${actual} is not close to ${expected} (${places} places)`);
}
