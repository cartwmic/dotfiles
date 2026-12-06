// The limits hub reader the burn check uses: the Claude and Codex limits as T3 reads them, through the personal CLIProxyAPI hub.
// Ported from the coordinator's status-limits.ts without the dashboard parts (the page view and its source). Pure mapping, ports injected, nothing cached on disk.
// The reader takes its ports (the management key reader, fetch) as arguments. The key lives in memory only.
export const LIMITS_CALL_TIMEOUT_MS = 15_000;  // T3's per-call timeout
export const LIMITS_AT_ONCE = 4;               // T3's account concurrency

export type LimitsProvider = 'claude' | 'codex';

/** One window as T3 reads it. */
export interface LimitWindow {
  label: string;               // 'Session' | 'Weekly' | 'Monthly' | 'Weekly · <display_name>' | 'Monthly spend'
  usedPercent: number;         // 0..100: T3's clampPercent of the reply's number; not rounded
  resetsAt: string | null;     // ISO-8601 UTC (Date#toISOString); null when the reply has none or an unusable one
}

/** One enabled account of the hub, after its usage call. */
export interface AccountLimits {
  name: string;                // auth-file email; auth_index when it has none
  provider: LimitsProvider;
  windows: LimitWindow[];      // in D10 order; empty exactly when failure !== null
  failure: string | null;      // the words the page shows (section 3.1); null = read
}

/** What one read ended with. The reader never rejects and never throws. */
export type LimitsOutcome =
  | { kind: 'read'; accounts: AccountLimits[] }                      // the hub answered; accounts in hub order, may be empty
  | { kind: 'no-key' }                                               // op read failed; no hub call was made
  | { kind: 'refused'; status: number; sent: boolean }               // hub 401/403 (sent: true), or the key is the one already refused (sent: false, status = that refusal's)
  | { kind: 'hub-failed'; why: string; code?: string };             // why: 'timed out' | 'no answer' | 'HTTP <n>' | 'reply not understood'; code: node error code, for the log only

