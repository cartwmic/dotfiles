"""Checks for the checked Codex seat launcher (AGENT-41 run 4, Slice 1): the decision core in
dot_local/share/agent-harness/seats/codex_seat_launch.py.

Each test names one check and the reason it must refuse. The core is pure, so these run with no Codex binary, no T3 server and no
home directory. Run on kgate with the rest of tests/seat-policy:

    python3 -m unittest discover -s tests/seat-policy -v
"""
import dataclasses
import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "dot_local" / "share" / "agent-harness" / "seats" / "codex_seat_launch.py"
core = None
SHA = "a" * 64
OTHER_SHA = "b" * 64
HOME = "/home/x/.t3/codex-seats/lead"
SOURCE = HOME + "/hooks.json"
GOOD_HASH = "sha256:" + "c" * 64


def setUpModule():
    global core
    spec = importlib.util.spec_from_file_location("codex_seat_launch", MODULE)
    core = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(core)


def good(seat="lead"):
    """Facts for a launch that passes every check. Each test changes one field from here."""
    home = "/home/x/.t3/codex-seats/%s" % seat
    return core.Facts(
        seat=seat, t3_seat=seat, coordinator_seat=seat, generated=frozenset(core.SEATS),
        codex_home=home, expected_home=home, lock_seat=seat,
        binary_sha256=SHA, trust_sha256=SHA, reviewed_shas=frozenset({SHA}),
        manifest_problems=(), hooks_problems=(),
        proven=frozenset({"tool_classes"}), required=frozenset({"tool_classes"}),
    )


def change(f, **kw):
    return dataclasses.replace(f, **kw)


class IdentityTests(unittest.TestCase):
    def test_a_passing_launch_is_allowed(self):
        d = core.decide(good())
        self.assertTrue(d.allowed)
        self.assertEqual(d.check, "ok")

    def test_a_seat_outside_the_two_dedicated_seats_is_refused_without_echoing_its_name(self):
        d = core.decide(change(good("scout"), t3_seat="scout", coordinator_seat="scout"))
        self.assertFalse(d.allowed)
        self.assertEqual((d.check, d.reason), ("identity", "not a dedicated seat"))
        self.assertNotIn("scout", d.reason)

    def test_t3_seat_naming_another_seat_is_refused(self):
        d = core.decide(change(good("lead"), t3_seat="builder"))
        self.assertEqual((d.check, d.reason), ("identity", "T3_SEAT does not name the seat"))

    def test_missing_t3_seat_is_refused_not_allowed(self):
        d = core.decide(change(good("lead"), t3_seat=None))
        self.assertFalse(d.allowed)
        self.assertEqual(d.check, "identity")

    def test_coordinator_seat_naming_another_seat_is_refused(self):
        d = core.decide(change(good("builder"), coordinator_seat="lead"))
        self.assertEqual((d.check, d.reason), ("identity", "COORDINATOR_SEAT does not name the seat"))

    def test_seat_without_a_rendered_enabled_instance_is_refused(self):
        d = core.decide(change(good("builder"), generated=frozenset({"lead"})))
        self.assertEqual((d.check, d.reason), ("identity", "no rendered enabled instance for the seat"))


class HomeTests(unittest.TestCase):
    def test_codex_home_other_than_the_seat_home_is_refused(self):
        d = core.decide(change(good("lead"), codex_home="/home/x/.t3/codex-seats/builder"))
        self.assertEqual((d.check, d.reason), ("home", "CODEX_HOME is not the seat's home"))

    def test_seat_lock_naming_another_seat_is_refused(self):
        d = core.decide(change(good("lead"), lock_seat="builder"))
        self.assertEqual((d.check, d.reason), ("home", "seat.lock does not name the seat"))

    def test_unreadable_seat_lock_is_refused(self):
        d = core.decide(change(good("lead"), lock_seat=None))
        self.assertEqual((d.check, d.reason), ("home", "seat.lock does not name the seat"))


