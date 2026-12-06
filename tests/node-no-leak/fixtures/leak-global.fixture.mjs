import test from "node:test";
test("planted: replaces Date and adds a global and keeps both", () => { globalThis.__plantedGlobal = 1; globalThis.Date = class extends Date {}; });
test("after the global leak", () => {});