export interface LimitsDeps {
  hubUrl: string;                          // limits_hub_url
  opRead(): Promise<string>;               // reads the management key; rejects on failure. The reader calls it only when it holds no key
  fetch?: typeof fetch;                    // default globalThis.fetch
  callTimeoutMs?: number;                  // default LIMITS_CALL_TIMEOUT_MS; tests shorten it
}
export interface LimitsReader { read(): Promise<LimitsOutcome> }
export function createLimitsReader(deps: LimitsDeps): LimitsReader {  // holds { key, refused } in memory
  const doFetch: typeof fetch = deps.fetch ?? ((input, init) => fetch(input, init));
  const timeoutMs = deps.callTimeoutMs ?? LIMITS_CALL_TIMEOUT_MS;
  // `key` is held only while the hub has not refused it. A refusal drops it, so every later read asks op again and compares the result with `refused`.
  let key: string | undefined;
  let refused: { key: string; status: number } | undefined;

  const refuse = (sentKey: string, status: number): LimitsOutcome => {
    refused = { key: sentKey, status };
    key = undefined;
    return { kind: 'refused', status, sent: true };
  };
  const apiUrl = (path: string): URL => {
    const base = new URL(deps.hubUrl);
    // T3's way: the hub may be given as its page URL (management.html) or as its root.
    base.pathname = base.pathname.replace(/(\/management\.html)?\/?$/i, '/');
    return new URL(`v0/management/${path}`, base);
  };

  async function call(url: URL, method: 'GET' | 'POST', token: string, body?: string): Promise<HubReply> {
    const headers: Record<string, string> = { Authorization: `Bearer ${token}` };
    const init: RequestInit = { method, headers, signal: AbortSignal.timeout(timeoutMs) };
    if (body !== undefined) {
      headers['Content-Type'] = 'application/json';
      init.body = body;
    }
    let res: Response;
    try {
      res = await doFetch(url, init);
    } catch (e) {
      return failed(e);
    }
    try {
      return { ok: true, status: res.status, text: await res.text() };
    } catch (e) {
      return failed(e);
    }
  }

  async function readKey(): Promise<string | undefined> {
    try {
      const read: unknown = await deps.opRead();
      return typeof read === 'string' && read !== '' ? read : undefined;
    } catch {
      return undefined;
    }
  }

  async function readAccount(file: AccountFile, token: string): Promise<AccountLimits | number> {
    const fail = (words: string): AccountLimits => ({ name: file.name, provider: file.provider, windows: [], failure: words });
    const header: Record<string, string> = file.provider === 'claude'
      ? { Authorization: 'Bearer $TOKEN$', 'anthropic-beta': 'oauth-2025-04-20', 'User-Agent': 'claude-code/2.1.273' }
      : { Authorization: 'Bearer $TOKEN$', 'Content-Type': 'application/json', 'OpenAI-Beta': 'codex-1', Originator: 'Codex Desktop' };
    const accountId = stringOf(file.id_token.chatgpt_account_id);
    if (file.provider === 'codex' && accountId !== undefined && accountId !== '') header['Chatgpt-Account-Id'] = accountId;
    const url = file.provider === 'claude' ? CLAUDE_USAGE_URL : CODEX_USAGE_URL;

    const reply = await call(apiUrl('api-call'), 'POST', token, JSON.stringify({ auth_index: file.auth_index, method: 'GET', url, header }));
    if (!reply.ok) return fail(reply.why === 'timed out' ? 'could not read (timed out)' : 'could not read (no answer)');
    if (reply.status === 401 || reply.status === 403) return reply.status;
    if (!inRange(reply.status)) return fail(`could not read (HTTP ${reply.status})`);

    // The hub's envelope is {status_code, header, body}; the provider's body is a JSON string inside it.
    const envelope = parseJson(reply.text);
    const providerStatus = isObject(envelope) ? envelope.status_code : undefined;
    if (typeof providerStatus !== 'number') return fail(NOT_UNDERSTOOD);
    if (!inRange(providerStatus)) return fail(`could not read (HTTP ${providerStatus})`);
    const bodyText = isObject(envelope) ? envelope.body : undefined;
    if (typeof bodyText !== 'string') return fail(NOT_UNDERSTOOD);
    // An unparsable body gives undefined here, which windowsOf maps to no windows.
    const windows = windowsOf(file.provider, parseJson(bodyText), planOf(file));
    return windows.length === 0 ? fail(NOT_UNDERSTOOD) : { name: file.name, provider: file.provider, windows, failure: null };
  }

  async function readHub(): Promise<LimitsOutcome> {
    if (key === undefined) {
      const read = await readKey();
      if (read === undefined) return { kind: 'no-key' };
      // The refused key: no hub call. The key is not held, so the next read asks op again.
      if (refused !== undefined && refused.key === read) return { kind: 'refused', status: refused.status, sent: false };
      key = read;
    }
    const token = key;

    const listed = await call(apiUrl('auth-files'), 'GET', token);
    if (!listed.ok) return hubFailure(listed);
    if (listed.status === 401 || listed.status === 403) return refuse(token, listed.status);
    if (!inRange(listed.status)) return { kind: 'hub-failed', why: `HTTP ${listed.status}` };
    const files = filesOf(listed.text);
    if (files === undefined) return { kind: 'hub-failed', why: NOT_UNDERSTOOD };
    refused = undefined;

    // Usage calls: at most LIMITS_AT_ONCE in flight. A hub refusal stops new calls; calls already started finish.
    const enabled = accountsToCall(files);
    const results: Array<AccountLimits | undefined> = enabled.map(() => undefined);
    let refusedBy = undefined as number | undefined;
    let next = 0;
    const worker = async (): Promise<void> => {
      while (refusedBy === undefined && next < enabled.length) {
        const index = next;
        next += 1;
        const file = enabled[index];
        if (file === undefined) return;
        const result = await readAccount(file, token);
        if (typeof result === 'number') refusedBy ??= result;
        else results[index] = result;
      }
    };
    await Promise.all(Array.from({ length: Math.min(LIMITS_AT_ONCE, enabled.length) }, () => worker()));
    if (refusedBy !== undefined) return refuse(token, refusedBy);
    return { kind: 'read', accounts: results.filter(isAccount) };
  }

  return {
    async read(): Promise<LimitsOutcome> {
      try {
        return await readHub();
      } catch {
        // Every case the hub can produce is an outcome above, so reaching here is a bug.
        return { kind: 'hub-failed', why: NOT_UNDERSTOOD };
      }
    },
  };
}

/** The pure mapping. `body` is the parsed JSON of the provider's reply; `planType` is Codex's (D3). Windows that cannot be read are left out. */
export function windowsOf(provider: LimitsProvider, body: unknown, planType?: string): LimitWindow[] {
  if (!isObject(body)) return [];
  return provider === 'claude' ? claudeWindows(body) : codexWindows(body, planType);
}

