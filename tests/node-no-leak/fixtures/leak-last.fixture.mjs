// The last test of a run leaks: nothing starts after it, so only the check at the end of the run can see it.
import test from "node:test";
test("planted: the last test replaces a timer", () => { globalThis.setInterval = () => 0; });
