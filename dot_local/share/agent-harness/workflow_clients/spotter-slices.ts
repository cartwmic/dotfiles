// Each review unit is one complete Git hunk. Declaration and caller hints
// come only from the pinned objects and are optional when context is tight.
import { execFile } from "node:child_process";

export interface SemanticSlice {
  path: string;
  location: string;
  atomic: string;
  context: string;
}

interface RawChange {
  oldMode: string;
  newMode: string;
  status: string;
  oldPath: string;
  newPath: string;
}

interface ParsedHunk {
  oldStart: number;
  oldCount: number;
  newStart: number;
  newCount: number;
  heading: string;
  lines: string[];
  atomic: string;
}

interface ParsedSection {
  headerLines: string[];
  hunks: ParsedHunk[];
  isBinary: boolean;
  deletedFileMode: boolean;
  newFileMode: boolean;
  raw: RawChange;
}

interface GrepMatch {
  path: string;
  line: number;
  text: string;
}

interface EnclosingInfo {
  signature: string;
  symbol: string | null;
  className: string | null;
  headerStartLine: number;
  headerEndLine: number;
}

const SHA40_RE = /^[0-9a-f]{40}$/i;
const CONTROL_FLOW_RE = /^(?:if|else|for|while|do|switch|case|catch|try|finally|with|match|select|return|throw|yield|await|typeof|sizeof|delete|new|using|lock|synchronized|foreach)\b/;
const GENERIC_METHODS = new Set(["constructor", "__init__", "__new__", "__del__", "init", "main", "default", "toString", "valueOf"]);
const GENERIC_STEMS = new Set(["index", "main", "mod", "lib", "init", "__init__", "readme", "test", "spec", "types", "utils", "helpers"]);

function gitEnv(): NodeJS.ProcessEnv {
  const env: NodeJS.ProcessEnv = { ...process.env, GIT_TERMINAL_PROMPT: "0" };
  delete env.GIT_DIR;
  delete env.GIT_WORK_TREE;
  delete env.GIT_INDEX_FILE;
  delete env.GIT_OBJECT_DIRECTORY;
  delete env.GIT_ALTERNATE_OBJECT_DIRECTORIES;
  delete env.GIT_EXTERNAL_DIFF;
  delete env.GIT_DIFF_OPTS;
  return env;
}

function runGit(
  cwd: string,
  args: string[],
  acceptExitCodes: number[] = [0],
  input?: string,
): Promise<{ code: number; stdout: string; stderr: string }> {
  return new Promise((resolve, reject) => {
    const fullArgs = [
      "-c", "core.quotePath=false",
      "-c", "core.fsmonitor=false",
      "-c", "diff.suppressBlankEmpty=false",
      "--no-pager", "--no-replace-objects",
      ...args,
    ];
    const child = execFile(
      "git",
      fullArgs,
      { cwd, encoding: "utf8", maxBuffer: Infinity, env: gitEnv() },
      (err, stdout, stderr) => {
        if (!err) {
          resolve({ code: 0, stdout, stderr });
          return;
        }
        const code = typeof (err as NodeJS.ErrnoException & { code?: unknown }).code === "number"
          ? ((err as unknown as { code: number }).code)
          : null;
        if (code !== null && acceptExitCodes.includes(code)) {
          resolve({ code, stdout: stdout ?? "", stderr: stderr ?? "" });
          return;
        }
        const detail = (stderr || err.message || "git command failed").trim();
        reject(new Error(`git ${args[0] ?? ""} failed: ${detail}`));
      },
    );
    child.stdin?.on("error", reject);
    child.stdin?.end(input);
  });
}

function validateCommitSha(label: string, value: string): string {
  if (typeof value !== "string" || !SHA40_RE.test(value)) {
    throw new Error(`${label} must be an immutable 40-hex commit SHA`);
  }
  return value.toLowerCase();
}

