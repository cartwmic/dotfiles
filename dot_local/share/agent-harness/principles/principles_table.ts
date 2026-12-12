// The design-principles table the diff reviewer returns (intent: the Reviewer seat grades the principles, not the builder). Pure: no I/O, no imports, so
// tests/t3-workflows/ts_loader.js loads it like seats/load-bars.ts. `change` (workflow code) and `merge-gate` both call these rules, so there is one definition.
//
// A row is {section, result, evidence, obligation?, consequence?}. Cite forms in evidence: a file cite `path:N` or `path:N-M` (repo-relative, `./` stripped, no
// absolute path, no `..`), and a run cite `run:<id>` or `gha:<digits>`. pass needs a cite and every file cite must exist at the reviewed head. fail needs a cite
// plus obligation and consequence. n/a needs a one-line reason in evidence. A table is complete when every numbered section has exactly one valid row.

export interface PrincipleRow {
  section: number;
  result: "pass" | "fail" | "n/a";
  evidence: string;
  obligation?: string;
  consequence?: string;
}

export interface TableCheck {
  ok: boolean; // complete, no fail row, every cite valid
  reason: "ok" | "no-table" | "incomplete" | "fail-row" | "bad-evidence" | "missing-file";
  failRows: number[];
  missing: number[];
  extra: number[];
  badEvidence: number[];
  missingFiles: string[];
  findings: string[];
}

export interface RecordEntry {
  name?: string;
  role?: string;
  head?: string;
  round?: number;
  principles?: unknown;
  noReply?: boolean; // a timeout or decode failure: the reviewer returned no reply at all
}

export interface RecordCheck {
  ok: boolean;
  reasons: string[]; // one line per refused reviewer, naming the head and the rows
}

