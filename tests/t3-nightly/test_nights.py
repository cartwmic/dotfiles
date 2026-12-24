"""The nights of the nightly update job: which machine gets what, when, and what stops it. The machines are stand-ins; the order, the log and the lock are the job's own.

    python3 -m unittest discover -s tests/t3-nightly
"""
import fcntl
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from nightly import NEW, NEWER, OLD, ROOT, SETTINGS, Case, Host, make_world  # noqa: E402


class TheOwnersExamples(Case):
    def test_a_release_goes_to_the_agent_host_first_and_to_the_others_one_night_later(self):
        hosts = {"agent-host": Host(), "homelab-steward": Host(), "omarchy": Host()}
        world, _, night = make_world(self, hosts)
        first = night(28)
        self.assertEqual({name: host.version for name, host in hosts.items()}, {"agent-host": NEW, "homelab-steward": OLD, "omarchy": OLD})
        self.assertIn("agent-host has not run", first["omarchy"]["why"])
        second = night(29)
        self.assertEqual({host.version for host in hosts.values()}, {NEW})
        self.assertEqual(world.told, [])
        sent = [line["machine"] for line in world.lines() if line["result"] == "sent"]
        self.assertEqual(sent, ["agent-host", "homelab-steward", "omarchy"])
        self.assertEqual({key: second["omarchy"][key] for key in ("result", "before", "after", "minutes_away", "chats_before", "chats_after", "cut", "continued", "limits_check")},
                         {"result": "done", "before": OLD, "after": NEW, "minutes_away": 6.0, "chats_before": 40, "chats_after": 40, "cut": 3, "continued": 2, "limits_check": "good"})
        self.assertNotIn("bad", second["omarchy"])

    def test_an_agent_host_that_does_not_come_back_stops_everything_and_is_told(self):
        hosts = {"agent-host": Host("silent"), "omarchy": Host()}
        world, _, night = make_world(self, hosts)
        self.assertEqual(night(28)["agent-host"]["result"], "failed")
        self.assertEqual(len(world.told), 1)
        self.assertIn("0.1.18 is not back after 30 minutes", world.told[0])
        self.assertEqual(world.programs_ran, [])
        night(29)
        self.assertEqual((hosts["agent-host"].asked, hosts["omarchy"].asked), ([(NEW, 190)], []))   # accepted is no success, and it is not sent again

    def test_a_machine_that_sleeps_is_left_out_and_asked_again_the_next_night(self):
        hosts = {"agent-host": Host(), "spotify-steward": Host(), "omarchy": Host()}
        world, _, night = make_world(self, hosts)
        night(28)
        hosts["spotify-steward"].awake = False
        lines = night(29)
        self.assertEqual((lines["spotify-steward"]["result"], lines["spotify-steward"]["why"]), ("skipped", "not reachable"))
        self.assertEqual((hosts["omarchy"].version, hosts["spotify-steward"].version, world.told), (NEW, OLD, []))
        hosts["spotify-steward"].awake = True
        night(30)
        self.assertEqual(hosts["spotify-steward"].version, NEW)

    def test_without_a_new_t3_only_the_agent_programs_are_updated(self):
        hosts = {"agent-host": Host(), "omarchy": Host()}
        world, _, night = make_world(self, hosts, stable="0.1.17")
        for host in hosts.values():
            host.programs = [{"program": "claudeAgent", "by": "t3", "before": "2.1.357", "after": "2.1.358", "result": "updated"}]
        lines = night(28)
        self.assertEqual([host.asked for host in hosts.values()], [[], []])
        self.assertEqual(world.programs_ran, ["agent-host", "omarchy"])
        self.assertEqual((lines["agent-host"]["why"], lines["agent-host"]["programs"][0]["after"]), ("no newer release than " + OLD, "2.1.358"))


class TheWorkComputer(Case):
    def test_nothing_is_ever_sent_to_it_even_when_it_is_switched_on(self):
        world, settings, night = make_world(self, {"agent-host": Host(), "omarchy": Host()}, on=["agent-host", "omarchy", "work-computer"])
        world.kubectl = lambda *a, **k: self.fail("contacted")
        lines = [night(day)["work-computer"] for day in (28, 29)]
        self.assertEqual({(line["result"], line["why"]) for line in lines}, {("skipped", "no way to reach it yet: T3's link offers no update request")})
        self.assertNotIn("work-computer", world.contacted)
        self.assertEqual(settings["machines"][-1]["name"], "work-computer")   # and it is the last one