const CLAUDE_USAGE_URL = 'https://api.anthropic.com/api/oauth/usage';
const CODEX_USAGE_URL = 'https://chatgpt.com/backend-api/wham/usage';
const NOT_UNDERSTOOD = 'reply not understood';
const NODE_CODE = /^[A-Z0-9_]{1,64}$/;

type HubReply = { ok: true; status: number; text: string } | { ok: false; why: 'timed out' | 'no answer'; code?: string };

/** One enabled claude or codex account of the hub's list. */
interface AccountFile { name: string; provider: LimitsProvider; auth_index: string; id_token: Record<string, unknown> }

/** A window with its sort key: the kind first (Session, Weekly, Monthly), then the id in plain string order. */
interface Ranked { rank: number; id: string; window: LimitWindow }

const isObject = (v: unknown): v is Record<string, unknown> => typeof v === 'object' && v !== null && !Array.isArray(v);
const finite = (v: unknown): v is number => typeof v === 'number' && Number.isFinite(v);
const stringOf = (v: unknown): string | undefined => (typeof v === 'string' ? v : undefined);
const clamp = (n: number): number => Math.min(100, Math.max(0, n));
const inRange = (status: number): boolean => status >= 200 && status <= 299;
const isAccount = (a: AccountLimits | undefined): a is AccountLimits => a !== undefined;

function parseJson(text: string): unknown {
  try {
    return JSON.parse(text) as unknown;
  } catch {
    return undefined;
  }
}

/** The hub's `files` list, or undefined when the reply is not {files: [...]}. */
function filesOf(text: string): unknown[] | undefined {
  const parsed = parseJson(text);
  if (!isObject(parsed)) return undefined;
  const files = parsed.files;
  return Array.isArray(files) ? files : undefined;
}

/** The accounts to read: enabled, claude or codex, with a string auth_index. Hub order. */
function accountsToCall(files: unknown[]): AccountFile[] {
  const out: AccountFile[] = [];
  for (const file of files) {
    if (!isObject(file) || file.disabled === true) continue;
    const provider = file.provider;
    if (provider !== 'claude' && provider !== 'codex') continue;
    const authIndex = stringOf(file.auth_index);
    if (authIndex === undefined) continue;
    const email = stringOf(file.email);
    const idToken = isObject(file.id_token) ? file.id_token : {};
    out.push({ name: email !== undefined && email !== '' ? email : authIndex, provider, auth_index: authIndex, id_token: idToken });
  }
  return out;
}

/** Codex's plan: the reply's plan_type (windowsOf) or else the auth file's id_token. */
function planOf(file: AccountFile): string | undefined {
  return stringOf(file.id_token.plan_type) ?? stringOf(file.id_token.chatgpt_plan_type);
}

function failed(e: unknown): Extract<HubReply, { ok: false }> {
  const why = isObject(e) && e.name === 'TimeoutError' ? 'timed out' : 'no answer';
  const code = nodeCodeOf(e);
  return code === undefined ? { ok: false, why } : { ok: false, why, code };
}

/** The node error code, from the error or its cause (fetch puts ECONNREFUSED on the cause). For the log only. */
function nodeCodeOf(e: unknown): string | undefined {
  const own = isObject(e) ? stringOf(e.code) : undefined;
  const cause = isObject(e) ? e.cause : undefined;
  const nested = isObject(cause) ? stringOf(cause.code) : undefined;
  return [own, nested].find((c): c is string => c !== undefined && NODE_CODE.test(c));
}

function hubFailure(reply: Extract<HubReply, { ok: false }>): LimitsOutcome {
  return reply.code === undefined ? { kind: 'hub-failed', why: reply.why } : { kind: 'hub-failed', why: reply.why, code: reply.code };
}

/** Each read replaces the whole list of accounts: the view of one read, in its order. */

function inOrder(found: Ranked[]): LimitWindow[] {
  return found
    .sort((a, b) => a.rank - b.rank || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0))
    .map((f) => f.window);
}

function isoOf(v: unknown): string | null {
  if (typeof v !== 'string') return null;
  const ms = Date.parse(v);
  return Number.isNaN(ms) ? null : new Date(ms).toISOString();
}

/** Codex's reset_at is epoch seconds; 0 or a missing value is no reset time. */
function epochIso(v: unknown): string | null {
  if (!finite(v) || v <= 0) return null;
  const at = new Date(v * 1000);
  return Number.isNaN(at.getTime()) ? null : at.toISOString();
}