class PinTests(unittest.TestCase):
    def test_missing_pinned_binary_is_refused(self):
        d = core.decide(change(good(), binary_sha256=None))
        self.assertEqual((d.check, d.reason), ("pin", "pinned binary is missing"))

    def test_trust_state_without_a_pin_is_refused(self):
        d = core.decide(change(good(), trust_sha256=None))
        self.assertEqual((d.check, d.reason), ("pin", "trust state does not name the pinned binary"))

    def test_trust_state_naming_another_digest_is_refused(self):
        d = core.decide(change(good(), trust_sha256=OTHER_SHA))
        self.assertEqual((d.check, d.reason), ("pin", "trust state does not name the pinned binary"))

    def test_pinned_digest_not_in_the_reviewed_capability_file_is_refused(self):
        d = core.decide(change(good(), reviewed_shas=frozenset({OTHER_SHA})))
        self.assertEqual((d.check, d.reason), ("pin", "pinned digest is not in the reviewed capability file"))

    def test_a_sha256_must_be_64_lowercase_hex(self):
        self.assertTrue(core.is_sha256_hex(SHA))
        self.assertFalse(core.is_sha256_hex(SHA.upper()))
        self.assertFalse(core.is_sha256_hex("a" * 63))
        self.assertFalse(core.is_sha256_hex(None))


class ManifestTests(unittest.TestCase):
    def test_manifest_problems_name_missing_changed_and_unexpected_files(self):
        expected = {"hooks.json": SHA, "AGENTS.md": SHA, "seat.lock": SHA}
        actual = {"hooks.json": OTHER_SHA, "AGENTS.md": SHA, "extra.md": SHA}
        problems = core.manifest_problems(expected, actual)
        self.assertEqual(problems, ("digest or mode mismatch hooks.json", "missing seat.lock", "unexpected file in a managed tree"))

    def test_a_mode_change_alone_is_a_mismatch(self):
        problems = core.manifest_problems({"hooks.json": SHA + ":0444"}, {"hooks.json": SHA + ":0666"})
        self.assertEqual(problems, ("digest or mode mismatch hooks.json",))

    def test_an_unexpected_file_is_reported_without_its_name(self):
        problems = core.manifest_problems({"hooks.json": SHA}, {"hooks.json": SHA, "ev\nil.md": SHA})
        self.assertEqual(problems, ("unexpected file in a managed tree",))
        self.assertNotIn("ev", " ".join(problems))

    def test_clean_manifest_has_no_problems(self):
        expected = {"hooks.json": SHA}
        self.assertEqual(core.manifest_problems(expected, {"hooks.json": SHA}), ())

    def test_empty_manifest_is_a_problem_not_a_pass(self):
        self.assertEqual(core.manifest_problems({}, {}), ("the manifest has no entries",))

    def test_manifest_problem_refuses_the_launch_at_the_manifest_check(self):
        d = core.decide(change(good(), manifest_problems=("digest or mode mismatch rules/agent-guard.rules",)))
        self.assertEqual((d.check, d.reason), ("manifest", "digest or mode mismatch rules/agent-guard.rules"))


def reg(key, event, matcher, command):
    return core.Registration(key=key, event_name=event, matcher=matcher, command=command, source=SOURCE)


def base_expected():
    return (reg("SessionStart", "sessionStart", None, "cmd-start"), reg("PreToolUse:guard", "preToolUse", "*", "cmd-guard"))


def hook(event, command, matcher=None, **overrides):
    """One hooks/list entry in the shape the pinned app-server returns (see the probe's check_listed_hooks)."""
    entry = {
        "eventName": event, "command": command, "matcher": matcher, "handlerType": "command", "enabled": True,
        "isManaged": False, "sourcePath": SOURCE, "key": SOURCE + ":" + str(event) + ":" + str(command),
        "currentHash": GOOD_HASH, "trustStatus": "trusted",
    }
    entry.update(overrides)
    return entry


def listing(*hooks, **entry_fields):
    entry = {"cwd": HOME, "hooks": list(hooks), "errors": [], "warnings": []}
    entry.update(entry_fields)
    return [entry]


def good_listing():
    return listing(hook("sessionStart", "cmd-start"), hook("preToolUse", "cmd-guard", "*"))


