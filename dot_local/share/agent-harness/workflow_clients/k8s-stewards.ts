// Loader and state evaluator for the Kubernetes Discord stewards listed in agents.json.
// Written so tests/t3-workflows/ts_loader.js can load it: every runtime export is `export function`, and this file imports only Node stdlib.
import * as fs from "node:fs";

export interface K8sStewardSpec {
  name: string;
  namespace: string;
  kind: "deployment" | "statefulset";
  workload: string;
}

export interface StewardState {
  line: string;
  faults: Map<string, string>;
  rolling: boolean;
  unread: boolean;
}

// A restart is no fault until a pod stays not Ready for longer than this. Nightly restarts of 25 to 29 December 2026 took up to 3 minutes.
const K8S_RESTART_MS = 5 * 60_000;
const K8S_STORM_RESTARTS = 3;
const K8S_STORM_WINDOW_MS = 30 * 60_000;
const K8S_LABEL_RX = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;

function nonBlankString(v: unknown): string | null {
  return typeof v === "string" && v.trim() !== "" ? v : null;
}

function isPlainObject(v: unknown): v is Record<string, unknown> {
  return v !== null && typeof v === "object" && !Array.isArray(v);
}

/** Read and validate the Kubernetes steward workload entries from agents.json; fails closed on any unreadable, malformed, missing, or duplicate workload. */
export function loadK8sStewards(registerPath: string): K8sStewardSpec[] {
  let raw: string;
  try {
    raw = fs.readFileSync(registerPath, "utf8");
  } catch (err) {
    throw new Error(`agents.json: cannot read (${String((err as Error).message ?? err)})`);
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch (err) {
    throw new Error(`agents.json: invalid JSON (${String((err as Error).message ?? err)})`);
  }
  if (!isPlainObject(parsed) || !Array.isArray(parsed.agents)) {
    throw new Error("agents.json: root must be an object with an agents array");
  }

  const seenNames = new Set<string>();
  const seenNamespaces = new Set<string>();
  const seenWorkloads = new Set<string>();
  const specs: K8sStewardSpec[] = [];

  for (let i = 0; i < parsed.agents.length; i += 1) {
    const row = parsed.agents[i];
    if (!isPlainObject(row)) throw new Error(`agents[${i}]: not an object`);
    const name = nonBlankString(row.name);
    if (!name) throw new Error(`agents[${i}].name: missing or non-string`);
    if (seenNames.has(name)) throw new Error(`agents[${name}].name: duplicate`);
    seenNames.add(name);

    const host = nonBlankString(row.host) ?? "";
    let ownPodNs: string | null = null;
    if (host.startsWith("own-pod:")) {
      ownPodNs = host.slice("own-pod:".length);
      if (!ownPodNs.trim()) throw new Error(`agents[${name}].host: ${host} has nothing after own-pod:`);
    }

    const triggerNamespaces: string[] = [];
    if (Array.isArray(row.triggers)) {
      for (const trig of row.triggers) {
        if (!isPlainObject(trig)) continue;
        const t = nonBlankString(trig.trigger);
        if (!t) continue;
        if (t.startsWith("bridge:") || t.startsWith("shim:")) {
          const ns = t.slice(t.indexOf(":") + 1);
          if (!ns.trim()) throw new Error(`agents[${name}].triggers: ${t} has nothing after prefix`);
          triggerNamespaces.push(ns);
        }
      }
    }

    const needsWorkload = ownPodNs !== null || triggerNamespaces.length > 0;
    if (row.workload === undefined) {
      if (needsWorkload) throw new Error(`agents[${name}].workload: missing for k8s steward`);
      continue;
    }
    if (!isPlainObject(row.workload)) throw new Error(`agents[${name}].workload: must be an object`);

    const ns = nonBlankString(row.workload.namespace);
    const kind = nonBlankString(row.workload.kind);
    const workload = nonBlankString(row.workload.name);
    if (!ns || !K8S_LABEL_RX.test(ns)) throw new Error(`agents[${name}].workload.namespace: invalid DNS label`);
    if (kind !== "deployment" && kind !== "statefulset") throw new Error(`agents[${name}].workload.kind: must be deployment or statefulset`);
    if (!workload || !K8S_LABEL_RX.test(workload)) throw new Error(`agents[${name}].workload.name: invalid DNS label`);

    if (ownPodNs !== null && ns !== ownPodNs) {
      throw new Error(`agents[${name}].workload.namespace: ${ns} does not match host own-pod:${ownPodNs}`);
    }
    for (const tns of triggerNamespaces) {
      if (ns !== tns) throw new Error(`agents[${name}].workload.namespace: ${ns} does not match trigger namespace ${tns}`);
    }
    if (seenNamespaces.has(ns)) throw new Error(`agents[${name}].workload.namespace: duplicate namespace ${ns}`);
    seenNamespaces.add(ns);

    const wlKey = `${ns}|${kind}|${workload}`;
    if (seenWorkloads.has(wlKey)) throw new Error(`agents[${name}].workload: duplicate workload ${wlKey}`);
    seenWorkloads.add(wlKey);

    specs.push({ name, namespace: ns, kind, workload });
  }

  if (specs.length === 0) throw new Error("agents.json: zero k8s stewards loaded");
  return specs;
}

/** One steward's state from `kubectl get <workload>,pods -o json` for its namespace. Fails closed when selector.matchLabels is empty or matches zero pods while replicas report ready. */
export function stewardState(spec: K8sStewardSpec, json: unknown, now: number): StewardState {
  const faults = new Map<string, string>();
  const items = Array.isArray((json as { items?: unknown })?.items) ? ((json as { items: Record<string, any>[] }).items) : [];
  const wl = items.find((i) => String(i.kind ?? "").toLowerCase() === spec.kind && i.metadata?.name === spec.workload);
  if (!wl) {
    faults.set(`${spec.name}|missing`, `${spec.name}: ${spec.kind} ${spec.workload} is not in namespace ${spec.namespace}`);
    return { line: `${spec.name}=missing`, faults, rolling: false, unread: false };
  }
  const desired = Number(wl.spec?.replicas ?? 1);
  const ready = Number(wl.status?.readyReplicas ?? 0);
  const rawMatch = wl.spec?.selector?.matchLabels;
  const wantedEntries: [string, string][] = isPlainObject(rawMatch)
    ? Object.entries(rawMatch).filter((entry): entry is [string, string] => typeof entry[1] === "string")
    : [];
  const pods = wantedEntries.length > 0
    ? items.filter((i) => i.kind === "Pod" && wantedEntries.every(([k, v]) => i.metadata?.labels?.[k] === v))
    : [];
  const readyOf = (p: Record<string, any>) => (p.status?.conditions ?? []).find((c: Record<string, any>) => c.type === "Ready");
  // Kubernetes records when a pod last became Ready or stopped being it, for a new pod and for a container that restarts inside an old one.
  const changing = (p: Record<string, any>) => now - Date.parse(String(readyOf(p)?.lastTransitionTime ?? p.metadata?.creationTimestamp ?? "")) < K8S_RESTART_MS;
  let restarts = 0;
  let storm = "";
  const notReady: string[] = [];
  for (const p of pods) {
    const cs: Record<string, any>[] = p.status?.containerStatuses ?? [];
    const readyCond = readyOf(p)?.status === "True";
    if (!changing(p) && (p.status?.phase !== "Running" || !readyCond || cs.some((c) => !c.ready))) notReady.push(`${p.metadata?.name} is ${p.status?.phase ?? "unknown"}${readyCond ? "" : ", not Ready"}`);
    for (const c of cs) {
      restarts += Number(c.restartCount ?? 0);
      const term = c.lastState?.terminated;
      const started = Date.parse(String(term?.startedAt ?? ""));
      const last = Date.parse(String(term?.finishedAt ?? ""));
      const healthyRun = term?.exitCode === 0 && Number.isFinite(started) && Number.isFinite(last) && last - started >= K8S_STORM_WINDOW_MS;
      if (c.state?.waiting?.reason === "CrashLoopBackOff" || (!healthyRun && Number(c.restartCount ?? 0) >= K8S_STORM_RESTARTS && now - last < K8S_STORM_WINDOW_MS)) storm ||= `${p.metadata?.name}/${c.name} restarted ${c.restartCount} times (last ${Number.isFinite(last) ? Math.round((now - last) / 60_000) + " min ago" : "unknown"})`;
    }
  }
  // One pod that changes does not excuse another that is down or was never made, and a workload that is whole again has recovered: its next outage is a new one.
  const rolling = notReady.length === 0 && pods.length >= desired && pods.some(changing) && !(ready >= desired && pods.every((p) => readyOf(p)?.status === "True"));
  if (wantedEntries.length === 0) {
    faults.set(`${spec.name}|bad-selector`, `${spec.name}: ${spec.kind} ${spec.workload} has no selector.matchLabels`);
  } else if (desired > 0 && ready > 0 && pods.length === 0) {
    faults.set(`${spec.name}|bad-selector`, `${spec.name}: ${spec.kind} ${spec.workload} selector matched 0 pods while ${ready}/${desired} ready`);
  }
  if (!rolling) {
    if (ready === 0) faults.set(`${spec.name}|zero-ready`, `${spec.name}: 0 of ${desired} replicas ready`);
    else if (ready < desired) faults.set(`${spec.name}|short`, `${spec.name}: ${ready} of ${desired} replicas ready`);
    if (notReady.length > 0) faults.set(`${spec.name}|pod`, `${spec.name}: ${notReady.join("; ")}`);
  }
  if (storm) faults.set(`${spec.name}|restarts`, `${spec.name}: restart storm, ${storm}`);
  return { line: `${spec.name}=${ready}/${desired} ${rolling ? "rolling-out" : faults.size > 0 ? "FAULT" : "ok"} pods=${pods.length} restarts=${restarts}`, faults, rolling, unread: false };
}