function validateCwd(cwd: string): string {
  if (typeof cwd !== "string" || cwd.trim() === "" || cwd.includes("\0")) {
    throw new Error("cwd must be a valid non-empty directory path");
  }
  return cwd;
}

async function verifyCommit(cwd: string, label: string, sha: string): Promise<void> {
  const res = await runGit(cwd, ["cat-file", "-e", `${sha}^{commit}`], [0, 1, 128]);
  if (res.code !== 0) {
    throw new Error(`${label} commit not found in repository: ${sha}`);
  }
}

// --patch-with-raw -z gives us unambiguous names, including tabs, spaces
// and newlines. A type change has one raw record but two patch sections.
function parseRawAndPatch(output: string): ParsedSection[] {
  if (!output) return [];
  const boundary = output.indexOf("\0\0");
  if (boundary < 0) throw Error("Missing raw diff metadata");
  const fields = output.slice(0, boundary).split("\0");
  const changes: RawChange[] = [];
  for (let i = 0; i < fields.length;) {
    const match = /^:(\d{6}) (\d{6}) [0-9a-f]+ [0-9a-f]+ ([A-Z])\d*$/.exec(fields[i++]);
    if (!match) throw Error("Unexpected Git raw record");
    const [, oldMode, newMode, status] = match;
    const oldPath = fields[i++];
    const newPath = /^[RC]$/.test(status) ? fields[i++] : oldPath;
    if (!oldPath || !newPath) throw Error("Missing Git path");
    const change = { oldMode, newMode, status, oldPath, newPath };
    changes.push(change);
    if (status === "T") changes.push(change);
  }
  // A content line in a unified patch always starts with a prefix. Neither
  // delimiter can therefore match content, even when editing another diff.
  const sections = output.slice(boundary + 2).replace(/\n$/, "").split(/\n(?=diff --git )/);
  if (sections.length !== changes.length) throw Error("Git section count differs from raw diff");
  return sections.map((section, index) => {
    const [header, ...blocks] = section.split(/\n(?=@@ )/);
    if (!header.startsWith("diff --git ")) throw Error("Missing Git section");
    const hunks = blocks.map(atomic => {
      const lines = atomic.split("\n");
      const match = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$/.exec(lines[0]);
      if (!match) throw Error("Invalid hunk header");
      const [, from, before = "1", to, after = "1", heading] = match;
      let old = 0, next = 0;
      for (const line of lines.slice(1)) {
        if (/^[ -]/.test(line)) old++;
        if (/^[ +]/.test(line)) next++;
      }
      if (old !== Number(before) || next !== Number(after)) throw Error("Incomplete Git hunk");
      return { oldStart: Number(from), oldCount: old, newStart: Number(to), newCount: next, heading: heading.trim(), lines, atomic };
    });
    return {
      raw: changes[index], hunks, headerLines: header.split("\n"),
      isBinary: /^Binary files /m.test(header),
      newFileMode: /^new file mode /m.test(header),
      deletedFileMode: /^deleted file mode /m.test(header),
    };
  });
}

function stripStringsAndLineComment(line: string): string {
  let out = "";
  let quote: string | null = null;
  for (let i = 0; i < line.length; i++) {
    const ch = line[i];
    if (quote !== null) {
      if (ch === "\\") {
        i++;
        continue;
      }
      if (ch === quote) quote = null;
      out += " ";
      continue;
    }
    if (ch === "'" || ch === '"' || ch === "`") {
      quote = ch;
      out += " ";
      continue;
    }
    if (ch === "/" && line[i + 1] === "/") break;
    if (ch === "#" && (i === 0 || /\s/.test(line[i - 1]))) break;
    out += ch;
  }
  return out;
}

function leadingIndent(line: string): number {
  return line.match(/^[ \t]*/)![0].replace(/\t/g, "    ").length;
}

function isBlankOrComment(line: string): boolean {
  const t = line.trim();
  return t === "" || t.startsWith("//") || t.startsWith("#") || t.startsWith("/*") || t.startsWith("*") || t.startsWith("--");
}

