import { realpathSync } from 'node:fs';
import { pathToFileURL } from 'node:url';

/** Whether the module whose import.meta.url is `moduleUrl` is the script this process was started with (`node .../file.ts`). Node gives import.meta.url the real path of the file,
 *  and process.argv[1] the path as it was typed, which goes through any symlinked directory; so the argv path is resolved before the two are compared. False when argv[1] is missing or does not resolve. */
export function isMainModule(moduleUrl: string): boolean {
  try {
    return moduleUrl === pathToFileURL(realpathSync(process.argv[1] ?? '')).href;
  } catch {
    return false;
  }
}
