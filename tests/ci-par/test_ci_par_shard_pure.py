"""Pure tests for the shard helpers in scripts/ci-par.py.

Each case calls a real function with plain values and checks what it returns. The module is loaded from its file the same way
tests/ci-par/test_ci_par.py loads it. Nothing here replaces a function, and nothing reads or writes a file, a process or the network.
"""
import importlib.util
import math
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
SHARD_SECONDS = CP.SHARD_JOB_SECONDS
SHARD_EXTRA = CP.SHARD_EXTRA_JOB_SECONDS
SHARD_MEAN = sum(SHARD_SECONDS.values()) / len(SHARD_SECONDS)
CRASH_WEIGHT = SHARD_SECONDS["test_t3_workflows_gate_and_watchdog.py#crash"]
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
CONTEXT_JOURNEY = "test_obligation_context_journey.py"
CRASH = {CP.SHARD_CRASH_JOB: (CRASH_WEIGHT, [CP.CRASH_ID])}


class ShardJobsTest(unittest.TestCase):
    def assert_jobs(self, files, want):
        got = CP.shard_jobs(files)
        self.assertEqual(sorted(got), sorted(want))
        for name, (weight, ids) in want.items():
            self.assertAlmostEqual(got[name][0], weight, places=9, msg=name)
            self.assertEqual(got[name][1], ids, name)
        expected_ids = [CP.CRASH_ID] + [t for ids in files.values() for t in ids if t != CP.CRASH_ID]
        self.assertEqual(sorted(t for _, ids in got.values() for t in ids), sorted(expected_ids), "each id is in exactly one job")

    def test_crash_seconds_removed_and_weight_tables_are_valid(self):
        self.assertFalse(hasattr(CP, "CRASH_SECONDS"))
        self.assertEqual(len(SHARD_SECONDS), 44)
        self.assertEqual(CRASH_WEIGHT, 35.175)
        self.assertAlmostEqual(sum(SHARD_SECONDS.values()), 292.117, places=9)
        self.assertEqual(SHARD_EXTRA, {CONTEXT_JOURNEY: 36.501})
        self.assertTrue(all(isinstance(k, str) and k and math.isfinite(v) and v > 0 for k, v in SHARD_SECONDS.items()))
        self.assertTrue(all(isinstance(k, str) and k and math.isfinite(v) and v > 0 for k, v in SHARD_EXTRA.items()))
        self.assertEqual(
            CP.SHARD_OPPOSITE,
            {
                f"{DIR}:{JOURNEY}#1": f"{DIR}:{JOURNEY}#2",
                f"{DIR}:{JOURNEY}#2": f"{DIR}:{JOURNEY}#1",
            },
        )

    def test_empty_input_is_only_the_crash_job(self):
        self.assert_jobs({}, CRASH)

    def test_a_listed_plain_file_is_one_job_at_its_table_weight(self):
        ids = ["test_bars.A.test_one", "test_bars.A.test_two"]
        self.assert_jobs({"test_bars.py": ids}, {**CRASH, f"{DIR}:test_bars.py": (SHARD_SECONDS["test_bars.py"], ids)})

    def test_an_unlisted_plain_file_weighs_the_mean_of_the_table(self):
        ids = ["test_new_thing.A.test_one"]
        self.assert_jobs({"test_new_thing.py": ids}, {**CRASH, f"{DIR}:test_new_thing.py": (SHARD_MEAN, ids)})

    def test_context_journey_uses_extra_table_only_when_discovered_and_leaves_mean_unchanged(self):
        ctx_ids = [f"{CONTEXT_JOURNEY[:-3]}.A.test_one"]
        unlisted_ids = ["test_new_thing.A.test_one"]
        self.assert_jobs(
            {CONTEXT_JOURNEY: ctx_ids, "test_new_thing.py": unlisted_ids},
            {
                **CRASH,
                f"{DIR}:{CONTEXT_JOURNEY}": (36.501, ctx_ids),
                f"{DIR}:test_new_thing.py": (SHARD_MEAN, unlisted_ids),
            },
        )

    def test_the_gate_file_deals_its_five_methods_round_robin_into_four_groups(self):
        self.assertEqual(CP.SHARD_GROUPS, 4)
        ms = [f"{GATE_CLASS}.test_method_{i}" for i in range(5)]
        want = {
            **CRASH,
            f"{DIR}:{GATE}#T3WorkflowsTests/1": (SHARD_SECONDS[f"{GATE}#T3WorkflowsTests/1"], [ms[0], ms[4]]),
            f"{DIR}:{GATE}#T3WorkflowsTests/2": (SHARD_SECONDS[f"{GATE}#T3WorkflowsTests/2"], [ms[1]]),
            f"{DIR}:{GATE}#T3WorkflowsTests/3": (SHARD_SECONDS[f"{GATE}#T3WorkflowsTests/3"], [ms[2]]),
            f"{DIR}:{GATE}#T3WorkflowsTests/4": (SHARD_SECONDS[f"{GATE}#T3WorkflowsTests/4"], [ms[3]]),
        }
        self.assert_jobs({GATE: [CP.CRASH_ID, *ms]}, want)

    def test_a_gate_file_with_fewer_methods_than_groups_gets_no_empty_jobs(self):
        ms = [f"{GATE_CLASS}.test_method_{i}" for i in range(2)]
        want = {
            **CRASH,
            f"{DIR}:{GATE}#T3WorkflowsTests/1": (SHARD_SECONDS[f"{GATE}#T3WorkflowsTests/1"], [ms[0]]),
            f"{DIR}:{GATE}#T3WorkflowsTests/2": (SHARD_SECONDS[f"{GATE}#T3WorkflowsTests/2"], [ms[1]]),
        }
        self.assert_jobs({GATE: [CP.CRASH_ID, *ms]}, want)

    def test_the_class_split_file_deals_its_T3WorkflowsTests_round_robin_and_keeps_another_class_whole(self):
        ms = [f"{T3_CLASS}.test_method_{i}" for i in range(5)]
        adopt = "test_t3_workflows.ChangeAdoptTests"
        adopt_ids = [f"{adopt}.test_a", f"{adopt}.test_b"]
        want = {
            **CRASH,
            f"{DIR}:{T3}#T3WorkflowsTests/1": (SHARD_SECONDS[f"{T3}#T3WorkflowsTests/1"], [ms[0], ms[4]]),
            f"{DIR}:{T3}#T3WorkflowsTests/2": (SHARD_SECONDS[f"{T3}#T3WorkflowsTests/2"], [ms[1]]),
            f"{DIR}:{T3}#T3WorkflowsTests/3": (SHARD_SECONDS[f"{T3}#T3WorkflowsTests/3"], [ms[2]]),
            f"{DIR}:{T3}#T3WorkflowsTests/4": (SHARD_SECONDS[f"{T3}#T3WorkflowsTests/4"], [ms[3]]),
            f"{DIR}:{T3}#ChangeAdoptTests": (SHARD_SECONDS[f"{T3}#ChangeAdoptTests"], adopt_ids),
        }
        self.assert_jobs({T3: [*ms, *adopt_ids]}, want)

    def test_a_class_the_table_does_not_list_weighs_the_shard_mean(self):
        fast = "test_vouch_workflow.VouchFast"
        new = "test_vouch_workflow.VouchNew"
        fast_ids = [f"{fast}.test_a", f"{fast}.test_b"]
        new_ids = [f"{new}.test_c"]
        want = {
            **CRASH,
            f"{DIR}:{VOUCH}#VouchFast": (SHARD_SECONDS[f"{VOUCH}#VouchFast"], fast_ids),
            f"{DIR}:{VOUCH}#VouchNew": (SHARD_MEAN, new_ids),
        }
        self.assert_jobs({VOUCH: [*fast_ids, *new_ids]}, want)

    def test_the_journey_file_alternates_discovery_order_across_classes_with_table_weights(self):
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
            f"{DIR}:{JOURNEY}#1": (SHARD_SECONDS[f"{JOURNEY}#1"], [j_ids[0], j_ids[2], j_ids[4]]),
            f"{DIR}:{JOURNEY}#2": (SHARD_SECONDS[f"{JOURNEY}#2"], [j_ids[1], j_ids[3]]),
            f"{DIR}:test_bars.py": (SHARD_SECONDS["test_bars.py"], bars_ids),
        }
        self.assert_jobs({JOURNEY: j_ids, "test_bars.py": bars_ids}, want)

    def test_the_journey_file_with_small_inputs_emits_no_empty_jobs(self):
        one = ["test_obligation_gate_journey.ClassA.test_only"]
        self.assert_jobs({JOURNEY: one}, {**CRASH, f"{DIR}:{JOURNEY}#1": (SHARD_SECONDS[f"{JOURNEY}#1"], one)})
        self.assert_jobs({JOURNEY: []}, CRASH)

    def test_merge_gate_public_patch_uses_sharded_weight_without_mutating_shared_tables(self):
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
            f"{DIR}:{patch_file}": (2.110, patch_ids),
            f"{DIR}:test_new_thing.py": (SHARD_MEAN, unlisted_ids),
            f"{DIR}:test_bars.py": (SHARD_SECONDS["test_bars.py"], bars_ids),
            f"{DIR}:{JOURNEY}#1": (SHARD_SECONDS[f"{JOURNEY}#1"], [journey_ids[0], journey_ids[2]]),
            f"{DIR}:{JOURNEY}#2": (SHARD_SECONDS[f"{JOURNEY}#2"], [journey_ids[1]]),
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
        self.assertEqual(CP.MEASURED_CLASS_SECONDS[T3_CLASS], 130.524)
        self.assertAlmostEqual(
            sum(CP.MEASURED_CLASS_SECONDS.values()) / len(CP.MEASURED_CLASS_SECONDS),
            CLASS_MEAN,
            places=9,
        )

    def test_removed_file_omits_its_job_and_preserves_remaining_ownership(self):
        files = {
            "test_ask_owner.py": ["test_ask_owner.A.test_1"],
            "test_decision.py": ["test_decision.A.test_1"],
        }
        want = {
            **CRASH,
            f"{DIR}:test_ask_owner.py": (SHARD_SECONDS["test_ask_owner.py"], ["test_ask_owner.A.test_1"]),
            f"{DIR}:test_decision.py": (SHARD_SECONDS["test_decision.py"], ["test_decision.A.test_1"]),
        }
        self.assert_jobs(files, want)
        self.assertNotIn(f"{DIR}:test_bars.py", CP.shard_jobs(files))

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
        self.assertAlmostEqual(jobs[f"{DIR}:{patch_file}"][0], 2.110, places=9)
        self.assertIn(f"{DIR}:{JOURNEY}#1", jobs)
        self.assertIn(f"{DIR}:{JOURNEY}#2", jobs)
        where, order = CP.shard_assign(jobs)
        self.assertEqual(where[CP.SHARD_CRASH_JOB], 2)
        self.assertEqual(order[2][0], CP.SHARD_CRASH_JOB)
        self.assertEqual(where[f"{DIR}:{JOURNEY}#1"] + where[f"{DIR}:{JOURNEY}#2"], 3)
        self.assertEqual(sorted(order[1] + order[2]), sorted(jobs), "every job is in exactly one shard")
        s1_ids = [tid for name in order[1] for tid in jobs[name][1]]
        s2_ids = [tid for name in order[2] for tid in jobs[name][1]]
        all_assigned = s1_ids + s2_ids
        expected_all = [tid for ids in files.values() for tid in ids]
        self.assertEqual(len(all_assigned), len(set(all_assigned)))
        self.assertEqual(sorted(all_assigned), sorted(expected_all))


