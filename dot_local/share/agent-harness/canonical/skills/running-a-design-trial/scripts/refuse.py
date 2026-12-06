"""An argument parser that puts what it refused in the run's log line (design principle 14). Not a CLI of its own. Stdlib only."""
import argparse
import sys

sys.dont_write_bytecode = not sys.pycache_prefix


class ReasonParser(argparse.ArgumentParser):
    def __init__(self, stats, **kwargs):
        super().__init__(**kwargs)
        self._stats = stats

    def error(self, message):
        self._stats["reason"] = message
        super().error(message)