class HookTests(unittest.TestCase):
    def check(self, entries, expected=None, recorded=None):
        return core.hooks_problems(expected or base_expected(), entries, HOME, recorded=recorded)

    # One to one matching: the shape of the real registrations.

    def test_exact_trusted_registrations_have_no_problems(self):
        self.assertEqual(self.check(good_listing()), ())

    def test_absent_matcher_is_accepted_only_where_the_reviewed_registration_is_unfiltered(self):
        entry = hook("sessionStart", "cmd-start")
        del entry["matcher"]
        self.assertEqual(self.check(listing(entry, hook("preToolUse", "cmd-guard", "*"))), ())

    def test_null_matcher_is_refused_where_a_star_matcher_is_reviewed(self):
        problems = self.check(listing(hook("sessionStart", "cmd-start"), hook("preToolUse", "cmd-guard", None)))
        self.assertEqual(problems[0], "missing registration PreToolUse:guard")

    def test_star_matcher_is_refused_where_no_matcher_is_reviewed(self):
        problems = self.check(listing(hook("sessionStart", "cmd-start", "*"), hook("preToolUse", "cmd-guard", "*")))
        self.assertEqual(problems[0], "missing registration SessionStart")

    def test_two_correct_registrations_for_one_event_both_pass(self):
        expected = base_expected() + (reg("PreToolUse:protect", "preToolUse", "*", "cmd-protect"),)
        ordered = listing(hook("sessionStart", "cmd-start"), hook("preToolUse", "cmd-guard", "*"), hook("preToolUse", "cmd-protect", "*"))
        reversed_ = listing(hook("sessionStart", "cmd-start"), hook("preToolUse", "cmd-protect", "*"), hook("preToolUse", "cmd-guard", "*"))
        self.assertEqual(self.check(ordered, expected), ())
        self.assertEqual(self.check(reversed_, expected), ())

    def test_a_duplicate_standing_in_for_a_second_requirement_is_refused(self):
        expected = base_expected() + (reg("PreToolUse:protect", "preToolUse", "*", "cmd-protect"),)
        problems = self.check(listing(hook("sessionStart", "cmd-start"), hook("preToolUse", "cmd-guard", "*"),
                                      hook("preToolUse", "cmd-guard", "*")), expected)
        self.assertIn("duplicate registration PreToolUse:guard", problems)
        self.assertIn("missing registration PreToolUse:protect", problems)

    def test_one_registration_serving_two_requirements_is_refused_as_reused(self):
        expected = base_expected() + (reg("PreToolUse:guard-again", "preToolUse", "*", "cmd-guard"),)
        problems = self.check(listing(hook("sessionStart", "cmd-start"), hook("preToolUse", "cmd-guard", "*")), expected)
        self.assertIn("reused registration PreToolUse:guard", problems)

    def test_a_substituted_command_is_refused_as_missing_and_unexpected(self):
        problems = self.check(listing(hook("sessionStart", "cmd-start"), hook("preToolUse", "cmd-other", "*")))
        self.assertEqual(problems[0], "missing registration PreToolUse:guard")
        self.assertIn("unexpected registration", problems)

    def test_a_malformed_hash_is_refused(self):
        bad_hashes = ("sha256:" + "A" * 64, "sha256:" + "a" * 63, "md5:" + "a" * 64, "sha256:" + "g" * 64, "sha256:" + "a" * 65)
        for bad in bad_hashes:
            entries = listing(hook("sessionStart", "cmd-start"), hook("preToolUse", "cmd-guard", "*", currentHash=bad))
            self.assertEqual(self.check(entries), ("registration hash is not a sha256 PreToolUse:guard",), bad)

    def test_a_bare_prefix_is_not_a_sha256(self):
        entries = listing(hook("sessionStart", "cmd-start", currentHash="sha256:"), hook("preToolUse", "cmd-guard", "*"))
        self.assertEqual(self.check(entries), ("registration hash is not a sha256 SessionStart",))

    # Trust and handler.

    def test_untrusted_or_managed_registration_is_refused(self):
        for status in ("untrusted", "managed"):
            entries = listing(hook("sessionStart", "cmd-start"), hook("preToolUse", "cmd-guard", "*", trustStatus=status))
            self.assertEqual(self.check(entries), ("registration is not trusted PreToolUse:guard",), status)

    def test_disabled_registration_is_a_problem(self):
        entries = listing(hook("sessionStart", "cmd-start"), hook("preToolUse", "cmd-guard", "*", enabled=False))
        self.assertEqual(self.check(entries), ("handler is not an enabled user command PreToolUse:guard",))

    def test_managed_or_non_command_handler_is_refused(self):
        managed = listing(hook("sessionStart", "cmd-start"), hook("preToolUse", "cmd-guard", "*", isManaged=True))
        other = listing(hook("sessionStart", "cmd-start"), hook("preToolUse", "cmd-guard", "*", handlerType="prompt"))
        self.assertEqual(self.check(managed), ("handler is not an enabled user command PreToolUse:guard",))
        self.assertEqual(self.check(other), ("handler is not an enabled user command PreToolUse:guard",))

    def test_a_source_path_outside_the_seats_hooks_json_leaves_the_requirement_missing(self):
        entries = listing(hook("sessionStart", "cmd-start", sourcePath="/elsewhere/hooks.json"), hook("preToolUse", "cmd-guard", "*"))
        problems = self.check(entries)
        self.assertEqual(problems[0], "missing registration SessionStart")

    def test_a_key_outside_the_seats_hooks_json_leaves_the_requirement_missing(self):
        entries = listing(hook("sessionStart", "cmd-start", key="/elsewhere/hooks.json:x"), hook("preToolUse", "cmd-guard", "*"))
        self.assertEqual(self.check(entries)[0], "missing registration SessionStart")

    # The trust record: the key and hash recorded at trust time must be the ones listed.

    def test_the_recorded_key_and_hash_must_match_exactly(self):
        entries = good_listing()
        recorded = {"SessionStart": (SOURCE + ":sessionStart:cmd-start", GOOD_HASH),
                    "PreToolUse:guard": (SOURCE + ":preToolUse:cmd-guard", GOOD_HASH)}
        self.assertEqual(self.check(entries, recorded=recorded), ())

    def test_a_hash_that_differs_from_the_trust_record_is_refused(self):
        entries = listing(hook("sessionStart", "cmd-start"), hook("preToolUse", "cmd-guard", "*", currentHash="sha256:" + "d" * 64))
        recorded = {"SessionStart": (SOURCE + ":sessionStart:cmd-start", GOOD_HASH),
                    "PreToolUse:guard": (SOURCE + ":preToolUse:cmd-guard", GOOD_HASH)}
        self.assertEqual(self.check(entries, recorded=recorded), ("registration differs from its trusted record PreToolUse:guard",))

    def test_a_requirement_with_no_trust_record_is_refused(self):
        recorded = {"SessionStart": (SOURCE + ":sessionStart:cmd-start", GOOD_HASH)}
        self.assertEqual(self.check(good_listing(), recorded=recorded), ("no trusted record for registration PreToolUse:guard",))

    # Folder, errors, extras, malformed input.

    def test_an_entry_for_another_folder_is_refused(self):
        entries = good_listing()
        entries[0]["cwd"] = "/elsewhere"
        self.assertEqual(self.check(entries), ("hooks/list entry is for another folder",))

    def test_errors_or_warnings_are_refused(self):
        entries = good_listing()
        entries[0]["errors"] = ["x"]
        self.assertEqual(self.check(entries), ("hooks/list reports errors or warnings",))

    def test_an_extra_registration_is_a_problem_and_its_name_is_not_echoed(self):
        entries = listing(hook("sessionStart", "cmd-start"), hook("preToolUse", "cmd-guard", "*"), hook("Stop", "cmd-stop"))
        self.assertEqual(self.check(entries), ("unexpected registration",))

    def test_an_untrusted_event_name_is_never_echoed(self):
        entries = listing(hook("sessionStart", "cmd-start"), hook("preToolUse", "cmd-guard", "*"), hook("evil\nname", "x"))
        problems = self.check(entries)
        self.assertEqual(problems, ("unexpected registration",))
        self.assertNotIn("evil", " ".join(problems))

    def test_a_non_string_event_name_is_refused_without_a_crash(self):
        entries = listing(hook("sessionStart", "cmd-start"), hook("preToolUse", "cmd-guard", "*"), hook(None, "x"))
        self.assertEqual(self.check(entries), ("unexpected registration",))

    def test_malformed_entry_is_a_problem(self):
        self.assertEqual(self.check(["not-a-dict"]), ("malformed hooks/list entry",))

    def test_malformed_hook_list_is_a_problem(self):
        entries = listing()
        entries[0]["hooks"] = "not-a-list"
        self.assertEqual(self.check(entries), ("malformed hooks/list entry",))

    def test_no_entries_is_a_problem(self):
        self.assertEqual(self.check([]), ("hooks/list returned no entries",))

    def test_no_expected_registrations_is_a_problem(self):
        self.assertEqual(core.hooks_problems((), good_listing(), HOME), ("no expected registrations",))

    def test_a_symlinked_source_resolves_before_comparison(self):
        link = "/link/hooks.json"
        entries = listing(hook("sessionStart", "cmd-start", sourcePath=link), hook("preToolUse", "cmd-guard", "*", sourcePath=link))
        resolve = lambda path: SOURCE if path == link else path
        self.assertEqual(core.hooks_problems(base_expected(), entries, HOME, resolve), ())

    def test_a_hooks_problem_refuses_the_launch_at_the_hooks_check(self):
        problems = self.check(listing(hook("sessionStart", "cmd-start")))
        d = core.decide(change(good(), hooks_problems=problems))
        self.assertEqual((d.check, d.reason), ("hooks", "missing registration PreToolUse:guard"))