// A cite may sit in plain text or in backticks. A file cite may start with `.` (`.chezmoiignore:10`) or `./`; a name with no dot and no slash is not a file.
const FILE_CITE = /(?:^|[\s(,;`])(\/?(?:\.\/)?\.?[A-Za-z0-9_][\w.\/-]*):(\d+)(?:-(\d+))?(?=$|[\s),;.`])/g;
const RUN_CITE = /(?:^|[\s(,;`])(run:[A-Za-z0-9][A-Za-z0-9._-]{5,}|gha:\d+)(?=$|[\s),;.`])/g;

// Numbered sections of design-principles.md, from its `## N.` headings. Empty means the file had none (the caller treats that as a read failure).
export function sectionsOf(markdown: string): number[] {
  const found = new Set<number>();
  for (const m of markdown.matchAll(/^## (\d+)\. /gm)) found.add(Number(m[1]));
  return [...found].sort((a, b) => a - b);
}

// The list the table is checked against: main's sections, plus the head's when the PR changes the file (so deleting a section does not shrink the list).
export function requiredSections(mainMd: string, headMd: string | null): number[] {
  const all = new Set<number>(sectionsOf(mainMd));
  if (headMd !== null) for (const s of sectionsOf(headMd)) all.add(s);
  return [...all].sort((a, b) => a - b);
}

// The cites in an evidence string: file cites and run cites. URLs and clock times are not cites (a file cite needs a dot or a slash in its name).
// `bad` lists a file cite that is absolute or contains `..`, so it cannot count.
export function citesOf(evidence: string): { files: { path: string; from: number; to: number }[]; runs: string[]; bad: string[] } {
  const files: { path: string; from: number; to: number }[] = [];
  const bad: string[] = [];
  for (const m of evidence.matchAll(FILE_CITE)) {
    const raw = m[1];
    const path = raw.replace(/^\.\//, "");
    if (!/[./]/.test(path)) continue; // a bare word with a colon and a number is not a file
    const from = Number(m[2]);
    const to = m[3] === undefined ? from : Number(m[3]);
    if (path.startsWith("/") || path.split("/").includes("..") || to < from) {
      bad.push(raw);
      continue;
    }
    files.push({ path, from, to });
  }
  const runs = [...evidence.matchAll(RUN_CITE)].map((m) => m[1]);
  return { files, runs, bad };
}

// Checks one reviewer's table. `rows` undefined means the reply had no table field. `existingPaths` is the head's tree (git ls-tree -r --name-only).
export function checkTable(rows: unknown, sections: number[], existingPaths: string[]): TableCheck {
  const out: TableCheck = { ok: false, reason: "ok", failRows: [], missing: [], extra: [], badEvidence: [], missingFiles: [], findings: [] };
  if (rows === undefined || rows === null || !Array.isArray(rows)) {
    out.reason = "no-table";
    out.findings.push("no principles table returned: the reply has no principles field");
    return out;
  }
  const have = new Map<number, number>();
  const exists = new Set(existingPaths);
  for (const raw of rows) {
    const row = (raw ?? {}) as Partial<PrincipleRow>;
    const section = typeof row.section === "number" && Number.isInteger(row.section) ? row.section : NaN;
    if (!Number.isInteger(section) || !sections.includes(section)) {
      out.extra.push(section);
      continue;
    }
    have.set(section, (have.get(section) ?? 0) + 1);
    const evidence = typeof row.evidence === "string" ? row.evidence.trim() : "";
    const result = row.result;
    if (result !== "pass" && result !== "fail" && result !== "n/a") {
      out.badEvidence.push(section);
      out.findings.push(`principle ${section}: result must be pass, fail or n/a`);
      continue;
    }
    // A fail row is counted as a fail row before any evidence check, so a fail row with bad evidence still shows in failRows.
    if (result === "fail") {
      out.failRows.push(section);
      const missingParts = ["obligation", "consequence"].filter((k) => typeof (row as Record<string, unknown>)[k] !== "string" || ((row as Record<string, string>)[k]).trim() === "");
      const label = missingParts.length ? ` (missing ${missingParts.join(" and ")})` : "";
      out.findings.push(`[BLOCKING] principle ${section}: ${row.obligation ?? "(no obligation)"} / ${evidence} / ${row.consequence ?? "(no consequence)"}${label}`);
    }
    if (result === "n/a") {
      if (evidence.length === 0 || /[\r\n]/.test(evidence)) {
        out.badEvidence.push(section);
        out.findings.push(`principle ${section}: n/a needs a one-line reason why it does not apply`);
      }
      continue;
    }
    const cites = citesOf(evidence);
    if (cites.bad.length > 0) {
      out.badEvidence.push(section);
      out.findings.push(`principle ${section}: cite ${cites.bad[0]} is absolute or has .. (use a repo-relative path)`);
      continue;
    }
    if (cites.files.length + cites.runs.length === 0) {
      out.badEvidence.push(section);
      out.findings.push(`principle ${section}: ${result} needs evidence: a file and line (path:N) or a run id (run:<id>)`);
      continue;
    }
    for (const f of cites.files) {
      if (!exists.has(f.path)) {
        out.missingFiles.push(f.path);
        out.findings.push(`principle ${section}: cites ${f.path}, which is not in the reviewed head`);
      }
    }
  }
  for (const s of sections) {
    const n = have.get(s) ?? 0;
    if (n === 0) out.missing.push(s);
    if (n > 1) out.extra.push(s);
  }
  if (out.missing.length) out.findings.push(`missing rows for principles ${out.missing.join(", ")}`);
  if (out.extra.length) out.findings.push(`rows that match no section or repeat one: ${out.extra.join(", ")}`);
  const incomplete = out.missing.length > 0 || out.extra.length > 0 || out.badEvidence.length > 0;
  if (incomplete) out.reason = "incomplete";
  else if (out.failRows.length > 0) out.reason = "fail-row";
  else if (out.missingFiles.length > 0) out.reason = "missing-file";
  out.ok = out.reason === "ok";
  return out;
}

// The gate's decision over the record. `reviews` is the last round (all on one head). `history` is every earlier round. Only `role: "diff"` entries count.
// Rules: at least one diff review in `reviews` on the head; every `reviews` entry on the head must have a complete, fail-free table; every `history` entry
// on the head must too. A no-reply entry (`noReply`, a timeout or decode failure) has no table and so refuses; the flag only labels it for logs. An entry on
// another head in `reviews` is refused. Heads compare lower-cased, as validateChangeRecord does.
export function checkRecordTables(reviews: RecordEntry[], history: RecordEntry[], prHead: string, sections: number[], existingPaths: string[]): RecordCheck {
  const reasons: string[] = [];
  const same = (h: unknown) => typeof h === "string" && h.toLowerCase() === prHead.toLowerCase();
  const diffNow = reviews.filter((r) => r && r.role === "diff");
  if (!diffNow.some((r) => same(r.head))) reasons.push(`no diff reviewer review on head ${prHead}`);
  for (const r of reviews) {
    if (!r || r.role !== "diff") continue;
    if (!same(r.head)) {
      reasons.push(`${r.name ?? "reviewer"}: its review is for head ${r.head}, not ${prHead}`);
      continue;
    }
    const c = checkTable(r.principles, sections, existingPaths);
    if (!c.ok) reasons.push(`${r.name ?? "reviewer"} on ${prHead}${r.noReply ? " (no reply)" : ""}: ${c.reason}: ${c.findings.join("; ")}`);
  }
  for (const r of history) {
    if (!r || r.role !== "diff" || !same(r.head)) continue;
    const c = checkTable(r.principles, sections, existingPaths);
    if (!c.ok) reasons.push(`${r.name ?? "reviewer"} on ${prHead} in round ${r.round ?? "?"} of history${r.noReply ? " (no reply)" : ""}: ${c.reason}: ${c.findings.join("; ")}`);
  }
  return { ok: reasons.length === 0, reasons };
}