class WhatStopsIt(Case):
    def failed(self, after, **more):
        hosts = {"agent-host": Host(after), "omarchy": Host()}
        vars(hosts["agent-host"]).update(more)
        world, _, night = make_world(self, hosts)
        line = night(28)["agent-host"]
        self.assertEqual((line["result"], len(world.told), hosts["omarchy"].asked, world.programs_ran), ("failed", 1, [], []))
        self.assertIn(line["why"], world.told[0])
        return line, world, hosts, night

    def test_a_version_that_went_back_by_itself_is_never_tried_again_on_any_machine(self):
        line, world, hosts, night = self.failed("rolls back")
        self.assertEqual((line["after"], line["bad"]), (OLD, NEW))
        self.assertIn("went back to %s by itself" % OLD, line["why"])
        hosts["agent-host"].after = "good"
        self.assertIn("is not tried again", night(29)["agent-host"]["why"])
        world.npm["latest"] = NEWER
        night(30)
        self.assertEqual(hosts["agent-host"].version, NEWER)

    def test_a_version_that_went_back_when_a_person_tried_it_counts_too(self):
        host = Host()
        host.status, host.target = "rolled-back", NEW
        _, _, night = make_world(self, {"agent-host": host})
        self.assertIn("is not tried again", night(28)["agent-host"]["why"])
        self.assertEqual(host.asked, [])

    def test_a_missing_chat_is_a_failure(self):
        self.assertIn("40 before, 38 now", self.failed("loses chats")[0]["why"])

    def test_a_refusal_is_a_failure_but_the_version_may_be_tried_again(self):
        line, _, hosts, night = self.failed("refuses")
        self.assertIn("no room", line["why"])
        hosts["agent-host"].after = "good"
        night(29)
        self.assertEqual(hosts["agent-host"].version, NEW)

    def test_limits_that_cannot_read_the_new_database_are_a_failure(self):
        line = self.failed("good", limits={"limits": "failed", "why": "OperationalError: no such column"})[0]
        self.assertIn("no such column", line["why"])
        self.assertEqual(line["limits_check"], "failed")

    def test_limits_that_are_not_installed_are_only_noted(self):
        host = Host()
        host.limits = {"limits": "not installed"}
        _, _, night = make_world(self, {"agent-host": host})
        line = night(28)["agent-host"]
        self.assertEqual((line["result"], line["limits_check"]), ("done", "not installed"))

    def test_a_lost_link_is_looked_after_and_not_sent_again(self):
        host = Host("breaks the link")
        _, _, night = make_world(self, {"agent-host": host})
        self.assertEqual((night(28)["agent-host"]["result"], len(host.asked)), ("done", 1))

    def test_after_the_job_itself_was_ended_the_next_start_looks_how_it_went(self):
        for after, result, told in (("good", "done", 0), ("rolls back", "failed", 1)):
            with self.subTest(after):
                self.setUp()
                host = Host(after)
                world, _, night = make_world(self, {"agent-host": host})
                bring_home, self.job.bring_home = self.job.bring_home, lambda *a: sys.exit("ended")
                with self.assertRaises(SystemExit):
                    night(28)
                self.job.bring_home = bring_home
                line = night(29)["agent-host"]
                self.assertEqual((line["result"], line["wanted"], line["chats_before"], len(host.asked), len(world.told)), (result, NEW, 40, 1, told))

    def test_a_fault_of_the_job_is_told_and_stops_the_night(self):
        world, _, night = make_world(self, {"agent-host": Host(), "omarchy": Host()})
        world.release = lambda name: {}["npm"]
        self.assertEqual(list(night(28)), ["agent-host"])
        self.assertIn("the job broke: KeyError", world.told[0])


