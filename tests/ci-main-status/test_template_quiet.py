"""The fixture repository every ci-main-status test copies has background maintenance off, so a copy never meets git's maintenance.lock (dotfiles issue 1208)."""
import unittest

from test_ci_main_status import git, template_repo


class TemplateIsQuiet(unittest.TestCase):
    def test_the_template_repository_has_background_maintenance_off(self):
        src, _ = template_repo()
        self.assertEqual(git(src, "config", "--get", "gc.auto"), "0")
        self.assertEqual(git(src, "config", "--get", "--type=bool", "maintenance.auto"), "false")


if __name__ == "__main__":
    unittest.main()