CRASH_JOB = CP.SHARD_CRASH_JOB
GATE_1 = f"{DIR}:{JOURNEY}#1"
GATE_2 = f"{DIR}:{JOURNEY}#2"


class ShardAssignTest(unittest.TestCase):
    def test_each_case_is_placed_on_the_expected_shards_and_launch_order(self):
        cases = [
            (
                "only the crash job",
                {CRASH_JOB: (CRASH_WEIGHT, [])},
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
            (
                "opposite gate journey groups: #1 heavier than #2 overrides greedy co-location on shard 1",
                {CRASH_JOB: (35.175, []), GATE_1: (22.053, []), GATE_2: (19.824, [])},
                {CRASH_JOB: 2, GATE_1: 1, GATE_2: 2},
                {1: [GATE_1], 2: [CRASH_JOB, GATE_2]},
            ),
            (
                "opposite gate journey groups: #2 heavier than #1 puts #2 on shard 1 and #1 on shard 2",
                {CRASH_JOB: (35.175, []), GATE_1: (15.0, []), GATE_2: (20.0, [])},
                {CRASH_JOB: 2, GATE_2: 1, GATE_1: 2},
                {1: [GATE_2], 2: [CRASH_JOB, GATE_1]},
            ),
            (
                "opposite gate journey groups: equal weights tie-break #1 to shard 1 and #2 to shard 2",
                {CRASH_JOB: (35.175, []), GATE_1: (18.0, []), GATE_2: (18.0, [])},
                {CRASH_JOB: 2, GATE_1: 1, GATE_2: 2},
                {1: [GATE_1], 2: [CRASH_JOB, GATE_2]},
            ),
            (
                "single gate journey group #1 without partner places normally",
                {CRASH_JOB: (35.175, []), GATE_1: (20.0, [])},
                {CRASH_JOB: 2, GATE_1: 1},
                {1: [GATE_1], 2: [CRASH_JOB]},
            ),
            (
                "single gate journey group #2 without partner places normally",
                {CRASH_JOB: (35.175, []), GATE_2: (20.0, [])},
                {CRASH_JOB: 2, GATE_2: 1},
                {1: [GATE_2], 2: [CRASH_JOB]},
            ),
            (
                "skewed jobs pack longest-first into lighter shard",
                {CRASH_JOB: (35.0, []), "a": (30.0, []), "b": (10.0, []), "c": (8.0, []), "d": (5.0, []), "e": (2.0, [])},
                {CRASH_JOB: 2, "a": 1, "b": 1, "c": 2, "d": 1, "e": 2},
                {1: ["a", "b", "d"], 2: [CRASH_JOB, "c", "e"]},
            ),
        ]
        for name, jobs, want_where, want_order in cases:
            with self.subTest(name):
                where, order = CP.shard_assign(jobs)
                self.assertEqual(where, want_where)
                self.assertEqual(order, want_order)
                self.assertEqual(sorted(order[1] + order[2]), sorted(jobs), "every job is in exactly one shard")


class WorkloadReplayTest(unittest.TestCase):
    @staticmethod
    def _main_files():
        files = {
            JOURNEY: [
                f"{JOURNEY[:-3]}.ClassA.test_1",
                f"{JOURNEY[:-3]}.ClassA.test_2",
            ],
            GATE: [
                CP.CRASH_ID,
                *[f"{GATE_CLASS}.test_m_{i}" for i in range(4)],
            ],
            T3: [
                *[f"{T3_CLASS}.test_m_{i}" for i in range(4)],
                *[
                    f"{T3[:-3]}.{cls}.test_0"
                    for cls in (
                        "ChangeAdoptTests",
                        "ChangeDispatchProofTest",
                        "ChangeOwnerGapsTests",
                        "ChangeRepairNoteTests",
                        "SuiteReceiptTests",
                    )
                ],
            ],
            VOUCH: [
                f"{VOUCH[:-3]}.{cls}.test_0"
                for cls in (
                    "VouchConverges",
                    "VouchFast",
                    "VouchHarnessMatrixTest",
                    "VouchProjectCheck",
                    "VouchRecordedRepair",
                    "VouchScopedRepair",
                    "VouchSecondRead",
                    "VouchWorkflow",
                )
            ],
        }
        for key in SHARD_SECONDS:
            if "#" not in key:
                files[key] = [f"{key[:-3]}.A.test_0"]
        return files

    def _assert_workload_invariants(self, files, jobs, where, order):
        self.assertEqual(where[CRASH_JOB], 2)
        self.assertEqual(order[2][0], CRASH_JOB)
        self.assertEqual(where[GATE_1] + where[GATE_2], 3)
        self.assertEqual(sorted(order[1] + order[2]), sorted(jobs))
        expected_ids = [tid for ids in files.values() for tid in ids]
        actual_ids = [tid for s in (1, 2) for name in order[s] for tid in jobs[name][1]]
        self.assertEqual(len(actual_ids), len(set(actual_ids)))
        self.assertEqual(sorted(actual_ids), sorted(expected_ids))
        self.assertEqual(
            order[1],
            sorted(order[1], key=lambda n: (-jobs[n][0], n)),
        )
        self.assertEqual(
            order[2][1:],
            sorted(order[2][1:], key=lambda n: (-jobs[n][0], n)),
        )

    def test_44_job_main_workload_balances_shards_through_helpers(self):
        files = self._main_files()
        jobs = CP.shard_jobs(files)
        where, order = CP.shard_assign(jobs)
        self.assertEqual(len(jobs), 44)
        self.assertNotIn(f"{DIR}:{CONTEXT_JOURNEY}", jobs)
        self._assert_workload_invariants(files, jobs, where, order)
        self.assertEqual(where[GATE_1], 1)
        self.assertEqual(where[GATE_2], 2)
        self.assertAlmostEqual(sum(jobs[n][0] for n in order[1]), 146.090, places=3)
        self.assertAlmostEqual(sum(jobs[n][0] for n in order[2]), 146.027, places=3)
        self.assertEqual(
            order[1][:3],
            [
                GATE_1,
                f"{DIR}:test_obligation_waiver_journey.py",
                f"{DIR}:{T3}#T3WorkflowsTests/4",
            ],
        )
        self.assertEqual(
            order[2][:3],
            [
                CRASH_JOB,
                GATE_2,
                f"{DIR}:test_finding_triage.py",
            ],
        )

    def test_45_job_agent_418_workload_places_context_journey_first_without_injected_weights(self):
        files = {
            **self._main_files(),
            CONTEXT_JOURNEY: [f"{CONTEXT_JOURNEY[:-3]}.A.test_0"],
        }
        jobs = CP.shard_jobs(files)
        where, order = CP.shard_assign(jobs)
        self.assertEqual(len(jobs), 45)
        ctx_job = f"{DIR}:{CONTEXT_JOURNEY}"
        self.assertAlmostEqual(jobs[ctx_job][0], 36.501, places=9)
        self._assert_workload_invariants(files, jobs, where, order)
        self.assertEqual(where[ctx_job], 1)
        self.assertEqual(order[1][0], ctx_job)
        self.assertEqual(where[GATE_1], 2)
        self.assertEqual(where[GATE_2], 1)
        self.assertAlmostEqual(sum(jobs[n][0] for n in order[1]), 164.275, places=3)
        self.assertAlmostEqual(sum(jobs[n][0] for n in order[2]), 164.343, places=3)
        self.assertEqual(
            order[1][:3],
            [
                ctx_job,
                GATE_2,
                f"{DIR}:test_obligation_waiver_journey.py",
            ],
        )
        self.assertEqual(
            order[2][:3],
            [
                CRASH_JOB,
                GATE_1,
                f"{DIR}:{T3}#T3WorkflowsTests/4",
            ],
        )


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
