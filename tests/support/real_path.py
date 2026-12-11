"""@real_path marks a test that proves an outer path: a real browser, a real cluster, or a real CLI run.

The no-skip gate counts the marks in the source at each commit (dot_local/share/test-ledger/ledger.py, count_real_path).
If a pull request has fewer marks than main, the gate asks the owner before it merges. Write the mark as
`@real_path` or `@real_path()`, with this name, and nothing else.
"""


def real_path(func=None):
    def mark(fn):
        fn._noskip_real_path = True
        return fn

    if func is None:
        return mark
    return mark(func)
