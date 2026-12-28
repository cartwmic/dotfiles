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
        self.assertEqual(CRASH_WEIGHT, 11.8)
        self.assertTrue(all(isinstance(k, str) and k and math.isfinite(v) and v > 0 for k, v in SHARD_SECONDS.items()))

    def test_empty_input_is_only_the_crash_job(self):
        self.assert_jobs({}, CRASH)

    def test_a_listed_plain_file_is_one_job_at_its_table_weight(self):
        ids = ["test_bars.A.test_one", "test_bars.A.test_two"]
        self.assert_jobs({"test_bars.py": ids}, {**CRASH, f"{DIR}:test_bars.py": (SHARD_SECONDS["test_bars.py"], ids)})

    def test_an_unlisted_plain_file_weighs_the_mean_of_the_table(self):
        ids = ["test_new_thing.A.test_one"]
        self.assert_jobs({"test_new_thing.py": ids}, {**CRASH, f"{DIR}:test_new_thing.py": (SHARD_MEAN, ids)})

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

    def test_land_work_is_split_across_both_legs_without_losing_or_repeating_an_id(self):
        ids = [f"test_land_workflow.Land.test_{i}" for i in range(25)]
        other = ["test_land_workflow.ReviewRecord.test_a", "test_land_workflow.ReviewRecord.test_b", "test_land_workflow.CausedBy.test_c"]
        jobs = CP.shard_jobs({"test_land_workflow.py": [*ids, *other]})
        self.assertEqual(jobs[f"{DIR}:test_land_workflow.py#ReviewRecord"][1], other[:2])
        self.assertEqual(jobs[f"{DIR}:test_land_workflow.py#CausedBy"][1], other[2:])
        _, order = CP.shard_assign(jobs)
        legs = [[t for name in names for t in jobs[name][1] if t != CP.CRASH_ID] for names in order.values()]
        self.assertTrue(all(legs))
        self.assertCountEqual(legs[0] + legs[1], [*ids, *other])
        for names in order.values():
            parts = [name for name in names if "#Land/" in name]
            self.assertEqual(len(parts), 8)
            for name in parts:
                self.assertEqual(jobs[name][0], SHARD_SECONDS[name.split(":", 1)[1]])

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
        receipt = "test_t3_workflows.SuiteReceiptTests"
        receipt_ids = [f"{receipt}.test_a", f"{receipt}.test_b"]
        want = {
            **CRASH,
            f"{DIR}:{T3}#T3WorkflowsTests/1": (SHARD_SECONDS[f"{T3}#T3WorkflowsTests/1"], [ms[0], ms[4]]),
            f"{DIR}:{T3}#T3WorkflowsTests/2": (SHARD_SECONDS[f"{T3}#T3WorkflowsTests/2"], [ms[1]]),
            f"{DIR}:{T3}#T3WorkflowsTests/3": (SHARD_SECONDS[f"{T3}#T3WorkflowsTests/3"], [ms[2]]),
            f"{DIR}:{T3}#T3WorkflowsTests/4": (SHARD_SECONDS[f"{T3}#T3WorkflowsTests/4"], [ms[3]]),
            f"{DIR}:{T3}#SuiteReceiptTests": (SHARD_SECONDS[f"{T3}#SuiteReceiptTests"], receipt_ids),
        }
        self.assert_jobs({T3: [*ms, *receipt_ids]}, want)

    def test_a_class_the_table_does_not_list_weighs_the_shard_mean(self):
        fast = "test_vouch_workflow.VouchWorkflow"
        new = "test_vouch_workflow.VouchNew"
        fast_ids = [f"{fast}.test_a", f"{fast}.test_b"]
        new_ids = [f"{new}.test_c"]
        want = {
            **CRASH,
            f"{DIR}:{VOUCH}#VouchWorkflow": (SHARD_SECONDS[f"{VOUCH}#VouchWorkflow"], fast_ids),
            f"{DIR}:{VOUCH}#VouchNew": (SHARD_MEAN, new_ids),
        }
        self.assert_jobs({VOUCH: [*fast_ids, *new_ids]}, want)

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
        gate_ids = [CP.CRASH_ID, *[f"{GATE_CLASS}.test_m_{i}" for i in range(5)]]
        t3_ids = [f"{T3_CLASS}.test_t_{i}" for i in range(5)]
        vouch_ids = [
            "test_vouch_workflow.VouchWorkflow.test_v_0",
            "test_vouch_workflow.VouchNew.test_v_1",
        ]
        unlisted_ids = ["test_new_thing.A.test_one"]
        files = {
            GATE: gate_ids,
            T3: t3_ids,
            VOUCH: vouch_ids,
            "test_new_thing.py": unlisted_ids,
        }
        jobs = CP.shard_jobs(files)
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


