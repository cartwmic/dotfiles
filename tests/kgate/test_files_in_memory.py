"""A job's files in memory, and the bytes it writes to disk (docs/kgate.md, "Files in memory" and "Record").

The profile, the pod spec, the text of a full space and the disk count are checked directly. The journeys run the real script against test_kgate.py's fake `ssh`;
FAKE_SPACE (tests/kgate/inproc.py) names a file with the size and the use, in blocks, of the space the pod side then sees at /tmp,
or a folder on a real small memory space that a test fills (small_space).
"""
import contextlib
import json
import os
import subprocess
import sys
import shutil
import tempfile
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_kgate as TK  # noqa: E402  (renders kgate once, and gives the fake ssh and op)

K = TK.K
GIB = 2**30
FILES = 'files_in_memory = "3Gi"\n'


def space(blocks, free, size=4096):
    return types.SimpleNamespace(f_blocks=blocks, f_bfree=free, f_frsize=size)


@contextlib.contextmanager
def small_space(where, mib=16):
    """(a folder that is a real small memory space, its MiB): a tmpfs in a mount namespace of its own (seen from here through /proc), else one that sudo mounts, else, in a kgate
    pod, which may mount nothing, a folder of its own in the pod's /dev/shm. Other suites keep semaphores in that /dev/shm (Python's multiprocessing), so the test that fills it is
    in timing-bound.txt: it runs after them."""
    size = "%dM" % mib
    where.mkdir()
    holder = subprocess.Popen(["unshare", "-Urm", "sh", "-c", 'mount -t tmpfs -o size="$2" tmpfs "$1" && echo up && exec cat', "sh", str(where), size],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        if holder.stdout.readline() == "up\n":
            yield Path("/proc/%d/root" % holder.pid + str(where.resolve())), mib
            return
        said = holder.communicate()[1]
        done = subprocess.run(["sudo", "-n", "mount", "-t", "tmpfs", "-o", "size=%s,mode=1777" % size, "tmpfs", str(where)], capture_output=True, text=True) if shutil.which("sudo") else None
        shm = os.statvfs("/dev/shm")
        if (done is None or done.returncode) and shm.f_blocks * shm.f_frsize <= 512 << 20:
            with tempfile.TemporaryDirectory(prefix="kgate-fill-", dir="/dev/shm") as own:   # so a run can never write or remove another run's file
                yield Path(own), shm.f_blocks * shm.f_frsize >> 20
            return
        if done is None or done.returncode:
            raise AssertionError("no way here to make a small memory space: unshare: %s; sudo mount: %s" % (said.strip(), done.stderr.strip() if done else "no sudo"))
        try:
            yield where, mib
        finally:
            subprocess.run(["sudo", "-n", "umount", str(where)], check=True)
    finally:
        with contextlib.suppress(ProcessLookupError):
            holder.kill()
        holder.wait()
        for stream in (holder.stdin, holder.stdout, holder.stderr):
            stream.close()


class Profile(unittest.TestCase):
    def test_a_profile_may_set_the_size_or_say_why_its_files_are_on_disk(self):
        self.assertEqual(K.parse_profile(FILES)["files_in_memory"], "3Gi")
        self.assertEqual(K.parse_profile('files_on_disk = "builds container images, 20 GiB"')["files_on_disk"], "builds container images, 20 GiB")
        self.assertEqual([K.parse_profile("")[k] for k in ("files_in_memory", "files_on_disk")], [None, None])
        with self.assertRaisesRegex(K.Unavailable, "files_in_memory must look like"):
            K.parse_profile('files_in_memory = "lots"')

    def test_disk_without_a_reason_is_refused_and_so_are_both_keys_together(self):
        for bad in ('""', '"  "', "true", "false"):
            with self.assertRaisesRegex(K.Unavailable, "files_on_disk must say why", msg=bad):
                K.parse_profile("files_on_disk = " + bad)
        with self.assertRaisesRegex(K.Unavailable, "both files_in_memory and files_on_disk"):
            K.parse_profile(FILES + 'files_on_disk = "a reason"')

    def test_a_kubectl_cluster_takes_neither_key(self):
        for key in (FILES, 'files_on_disk = "a reason"\n'):
            with self.assertRaisesRegex(K.Unavailable, "for the homelab only"):
                K.parse_profile(key + 'cluster = "example"\n')


class PodSpec(unittest.TestCase):
    def container(self, **kw):
        pod = K.pod_manifests("kgate-1-2", TK.DIGEST, kw.pop("cpu", 4), "512Mi", None, {}, None, memory_limit="1Gi", **kw)["items"][-1]["spec"]
        return pod, pod["containers"][0]

    def test_one_space_holds_every_folder_and_its_size_is_on_top_of_the_memory(self):
        pod, c = self.container(shm="256Mi", files={"size": "3Gi", "own": ["/home/u/wt", "/home/u/main/.git"]})
        self.assertEqual([v for v in pod["volumes"] if v["name"] == "files"], [{"name": "files", "emptyDir": {"medium": "Memory", "sizeLimit": "3Gi"}}])
        mounts = [m for m in c["volumeMounts"] if m["name"] == "files"]
        self.assertEqual([m["mountPath"] for m in mounts], ["/tmp", "/var/tmp", "/home/u/wt", "/home/u/main/.git"])
        self.assertEqual(len({m["subPath"] for m in mounts}), 4, "each folder is a part of the one space of its own")
        self.assertEqual((c["resources"]["requests"]["memory"], c["resources"]["limits"]["memory"]), ("1792Mi", "4352Mi"), "512Mi and 1Gi, plus 256Mi shm, and of the 3Gi for files a third in the request and all in the limit")
        self.assertIn({"name": "TMPDIR", "value": "/tmp"}, c["env"], "scratch files are in the space")

    def test_a_test_about_a_real_disk_has_a_path_on_disk(self):
        # $KGATE_OUT (docs/kgate.md, "A path on disk"): its volume is not the memory space, and no memory folder is mounted at or above it
        pod, c = self.container(shm="256Mi", files={"size": "3Gi", "own": ["/home/u/wt"]})
        path = next(e["value"] for e in c["env"] if e["name"] == "KGATE_OUT")
        volume = {m["mountPath"]: m["name"] for m in c["volumeMounts"]}[path]
        self.assertEqual(next(v for v in pod["volumes"] if v["name"] == volume), {"name": volume, "emptyDir": {}}, "an emptyDir with no medium is on the machine's disk")
        in_memory = [m["mountPath"] for m in c["volumeMounts"] if m["name"] in {v["name"] for v in pod["volumes"] if v.get("emptyDir", {}).get("medium") == "Memory"}]
        self.assertEqual([p for p in in_memory if (path + "/").startswith(p + "/")], [])

    def test_a_worktree_already_under_tmp_gets_no_mount_of_its_own(self):
        _, c = self.container(files={"size": "3Gi", "own": ["/tmp/wt", "/tmpfoo/.git"]})
        self.assertEqual([m["mountPath"] for m in c["volumeMounts"] if m["name"] == "files"], ["/tmp", "/var/tmp", "/tmpfoo/.git"])


class PodFolders(unittest.TestCase):
    def test_the_memory_folders_get_the_modes_the_image_and_the_unpack_gave_them(self):
        with tempfile.TemporaryDirectory() as d:
            for path in ("/tmp", "/var/tmp", "/wt"):
                os.makedirs(d + path)
                os.chmod(d + path, 0o777)   # what the kubelet makes a subPath folder
            K.files_modes([d + "/wt"], root=d)
            self.assertEqual([oct(os.stat(d + p).st_mode & 0o7777) for p in ("/tmp", "/var/tmp", "/wt")], ["0o1777", "0o1777", "0o755"])


class SpaceMeter(unittest.TestCase):
    def meter(self, *samples):
        told, left = [], list(samples)
        m = K.SpaceMeter("/tmp", told.append, statvfs=lambda path: left.pop(0))
        for _ in samples:
            m.sample()
        return m, told

    def test_a_space_that_was_full_and_is_empty_again_stays_full_and_says_so_once(self):
        m, told = self.meter(space(100, 60), space(100, 0), space(100, 0), space(100, 99))
        self.assertEqual((m.full, m.peak, m.size), (True, 100 * 4096, 100 * 4096))
        self.assertEqual(told, [m], "told at the moment it filled, once: a pod lost right after still leaves the line")

    def test_a_space_that_never_filled_keeps_its_highest_use(self):
        m, told = self.meter(space(100, 60), space(100, 1), space(100, 99))
        self.assertEqual((m.full, m.peak, told), (False, 99 * 4096, []))

    def test_it_samples_on_its_own_thread_and_reads_once_more_at_the_end(self):
        reads = []
        m = K.SpaceMeter("/tmp", lambda _: None, statvfs=lambda path: reads.append(path) or space(10, 5))
        m.start()
        m.stop()
        self.assertGreaterEqual(len(reads), 2, "one before CMD can start and one after it ended")
        self.assertEqual(m.peak, 5 * 4096)


class TroubleText(unittest.TestCase):
    """files_trouble: what the end line says when the space or the memory ran out."""

    def test_a_full_space_names_the_space_its_size_and_the_key_and_says_it_is_no_test_failure(self):
        text = K.files_trouble("3Gi", "4352Mi", full=True, killed=False, peak=3 * GIB)
        for words in ("files_in_memory is full", "3Gi", "set files_in_memory in kgate.toml to more than 3Gi", "not a test failure"):
            self.assertIn(words, text)

    def test_a_memory_kill_names_the_limit_what_the_files_took_and_the_key_that_helps(self):
        text = K.files_trouble("3Gi", "4352Mi", full=False, killed=True, peak=GIB)
        for words in ("out of memory", "4352Mi", "1.00 GiB", "raise memory_limit", "not a test failure"):
            self.assertIn(words, text)
        self.assertNotIn("is full", text)
        self.assertIn("files_in_memory is full", K.files_trouble("3Gi", "4352Mi", full=True, killed=True, peak=3 * GIB))

    def test_nothing_wrong_says_nothing(self):
        self.assertIsNone(K.files_trouble("3Gi", "4352Mi", full=False, killed=False, peak=GIB))


class DiskBytes(unittest.TestCase):
    STAT = "8:64 rbytes=1 wbytes=700 rios=1 wios=2 dbytes=0 dios=0\n252:1 rbytes=1 wbytes=700 rios=1 wios=2\n8:80 \n8:0 rbytes=0 wbytes=11\n"

    def test_written_bytes_are_summed_over_the_real_disks_once(self):
        # 252:1 is the encryption layer on 8:64: the kernel counts the same bytes for both
        self.assertEqual(K.disk_write_bytes(self.STAT, real=lambda dev: dev != "252:1"), 711)
        self.assertEqual(K.disk_write_bytes("", real=lambda dev: True), 0, "an empty file is a job that wrote nothing")

    def test_no_file_is_null_and_not_zero(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(K.read_disk_writes(d))
            Path(d, "io.stat").write_text("9999:1 rbytes=0 wbytes=5\n")
            self.assertEqual(K.read_disk_writes(d), 5, "a device this kernel does not list still counts")


class Jobs(unittest.TestCase):
    for _name in ("kgate", "launcher", "records", "calls", "op_env", "profile"):
        locals()[_name] = getattr(TK.Black, _name)

    def setUp(self):
        TK.Black.setUp(self)
        self.cgroup = self.tmp / "cgroup"
        self.cgroup.mkdir()
        self.space = self.tmp / "space"
        self.space.write_text("786432 1000")   # 3Gi in 4096-byte blocks, 1000 used
        self.env = {"KGATE_CGROUP": str(self.cgroup), "FAKE_SPACE": str(self.space)}

    def run_job(self, *args, **env):
        done = self.kgate(*args, env={**self.env, **env})
        return done, self.records()[-1]

    def last_lines(self, done):
        return "\n".join(done.stdout.strip().splitlines()[-2:])

    def pod(self):
        return [c["manifest"] for c in self.calls() if "manifest" in c][-1]["items"][-1]["spec"]["containers"][0]

    def job_file(self, rec):
        return json.loads((self.fake / "jobroot" / "tmp" / rec["id"] / "job.json").read_text())

    FILL = "echo '786432 786432' > \"$FAKE_SPACE\"; "

    def test_a_job_with_room_left_passes_and_records_the_highest_use(self):
        self.profile(extra=FILES)
        done, rec = self.run_job("--", "sh", "-c", "echo '786432 262144' > \"$FAKE_SPACE\"")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual((rec["files_in_memory"], rec["files_peak_bytes"], rec["files_full"], rec["reason"]), ("3Gi", GIB, False, None))
        self.assertIsNone(rec["scratch_tmpfs"], "the default TMPDIR folder is not added as well")
        mounts = [m["mountPath"] for m in self.pod()["volumeMounts"] if m["name"] == "files"]
        self.assertEqual(mounts[:2], ["/tmp", "/var/tmp"])
        self.assertIn("2304Mi memory request, 4352Mi limit", done.stdout, "1Gi, 256Mi shm, and a third or all of the 3Gi of files")

    def test_the_files_are_in_memory_with_no_key_set_and_with_an_old_profiles_keys(self):
        # what a repo's kgate.toml said before the files were in memory still parses, at every old commit, and changes nothing
        for old in ("", "scratch_tmpfs = false", 'scratch_tmpfs = "256Mi"\ntmp_tmpfs = "512Mi"'):
            self.profile(extra=old)
            done, rec = self.run_job("--", "true")
            self.assertEqual(done.returncode, 0, done.stdout)
            self.assertEqual((rec["files_in_memory"], rec["files_on_disk"], rec["scratch_tmpfs"]), (K.standard_files(4), None, None), old)
            names = {m["name"] for m in self.pod()["volumeMounts"]}
            self.assertEqual((names & {"files", "scratch", "tmp"}), {"files"}, old)
            self.assertEqual(self.pod()["resources"]["requests"]["ephemeral-storage"], "1Gi", old)
            self.assertIn("files: %s in memory\n" % K.standard_files(4), done.stdout)

    def test_the_standard_size_is_3gi_for_each_slot_the_job_books(self):
        self.assertEqual([(n, K.standard_files(n)) for n in (1, 2, 4, 5, 8, 12)], [(1, "3Gi"), (2, "3Gi"), (4, "3Gi"), (5, "6Gi"), (8, "6Gi"), (12, "9Gi")])
        burst = "cpu_limit = 4\n"
        for extra, flags, booked, size in (("", ("--cpu", "3"), 2, "3Gi"), ("", ("--cpu", "5"), 3, "6Gi"), ("", ("--cpu", "12"), 6, "9Gi"), (burst, ("--cpu", "2"), 1, "3Gi"),
                                           ("", ("--cpu", "8"), 4, "6Gi"), ("cpu_limit = 8\n", ("--cpu", "2"), 1, "3Gi"),   # the size --cpu gave before it booked half
                                           (FILES, ("--cpu", "12"), 6, "3Gi")):   # the last one: the profile's own size wins
            self.profile(extra=extra)
            done, rec = self.run_job(*flags, "--", "true")
            self.assertEqual((done.returncode, rec["cpu"], rec["files_in_memory"]), (0, booked, size), done.stdout)
            self.assertIn("files: %s in memory\n" % size, done.stdout)

    def test_a_full_space_is_69_by_name_in_the_last_lines_when_cmd_failed(self):
        self.profile(extra=FILES)
        done, rec = self.run_job("--", "sh", "-c", self.FILL + "echo 'AssertionError: expected 1 file, found 0'; exit 1")
        self.assertEqual(done.returncode, 69, done.stdout)
        for text in (self.last_lines(done), rec["reason"]):
            self.assertIn("files_in_memory is full", text)
            self.assertIn("not a test failure", text)
            self.assertIn("CMD itself exited 1", text)
        self.assertEqual((rec["exit"], rec["ran"], rec["files_full"], rec["files_peak_bytes"]), (69, True, True, 3 * GIB))

    def test_a_job_that_filled_the_space_and_still_exits_0_does_not_pass(self):
        self.profile(extra=FILES)
        done, rec = self.run_job("--", "sh", "-c", self.FILL + "exit 0")
        self.assertEqual((done.returncode, rec["exit"]), (69, 69), done.stdout)
        self.assertIn("CMD itself exited 0", self.last_lines(done))

    def test_a_job_that_really_fills_a_small_space_ends_as_69_with_the_message(self):
        with small_space(self.tmp / "small") as (real, mib):
            self.profile(extra='files_in_memory = "%dMi"' % mib)
            cmd = 'dd if=/dev/zero of="$FAKE_SPACE/kgate-fill" bs=1M count=%d; echo the test says it passed; exit 0' % (mib + 1)
            try:
                done, rec = self.run_job("--", "sh", "-c", cmd, FAKE_SPACE=str(real))
            finally:
                (real / "kgate-fill").unlink(missing_ok=True)
        self.assertIn("No space left on device", done.stdout)
        self.assertIn("the test says it passed", done.stdout)
        self.assertEqual((done.returncode, rec["files_full"], rec["files_peak_bytes"]), (69, True, mib << 20), done.stdout)
        for text in (self.last_lines(done), rec["reason"]):
            for part in ("files_in_memory is full: the %dMi of memory" % mib, "not a test failure", "set files_in_memory in kgate.toml to more than %dMi" % mib):
                self.assertIn(part, text)

    def test_a_memory_kill_is_named_when_cmd_failed_and_only_noted_when_it_passed(self):
        self.profile(extra=FILES)
        (self.cgroup / "memory.events").write_text("oom 1\noom_kill 2\noom_group_kill 0\n")
        done, rec = self.run_job("--", "sh", "-c", "exit 137")
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("raise memory_limit", self.last_lines(done))
        self.assertIn("CMD itself exited 137", rec["reason"])
        self.assertFalse(rec["files_full"])
        done, rec = self.run_job("--", "true")
        self.assertEqual((done.returncode, rec["reason"]), (0, None), done.stdout)

    def test_a_pod_lost_to_a_memory_kill_says_so_too(self):
        self.profile(extra=FILES)
        done, rec = self.run_job("--", "sh", "-c", "sleep infinity", FAKE_DIE="1", FAKE_OOM_KILLS="1")
        self.assertEqual(done.returncode, 69, done.stdout)
        self.assertIn("raise memory_limit", rec["reason"])
        self.assertIn("not a test failure", self.last_lines(done))

    def test_files_that_do_not_fit_at_the_start_are_named_although_no_line_came_from_the_pod(self):
        self.profile(extra=FILES)
        done, rec = self.run_job("--", "true", FAKE_UNPACK_FULL="1")
        self.assertEqual((done.returncode, rec["ran"], rec["files_full"]), (69, False, True), done.stdout)
        self.assertIn("files_in_memory is full", self.last_lines(done))
        self.assertIn("CMD not run", rec["reason"])

    def test_files_on_disk_send_and_read_nothing_about_the_space(self):
        self.profile(extra='files_on_disk = "a reason"')
        (self.cgroup / "memory.events").write_text("oom_kill 2\n")
        done, rec = self.run_job("--", "sh", "-c", self.FILL + "exit 137")
        self.assertEqual((done.returncode, rec["reason"]), (137, None), done.stdout)
        self.assertEqual((rec["files_in_memory"], rec["files_peak_bytes"], rec["files_full"]), (None, None, None))
        self.assertNotIn("files_in_memory", self.job_file(rec))
        self.assertNotIn("files", [m["name"] for m in self.pod()["volumeMounts"]])
        self.assertEqual(self.pod()["resources"]["requests"]["ephemeral-storage"], "4Gi")   # with the files in memory it books 1Gi

    def test_the_bytes_written_to_disk_are_recorded_with_no_key_set_and_null_without_the_file(self):
        _, rec = self.run_job("--", "true")
        self.assertIsNone(rec["disk_write_bytes"])
        self.assertEqual(rec["exit"], 0, "a missing file never fails a job")
        (self.cgroup / "io.stat").write_text("9999:1 rbytes=4 wbytes=123456 rios=1 wios=1\n")
        _, rec = self.run_job("--", "true")
        self.assertEqual(rec["disk_write_bytes"], 123456)


class Report(unittest.TestCase):
    BASE = {"cmd": "t", "repo": "r", "node": "n", "exit": 0, "pod_start_s": 1.0, "duration_s": 5.0, "peak_bytes": 2 * GIB, "mem_limit": "1Gi"}

    def test_a_row_has_the_median_of_the_bytes_written_to_disk(self):
        row = K.report_row(("r", "t", "other"), [dict(self.BASE, disk_write_bytes=n) for n in (10, 30, 500)] + [self.BASE])
        self.assertEqual(row["disk_write_median_bytes"], 30, "a record without the number is left out")
        self.assertIsNone(K.report_row(("r", "t", "other"), [self.BASE])["disk_write_median_bytes"])

    def test_the_files_in_memory_are_part_of_the_limit_a_peak_is_a_share_of(self):
        row = K.report_row(("r", "t", "other"), [dict(self.BASE, files_in_memory="3Gi")])
        self.assertEqual((row["peak_pct_of_limit_max"], row["limit_max_bytes"]), (50.0, 4 * GIB), "2 GiB of the 1 GiB and the 3 GiB for files")


if __name__ == "__main__":
    unittest.main()
