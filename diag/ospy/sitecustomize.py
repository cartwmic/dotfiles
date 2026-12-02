"""OS-independence spy (diag only): with OSPY_OUT set, log every subprocess a test starts, per test id, as JSON lines:
{"test", "kind": "run"|"popen", "argv" (temp dirs and the repo path normalised), "in" (md5 of input), "rc", "out", "err" (md5 of output, temp paths normalised)}.
Run the same suites on macOS and Linux and compare: a test whose calls are all chezmoi or python and whose records are identical on both checks
nothing that differs between them."""
import hashlib, inspect, json, os, re, subprocess, sys
OUT = os.environ.get("OSPY_OUT")
if OUT:
    _run, _popen_init = subprocess.run, subprocess.Popen.__init__
    TMP = re.compile(r"(/private)?(/var/folders/[^/]+/[^/]+/T|/tmp|" + re.escape(os.environ.get("RUNNER_TEMP", "/nonexistent")) + r")/[^/\s\"']+")
    REPO = os.getcwd()

    def norm(s):
        s = s.replace(REPO, "<repo>")
        s = TMP.sub("<tmp>", s)
        return re.sub(r"/(Users|home)/[^/\s\"']+", "<home>", s)

    def md5(x):
        if x is None:
            return None
        if isinstance(x, bytes):
            x = x.decode("utf-8", "replace")
        return hashlib.md5(norm(x).encode()).hexdigest()[:12]

    def test_id():
        for f in inspect.stack():
            s = f.frame.f_locals.get("self")
            if s is not None and hasattr(s, "id") and hasattr(s, "_testMethodName"):
                return s.id()
        return "?"

    def log(rec):
        with open("%s.%d" % (OUT, os.getpid()), "a") as f:
            f.write(json.dumps(rec, sort_keys=True) + "\n")

    def run(*a, **kw):
        r = _run(*a, **kw)
        argv = a[0] if a else kw.get("args")
        argv = [argv] if isinstance(argv, (str, bytes)) else list(argv)
        log({"test": test_id(), "kind": "run", "argv": [norm(str(x)) for x in argv], "in": md5(kw.get("input")), "rc": r.returncode,
             "out": md5(r.stdout) if kw.get("capture_output") or kw.get("stdout") == subprocess.PIPE else "-", "err": md5(r.stderr) if kw.get("capture_output") or kw.get("stderr") == subprocess.PIPE else "-"})
        return r

    def popen_init(self, *a, **kw):
        if not any(f.function == "run" and f.filename == subprocess.__file__ for f in inspect.stack()[1:4]):
            argv = a[0] if a else kw.get("args")
            argv = [argv] if isinstance(argv, (str, bytes)) else list(argv)
            log({"test": test_id(), "kind": "popen", "argv": [norm(str(x)) for x in argv]})
        return _popen_init(self, *a, **kw)

    subprocess.run = run
    subprocess.Popen.__init__ = popen_init
