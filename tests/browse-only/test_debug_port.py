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

    def test_the_loopback_spellings_are_refused(self):
        for url in ("http://127.1:9333/json/version", "http://2130706433:9333/json/version",
                    "http://0x7f000001:9333/json/version", "http://LOCALHOST:9333/json/version",
                    "http://[0:0:0:0:0:0:0:1]:9333/json/version"):
            self.assert_refused(self.run_command("curl -s %s" % url), url)

    def test_the_network_tools_and_bare_json_are_refused(self):
        self.assert_refused(self.run_command("socat - TCP:127.0.0.1:9333"), "socat")
        self.assert_refused(self.run_command("npx wscat -c ws://127.0.0.1:9333/devtools/browser/abc"),
                            "npx wscat")
        self.assert_refused(self.run_command("curl -s http://127.0.0.1:9444/json"), "bare /json")
        self.assert_refused(self.run_command("lsof -nP -iTCP:9333 && curl 127.0.0.1:9333/json/version"),
                            "lsof then curl")

    def test_ordinary_loopback_work_is_allowed(self):
        self.assert_allowed(self.run_command("curl -s http://127.0.0.1:8080/health"), "health")
        self.assert_allowed(self.run_command("git commit -m 'fix 127.0.0.1:9333 handling'"), "commit msg")


if __name__ == "__main__":
    unittest.main()
