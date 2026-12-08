#!/bin/sh
# mutate.sh: run the suite against copies of the command with one protection cut out at a time. Every mutant must turn the suite red.
# Exit 0 when the unmutated suite passes and every mutant was applied and killed; exit 1 otherwise. A mutant is judged by the PriorArtClone tests alone: the
# RedControls tests cut the same protections out of their own copy, so they would fail on any mutated file whether or not the real tests notice. It edits the command in place and puts it back when it ends
# or is interrupted, so run it on a throwaway copy of the tree: through kgate, from the repo root:
#   run-and-wake -- kgate -- sh tests/prior-art-clone/mutate.sh
set -u
F=dot_local/bin/executable_prior-art-clone
orig=$(mktemp /tmp/pac-orig.XXXXXX)
out=$(mktemp /tmp/pac-out.XXXXXX)
cp "$F" "$orig"
trap 'cp "$orig" "$F"; rm -f "$orig" "$out"' EXIT
trap 'exit 130' INT TERM
survived=0
broken=0
suite() { python3 -m unittest discover -s tests/prior-art-clone "$@" >"$out" 2>&1; }
summary() { grep -E '^(Ran|OK|FAILED|FAIL:|ERROR:)' "$out"; }

echo "=== UNMUTATED (the whole suite, RedControls included)"
if suite; then summary; else summary; echo "NOT GREEN: the suite fails before any mutation"; broken=$((broken + 1)); fi

run() {
  echo "=== MUTANT: $1"
  cp "$orig" "$F"
  if ! python3 - "$F" "$2" "$3" <<'PY'
import sys
path, old, new = sys.argv[1:]
text = open(path).read()
assert text.count(old) == 1, "text to cut not found exactly once: " + old
open(path, "w").write(text.replace(old, new))
PY
  then
    echo "NOT APPLIED"
    broken=$((broken + 1))
    return
  fi
  if suite -k PriorArtClone; then
    echo "SURVIVED: the suite stayed green"
    survived=$((survived + 1))
  fi
  summary
}

run "no delete" "cleaned, safe = remove_folder(folder, base, made)" "cleaned, safe = False, True"
run "no cap" "if watch.bytes() > cap_bytes:" "if False:"
run "no signal handler" "signal.signal(sig, on_signal)" "pass"
run "no read at process end" "return code, watch.bytes() > cap_bytes" "return code, False"
run "no signal mask" "signal.pthread_sigmask(signal.SIG_BLOCK, held)" "pass"
run "no group kill" "os.killpg(proc.pid, signal.SIGKILL)" "proc.kill()"
run "no group kill before the final read" "                kill_group(proc)  # anything CMD left running in the background stops before the size is read, so it cannot write during the read or after
                proc = None
" ""
run "no signal mask in the group kill" "
    before = signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)" "
    before = signal.pthread_sigmask(signal.SIG_BLOCK, set())"
run "no signal hold across the start of the command" "        before = signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)" "        before = signal.pthread_sigmask(signal.SIG_BLOCK, set())"
run "no plain read when nice or ionice fails" "if kib is None and self.prefix:" "if False:"
run "no overflow check" "except (ValueError, OverflowError):" "except ValueError:"
run "no refusal of a command that is not executable" "except OSError as exc:  # CMD missing or not executable" "except FileNotFoundError as exc:  # CMD missing or not executable"
run "no inode check" "and (now.st_dev, now.st_ino) == made" ""
run "no resolved temp dir" "base = os.path.realpath(tempfile.gettempdir())" "base = tempfile.gettempdir()"
run "no nice" "if shutil.which(tool[0]) for word in tool" "if False for word in tool"
run "no backoff" "self.interval = max(self.floor, 4 * took)" "self.interval = self.floor"
run "no home check" 'if home != Path("/") and Path(base).is_relative_to(home):' "if False:"
run "no du error handling" "except OSError:  # no du to run" "except ZeroDivisionError:  # no du to run"
run "no guard on a stderr nobody reads" "    except OSError:
        sys.stderr = open(os.devnull" "    except ZeroDivisionError:
        sys.stderr = open(os.devnull"
run "no closing flag" "        if not closing:
            closing.append(True)  # the one signal that raises; a second one, wherever it lands (even as the group is being stopped), does nothing
            raise Interrupted(128 + signum)" "        if True:
            raise Interrupted(128 + signum)"
run "the first signal does not set the closing flag" "            closing.append(True)  # the one signal that raises; a second one, wherever it lands (even as the group is being stopped), does nothing
" ""
run "no guard around the log notes" '        except Interrupted as exc:
            code, outcome = exc.code, "interrupted"
    finally:' '        except ZeroDivisionError:
            pass
    finally:'
run "a size read at the cleanup" "record.update(bytes=watch.last_bytes," "record.update(bytes=watch.bytes(),"
run "no handler for Ctrl-C" "    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, on_signal)" "    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, on_signal)"
run "a folder the command deleted is called a refusal" "    if not os.path.lexists(folder):  # CMD removed it itself" "    if False:  # CMD removed it itself"
run "du output read as text" "stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout" "capture_output=True, text=True).stdout"
run "no per-folder catch when unlocking" "        except OSError:  # this one stays locked; its siblings must still be unlocked
            pass" "        except OSError:  # this one stays locked; its siblings must still be unlocked
            return"
run "a failed reset hides the children of a directory" "        except OSError:  # it may still be traversable, so go on to its children
            pass" "        except OSError:  # it may still be traversable, so go on to its children
            continue"
run "a missing git logged as a failed command" 'code, outcome = start_failure(exc, git), "clone-failed"' 'code, outcome = start_failure(exc, git), "cmd-failed"'
run "a folder the command deleted is called a du problem" "        if kib is None and not os.path.lexists(self.folder):" "        if False:"
run "no signal code mapping" "code = 128 - code if code < 0 else code" "code = code"
run "no stop of the group on the capped path" "                kill_group(proc)  # stopped here, not in the finally: a signal landing as the stop begins then raises inside the try, and the finally still stops the group
                proc = None
                return None, True" "                return None, True"
run "the wait for the command holds Popen's lock" "        done, status = os.waitpid(proc.pid, os.WNOHANG)
        if done:
            proc.returncode = os.waitstatus_to_exitcode(status)
            return proc.returncode
" "        try:
            return proc.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            return None
"
echo "=== mutants that stayed green: $survived; not applied or suite not green: $broken"
[ "$survived" -eq 0 ] && [ "$broken" -eq 0 ]