class CapabilityTests(unittest.TestCase):
    def test_required_control_not_proven_is_refused_by_name(self):
        d = core.decide(change(good(), required=frozenset({"tool_classes", "skills"}), proven=frozenset({"tool_classes"})))
        self.assertEqual((d.check, d.reason), ("capabilities", "required control skills is not proven for this digest"))

    def test_no_required_controls_declared_is_refused(self):
        d = core.decide(change(good(), required=frozenset(), proven=frozenset()))
        self.assertEqual((d.check, d.reason), ("capabilities", "no required controls declared"))

    def test_all_required_controls_proven_is_allowed(self):
        d = core.decide(change(good(), required=frozenset({"tool_classes"}), proven=frozenset({"tool_classes", "skills"})))
        self.assertTrue(d.allowed)

    def test_reviewed_role_policy_requires_exactly_the_six_binary_checks_at_launch(self):
        # Test-edit (AGENT-41 run 4, #5801, Coordinator correction): launch requires the six binary hook checks only. The four others are
        # required before merge and switch, not at launch, so they are not in REQUIRED_CONTROLS and are not read by the launch decision.
        six = {"shell_pre_tool_use", "patch_pre_tool_use", "mcp_pre_tool_use", "prompt_refuse", "stop_block", "session_start"}
        self.assertEqual(core.REQUIRED_CONTROLS, frozenset(six))
        self.assertEqual(core.PRE_SWITCH_CONTROLS, frozenset({"tool_classes", "mcp_scope", "skills", "effort"}))
        self.assertEqual(core.REQUIRED_CONTROLS & core.PRE_SWITCH_CONTROLS, frozenset())

    def test_a_proven_set_missing_one_reviewed_control_is_refused(self):
        everything_but_stop = core.REQUIRED_CONTROLS - {"stop_block"}
        d = core.decide(change(good(), required=core.REQUIRED_CONTROLS, proven=everything_but_stop))
        self.assertEqual((d.check, d.reason), ("capabilities", "required control stop_block is not proven for this digest"))


