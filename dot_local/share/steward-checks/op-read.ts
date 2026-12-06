// `op read <ref>` for the steward checks: the 1Password service-account token comes from its file and lives only in the child's environment. Nothing here writes or prints the token or an op:// item path.
import { execFile } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";

/** The `op` to run: the agent-harness shim when this machine has one (it runs op under a service account, never the desktop app), else `op` on PATH. */
export function opCommandOf(home: string): string {
  const shim = join(home, ".local/share/op-shim/op");
  return existsSync(shim) ? shim : "op";
}

/**
 * Runs `op read <ref>` and resolves the value. Rejects with a message that holds neither the token, the value, nor any op:// reference
 * (node's own message repeats the command line, and op names the item it could not read). cwd is the home directory, so op never asks for access to a caller's directory.
 */
export function opRead(ref: string, env: NodeJS.ProcessEnv, home: string): Promise<string> {
  const tokenFile = join(home, ".config/agent-harness/op-service-token");
  let serviceToken: string | undefined;
  try {
    serviceToken = existsSync(tokenFile) ? readFileSync(tokenFile, "utf8").trim() || undefined : undefined;
  } catch {
    serviceToken = undefined;
  }
  const childEnv: NodeJS.ProcessEnv = { ...env, ...(serviceToken ? { OP_SERVICE_ACCOUNT_TOKEN: serviceToken } : {}) };
  const op = opCommandOf(home);
  return new Promise((resolve, reject) => {
    execFile(op, ["read", ref], { env: childEnv, cwd: home, timeout: 30_000, maxBuffer: 1024 * 1024 }, (error, stdout, stderr) => {
      const secrets = [serviceToken, ref, String(stdout).trim()].filter((s): s is string => !!s);
      const scrub = (text: string): string => secrets.reduce((acc, secret) => acc.split(secret).join("[redacted]"), text).replace(/op:\/\/[^\s'"`]*/g, "[op item]");
      if (error) {
        const reason = scrub(String(stderr).trim() || error.message).split("\n")[0]!.slice(0, 300);
        reject(new Error(`op read failed: ${reason}`));
      } else if (String(stdout).trim() === "") {
        reject(new Error("op read printed nothing"));
      } else {
        resolve(String(stdout).trim());
      }
    });
  });
}