function cleanSignatureText(raw: string): string {
  return raw
    .replace(/\s+/g, " ")
    .replace(/\(\s+/g, "(")
    .replace(/,?\s+\)/g, ")")
    .trim()
    .replace(/\s*\{$/, "")
    .trim();
}

function parseDeclaration(sig: string): { isDecl: boolean; isContainer: boolean; symbol: string | null; className: string | null } {
  const clean = cleanSignatureText(sig);
  if (!clean || CONTROL_FLOW_RE.test(clean)) {
    return { isDecl: false, isContainer: false, symbol: null, className: null };
  }

  // Class / struct / interface / trait / enum / module / impl
  const containerMatch = clean.match(
    /^(?:export\s+(?:default\s+)?)?(?:pub(?:\s*\([^)]*\))?\s+)?(?:abstract\s+|final\s+|sealed\s+|open\s+|data\s+)?(?:class|struct|interface|trait|enum|mod|module|defmodule)\s+([A-Za-z_$][\w$]*)\b/,
  );
  if (containerMatch) {
    return { isDecl: true, isContainer: true, symbol: containerMatch[1], className: containerMatch[1] };
  }

  const implMatch = clean.match(/^impl(?:<[^>]*>)?\s+(?:[A-Za-z_]\w*(?:::[A-Za-z_]\w*)*(?:<[^>]*>)?\s+for\s+)?([A-Za-z_]\w*)/);
  if (implMatch) {
    return { isDecl: true, isContainer: true, symbol: implMatch[1], className: implMatch[1] };
  }

  // Go type struct / interface
  const goTypeMatch = clean.match(/^type\s+([A-Za-z_]\w*)\s+(?:struct|interface)\b/);
  if (goTypeMatch) {
    return { isDecl: true, isContainer: true, symbol: goTypeMatch[1], className: goTypeMatch[1] };
  }

  // Go func with optional receiver
  const goFuncMatch = clean.match(/^func\s+(?:\([^)]+\)\s*)?([A-Za-z_]\w*)\s*(?:\[[^\]]*\])?\s*\(/);
  if (goFuncMatch) {
    return { isDecl: true, isContainer: false, symbol: goFuncMatch[1], className: null };
  }

  // JS/TS/Rust/Python/Ruby/Elixir/PHP/Kotlin keyword function declarations
  const kwFuncMatch = clean.match(
    /^(?:export\s+(?:default\s+)?)?(?:pub(?:\s*\([^)]*\))?\s+)?(?:public|private|protected|internal|static|async|unsafe|const|extern(?:\s+"[^"]+")?|override|suspend|inline|virtual|final)?(?:\s+(?:async|unsafe|const|static|override|suspend|inline))*\s*(?:function\*?|fn|fun|defp?|sub|proc|procedure)\s+([A-Za-z_$][\w$?!]*)\s*(?:<[^>]*>)?\s*(?:\(|$|\{)/,
  );
  if (kwFuncMatch) {
    return { isDecl: true, isContainer: false, symbol: kwFuncMatch[1], className: null };
  }

  // JS/TS arrow or function expression assigned to const/let/var
  const arrowMatch = clean.match(
    /^(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s+)?(?:function\b|.*=>\s*$)/,
  );
  if (arrowMatch) {
    return { isDecl: true, isContainer: false, symbol: arrowMatch[1], className: null };
  }

  // Bash function: name() { or function name {
  const bashMatch = clean.match(/^(?:function\s+)?([A-Za-z_][\w-]*)\s*\(\s*\)$|^function\s+([A-Za-z_][\w-]*)$/);
  if (bashMatch) {
    return { isDecl: true, isContainer: false, symbol: bashMatch[1] || bashMatch[2], className: null };
  }

  // Class/type methods in TS/JS/Java/C#/C++/Dart/Swift: [modifiers/returnType] name(...) [: RetType]
  if (clean.includes("(") && !clean.startsWith(".") && !clean.endsWith(";") && !clean.includes("=") && !/=>\s*$/.test(clean)) {
    const openIdx = clean.indexOf("(");
    const beforeParen = clean.slice(0, openIdx).replace(/<[^>]*>$/, "").trim();
    const afterParen = clean.slice(openIdx);
    if (!/[."'`,]/.test(beforeParen) && !/^\(\s*["'\d]/.test(afterParen)) {
      const nameMatch = beforeParen.match(/(?:^|\s|::)([A-Za-z_$][\w$]*)$/);
      if (nameMatch) {
        const sym = nameMatch[1];
        if (!CONTROL_FLOW_RE.test(sym) && !/^(?:new|return|throw|typeof|await|yield)$/.test(sym)) {
          return { isDecl: true, isContainer: false, symbol: sym, className: null };
        }
      }
    }
  }

  return { isDecl: false, isContainer: false, symbol: null, className: null };
}

