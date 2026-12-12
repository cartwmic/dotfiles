// Where design-principles.md lives and which changed paths touch it. One definition for `change` (workflow code) and `merge-gate`, so both read the same file.
// The file lives only in dotfiles; a change to it is recognised by its repo-relative path.

const PRINCIPLES_REPO = "cartwmic/dotfiles";
const PRINCIPLES_PATH = "dot_local/share/agent-harness/design-principles.md";

// True when a list of changed repo-relative paths (a `git diff --name-only`, or a PR's file list) includes the principles file.
export function changesPrinciplesFile(changedPaths: string[]): boolean {
  return changedPaths.map((p) => p.trim()).includes(PRINCIPLES_PATH);
}

// The loader in tests/t3-workflows/ts_loader.js reads `export function` and `export { ... }` only, so the constants are exported by name here.
export { PRINCIPLES_REPO, PRINCIPLES_PATH };
