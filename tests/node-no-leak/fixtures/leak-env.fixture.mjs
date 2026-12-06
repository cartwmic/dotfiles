import test from "node:test";
test("planted: sets an environment variable and keeps it", () => { process.env.NODE_LEAK_PLANTED = "1"; });
test("after the env leak", () => {});