class WhatWaits(Case):
    def test_unsafe_data_waits_for_the_next_slot_the_same_night(self):
        world, _, night = make_world(self, {"agent-host": Host()})
        world.danger = {"agent-host": "a volume backup runs"}
        self.assertEqual(night(28, until="07:36"), {})
        world.danger = {}
        line = night(28)["agent-host"]
        self.assertEqual((line["result"], line["after"], line["utc"][11:16]), ("done", NEW, "08:06"))

    def test_three_skipped_nights_in_a_row_are_told_once(self):
        host = Host()
        world, _, night = make_world(self, {"agent-host": host})
        world.danger = {"agent-host": "not every copy of a volume is whole: x"}
        night(27), night(28)
        self.assertEqual(world.told, [])
        night(29)
        self.assertIn("skipped agent-host for 3 nights in a row. Last reason: not every copy", world.told[0])
        night(30)
        self.assertEqual((len(world.told), host.asked), (1, []))

    def test_the_first_machine_must_still_run_the_version_and_answer(self):
        hosts = {"agent-host": Host(), "omarchy": Host()}
        _, _, night = make_world(self, hosts)
        night(28)
        hosts["agent-host"].awake = False
        self.assertIn("agent-host has not run", night(29)["omarchy"]["why"])

    def test_a_version_a_person_put_on_the_first_machine_today_waits_a_night_too(self):
        hosts = {"agent-host": Host(), "omarchy": Host()}
        hosts["agent-host"].version, hosts["agent-host"].step = NEW, 190
        _, _, night = make_world(self, hosts)
        self.assertIn("agent-host has not run", night(28)["omarchy"]["why"])
        night(29)
        self.assertEqual((hosts["agent-host"].asked, hosts["omarchy"].version), ([], NEW))

    def test_a_newer_release_on_the_first_machine_does_not_skip_the_night_for_the_others(self):
        hosts = {"agent-host": Host(), "omarchy": Host()}
        world, _, night = make_world(self, hosts)
        night(28)
        world.npm["latest"] = NEWER
        night(29)
        self.assertEqual((hosts["agent-host"].version, hosts["omarchy"].version), (NEWER, NEW))

    def test_stable_never_spreads_a_test_build(self):
        hosts = {"agent-host": Host(), "omarchy": Host()}
        hosts["omarchy"].version = "0.1.18-nightly.20261221.6587"
        _, settings, night = make_world(self, hosts, stable="0.1.17")
        night(28), night(29)
        self.assertEqual(hosts["omarchy"].asked, [])
        settings["channel"] = "every"
        night(30)
        self.assertEqual((hosts["agent-host"].version, hosts["omarchy"].version), ("0.1.19-nightly.20261229.7001", OLD))

    def test_an_older_database_is_never_installed(self):
        host = Host()
        host.step = 191
        _, _, night = make_world(self, {"agent-host": host})
        self.assertIn("older database (step 190, here 191)", night(28)["agent-host"]["why"])
        self.assertEqual(host.asked, [])

    def test_a_machine_that_is_not_ready_gets_no_t3_but_its_programs(self):
        for change in ({"own_form": False}, {"status": "pending"}):
            with self.subTest(change):
                self.setUp()
                host = Host()
                vars(host).update(change)
                world, _, night = make_world(self, {"agent-host": host})
                self.assertEqual((night(28)["agent-host"]["result"], host.asked, world.programs_ran), ("skipped", [], ["agent-host"]))

    def test_a_machine_that_is_off_is_never_contacted(self):
        world, _, night = make_world(self, {"agent-host": Host(), "omarchy": Host()}, on=["omarchy"])
        night(28)
        self.assertEqual(set(world.contacted), {"omarchy"})

    def test_the_database_file_in_too_many_pieces_is_joined_first_or_waits(self):
        for joins, version in ((None, NEW), ("mac_backup.py has no `join` yet", OLD)):
            with self.subTest(joins=joins):
                self.setUp()
                hosts = {"agent-host": Host(), "omarchy": Host()}
                world, _, night = make_world(self, hosts)
                night(28)
                world.extents, world.joins = 4_800_000, joins
                line = night(29)["omarchy"]
                self.assertEqual(hosts["omarchy"].version, version)
                if joins:
                    self.assertIn("200000 pieces, and mac_backup.py has no `join` yet", line["why"])

    def test_a_program_in_use_is_left_for_the_next_night_and_counted(self):
        host = Host()
        host.programs = [{"program": "claudeAgent", "result": "left", "why": "Active turns"}, {"program": "pi", "result": "failed", "why": "exit 1"}]
        world, _, night = make_world(self, {"agent-host": host})
        line = night(28)["agent-host"]
        self.assertEqual((line["programs_left"], line["result"], host.version), (1, "done", NEW))   # a program that fails does not stop the T3 order
        self.assertEqual([text.split("\n")[0] for text in world.told], ["pi could not be updated on agent-host: exit 1."])
        night(29)
        self.assertEqual(world.programs_ran, ["agent-host"] * 2)


