// Drives the patched InteractiveMode hosted select/input/confirm paths exactly as createExtensionUIContext wires them,
// against a stub host, and reports whether each dialog got its ticket (ticket.component set). Exit 1 when any did not.
const root = process.argv[2];
const { InteractiveMode } = await import(root + "/dist/modes/interactive/interactive-mode.js");
const { initTheme } = await import(root + "/dist/modes/interactive/theme/theme.js"); initTheme("dark", false);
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
console.log(JSON.stringify(results));
process.exit(Object.values(results).every((r) => r.ticketComponentSet) ? 0 : 1);
