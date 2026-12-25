import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { chmodSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { test } from "node:test";

const sourceDir = fileURLToPath(new URL("../../../../", import.meta.url));
const sourceTree = path.join(sourceDir, "tests/support/source_tree.py");
const settingsTemplate = path.join(sourceDir, ".chezmoitemplates/pi_settings_desired");
const inspectPromptTarget = ".pi/agent/extensions/inspect-prompt";
const desktopProfiles = ["personal", "axon-work-computer"];

test("desktop profiles render regular mode and include inspect-prompt without applying", () => {
	const tempHome = mkdtempSync(path.join(tmpdir(), "pi-profile-render-"));
	const stubBin = path.join(tempHome, "bin");
	mkdirSync(stubBin);
	const opStub = path.join(stubBin, "op");
	writeFileSync(opStub, '#!/bin/sh\nprintf \'{"models":[]}\\n\'\n');
	chmodSync(opStub, 0o755);
	// An empty config: the developer's own chezmoi.yaml (hooks, local data such as container mode) must not reach the render.
	const configFile = path.join(tempHome, "chezmoi.yaml");
	writeFileSync(configFile, "{}\n");
	const env = {
		...process.env,
		PATH: `${stubBin}${path.delimiter}${process.env.PATH ?? ""}`,
	};

	try {
		for (const profile of desktopProfiles) {
			const overrideData = {
				profile,
				...(profile === "axon-work-computer"
					? {
							workGitHost: "git.example.test",
							workGlmBaseUrl: "https://gateway.test",
							workGlmKeyRef: "op://test/gateway",
							workGlmModelId: "test-model",
							workAwsProfile: "test-aws",
							workDevportalMcpUrlRef: "op://test/devportal",
						}
					: {}),
			};
			const chezmoiArgs = [
				"--source",
				sourceDir,
				"--config",
				configFile,
				"--destination",
				path.join(tempHome, profile),
				"--override-data",
				JSON.stringify(overrideData),
			];
			const renderedSettings = execFileSync(
				"chezmoi",
				[...chezmoiArgs, "execute-template", "--file", settingsTemplate],
				{ encoding: "utf8", env },
			);
			const settings = JSON.parse(renderedSettings) as { tuiMode?: unknown };
			assert.equal(settings.tuiMode, "regular", `${profile} should select regular mode`);

			// `managed` reads every external archive; the copy in tests/support/source_tree.py points them at local files, so no GitHub 503 fails this.
			const managedTargets = execFileSync(
				"python3",
				[sourceTree, ...chezmoiArgs.map((arg) => (arg === sourceDir ? "{source}" : arg)), "managed", "--path-style", "relative"],
				{ encoding: "utf8" },
			)
				.trim()
				.split(/\r?\n/);
			assert.equal(
				managedTargets.includes(inspectPromptTarget),
				profile === "axon-work-computer",
				`${profile} should ${profile === "axon-work-computer" ? "include" : "exclude"} ${inspectPromptTarget}`,
			);
		}
	} finally {
		rmSync(tempHome, { recursive: true, force: true });
	}
});
