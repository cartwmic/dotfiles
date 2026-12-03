"""c3: a call to a Chrome DevTools debugging port is refused: curl, wget, websocat, or a python
or node script aimed at 127.0.0.1:9333 or localhost:9333; any loopback /json/version|list|new|
activate URL on any port; --remote-debugging-port and --remote-debugging-pipe. agent-chrome
focus is allowed, and ordinary loopback work (a health endpoint, a commit message naming the
port) is not refused."""
import unittest

from _runner import HookCase, cases, write_script


class DebugPortCases(HookCase):

    def test_debug_port_rule_cases_through_the_real_hook(self):
        for case in cases(rule="debug-port"):
            with self.subTest(case=case["name"]):
                self.check_case(case)

    def test_agent_chrome_focus_is_allowed(self):
        self.assert_allowed(self.run_command("agent-chrome focus abc123"), "agent-chrome focus")

    def test_a_python_script_aimed_at_the_devtools_port_is_refused(self):
        path = write_script(self.home, "probe.py",
                            "import urllib.request\n"
                            "urllib.request.urlopen('http://127.0.0.1:9333/json/version')\n")
        self.assert_refused(self.run_command("python3 %s" % path), "script 9333")

    def test_a_node_script_aimed_at_the_devtools_port_is_refused(self):
        path = write_script(self.home, "probe.js",
                            "fetch('http://localhost:9333/json/list');\n")
        self.assert_refused(self.run_command("node %s" % path), "node script 9333")

    def test_a_python_script_talking_to_a_normal_service_is_allowed(self):
        path = write_script(self.home, "ok.py",
                            "import urllib.request\n"
                            "urllib.request.urlopen('https://api.github.com')\n")
        self.assert_allowed(self.run_command("python3 %s" % path), "script github")


if __name__ == "__main__":
    unittest.main()