class OrderAndFailClosedTests(unittest.TestCase):
    def test_the_first_failing_check_is_the_one_reported(self):
        d = core.decide(change(good(), t3_seat="builder", binary_sha256=None))
        self.assertEqual(d.check, "identity")

    def test_missing_facts_are_refused_never_allowed(self):
        f = core.Facts(seat="lead", t3_seat=None, coordinator_seat=None, generated=frozenset(), codex_home=None,
                       expected_home="/h", lock_seat=None, binary_sha256=None, trust_sha256=None, reviewed_shas=frozenset(),
                       manifest_problems=("the manifest has no entries",), hooks_problems=("no expected registrations",),
                       proven=frozenset(), required=frozenset())
        d = core.decide(f)
        self.assertFalse(d.allowed)

    def test_each_launch_is_decided_from_its_own_facts_with_no_cached_success(self):
        first = core.decide(good())
        second = core.decide(change(good(), binary_sha256=None))
        self.assertTrue(first.allowed)
        self.assertFalse(second.allowed)


class RefusalLineTests(unittest.TestCase):
    """The exit code, the one log record and the stderr line are checked on the installed gate (test_codex_seat_io, test_codex_seat_entry).
    This class keeps only the direct diagnostic: the refusal line names the check and is one line."""

    def test_refusal_line_is_one_line_naming_the_check(self):
        line = core.refusal_line(core.decide(change(good(), binary_sha256=None)))
        self.assertEqual(line, "codex-seat-launch: refused: pin: pinned binary is missing")
        self.assertNotIn("\n", line)


class PostLaunchLimitTests(unittest.TestCase):
    def test_every_allow_reports_the_accepted_post_launch_limit(self):
        d = core.decide(good())
        self.assertIn("#1562", d.post_launch_limit)
        self.assertIn("not checked", d.post_launch_limit)

    def test_a_refusal_carries_no_post_launch_limit(self):
        self.assertIsNone(core.decide(change(good(), binary_sha256=None)).post_launch_limit)


if __name__ == "__main__":
    unittest.main()
