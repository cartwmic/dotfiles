"""Pure tests for the shard helpers in scripts/ci-par.py.

Each case calls a real function with plain values and checks what it returns. The module is loaded from its file the same way
tests/ci-par/test_ci_par.py loads it. Nothing here replaces a function, and nothing reads or writes a file, a process or the network.
"""
import importlib.util
import unittest
from pathlib import Path

RUNNER = Path(__file__).resolve().parents[2] / "scripts" / "ci-par.py"


def load():
    spec = importlib.util.spec_from_file_location("ci_par", RUNNER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CP = load()

RAN_2_OK = "Ran 2 tests in 0.1s\n\nOK\n"
IDS = ["a", "b"]
PAIRS = "its events are not [id, outcome] pairs"
ONCE = "its events are not each of its 2 ids, once"
RAN = "its Ran line does not show 2 tests with none skipped"


def rec(**changes):
    """A passing record for IDS, with the given fields replaced."""
    r = {"rc": 0, "events": [["a", "ok"], ["b", "ok"]], "out": RAN_2_OK}
    r.update(changes)
    return r


class ChangeRecordProblemTest(unittest.TestCase):
    def test_each_bad_record_gives_its_problem_and_a_passing_record_gives_none(self):
        cases = [
            ("passing record", rec(), IDS, None),
            ("empty job", {"rc": 0, "events": [], "out": ""}, [], None),
            ("exit 1", rec(rc=1), IDS, "exit 1"),
            ("exit is the string 0", rec(rc="0"), IDS, "exit '0'"),
            ("exit is False, which is not the int 0", rec(rc=False), IDS, "exit False"),
            ("exit missing", {"events": [["a", "ok"], ["b", "ok"]], "out": RAN_2_OK}, IDS, "exit None"),
            ("events not a list", rec(events="ab"), IDS, PAIRS),
            ("event with three items", rec(events=[["a", "ok", "x"], ["b", "ok"]]), IDS, PAIRS),
            ("event item not a string", rec(events=[["a", 1], ["b", "ok"]]), IDS, PAIRS),
            ("id not in the list", rec(events=[["a", "ok"], ["c", "ok"]]), IDS, ONCE),
            ("id missing", rec(events=[["a", "ok"]]), IDS, ONCE),
            ("id repeated", rec(events=[["a", "ok"], ["a", "ok"]]), IDS, ONCE),
            ("id repeated, every id present", rec(events=[["a", "ok"], ["a", "ok"], ["b", "ok"]]), IDS, ONCE),
            ("outcome FAIL", rec(events=[["a", "ok"], ["b", "FAIL"]]), IDS, "an outcome is not ok"),
            ("Ran count is 3", rec(out="Ran 3 tests in 0.1s\n\nOK\n"), IDS, RAN),
            ("one test skipped", rec(out="Ran 2 tests in 0.1s\n\nOK (skipped=1)\n"), IDS, RAN),
            ("out is not a string", rec(out=None), IDS, RAN),
        ]
        for name, r, ids, want in cases:
            with self.subTest(name):
                self.assertEqual(CP._change_record_problem(r, ids), want)


class CountsTest(unittest.TestCase):
    def test_counts_come_from_the_last_ran_line_and_its_own_skipped_count(self):
        cases = [
            ("no Ran line", "", (0, 0)),
            ("only a result line", "OK\n", (0, 0)),
            ("a single test", "Ran 1 test in 0.1s\n\nOK\n", (1, 0)),
            ("passing run with skips", "Ran 5 tests in 0.2s\n\nOK (skipped=2)\n", (5, 2)),
            ("failing run with skips", "Ran 4 tests in 0.2s\n\nFAILED (failures=1, skipped=2)\n", (4, 2)),
            ("echoed child run before the real one", "Ran 9 tests in 1.0s\n\nOK\nnoise\nRan 3 tests in 0.1s\n\nOK\n", (3, 0)),
            ("echoed child skip does not count", "Ran 9 tests in 1.0s\n\nOK (skipped=4)\nRan 3 tests in 0.1s\n\nOK\n", (3, 0)),
        ]
        for name, output, want in cases:
            with self.subTest(name):
                self.assertEqual(CP.counts(output), want)


DIR = CP.SHARD_DIR
SECONDS = CP.MEASURED_SECONDS[DIR]
CLASS_SECONDS = CP.MEASURED_CLASS_SECONDS
MEAN = sum(SECONDS.values()) / len(SECONDS)
CLASS_MEAN = sum(CLASS_SECONDS.values()) / len(CLASS_SECONDS)
GATE = "test_t3_workflows_gate_and_watchdog.py"
GATE_CLASS = "test_t3_workflows_gate_and_watchdog.T3WorkflowsTests"
T3 = "test_t3_workflows.py"
T3_CLASS = "test_t3_workflows.T3WorkflowsTests"
VOUCH = "test_vouch_workflow.py"
JOURNEY = "test_obligation_gate_journey.py"
CRASH = {CP.SHARD_CRASH_JOB: (CP.CRASH_SECONDS, [CP.CRASH_ID])}


class ShardJobsTest(unittest.TestCase):
    def assert_jobs(self, files, want):
        got = CP.shard_jobs(files)
        self.assertEqual(sorted(got), sorted(want))
        for name, (weight, ids) in want.items():
            self.assertAlmostEqual(got[name][0], weight, places=9, msg=name)
            self.assertEqual(got[name][1], ids, name)
        expected_ids = [CP.CRASH_ID] + [t for ids in files.values() for t in ids if t != CP.CRASH_ID]
        self.assertEqual(sorted(t for _, ids in got.values() for t in ids), sorted(expected_ids), "each id is in exactly one job")

    def test_empty_input_is_only_the_crash_job(self):
        self.assert_jobs({}, CRASH)

    def test_a_listed_plain_file_is_one_job_at_its_table_weight(self):
        ids = ["test_bars.A.test_one", "test_bars.A.test_two"]
        self.assert_jobs({"test_bars.py": ids}, {**CRASH, f"{DIR}:test_bars.py": (SECONDS["test_bars.py"], ids)})

    def test_an_unlisted_plain_file_weighs_the_mean_of_the_table(self):
        ids = ["test_new_thing.A.test_one"]
        self.assert_jobs({"test_new_thing.py": ids}, {**CRASH, f"{DIR}:test_new_thing.py": (MEAN, ids)})

    def test_the_gate_file_deals_its_five_methods_round_robin_into_four_groups(self):
        self.assertEqual(CP.SHARD_GROUPS, 4)
        ms = [f"{GATE_CLASS}.test_method_{i}" for i in range(5)]
        per = (SECONDS[GATE] - CP.CRASH_SECONDS) / 5
        want = {
            **CRASH,
            f"{DIR}:{GATE}#T3WorkflowsTests/1": (2 * per, [ms[0], ms[4]]),
            f"{DIR}:{GATE}#T3WorkflowsTests/2": (per, [ms[1]]),
            f"{DIR}:{GATE}#T3WorkflowsTests/3": (per, [ms[2]]),
            f"{DIR}:{GATE}#T3WorkflowsTests/4": (per, [ms[3]]),
        }
        self.assert_jobs({GATE: [CP.CRASH_ID, *ms]}, want)

    def test_a_gate_file_with_fewer_methods_than_groups_gets_no_empty_jobs(self):
        ms = [f"{GATE_CLASS}.test_method_{i}" for i in range(2)]
        per = (SECONDS[GATE] - CP.CRASH_SECONDS) / 2
        want = {
            **CRASH,
            f"{DIR}:{GATE}#T3WorkflowsTests/1": (per, [ms[0]]),
            f"{DIR}:{GATE}#T3WorkflowsTests/2": (per, [ms[1]]),
        }
        self.assert_jobs({GATE: [CP.CRASH_ID, *ms]}, want)

    def test_the_class_split_file_deals_its_T3WorkflowsTests_round_robin_and_keeps_another_class_whole(self):
        ms = [f"{T3_CLASS}.test_method_{i}" for i in range(5)]
        adopt = "test_t3_workflows.ChangeAdoptTests"
        adopt_ids = [f"{adopt}.test_a", f"{adopt}.test_b"]
        w = CLASS_SECONDS[T3_CLASS] / 5
        want = {
            **CRASH,
            f"{DIR}:{T3}#T3WorkflowsTests/1": (2 * w, [ms[0], ms[4]]),
            f"{DIR}:{T3}#T3WorkflowsTests/2": (w, [ms[1]]),
            f"{DIR}:{T3}#T3WorkflowsTests/3": (w, [ms[2]]),
            f"{DIR}:{T3}#T3WorkflowsTests/4": (w, [ms[3]]),
            f"{DIR}:{T3}#ChangeAdoptTests": (CLASS_SECONDS[adopt], adopt_ids),
        }
        self.assert_jobs({T3: [*ms, *adopt_ids]}, want)

    def test_a_class_the_table_does_not_list_weighs_the_class_mean(self):
        fast = "test_vouch_workflow.VouchFast"
        new = "test_vouch_workflow.VouchNew"
        fast_ids = [f"{fast}.test_a", f"{fast}.test_b"]
        new_ids = [f"{new}.test_c"]
        want = {
            **CRASH,
            f"{DIR}:{VOUCH}#VouchFast": (CLASS_SECONDS[fast], fast_ids),
            f"{DIR}:{VOUCH}#VouchNew": (CLASS_MEAN, new_ids),
        }
        self.assert_jobs({VOUCH: [*fast_ids, *new_ids]}, want)

    def test_the_journey_file_alternates_discovery_order_across_classes_with_mean_weight(self):
        j_ids = [
            "test_obligation_gate_journey.ClassA.test_1",
            "test_obligation_gate_journey.ClassA.test_2",
            "test_obligation_gate_journey.ClassB.test_3",
            "test_obligation_gate_journey.ClassC.test_4",
            "test_obligation_gate_journey.ClassC.test_5",
        ]
        bars_ids = ["test_bars.A.test_one", "test_bars.A.test_two"]
        want = {
            **CRASH,
            f"{DIR}:{JOURNEY}#1": (MEAN, [j_ids[0], j_ids[2], j_ids[4]]),
            f"{DIR}:{JOURNEY}#2": (MEAN, [j_ids[1], j_ids[3]]),
            f"{DIR}:test_bars.py": (SECONDS["test_bars.py"], bars_ids),
        }
        self.assert_jobs({JOURNEY: j_ids, "test_bars.py": bars_ids}, want)

    def test_the_journey_file_with_small_inputs_emits_no_empty_jobs(self):
        one = ["test_obligation_gate_journey.ClassA.test_only"]
        self.assert_jobs({JOURNEY: one}, {**CRASH, f"{DIR}:{JOURNEY}#1": (MEAN, one)})
        self.assert_jobs({JOURNEY: []}, CRASH)

    def test_merge_gate_public_patch_uses_sharded_weight_without_mutating_shared_table_or_mean(self):
        patch_file = "test_merge_gate_public_patch.py"
        patch_ids = [
            "test_merge_gate_public_patch.A.test_one",
            "test_merge_gate_public_patch.A.test_two",
        ]
        unlisted_ids = ["test_new_thing.A.test_one"]
        bars_ids = ["test_bars.A.test_one", "test_bars.A.test_two"]
        journey_ids = [
            "test_obligation_gate_journey.ClassA.test_1",
            "test_obligation_gate_journey.ClassA.test_2",
            "test_obligation_gate_journey.ClassB.test_3",
        ]
        want = {
            **CRASH,
            f"{DIR}:{patch_file}": (2.790, patch_ids),
            f"{DIR}:test_new_thing.py": (MEAN, unlisted_ids),
            f"{DIR}:test_bars.py": (SECONDS["test_bars.py"], bars_ids),
            f"{DIR}:{JOURNEY}#1": (MEAN, [journey_ids[0], journey_ids[2]]),
            f"{DIR}:{JOURNEY}#2": (MEAN, [journey_ids[1]]),
        }
        self.assert_jobs(
            {
                patch_file: patch_ids,
                "test_new_thing.py": unlisted_ids,
                "test_bars.py": bars_ids,
                JOURNEY: journey_ids,
            },
            want,
        )
        self.assertEqual(CP.MEASURED_SECONDS[DIR][patch_file], 54.926)
        self.assertAlmostEqual(
            sum(CP.MEASURED_SECONDS[DIR].values()) / len(CP.MEASURED_SECONDS[DIR]),
            MEAN,
            places=9,
        )

    def test_sharded_override_keeps_every_id_assigned_once_with_crash_first_on_shard_2(self):
        patch_file = "test_merge_gate_public_patch.py"
        patch_ids = [
            "test_merge_gate_public_patch.A.test_one",
            "test_merge_gate_public_patch.A.test_two",
        ]
        gate_ids = [CP.CRASH_ID, *[f"{GATE_CLASS}.test_m_{i}" for i in range(5)]]
        journey_ids = [f"test_obligation_gate_journey.ClassA.test_{i}" for i in range(4)]
        t3_ids = [f"{T3_CLASS}.test_t_{i}" for i in range(5)]
        vouch_ids = [
            "test_vouch_workflow.VouchFast.test_v_0",
            "test_vouch_workflow.VouchNew.test_v_1",
        ]
        unlisted_ids = ["test_new_thing.A.test_one"]
        files = {
            GATE: gate_ids,
            patch_file: patch_ids,
            JOURNEY: journey_ids,
            T3: t3_ids,
            VOUCH: vouch_ids,
            "test_new_thing.py": unlisted_ids,
        }
        jobs = CP.shard_jobs(files)
        self.assertAlmostEqual(jobs[f"{DIR}:{patch_file}"][0], 2.790, places=9)
        self.assertIn(f"{DIR}:{JOURNEY}#1", jobs)
        self.assertIn(f"{DIR}:{JOURNEY}#2", jobs)
        where, order = CP.shard_assign(jobs)
        self.assertEqual(where[CP.SHARD_CRASH_JOB], 2)
        self.assertEqual(order[2][0], CP.SHARD_CRASH_JOB)
        self.assertEqual(sorted(order[1] + order[2]), sorted(jobs), "every job is in exactly one shard")
        s1_ids = [tid for name in order[1] for tid in jobs[name][1]]
        s2_ids = [tid for name in order[2] for tid in jobs[name][1]]
        all_assigned = s1_ids + s2_ids
        expected_all = [tid for ids in files.values() for tid in ids]
        self.assertEqual(len(all_assigned), len(set(all_assigned)))
        self.assertEqual(sorted(all_assigned), sorted(expected_all))


CRASH_JOB = CP.SHARD_CRASH_JOB


class ShardAssignTest(unittest.TestCase):
    def test_each_case_is_placed_on_the_expected_shards_and_launch_order(self):
        cases = [
            (
                "only the crash job",
                {CRASH_JOB: (CP.CRASH_SECONDS, [])},
                {CRASH_JOB: 2},
                {1: [], 2: [CRASH_JOB]},
            ),
            (
                "uneven: each job goes to the lighter shard, and crash launches first on shard 2",
                {CRASH_JOB: (10.0, []), "A": (30.0, []), "B": (25.0, []), "C": (5.0, [])},
                {CRASH_JOB: 2, "A": 1, "B": 2, "C": 1},
                {1: ["A", "C"], 2: [CRASH_JOB, "B"]},
            ),
            (
                "a tie in load goes to shard 1",
                {CRASH_JOB: (10.0, []), "A": (10.0, []), "B": (1.0, [])},
                {CRASH_JOB: 2, "A": 1, "B": 1},
                {1: ["A", "B"], 2: [CRASH_JOB]},
            ),
            (
                "equal weights launch by name",
                {CRASH_JOB: (10.0, []), "x": (8.0, []), "v": (6.0, []), "y": (3.0, []), "w": (3.0, [])},
                {CRASH_JOB: 2, "x": 1, "v": 1, "w": 2, "y": 2},
                {1: ["x", "v"], 2: [CRASH_JOB, "w", "y"]},
            ),
            (
                "equal weights split across shards: the name decides placement",
                {CRASH_JOB: (1.0, []), "b": (3.0, []), "a": (3.0, [])},
                {CRASH_JOB: 2, "a": 1, "b": 2},
                {1: ["a"], 2: [CRASH_JOB, "b"]},
            ),
        ]
        for name, jobs, want_where, want_order in cases:
            with self.subTest(name):
                where, order = CP.shard_assign(jobs)
                self.assertEqual(where, want_where)
                self.assertEqual(order, want_order)
                self.assertEqual(sorted(order[1] + order[2]), sorted(jobs), "every job is in exactly one shard")


class PackClassGroupsTest(unittest.TestCase):
    def test_each_case_packs_to_the_expected_groups(self):
        cases = [
            ("no classes", [], 10, []),
            ("everything fits in one group", [(3, 0), (4, 1), (2, 2)], 10, [[0, 1, 2]]),
            ("an exact fill of the cap is allowed", [(6, 0), (4, 1)], 10, [[0, 1]]),
            ("uneven weights pack first-fit decreasing", [(5, 0), (4, 1), (3, 2), (2, 3), (1, 4)], 6, [[0, 4], [1, 3], [2]]),
            ("a class over the cap has a group of its own", [(12, 0), (3, 1), (4, 2)], 10, [[0], [1, 2]]),
            ("listed lightest first: heaviest classes still pack first", [(1, 0), (2, 1), (3, 2), (4, 3), (5, 4)], 6, [[0, 4], [1, 3], [2]]),
            ("equal weights: the lower listing index goes first", [(4, 2), (4, 0), (4, 1)], 8, [[0, 1], [2]]),
        ]
        for name, weights, cap, want in cases:
            with self.subTest(name):
                self.assertEqual(CP.pack_class_groups(weights, cap), want)


if __name__ == "__main__":
    unittest.main()
