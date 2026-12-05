// A loopback stand-in for the limits hub's management API: the two calls the burn check's reader makes, `auth-files` and `api-call`. It records every request and checks the bearer on each.
import { createServer } from "node:http";
import type { IncomingMessage, Server, ServerResponse } from "node:http";
import type { AddressInfo } from "node:net";

export interface HubAccount {
  auth_index: string;
  provider: string;
  email?: string;
  usage?: unknown; // sent as the provider body
  hubStatus?: number; // the hub's own HTTP status for this account's api-call; default 200
}

export interface HubRequest {
  path: "auth-files" | "api-call";
  key: string;
}

export interface Hub {
  url: string;
  requests: HubRequest[];
  setAccounts(accounts: HubAccount[]): void;
  failAll(status: number | null): void; // every request answers this status; null clears it
  stop(): Promise<void>;
}

export function startHub(options: { key: string }): Promise<Hub> {
  let accounts: HubAccount[] = [];
  let failing: number | null = null;
  const requests: HubRequest[] = [];

  const reply = (res: ServerResponse, status: number, payload: unknown): void => {
    res.writeHead(status, { "content-type": "application/json" });
    res.end(JSON.stringify(payload));
  };
  const readText = (req: IncomingMessage): Promise<string> =>
    new Promise((resolve, reject) => {
      const chunks: Buffer[] = [];
      req.on("data", (chunk: Buffer) => chunks.push(chunk));
      req.on("end", () => resolve(Buffer.concat(chunks).toString("utf8")));
      req.on("error", reject);
    });

  const server: Server = createServer((req, res) => {
    void (async () => {
      const path = new URL(req.url ?? "/", "http://hub.invalid").pathname;
      const route = path === "/v0/management/auth-files" ? "auth-files" : path === "/v0/management/api-call" ? "api-call" : undefined;
      if (route === undefined) return reply(res, 404, { error: "not found" });
      const key = /^Bearer (.*)$/.exec(req.headers.authorization ?? "")?.[1] ?? "";
      const raw = await readText(req);
      requests.push({ path: route, key });
      if (failing !== null) return reply(res, failing, { error: "failing" });
      if (key !== options.key) return reply(res, 401, { error: "invalid management key" });
      if (route === "auth-files") {
        return reply(res, 200, { files: accounts.map((a) => ({ auth_index: a.auth_index, provider: a.provider, email: a.email })) });
      }
      const authIndex = (JSON.parse(raw) as { auth_index?: string }).auth_index;
      const acct = accounts.find((a) => a.auth_index === authIndex);
      if (acct === undefined) return reply(res, 404, { error: "unknown auth_index" });
      const hub = acct.hubStatus ?? 200;
      if (hub < 200 || hub > 299) return reply(res, hub, { error: "hub error" });
      return reply(res, 200, { status_code: 200, header: {}, body: JSON.stringify(acct.usage ?? {}) });
    })().catch(() => reply(res, 500, { error: "stand-in failed" }));
  });

  return new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const { port } = server.address() as AddressInfo;
      resolve({
        url: `http://127.0.0.1:${port}/`,
        requests,
        setAccounts: (next) => {
          accounts = next.slice();
        },
        failAll: (status) => {
          failing = status;
        },
        stop: () =>
          new Promise<void>((done, fail) => {
            server.close((err) => (err ? fail(err) : done()));
            server.closeAllConnections();
          }),
      });
    });
  });
}

/** A Claude usage reply whose all-model Weekly window is `used` percent, resetting at `reset`. */
export const weekly = (used: number, reset: string): unknown => ({ five_hour: { utilization: 42, resets_at: "2026-11-11T21:30:00.000Z" }, seven_day: { utilization: used, resets_at: reset }, limits: [] });

/** A Codex usage reply (it must never count). */
export const codexBody = (): unknown => ({
  plan_type: "plus",
  rate_limit: {
    primary_window: { used_percent: 27, reset_at: Date.parse("2026-11-11T21:30:00.000Z") / 1000, limit_window_seconds: 18000 },
    secondary_window: { used_percent: 55, reset_at: Date.parse("2026-11-14T16:00:00.000Z") / 1000, limit_window_seconds: 604800 },
  },
});