/** Collects a full (possibly multi-line) signature ending at line `endIdx`. */
function collectMultiLineSignature(lines: string[], endIdx: number): { text: string; startIdx: number; endIdx: number } {
  let parenDepth = 0;
  let startIdx = endIdx;


  for (let i = endIdx; i >= 0; i--) {
    const stripped = stripStringsAndLineComment(lines[i]);
    for (let j = stripped.length - 1; j >= 0; j--) {
      const ch = stripped[j];
      if (ch === ")") parenDepth++;
      else if (ch === "(") parenDepth--;
    }
    startIdx = i;
    const trimmed = lines[i].trim();
    if (parenDepth <= 0) {
      if (
        trimmed === "{" ||
        trimmed.startsWith(")") ||
        trimmed.startsWith("->") ||
        trimmed.startsWith(":") ||
        trimmed.startsWith("where ") ||
        trimmed.startsWith("throws ") ||
        trimmed.startsWith("implements ") ||
        trimmed.startsWith("extends ")
      ) {
        if (i > 0) continue;
      }
      break;
    }
    if (i > 0 && /[;{}]$/.test(lines[i - 1].trim()) && parenDepth <= 0) break;
  }

  let finalEndIdx = endIdx;
  let fwdDepth = 0;
  for (let i = startIdx; i < lines.length; i++) {
    const stripped = stripStringsAndLineComment(lines[i]);
    for (let j = 0; j < stripped.length; j++) {
      const ch = stripped[j];
      if (ch === "(") fwdDepth++;
      else if (ch === ")") fwdDepth--;
    }
    finalEndIdx = i;
    const t = stripped.trim();
    if (fwdDepth <= 0 && (t.endsWith("{") || t.endsWith(":") || i >= endIdx)) {
      if (t.endsWith("{") || t.endsWith(":")) break;
      const nextTrim = (lines[i + 1] ?? "").trim();
      if (!nextTrim.startsWith("{") && !nextTrim.startsWith(")") && !nextTrim.startsWith("->") && !nextTrim.startsWith(":")) {
        break;
      }
    }
  }

  const joined = lines.slice(startIdx, finalEndIdx + 1).join(" ");
  return { text: cleanSignatureText(joined), startIdx, endIdx: finalEndIdx };
}

