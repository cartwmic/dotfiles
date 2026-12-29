"""Record unittest outcomes before the pool can discard a worker's output."""
import json
import os
import re
import subprocess
import sys
import traceback
import unittest


def command(pid, job, code=None):
    if job and (path := os.environ.get("CI_NIGHTLY_EVENTS")):
        with open(path, "a", encoding="utf8") as stream:
            stream.write(json.dumps([pid, job, {"start": True} if code is None else {"exit": code}]) + "\n")


def recording(base):
    path = os.environ.pop("CI_NIGHTLY_EVENTS", None)
    if not path:
        return base

    root = os.environ.get("CI_NIGHTLY_ROOT", os.getcwd())

    def case_name(test):
        module = type(test).__module__
        name = test if isinstance(test, str) else test.id()
        fixture = re.fullmatch(r"(?:setUp|tearDown)(Class|Module) [(](.+)[)]", name)
        if fixture:
            module = fixture[2].rpartition(".")[0] if fixture[1] == "Class" else fixture[2]
        source = getattr(sys.modules.get(module), "__file__", None)
        if not source:
            return name
        suite = os.path.relpath(os.path.dirname(os.path.realpath(source)), root)
        return name if suite == "." or suite.startswith("../") else f"{suite} / {name}"

    class Suite(unittest.TestSuite):
        entering = setup = None

        def _handleModuleFixture(self, test, result):
            module = type(test).__module__
            if self._get_previous_module(result) == module:
                return
            self.entering = module
            try:
                super()._handleModuleFixture(test, result)
            finally:
                self.entering = None
                if self.setup:
                    result.record(self.setup, None)
                    self.setup = None

        def _handleModuleTearDown(self, result):
            previous = self._get_previous_module(result)
            cleanup = previous and not result._moduleSetUpFailed
            name = f"tearDownModule ({previous})"
            if cleanup:
                result.record(name, "running module cleanup")
            try:
                super()._handleModuleTearDown(result)
            finally:
                if cleanup:
                    result.record(name, None)
            if self.entering and getattr(sys.modules.get(self.entering), "setUpModule", None) is not None:
                self.setup = f"setUpModule ({self.entering})"
                result.record(self.setup, "running setUpModule")

        def _handleClassSetUp(self, test, result):
            cls = type(test)
            if result._previousTestClass is cls:
                return
            name = f"setUpClass ({unittest.util.strclass(cls)})"
            result.record(name, "running setUpClass")
            try:
                return super()._handleClassSetUp(test, result)
            finally:
                result.record(name, None)

    unittest.TestLoader.suiteClass = Suite

    class Result(base):
        def startTestRun(self):
            unittest.TestLoader.suiteClass = unittest.TestSuite
            super().startTestRun()

        def record(self, test, step):
            with open(path, "a", encoding="utf8") as stream:
                stream.write(json.dumps([os.getpid(), case_name(test), step]) + "\n")

        def startTest(self, test):
            self.record(test, "running " + test.id().split(".")[-1])
            super().startTest(test)

        def stopTest(self, test):
            self.record(test, None)
            super().stopTest(test)

        def failed(self, test, err):
            if isinstance(err[1], subprocess.TimeoutExpired):
                cmd = err[1].cmd
                if isinstance(cmd, str) and re.fullmatch(r"land: [\w .:/-]{1,150}", cmd):
                    self.record(test, cmd)
                    return
                if isinstance(cmd, (tuple, list)) and cmd and isinstance(cmd[0], str):
                    self.record(test, "waiting for " + os.path.basename(cmd[0]))
                    return
            frames = traceback.extract_tb(err[2])
            frame = next((f for f in reversed(frames) if "/unittest/" not in f.filename), None)
            self.record(test, f"{frame.name} ({os.path.basename(frame.filename)}:{frame.lineno})" if frame else err[0].__name__)

        def addError(self, test, err):
            self.failed(test, err)
            super().addError(test, err)

        def addFailure(self, test, err):
            self.failed(test, err)
            super().addFailure(test, err)

        def addSubTest(self, test, subtest, err):
            if err:
                self.failed(test, err)
            super().addSubTest(test, subtest, err)

        def addUnexpectedSuccess(self, test):
            self.record(test, "unexpected success")
            super().addUnexpectedSuccess(test)

    return Result


if __name__ == "__main__":
    sys.path[0] = os.getcwd()
    unittest.TextTestRunner.resultclass = recording(unittest.TextTestResult)
    unittest.main(module=None)