function claudeWindows(body: Record<string, unknown>): LimitWindow[] {
  const found: Ranked[] = [];
  const session = body.five_hour;
  if (isObject(session) && finite(session.utilization)) {
    found.push({ rank: 0, id: 'five_hour', window: { label: 'Session', usedPercent: clamp(session.utilization), resetsAt: isoOf(session.resets_at) } });
  }
  const week = body.seven_day;
  if (isObject(week) && finite(week.utilization)) {
    found.push({ rank: 1, id: 'seven_day', window: { label: 'Weekly', usedPercent: clamp(week.utilization), resetsAt: isoOf(week.resets_at) } });
  }
  // Only weekly_scoped entries: session and weekly_all repeat the two windows above.
  if (Array.isArray(body.limits)) {
    for (const entry of body.limits) {
      const scoped = scopedWeekly(entry);
      if (scoped !== undefined) found.push(scoped);
    }
  }
  const spend = monthlySpendOf(body);
  if (spend !== undefined) found.push({ rank: 2, id: 'monthly_spend', window: { label: 'Monthly spend', usedPercent: spend, resetsAt: null } });
  return inOrder(found);
}

function scopedWeekly(entry: unknown): Ranked | undefined {
  if (!isObject(entry) || entry.kind !== 'weekly_scoped' || !finite(entry.percent)) return undefined;
  const scope = isObject(entry.scope) ? entry.scope : undefined;
  const model = scope !== undefined && isObject(scope.model) ? scope.model : undefined;
  const name = model === undefined ? undefined : stringOf(model.display_name);
  if (name === undefined) return undefined;
  const id = `seven_day_${name.toLowerCase().replace(/[^a-z0-9]+/g, '_')}`;
  return { rank: 1, id, window: { label: `Weekly · ${name}`, usedPercent: clamp(entry.percent), resetsAt: isoOf(entry.resets_at) } };
}

/** T3's Monthly spend: the spend object when it is complete and matched in currency and exponent, else extra_usage, else none. */
function monthlySpendOf(body: Record<string, unknown>): number | undefined {
  const spend = body.spend;
  if (isObject(spend) && spend.enabled === true) {
    const used = moneyOf(spend.used);
    const limit = moneyOf(spend.limit);
    if (used !== undefined && limit !== undefined && used.currency === limit.currency && used.exponent === limit.exponent && used.amount >= 0 && limit.amount > 0) {
      return clamp((used.amount / limit.amount) * 100);
    }
  }
  const extra = body.extra_usage;
  if (isObject(extra) && extra.is_enabled === true) {
    const used = extra.used_credits;
    const limit = extra.monthly_limit;
    if (finite(used) && finite(limit) && used >= 0 && limit > 0) return clamp((used / limit) * 100);
    const utilization = extra.utilization;
    if (finite(utilization) && utilization >= 0) return clamp(utilization);
  }
  return undefined;
}

function moneyOf(v: unknown): { amount: number; currency: string; exponent: number } | undefined {
  if (!isObject(v) || !finite(v.amount_minor) || !finite(v.exponent)) return undefined;
  const currency = stringOf(v.currency)?.trim();
  if (currency === undefined || currency === '') return undefined;
  return { amount: v.amount_minor, currency, exponent: v.exponent };
}

function codexWindows(body: Record<string, unknown>, planType: string | undefined): LimitWindow[] {
  const rate = body.rate_limit;
  if (!isObject(rate)) return [];
  const plan = stringOf(body.plan_type) ?? planType;
  const found: Ranked[] = [];
  for (const primary of [true, false]) {
    const w = rate[primary ? 'primary_window' : 'secondary_window'];
    if (!isObject(w) || !finite(w.used_percent)) continue;
    const seconds = finite(w.limit_window_seconds) ? w.limit_window_seconds : undefined;
    // T3's fallbacks when the reply gives no window length (D3).
    const fallback = primary ? (plan === 'free' || plan === 'go' ? 43200 : 300) : 10080;
    const minutes = seconds === undefined ? fallback : seconds / 60;
    const rank = minutes >= 43200 ? 2 : minutes >= 10080 ? 1 : 0;
    const label = rank === 2 ? 'Monthly' : rank === 1 ? 'Weekly' : 'Session';
    found.push({ rank, id: '', window: { label, usedPercent: clamp(w.used_percent), resetsAt: epochIso(w.reset_at) } });
  }
  return inOrder(found);
}