function findEnclosingForLine(lines: string[], targetIdx: number): EnclosingInfo | null {
  if (lines.length === 0) return null;
  const clamped = Math.max(0, Math.min(targetIdx, lines.length - 1));

  let braceBalance = 0;
  let minBrace = 0;
  let minIndent = Infinity;
  for (let k = clamped; k < lines.length; k++) {
    if (!isBlankOrComment(lines[k])) {
      minIndent = leadingIndent(lines[k]);
      break;
    }
  }
  if (minIndent === Infinity) minIndent = leadingIndent(lines[clamped]);

  let immediateFunc: EnclosingInfo | null = null;
  let enclosingClass: string | null = null;

  // Check if target line itself opens a declaration (possibly multi-line)
  const targetClean = cleanSignatureText(lines[clamped]);
  const targetDecl = parseDeclaration(targetClean);
  if (targetDecl.isDecl && !targetDecl.isContainer) {
    const fullTarget = collectMultiLineSignature(lines, clamped);
    const fullDecl = parseDeclaration(fullTarget.text);
    immediateFunc = {
      signature: fullDecl.isDecl ? fullTarget.text : targetClean,
      symbol: (fullDecl.isDecl ? fullDecl.symbol : null) ?? targetDecl.symbol,
      className: null,
      headerStartLine: fullTarget.startIdx + 1,
      headerEndLine: fullTarget.endIdx + 1,
    };
  }

  let skipAbove = lines.length;
  for (let i = clamped - 1; i >= 0; i--) {
    const line = lines[i];
    const stripped = stripStringsAndLineComment(line);

    let openedEnclosingBrace = false;
    for (let j = stripped.length - 1; j >= 0; j--) {
      const ch = stripped[j];
      if (ch === "}") {
        braceBalance++;
      } else if (ch === "{") {
        braceBalance--;
        if (braceBalance < minBrace) {
          minBrace = braceBalance;
          openedEnclosingBrace = true;
        }
      }
    }

    let openedEnclosingIndent = false;
    if (!isBlankOrComment(line)) {
      const ind = leadingIndent(line);
      if (ind < minIndent) {
        minIndent = ind;
        const t = line.trim();
        if (
          t.endsWith(":") ||
          (!t.endsWith(";") && /\b(?:def|defp|defmodule|class|module|function|fn|fun|func|struct|interface|impl|trait)\b/.test(t)) ||
          /^\)\s*(?:->\s*[^:]+)?\s*:\s*$/.test(t)
        ) {
          openedEnclosingIndent = true;
        }
      }
    }

    if (i >= skipAbove || (!openedEnclosingBrace && !openedEnclosingIndent)) continue;

    const collected = collectMultiLineSignature(lines, i);
    const parsed = parseDeclaration(collected.text);
    if (!parsed.isDecl) continue;

    skipAbove = collected.startIdx;
    if (parsed.isContainer) {
      if (!enclosingClass && parsed.className) enclosingClass = parsed.className;
      if (!immediateFunc) {
        immediateFunc = {
          signature: collected.text,
          symbol: parsed.symbol,
          className: parsed.className,
          headerStartLine: collected.startIdx + 1,
          headerEndLine: collected.endIdx + 1,
        };
      } else {
        immediateFunc.className = enclosingClass;
        break;
      }
    } else if (!immediateFunc) {
      immediateFunc = {
        signature: collected.text,
        symbol: parsed.symbol,
        className: null,
        headerStartLine: collected.startIdx + 1,
        headerEndLine: collected.endIdx + 1,
      };
    }

    if (immediateFunc && enclosingClass) break;
  }

  if (immediateFunc) {
    if (enclosingClass && !immediateFunc.signature.includes(enclosingClass)) {
      immediateFunc.className = enclosingClass;
    }
    return immediateFunc;
  }

  // Fallback: nearest preceding Markdown heading for prose/docs
  for (let i = clamped; i >= 0; i--) {
    const hm = lines[i].match(/^(#{1,6})\s+(.+?)\s*$/);
    if (hm) {
      return {
        signature: `${hm[1]} ${hm[2]}`,
        symbol: null,
        className: null,
        headerStartLine: i + 1,
        headerEndLine: i + 1,
      };
    }
  }

  return null;
}

function hunkChangedTargetLines(hunk: ParsedHunk, useOldSide: boolean): number[] {
  const targets: number[] = [];
  let curLine = useOldSide ? hunk.oldStart : hunk.newStart;
  let fallbackLine: number | null = null;

  for (let idx = 1; idx < hunk.lines.length; idx++) {
    const l = hunk.lines[idx];
    if (l.startsWith("\\")) continue;
    const isTargetOp = useOldSide ? l.startsWith("-") : l.startsWith("+");
    const isOppositeOp = useOldSide ? l.startsWith("+") : l.startsWith("-");

    if (isTargetOp) {
      const text = l.slice(1);
      if (!isBlankOrComment(text)) targets.push(curLine);
      else if (fallbackLine === null) fallbackLine = curLine;
      curLine++;
    } else if (l.startsWith(" ") || l === "") {
      curLine++;
    } else if (isOppositeOp) {
      if (fallbackLine === null) fallbackLine = curLine;
    }
  }

  if (targets.length > 0) {
    return targets.length === 1 ? targets : [targets[0], targets[targets.length - 1]];
  }
  if (fallbackLine !== null) return [fallbackLine];
  return [Math.max(1, useOldSide ? hunk.oldStart : hunk.newStart)];
}

function extractDeletedDeclarations(hunk: ParsedHunk): EnclosingInfo[] {
  const out: EnclosingInfo[] = [];
  const seen = new Set<string>();
  for (let idx = 1; idx < hunk.lines.length; idx++) {
    const l = hunk.lines[idx];
    if (!l.startsWith("-")) continue;
    const body = l.slice(1).trim();
    if (!body || isBlankOrComment(body)) continue;
    const parsed = parseDeclaration(body);
    if (parsed.isDecl && parsed.symbol && !seen.has(parsed.symbol)) {
      seen.add(parsed.symbol);
      out.push({
        signature: cleanSignatureText(body),
        symbol: parsed.symbol,
        className: parsed.className,
        headerStartLine: 0,
        headerEndLine: 0,
      });
    }
  }
  return out;
}

function parseGrepOutput(stdout: string, commitPrefix: string): GrepMatch[] {
  if (!stdout) return [];
  const lines = stdout.split("\n");
  const matches: GrepMatch[] = [];
  const prefix = `${commitPrefix}:`;
  for (const raw of lines) {
    if (!raw) continue;
    const nul1 = raw.indexOf("\0");
    if (nul1 === -1) continue;
    const nul2 = raw.indexOf("\0", nul1 + 1);
    if (nul2 === -1) continue;
    let filePart = raw.slice(0, nul1);
    if (filePart.startsWith(prefix)) filePart = filePart.slice(prefix.length);
    const lineNum = Number(raw.slice(nul1 + 1, nul2));
    if (!Number.isInteger(lineNum) || lineNum < 1) continue;
    const text = raw.slice(nul2 + 1);
    matches.push({ path: filePart, line: lineNum, text });
  }
  return matches;
}

function formatLocation(hunk: ParsedHunk): string {
  return `@@ -${hunk.oldStart},${hunk.oldCount} +${hunk.newStart},${hunk.newCount} @@`;
}

function metadataLocation(sec: ParsedSection): string {
  if (sec.isBinary) return "binary";
  if (sec.raw.status === "R") return "rename";
  if (sec.raw.status === "C") return "copy";
  return !sec.newFileMode && !sec.deletedFileMode && sec.raw.oldMode !== sec.raw.newMode ? "mode" : "metadata";
}

function searchableSymbol(info: EnclosingInfo): string | null {
  let sym = info.symbol;
  if (sym && GENERIC_METHODS.has(sym) && info.className) {
    sym = info.className;
  }
  if (!sym || sym.length < 2 || GENERIC_METHODS.has(sym)) return null;
  if (!/^[A-Za-z_$][\w$-]*$/.test(sym)) return null;
  return sym;
}

// Choose a representative direct invocation, not every textual occurrence
// of a possibly common name. Prefer a caller in the same module and language.
function immediateCaller(matches: GrepMatch[], slice: SemanticSlice, lookup: Lookup): GrepMatch | undefined {
  const { start, end, from, to } = lookup;
  const directory = slice.path.slice(0, slice.path.lastIndexOf("/") + 1);
  const extension = slice.path.split(".").pop();
  let best: GrepMatch | undefined;
  let bestRank = Infinity;
  for (const m of matches) {
    if (m.path === slice.path && ((m.line >= start && m.line <= end) || (m.line >= from && m.line <= to))) continue;
    if (isBlankOrComment(m.text)) continue;
    const rank = (m.path.split(".").pop() === extension ? 0 : 2) + (m.path.startsWith(directory) ? 0 : 1);
    if (rank < bestRank || (rank === bestRank && m.text.length < best!.text.length)) {
      best = m;
      bestRank = rank;
    }
  }
  return best;
}

type Lookup = { index: number; term: string; start: number; end: number; from: number; to: number; rename?: boolean };

async function runSemanticSlices(cwd: string, base: string, head: string): Promise<SemanticSlice[]> {
  const safeCwd = validateCwd(cwd);
  const baseSha = validateCommitSha("base", base);
  const headSha = validateCommitSha("head", head);

  await Promise.all([
    verifyCommit(safeCwd, "base", baseSha),
    verifyCommit(safeCwd, "head", headSha),
  ]);

  if (baseSha === headSha) return [];

  const diffRes = await runGit(safeCwd, [
    "diff",
    "--patch-with-raw", "--ignore-submodules=none", "--submodule=short",
    "-z",
    "-M",
    "--no-ext-diff",
    "--no-textconv",
    "--no-color",
    "--no-relative",
    "--src-prefix=a/",
    "--dst-prefix=b/",
    "--unified=3",
    baseSha,
    headSha,
    "--",
  ]);

  const sections = parseRawAndPatch(diffRes.stdout);
  if (sections.length === 0) return [];

  const fileCache = new Map<string, Promise<string[] | null>>();
  // Gather caller searches before running Git. A patch touching many helpers
  // must not scan the repository once per symbol. Feed literals over stdin.
  const lookups: Lookup[] = [];

  const readPinnedLines = (commit: string, filePath: string): Promise<string[] | null> => {
    const key = `${commit}:${filePath}`;
    let p = fileCache.get(key);
    if (!p) {
      p = runGit(safeCwd, ["cat-file", "-p", `${commit}:${filePath}`], [0, 128])
        .then((res) => (res.code === 0 ? res.stdout.split("\n") : null));
      fileCache.set(key, p);
    }
    return p;
  };

  const slices: SemanticSlice[] = [];

  for (const sec of sections) {
    const slicePath = sec.raw.newPath;

    if (sec.hunks.length === 0) {
      if (sec.raw.status === "R") {
        const oldPath = sec.raw.oldPath;
        const baseName = oldPath.split("/").pop() ?? oldPath;
        const stem = baseName.replace(/\.[^.]+$/, "");
        const refTerm = oldPath.includes("/") ? oldPath : stem;
        if (refTerm && !/[\r\n]/.test(refTerm) && !GENERIC_STEMS.has(stem.toLowerCase())) {
          lookups.push({ index: slices.length, term: refTerm, rename: true, start: 0, end: 0, from: 0, to: 0 });
        }
      }
      slices.push({
        path: slicePath,
        location: metadataLocation(sec),
        atomic: sec.headerLines.join("\n"),
        context: "",
      });
      continue;
    }

    const isDeletedSection = sec.raw.status === "D" || Boolean(sec.deletedFileMode);
    const isSubmodule = sec.raw.newMode === "160000" || sec.raw.oldMode === "160000";
    const pinnedCommit = isDeletedSection ? baseSha : headSha;
    const pinnedPath = isDeletedSection ? (sec.raw.oldPath) : slicePath;
    const fileLines = isSubmodule ? null : await readPinnedLines(pinnedCommit, pinnedPath);

    for (const hunk of sec.hunks) {
      const contextParts: string[] = [];
      if (sec.raw.status === "R") contextParts.push(`rename: ${sec.raw.oldPath} -> ${slicePath}`);
      if (sec.raw.status === "M" && sec.raw.oldMode !== sec.raw.newMode) {
        contextParts.push(`mode: ${sec.raw.oldMode} -> ${sec.raw.newMode}`);
      }

      const enclosingList: EnclosingInfo[] = [];
      const seenSigs = new Set<string>();

      if (fileLines !== null) {
        const targetLines = hunkChangedTargetLines(hunk, isDeletedSection);
        for (const ln of targetLines) {
          const info = findEnclosingForLine(fileLines, ln - 1);
          if (info && !seenSigs.has(info.signature)) {
            seenSigs.add(info.signature);
            enclosingList.push(info);
          }
        }
      }

      const deletedDecls = isDeletedSection ? [] : extractDeletedDeclarations(hunk);

      if (enclosingList.length > 0) {
        for (const info of enclosingList) {
          const prefix = info.className && !info.signature.includes(info.className) ? `${info.className} > ` : "";
          contextParts.push(`enclosing: ${prefix}${info.signature}`);
        }
      } else if (hunk.heading) {
        contextParts.push(`enclosing: ${hunk.heading}`);
      } else if (deletedDecls.length === 0) {
        contextParts.push(isSubmodule ? "enclosing: submodule commit" : "enclosing: top-level");
      }

      for (const del of deletedDecls) {
        contextParts.push(`deleted: ${del.signature}`);
      }

      const hunkStart = isDeletedSection ? hunk.oldStart : hunk.newStart;
      const hunkSpan = isDeletedSection ? hunk.oldCount : hunk.newCount;
      const hunkEnd = hunkSpan > 0 ? hunkStart + hunkSpan - 1 : hunkStart;

      const searched = new Set<string>();
      for (const info of [...enclosingList, ...deletedDecls]) {
        const term = searchableSymbol(info);
        if (!term || searched.has(term)) continue;
        searched.add(term);
        const atHead = !isDeletedSection && !deletedDecls.includes(info);
        lookups.push({
          index: slices.length, term,
          start: atHead ? info.headerStartLine : 0, end: atHead ? info.headerEndLine : 0,
          from: isDeletedSection ? 0 : hunkStart, to: isDeletedSection ? 0 : hunkEnd,
        });
      }

      slices.push({
        path: slicePath,
        location: formatLocation(hunk),
        atomic: hunk.atomic,
        context: contextParts.join("\n"),
      });
    }
  }

  if (lookups.length) {
    const terms = new Set(lookups.map(l => l.term));
    const result = await runGit(safeCwd,
      ["grep", "--no-textconv", "--full-name", "-z", "-n", "-I", "-F", "-w", "-f", "-", headSha, "--", ":/"],
      [0, 1], [...terms].join("\n") + "\n");
    const matches = parseGrepOutput(result.stdout, headSha);
    const byTerm = new Map<string, GrepMatch[]>();
    for (const {term, rename} of lookups) {
      const key = rename ? "path:" + term : term;
      if (byTerm.has(key)) continue;
      const literal = term.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      const ref = new RegExp("(^|\\W)" + literal + (rename ? "(?!\\w)" : "\\s*\\("));
      byTerm.set(key, matches.filter(m => m.text.includes(term) && ref.test(m.text)));
    }
    for (const lookup of lookups) {
      const slice = slices[lookup.index];
      const key = lookup.rename ? "path:" + lookup.term : lookup.term;
      const caller = immediateCaller(byTerm.get(key)!, slice, lookup);
      if (caller) {
        const hint = `callers (${lookup.term}):\n  ${caller.path}:${caller.line}: ${caller.text.trim()}`;
        slice.context += (slice.context ? "\n" : "") + hint;
      }
    }
  }
  return slices;
}

/** Extracts atomic hunk and metadata slices with pinned-Git semantic context for `base..head`. */
export function semanticSlices(cwd: string, base: string, head: string): Promise<SemanticSlice[]> {
  return runSemanticSlices(cwd, base, head);
}