class QueueGroupsTest(unittest.TestCase):
    def test_free_processors_split_long_groups_and_keep_the_crash_case_alone(self):
        ids = [f"test_land_workflow.Land.test_{i}" for i in range(160)]
        files = {CP.LAND_FILE: ids, CP.CRASH_ID.split(".")[0] + ".py": [CP.CRASH_ID]}
        small = CP.queue_groups(files, 4)
        wide = CP.queue_groups(files, 80)
        self.assertGreater(len(wide), len(small))
        for groups in (small, wide):
            self.assertEqual(groups[CP.SHARD_CRASH_JOB], [CP.CRASH_ID])
            self.assertCountEqual([t for group in groups.values() for t in group], ids + [CP.CRASH_ID])
            self.assertTrue(all(groups.values()))

    def test_bad_discovery_cannot_start_the_queue(self):
        key = CP.CRASH_ID.split(".")[0] + ".py"
        for files in ({}, {key: [CP.CRASH_ID, CP.CRASH_ID]}, {"test_x.py": ["test_x.X.test_one"]}):
            with self.subTest(files=files), self.assertRaises(CP.ShardFail):
                CP.queue_groups(files, 8)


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

    def test_four_shards_and_base_loads_balance_across_all_shards(self):
        jobs = {CRASH_JOB: (10.0, []), "A": (40.0, []), "B": (35.0, []), "C": (30.0, []), "D": (25.0, []), "E": (20.0, [])}
        where, order = CP.shard_assign(jobs, shards=4)
        self.assertEqual(where[CRASH_JOB], 2)
        self.assertEqual(order[2][0], CRASH_JOB)
        self.assertEqual(sorted(n for names in order.values() for n in names), sorted(jobs))
        self.assertEqual(set(order), {1, 2, 3, 4})
        self.assertEqual(where, {CRASH_JOB: 2, "A": 1, "B": 3, "C": 4, "D": 2, "E": 4})

        where_b, order_b = CP.shard_assign(jobs, shards=4, base_loads={1: 0.0, 2: 0.0, 3: 100.0, 4: 50.0})
        self.assertEqual(where_b[CRASH_JOB], 2)
        self.assertEqual(order_b[2][0], CRASH_JOB)
        self.assertEqual(order_b[3], [])
        self.assertEqual(where_b["A"], 1)
        self.assertEqual(where_b["B"], 2)
        with self.assertRaises(ValueError):
            CP.shard_assign(jobs, shards=1)
        with self.assertRaises(ValueError):
            CP.shard_assign(jobs, shards=4, base_loads={5: 1.0})
        with self.assertRaises(ValueError):
            CP.shard_assign(jobs, shards=4, base_loads={1: -1.0})


class WorkloadReplayTest(unittest.TestCase):
    @staticmethod
    def _main_files():
        files = {
            "test_land_workflow.py": [
                *[f"test_land_workflow.Land.test_{i}" for i in range(26)],
                "test_land_workflow.ReviewRecord.test_0",
                "test_land_workflow.CausedBy.test_0",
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
                        "SuiteReceiptTests",
                    )
                ],
            ],
            VOUCH: [
                f"{VOUCH[:-3]}.{cls}.test_0"
                for cls in (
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

    def test_retained_workload_balances_shards_through_helpers(self):
        files = self._main_files()
        jobs = CP.shard_jobs(files)
        where, order = CP.shard_assign(jobs)
        self._assert_workload_invariants(files, jobs, where, order)
        for names in order.values():
            self.assertEqual(sum("#Land/" in name for name in names), 8)
        self.assertEqual({name.split(":", 1)[1] for name in jobs}, set(SHARD_SECONDS))
        loads = [sum(jobs[n][0] for n in order[s]) for s in (1, 2)]
        self.assertLess(abs(loads[0] - loads[1]), 1)

        shards = len(CP.WORKFLOW_LEGS)
        where4, order4 = CP.shard_assign(jobs, shards=shards, base_loads=CP.WORKFLOW_BASE_LOADS)
        self.assertEqual(where4[CRASH_JOB], 2)
        self.assertEqual(order4[2][0], CRASH_JOB)
        self.assertEqual(sorted(n for names in order4.values() for n in names), sorted(jobs))
        expected_ids = [tid for ids in files.values() for tid in ids]
        actual_ids = [tid for s in range(1, shards + 1) for name in order4[s] for tid in jobs[name][1]]
        self.assertEqual(sorted(actual_ids), sorted(expected_ids))
        for s in range(1, shards + 1):
            self.assertTrue(order4[s], f"shard {s} must have work")
        effective = [CP.WORKFLOW_BASE_LOADS[s] + sum(jobs[n][0] for n in order4[s]) for s in range(1, shards + 1)]
        self.assertLess(max(effective) - min(effective), 5.0)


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
