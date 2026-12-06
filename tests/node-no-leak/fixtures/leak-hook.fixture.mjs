// A top-level hook runs for every file's tests when isolation is off; this one changes the working folder and never puts it back.
import test, { beforeEach } from "node:test";
beforeEach(() => { process.chdir("/"); });
test("planted: a top-level beforeEach that changes the folder", () => {});
test("after the hook leak", () => {});
