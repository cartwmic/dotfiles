// Shared fd-based file lock helper for obligation_kernel and workflow_clients.
// Written with `export function` / `export type` only so tests/t3-workflows/ts_loader.js loads it cleanly.
import { spawn, spawnSync } from "node:child_process";
import { closeSync, constants, existsSync, fstatSync, mkdirSync, openSync } from "node:fs";
import { dirname, resolve } from "node:path";

const FLOCK_BIN = "/usr/bin/flock";
const LOCK_TIMEOUT_MS = 5000;
const inProcessQueues = new Map<string, Promise<void>>();

export type FdLockHandle = {
  fd: number;
  lockPath: string;
  releaseOnce: () => void;
};

function lockCommand(write: boolean): { bin: string; args: string[] } {
  if (process.platform === "linux" && existsSync(FLOCK_BIN)) {
    return { bin: FLOCK_BIN, args: [write ? "-x" : "-s", "-w", "5", "3"] };
  }
  const mode = write ? "LOCK_EX" : "LOCK_SH";
  return { bin: "python3", args: ["-I", "-c", `import fcntl; fcntl.flock(3, fcntl.${mode})`] };
}

function openLockFd(lockPath: string, write: boolean): number {
  const abs = resolve(lockPath);
  mkdirSync(dirname(abs), { recursive: true, mode: 0o700 });
  const flags = (write ? constants.O_RDWR | constants.O_CREAT : constants.O_RDONLY | constants.O_CREAT) | constants.O_NOFOLLOW;
  const fd = openSync(abs, flags, 0o600);
  try {
    if (!fstatSync(fd).isFile()) {
      closeSync(fd);
      throw new Error("lock-not-regular-file");
    }
  } catch (err) {
    try {
      closeSync(fd);
    } catch {
      // ignore close error
    }
    throw err;
  }
  return fd;
}

/** Synchronous exclusive/shared OS flock for short-lived CLI calls. */
export function acquireFdLockSync(lockPath: string, write = true): FdLockHandle {
  const abs = resolve(lockPath);
  const fd = openLockFd(abs, write);
  const cmd = lockCommand(write);
  const res = spawnSync(cmd.bin, cmd.args, {
    stdio: ["ignore", "ignore", "ignore", fd],
    timeout: LOCK_TIMEOUT_MS,
  });
  if (res.status !== 0) {
    try {
      closeSync(fd);
    } catch {
      // ignore
    }
    throw new Error("fd-lock-failed");
  }
  let released = false;
  return {
    fd,
    lockPath: abs,
    releaseOnce: () => {
      if (released) return;
      released = true;
      try {
        closeSync(fd);
      } catch {
        // ignore
      }
    },
  };
}

/**
 * Asynchronous process-local FIFO mutex + OS flock for in-process callers (standing-adapter.ts and github-merge.ts).
 * Never blocks the Node event loop while waiting on another workflow or process, and `releaseOnce()` is idempotent.
 */
export function acquireFdLockAsync(lockPath: string, write = true): Promise<FdLockHandle> {
  const abs = resolve(lockPath);
  const prior = inProcessQueues.get(abs) ?? Promise.resolve();
  let releaseMutex!: () => void;
  const slot = new Promise<void>((res) => {
    releaseMutex = res;
  });
  const tail = prior.then(() => slot, () => slot);
  inProcessQueues.set(abs, tail);

  return (async () => {
    await prior;
    let released = false;
    let fd = -1;
    const releaseOnce = () => {
      if (released) return;
      released = true;
      if (fd >= 0) {
        try {
          closeSync(fd);
        } catch {
          // ignore
        }
        fd = -1;
      }
      if (inProcessQueues.get(abs) === tail) {
        inProcessQueues.delete(abs);
      }
      releaseMutex();
    };
    try {
      fd = openLockFd(abs, write);
      const cmd = lockCommand(write);
      await new Promise<void>((ok, fail) => {
        const child = spawn(cmd.bin, cmd.args, {
          stdio: ["ignore", "ignore", "ignore", fd],
        });
        let settled = false;
        const timer = setTimeout(() => {
          if (settled) return;
          settled = true;
          try {
            child.kill("SIGKILL");
          } catch {
            // ignore
          }
          fail(new Error("fd-lock-timeout"));
        }, LOCK_TIMEOUT_MS);
        child.once("error", (err) => {
          if (settled) return;
          settled = true;
          clearTimeout(timer);
          fail(err);
        });
        child.once("exit", (code) => {
          if (settled) return;
          settled = true;
          clearTimeout(timer);
          if (code === 0) ok();
          else fail(new Error(`fd-lock-exit-${code ?? "null"}`));
        });
      });
      return { fd, lockPath: abs, releaseOnce };
    } catch (err) {
      releaseOnce();
      throw err;
    }
  })();
}
