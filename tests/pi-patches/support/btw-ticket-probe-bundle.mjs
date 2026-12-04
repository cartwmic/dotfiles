// Same probe as btw-ticket-probe.mjs, but against the bundle chunk the CLI runs: InteractiveMode and
// initTheme are located by their exports, not by chunk name (names change on every Pi build).
// Exit 1 when any dialog kind did not get its ticket (ticket.component set).
import { readFile, readdir } from "node:fs/promises";
import { join } from "node:path";

const root = process.argv[2];
const chunksDir = join(root, "dist/bundle/chunks");
const names = (await readdir(chunksDir)).filter((n) => n.endsWith(".js") && !n.includes(".orig."));
const findChunk = async (symbol) => {
	for (const n of names) {
		const text = await readFile(join(chunksDir, n), "utf8");
		if (new RegExp("export\\s*{[^}]*\\b" + symbol + "\\b[^}]*}").test(text)) return join(chunksDir, n);
	}
	throw new Error("no bundle chunk exports " + symbol);
};
const modeChunk = await findChunk("InteractiveMode");
const themeChunk = await findChunk("initTheme");
const { InteractiveMode } = await import(modeChunk);
const theme = themeChunk === modeChunk ? await import(modeChunk) : await import(themeChunk);
theme.initTheme("dark", false);
const proto = InteractiveMode.prototype;
const host = {
	hostUIEnabled: true, hostUIVisible: true, hostUIGeneration: 0, hostUITickets: new Set(),
	session: { agent: { signal: undefined } },
	ui: { requestRender() {}, requestImmediateRender() {}, setFocus() {}, terminal: { columns: 80, rows: 24 } },
	keybindings: { matches: () => false, getKeys: () => [] },
	settingsManager: { getExternalEditorCommand: () => undefined },
	pushExtensionDialog() {}, removeExtensionDialog() {}, toggleToolOutputExpansion() {},
};
for (const k of ["showExtensionSelector", "showExtensionInput", "showExtensionConfirm", "runHostedUIPrompt", "createExtensionUIContext"]) host[k] = proto[k];
const ctx = proto.createExtensionUIContext.call(host);
const results = {};
for (const kind of ["select", "input", "confirm"]) {
	let captured, error;
	const orig = host.runHostedUIPrompt;
	host.runHostedUIPrompt = function (k, opts, open) { return orig.call(this, k, opts, (next, ticket) => { captured = ticket; try { return open(next, ticket); } catch (e) { error = e; throw e; } }); };
	if (kind === "select") ctx.select("t", ["a", "b"], {});
	if (kind === "input") ctx.input("t", "p", {});
	if (kind === "confirm") ctx.confirm("t", "m", {});
	await new Promise((r) => setTimeout(r, 10));
	results[kind] = { ticketComponentSet: captured?.component !== undefined, error: error?.message };
	host.runHostedUIPrompt = orig;
}
console.log(JSON.stringify({ chunk: modeChunk.split("/").pop(), ...results }));
process.exit(Object.values(results).every((r) => r.ticketComponentSet) ? 0 : 1);