class OneAtATime(Case):
    def test_while_another_job_holds_the_lock_nothing_is_sent(self):
        host = Host()
        world, _, night = make_world(self, {"agent-host": host})
        world.lockfile.parent.mkdir(parents=True)
        with open(world.lockfile, "w") as other:
            fcntl.flock(other, fcntl.LOCK_EX)
            line = night(28)["agent-host"]
        self.assertEqual((line["result"], line["why"], world.contacted), ("skipped", "another job holds t3-nightly.lock", []))
        night(29)
        self.assertEqual(host.version, NEW)

    def test_the_lock_is_held_from_the_first_look_to_the_last(self):
        world, _, night = make_world(self, {"agent-host": Host()})
        seen, call = [], world.call

        def watched(row, what, *args, **more):
            with open(world.lockfile) as other:
                try:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    seen.append((what, "free"))
                except BlockingIOError:
                    seen.append((what, "held"))
            return call(row, what, *args, **more)
        world.call = watched
        night(28)
        self.assertEqual({state for _, state in seen}, {"held"})
        self.assertEqual((seen[0][0], seen[-1][0]), ("look", "look"))


class TheComparison(Case):
    def nights(self, compared, after="good", command="compare --json"):
        world, settings, night = make_world(self, {"agent-host": Host(after), "omarchy": Host()})
        settings["compare_command"], world.compared = command, compared
        night(28)
        return world, [line for line in world.lines() if line["machine"] == "compare"]

    def test_it_runs_once_at_the_end_and_only_a_difference_is_told(self):
        for compared, result, told in (((0, "{}"), "equal", 0), ((1, '{"differs": ["pi"]}'), "different", 1), ((2, "no link"), "could not read", 1)):
            with self.subTest(result):
                self.setUp()
                world, lines = self.nights(compared)
                self.assertEqual(([(line["result"], line["said"]) for line in lines], len(world.told)), ([(result, compared[1])], told))
                self.assertEqual(world.lines()[-1], lines[0])

    def test_after_a_failed_night_there_is_still_one_message(self):
        world, lines = self.nights((1, "pi differs"), after="rolls back")
        self.assertEqual((len(lines), len(world.told)), (1, 1))
        self.assertIn("by itself", world.told[0])
        self.assertIn("pi differs", world.told[0])

    def test_without_a_command_the_step_is_left_out(self):
        world, lines = self.nights((1, ""), command="")
        self.assertEqual((lines, world.told, SETTINGS["compare_command"]), ([], [], ""))

    def test_the_command_itself_is_started_and_its_exit_code_read(self):
        tool = self.home / "compare"
        tool.write_text("#!/bin/sh\necho \"{\\\"asked\\\": \\\"$1\\\"}\"\nexit 1\n")
        tool.chmod(0o755)
        self.assertEqual(self.job.World().compare("%s --json" % tool), (1, '{"asked": "--json"}'))
        self.assertEqual(self.job.World().compare("/no/such/tool")[0], 2)


class Switches(Case):
    ROW = '  t3-nightly:\n    kind: x\n    enabled: true\n    hosts: [omarchy]\n    approved_at: "2026-12-24"\n  other:\n    enabled: true\n    hosts: [pve]\n'

    def test_only_an_enabled_and_dated_row_for_this_host_switches_it_on(self):
        on = self.job.switched_on
        self.assertTrue(on(self.ROW, "omarchy"))
        for text, host in ((self.ROW, "pve"), (self.ROW.replace("enabled: true", "enabled: false", 1), "omarchy"), (self.ROW.replace("2026-12-24", ""), "omarchy"), ("", "omarchy")):
            self.assertFalse(on(text, host), text)

    def test_a_job_that_is_off_does_nothing_at_all(self):
        config = self.home / ".config/agent-harness"
        config.mkdir(parents=True)
        (config / "schedule-approvals.yaml").write_text(self.ROW.replace("enabled: true", "enabled: false", 1))
        self.job.tick = lambda *a: self.fail("ran")
        self.job.main([])   # there is no settings file either: it is not even read
        self.assertFalse(self.job.World.log.exists())

    def test_as_delivered_everything_is_off(self):
        text = (ROOT / "dot_config/private_agent-harness/schedule-approvals.yaml").read_text()
        self.assertFalse(self.job.switched_on(text, "omarchy"))
        self.assertEqual({row["on"] for row in SETTINGS["machines"]}, {False})
        self.assertEqual((SETTINGS["channel"], [row["name"] for row in SETTINGS["machines"]][::5]), ("stable", ["agent-host", "work-computer"]))


class WhenAnUpdateIsGood(Case):
    def test_only_the_new_version_answering_with_a_committed_record_is(self):
        good = {"answers": NEW, "status": "committed", "targetVersion": NEW, "command": NEW, "chats": 41}
        for change, state in (({}, "good"), ({"status": "pending"}, "says pending"), ({"answers": None}, "answers with None"), ({"answers": OLD}, "answers with " + OLD),
                              ({"targetVersion": OLD}, "says committed"), ({"command": OLD}, "command is not the new one"), ({"chats": None}, "cannot be counted"), ({"chats": 39}, "missing"),
                              ({"status": "rolled-back", "answers": OLD}, "back"), ({"status": "failed", "answers": OLD}, "back"), ({"status": "rolled-back", "answers": None}, "answers with None"),
                              ({"status": "rolled-back", "answers": OLD, "targetVersion": OLD}, "answers with " + OLD)):
            with self.subTest(change):
                said = self.job.state_of({**good, **change}, NEW, 40)
                self.assertTrue(said == state or " " in state and state in said, said)
        self.assertIn("answers with None", self.job.state_of({}, NEW, 40))   # the machine itself did not answer


NOW = "2026-12-29T07:06:00Z"


def cluster(**changes):
    volume = {"metadata": {"name": "v1"}, "status": {"robustness": "healthy", "lastBackupAt": "2026-12-29T07:00:00Z", "kubernetesStatus": {"pvcName": "chats"}}}
    replica = {"spec": {"volumeName": "v1", "nodeID": "other", "healthyAt": NOW}, "status": {"currentState": "running"}}
    node = {"spec": {}, "status": {"conditions": [{"type": "Ready", "status": "True"}]}}
    return {**{"volumes": [volume], "replicas": [replica], "nodes": [node], "jobs": [], "pods": []}, **changes}


class SafeData(Case):
    def test_each_condition_alone_makes_the_machine_wait(self):
        now = self.job.dt.datetime.fromisoformat(NOW.replace("Z", "+00:00"))
        self.assertIsNone(self.job.unsafe(cluster(), "omarchy", now))
        good = cluster()
        volume, replica = good["volumes"][0], good["replicas"][0]
        dind = {"spec": {"containers": [{"name": "dind"}]}, "status": {"phase": "Running"}}
        for changes, why in (
                ({"volumes": []}, "no volumes"),
                ({"volumes": [{**volume, "status": {**volume["status"], "robustness": "degraded"}}]}, "not every copy of a volume is whole: chats"),
                ({"volumes": [{**volume, "status": {**volume["status"], "lastBackupAt": "2026-12-28T07:00:00Z"}}]}, "no backup in the last 24 hours: chats"),
                ({"replicas": [{**replica, "spec": {**replica["spec"], "nodeID": "omarchy"}}]}, "no whole copy on a second machine: chats"),
                ({"replicas": [{**replica, "spec": {**replica["spec"], "failedAt": NOW}}]}, "no whole copy on a second machine"),
                ({"nodes": [{"spec": {"unschedulable": True}, "status": {"conditions": []}}]}, "not ready"),
                ({"jobs": [{"status": {"active": 1}}]}, "a volume backup runs"), ({"pods": [dind]}, "a container build runs")):
            with self.subTest(why):
                self.assertIn(why, self.job.unsafe(cluster(**changes), "omarchy", now))

    def test_a_backup_counts_only_with_a_good_copy_of_t3s_database(self):
        def log(*rows):
            return "\n".join(json.dumps(dict(zip(("ts", "run", "event", "name", "code"), row))) for row in rows)
        good = log(("1", "a", "step", "sqlite-t3", 0), ("2", "a", "success"), ("3", "b", "step", "sqlite-t3", 1), ("4", "b", "success"), ("5", "c", "success"), ("6", "d", "step", "sqlite-t3", 0), ("7", "d", "failed"))
        self.assertEqual(self.job.copied_at(good), "2")
        self.assertIsNone(self.job.copied_at(log(("1", "a", "success"))))

    def test_versions_are_ordered_as_npm_orders_them(self):
        versions = ["0.1.17", "0.1.18-nightly.20261221.6587", "0.1.18-nightly.20261223.6701", "0.1.18", "0.1.19-nightly.20261229.7001", "0.1.19", "0.2.0", "0.10.0"]
        self.assertEqual(sorted(reversed(versions), key=self.job.order), versions)


if __name__ == "__main__":
    unittest.main()
