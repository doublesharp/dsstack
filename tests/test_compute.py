"""Behavior tests for the compute broker. A fake ssh runs the "remote" side locally under a temporary HOME."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skills/ds-resources/scripts/compute.py"
spec = importlib.util.spec_from_file_location("dsstack_compute", SCRIPT)
C = importlib.util.module_from_spec(spec)
_bytecode = sys.dont_write_bytecode
sys.dont_write_bytecode = True
spec.loader.exec_module(C)
sys.dont_write_bytecode = _bytecode

FAKE_SSH = """#!/bin/sh
# fake ssh: skip -o options and the host, run the remainder locally (command string or rsync -e)
while [ "$1" = "-o" ]; do shift 2; done
shift
if [ $# -eq 1 ]; then exec sh -c "$1"; fi
exec "$@"
"""
FAIL_SSH = "#!/bin/sh\necho 'ssh: connect to host builder: Connection refused' >&2\nexit 255\n"
HOST = "builder"


def wait_for(path, seconds=10):
    end = time.time() + seconds
    while time.time() < end:
        if path.exists() and path.read_text().strip():
            return path.read_text().strip()
        time.sleep(0.1)
    raise AssertionError(f"timed out waiting for {path}")


class ComputeCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        configured = os.environ.get("TMPDIR")
        if not configured or not Path(configured).is_dir():
            raise RuntimeError("Set TMPDIR to an existing task-owned output directory")
        cls.tmpdir = Path(configured).resolve()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="compute-test-", dir=self.tmpdir)
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.state, self.home = base / "state", base / "home"
        self.state.mkdir()
        self.home.mkdir()
        for name, text in (("fakessh", FAKE_SSH), ("badssh", FAIL_SSH)):
            (base / name).write_text(text)
            (base / name).chmod(0o755)
        self.fake, self.bad = str(base / "fakessh"), str(base / "badssh")
        self.profile = base / "profile.json"
        self.write_profile({"hosts": {HOST: {"python": sys.executable, "slots": {"shared": 4},
                                              "jobs": {"heavy": 14, "moderate": 4, "light": 2},
                                              "measure_marker": "~/bench/MEASURING"}},
                            "default_host": HOST})
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("COMPUTE_")}
        self.env.update(COMPUTE_STATE=str(self.state), COMPUTE_PROFILE=str(self.profile), HOME=str(self.home),
                        COMPUTE_SSH=self.fake, PYTHONDONTWRITEBYTECODE="1")
        self.set_loads(0, 0)
        proj = base / "work" / "myproj"
        (proj / "src").mkdir(parents=True)
        (proj / "target").mkdir()
        (proj / "target/big").write_text("x")
        (proj / ".git").mkdir()
        (proj / ".git/HEAD").write_text("ref")
        (proj / "src/a.txt").write_text("a")
        self.proj = proj
        self.procs = []
        self.addCleanup(self.reap)

    def reap(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.communicate()

    def write_profile(self, compute):
        """Pin the local machine's shape so tests do not depend on this host's cores or architecture."""
        local = {"slots": {"shared": 2}, "arch": "arm64", "jobs": {"heavy": 12, "moderate": 4, "light": 2},
                 **compute.get("local", {})}
        compute = {"poll_seconds": 0.1, "remote_poll_seconds": 0.3, **compute, "local": local}
        for host in compute.get("hosts", {}).values():
            host.setdefault("arch", "x86_64")
        self.profile.write_text(json.dumps({"compute": compute}))

    def set_loads(self, local_load, remote_load, local_cpus=12, remote_cpus=16):
        """Sampled load average is real and swings; every test pins it."""
        self.env["COMPUTE_FAKE_LOADS"] = json.dumps({"local": {"load1": local_load, "cpus": local_cpus},
                                                      HOST: {"load1": remote_load, "cpus": remote_cpus}})

    def compute(self, *args, timeout=60, ssh=None):
        env = dict(self.env, COMPUTE_SSH=ssh or self.fake)
        return subprocess.run([sys.executable, str(SCRIPT), *args], env=env, capture_output=True, text=True,
                              timeout=timeout)

    def popen(self, *args):
        p = subprocess.Popen([sys.executable, str(SCRIPT), *args], env=self.env, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)
        self.procs.append(p)
        return p

    def pool(self, name, units, remote=False):  # noqa: D401
        root = (self.home / "compute" / "slots") if remote else (self.state / "slots")
        return C.Pool(str(root), name, units)


@unittest.skipUnless(shutil.which("rsync"), "rsync is required")
class ComputeTests(ComputeCase):
    # ---- pools and names -------------------------------------------------

    def test_pool_limits_and_weights(self):
        pool = C.Pool(self.tmp.name, "shared", 4)
        a, b = pool.try_acquire(2, {"id": "a"}), pool.try_acquire(2, {"id": "b"})
        self.assertTrue(a and b)
        self.assertIsNone(pool.try_acquire(1, {"id": "c"}))
        a.release()
        c = pool.try_acquire(1, {"id": "c"})
        self.assertEqual(pool.free_units(), 1)
        b.release()
        c.release()
        self.assertEqual(pool.free_units(), 4)

    def test_killed_holder_frees_its_slot(self):
        code = (f"import importlib.util as u,time;s=u.spec_from_file_location('c',{str(SCRIPT)!r});m=u.module_from_spec(s);"
                f"s.loader.exec_module(m);p=m.Pool({self.tmp.name!r},'heavy',1);l=p.try_acquire(1,{{'id':'x'}});"
                "print('held',flush=True);time.sleep(60)")
        child = subprocess.Popen([sys.executable, "-B", "-c", code], stdout=subprocess.PIPE, text=True)
        self.procs.append(child)
        self.assertEqual(child.stdout.readline().strip(), "held")
        pool = C.Pool(self.tmp.name, "heavy", 1)
        self.assertIsNone(pool.try_acquire(1, {}))
        child.kill()
        child.wait()
        lease = pool.try_acquire(1, {})
        self.assertIsNotNone(lease)
        lease.release()

    def test_unsafe_names_are_rejected(self):
        for bad in ("", ".", "..", "a/b", "../x", "x y", "-x"):
            with self.assertRaises(ValueError):
                C.safe_name(bad, "dir")
        self.assertEqual(C.safe_name("my-proj_1.2", "dir"), "my-proj_1.2")
        r = self.compute("run", "--class", "moderate", "--where", HOST, "--sync", str(self.proj), "--name", "../evil",
                         "--", "true")
        self.assertEqual(r.returncode, 2)

    # ---- local scheduling --------------------------------------------------

    def test_queue_identity_is_visible_at_launch_and_in_status(self):
        for command in ("status", "balance"):
            result = self.compute(command, "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            data = json.loads(result.stdout)
            self.assertEqual(data["profile_path"], str(self.profile.resolve()))
            self.assertEqual(data["state_root"], str(self.state.resolve()))
        result = self.compute("run", "--class", "light", "--", "true")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(str(self.profile.resolve()), result.stderr)
        self.assertIn(str(self.state.resolve()), result.stderr)
        self.assertIn("COMPUTE_STATE", result.stderr)

    def test_jobs_sharing_a_named_resource_wait_even_with_free_cpu_slots(self):
        started = self.state / "first-started"
        release = self.state / "first-release"
        command = ("from pathlib import Path; import time; "
                   f"Path({str(started)!r}).write_text('ready');\n"
                   f"while not Path({str(release)!r}).exists(): time.sleep(0.02)")
        first = self.popen("run", "--class", "moderate", "--where", "local", "--resource", "shared-cache",
                           "--", sys.executable, "-c", command)
        wait_for(started)
        second_started = self.state / "second-started"
        second = self.popen("run", "--class", "moderate", "--where", "local", "--resource", "shared-cache",
                            "--", "touch", str(second_started))
        try:
            status = self.compute("status", "--json")
            self.assertEqual(status.returncode, 0, status.stderr)
            self.assertIn("shared-cache", json.loads(status.stdout)["local"]["resources"])
            self.assertFalse(second_started.exists())
        finally:
            release.touch()
        self.assertEqual(first.wait(timeout=5), 0)
        self.assertEqual(second.wait(timeout=5), 0)
        self.assertTrue(second_started.is_file())

    def test_heavy_job_queues_behind_a_running_one(self):
        first = self.popen("run", "--class", "heavy", "--", "sleep", "2")
        time.sleep(0.8)
        t0 = time.time()
        second = self.compute("run", "--class", "heavy", "--", "echo", "second")
        self.assertEqual(second.returncode, 0)
        self.assertIn("second", second.stdout)
        self.assertIn("queued behind 1 jobs", second.stderr)
        self.assertIn("waited", second.stderr)
        self.assertGreaterEqual(time.time() - t0, 0.8)
        first.wait(timeout=10)

    def test_moderate_allows_two_and_light_is_unlimited(self):
        release = self.state / "release"
        ready = [self.state / f"ready-{i}" for i in range(2)]
        command = ("from pathlib import Path; import sys, time; "
                   "Path(sys.argv[1]).write_text('ready'); end=time.monotonic()+30\n"
                   "while not Path(sys.argv[2]).exists() and time.monotonic()<end: time.sleep(0.02)")
        procs = [self.popen("run", "--class", "moderate", "--", sys.executable, "-c", command,
                            str(marker), str(release)) for marker in ready]
        try:
            for marker in ready:
                wait_for(marker)
            status = json.loads(self.compute("status", "--json").stdout)
            self.assertEqual(sum(1 for h in status["local"]["pools"]["shared"]["holders"] if h), 2)
            third = self.popen("run", "--class", "moderate", "--", "echo", "third")
            light = self.compute("run", "--class", "light", "--", "echo", "light", timeout=10)
            self.assertEqual((light.returncode, light.stdout.strip()), (0, "light"))
            deadline = time.monotonic() + 5
            while not C.list_waiters(str(self.state), "shared") and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertIsNone(third.poll())
            self.assertEqual([w["pid"] for w in C.list_waiters(str(self.state), "shared")], [third.pid])
        finally:
            release.touch()
        out, err = third.communicate(timeout=15)
        self.assertIn("third", out)
        self.assertIn("queued behind 2 jobs", err)
        for p in procs:
            self.assertEqual(p.wait(timeout=10), 0)

    def test_exit_code_and_job_count_reach_the_command(self):
        r = self.compute("run", "--class", "heavy", "--", "sh", "-c", "echo $COMPUTE_JOBS $COMPUTE_CLASS; exit 3")
        self.assertEqual(r.returncode, 3)
        self.assertEqual(r.stdout.split(), ["12", "heavy"])

    def test_without_a_profile_it_schedules_locally_only(self):
        env = {k: v for k, v in self.env.items() if k != "COMPUTE_PROFILE"}
        env["COMPUTE_PROFILE"] = str(self.tmp.name + "/absent.json")
        r = subprocess.run([sys.executable, str(SCRIPT), "run", "--class", "heavy", "--sync", str(self.proj), "--",
                            "sh", "-c", "echo $COMPUTE_HOST $COMPUTE_JOBS"], env=env, capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)  # an explicit profile path that is missing is an error
        env.pop("COMPUTE_PROFILE")
        env["HOME"] = str(self.home)
        r = subprocess.run([sys.executable, str(SCRIPT), "run", "--class", "heavy", "--sync", str(self.proj), "--",
                            "sh", "-c", "echo $COMPUTE_HOST $COMPUTE_JOBS"], env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.split()[0], "local")
        self.assertEqual(int(r.stdout.split()[1]), max(2, (os.cpu_count() or 4) - 2))
        r = subprocess.run([sys.executable, str(SCRIPT), "run", "--class", "heavy", "--where", "anything", "--",
                            "true"], env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn("unknown host", r.stderr)

    def test_state_defaults_to_profile_scratch_and_refuses_a_missing_volume(self):
        scratch = Path(self.tmp.name) / "vol"
        scratch.mkdir()
        env = {k: v for k, v in self.env.items() if k != "COMPUTE_STATE"}
        self.profile.write_text(json.dumps({"scratch": str(scratch), "require_mount": False, "compute": {}}))
        r = subprocess.run([sys.executable, str(SCRIPT), "run", "--class", "heavy", "--", "true"], env=env,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((scratch / ".compute/slots").is_dir())
        self.profile.write_text(json.dumps({"scratch": str(scratch / "missing"), "compute": {}}))
        r = subprocess.run([sys.executable, str(SCRIPT), "run", "--class", "heavy", "--", "true"], env=env,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, C.EXIT_BROKER)
        self.assertIn("unavailable", r.stderr)

    def test_ctrl_c_while_running_releases_the_slot(self):
        p = self.popen("run", "--class", "heavy", "--", "sleep", "60")
        time.sleep(1)
        p.send_signal(signal.SIGINT)
        p.wait(timeout=20)
        self.assertEqual(p.returncode, 128 + signal.SIGINT)
        r = self.compute("run", "--class", "heavy", "--", "true", timeout=10)
        self.assertEqual(r.returncode, 0)
        self.assertNotIn("queued", r.stderr)

    def test_ctrl_c_while_queued_leaves_no_queue_entry(self):
        holder = self.popen("run", "--class", "heavy", "--", "sleep", "3")
        time.sleep(0.8)
        q = self.popen("run", "--class", "heavy", "--", "true")
        time.sleep(0.8)
        q.send_signal(signal.SIGINT)
        q.wait(timeout=10)
        self.assertEqual(q.returncode, 130)
        self.assertEqual(os.listdir(self.state / "queue/shared"), [])
        holder.wait(timeout=10)

    def test_killed_broker_keeps_the_slot_until_the_job_exits(self):
        p = self.popen("run", "--class", "heavy", "--", "sleep", "3")
        time.sleep(0.8)
        p.kill()
        p.wait()
        pool = self.pool("shared", 2)
        self.assertIsNone(pool.try_acquire(2, {}))
        time.sleep(3.5)
        lease = pool.try_acquire(2, {})
        self.assertIsNotNone(lease)
        lease.release()

    # ---- measurement windows -----------------------------------------------

    def test_local_window_blocks_heavy_but_not_light_or_ignored(self):
        self.assertEqual(self.compute("measure", "begin", "--host", "local", "--reason", "t").returncode, 0)
        q = self.popen("run", "--class", "heavy", "--", "echo", "ran")
        time.sleep(1)
        self.assertIsNone(q.poll())
        self.assertEqual(self.compute("run", "--class", "light", "--", "true").returncode, 0)
        self.assertEqual(self.compute("run", "--class", "heavy", "--ignore-measure", "--", "true").returncode, 0)
        self.compute("measure", "end", "--host", "local")
        out, err = q.communicate(timeout=10)
        self.assertIn("ran", out)
        self.assertIn("measurement window", err)

    def test_second_begin_needs_force(self):
        self.assertEqual(self.compute("measure", "begin", "--host", "local").returncode, 0)
        self.assertNotEqual(self.compute("measure", "begin", "--host", "local").returncode, 0)
        self.assertEqual(self.compute("measure", "end", "--host", "local").returncode, 0)

    def test_remote_window_writes_marker_and_parks_remote_jobs(self):
        r = self.compute("measure", "begin", "--host", HOST, "--reason", "bench")
        self.assertEqual(r.returncode, 0, r.stderr)
        marker = self.home / "bench/MEASURING"
        self.assertEqual(json.loads(marker.read_text())["reason"], "bench")
        ok = self.compute("run", "--class", "heavy", "--sync", str(self.proj), "--", "sh", "-c", "echo $COMPUTE_HOST")
        self.assertEqual(ok.stdout.strip(), "local")  # auto never overflows into a measured host
        q = self.popen("run", "--class", "moderate", "--where", HOST, "--sync", str(self.proj), "--", "echo", "remote-ran")
        time.sleep(2)
        self.assertIsNone(q.poll())
        self.compute("measure", "end", "--host", HOST)
        self.assertFalse(marker.exists())
        out, err = q.communicate(timeout=30)
        self.assertIn("remote-ran", out)
        self.assertIn("measurement window", err)

    def test_wait_never_reports_drained_for_an_unreachable_host(self):
        r = self.compute("measure", "begin", "--host", HOST, "--wait", "2", ssh=self.bad)
        self.assertNotIn("host drained", r.stdout)
        self.assertNotEqual(r.returncode, 0)

    def test_pause_commands_come_from_the_profile_and_never_prompt_for_a_password(self):
        self.write_profile({"hosts": {HOST: {"python": sys.executable, "measure_marker": "~/bench/MEASURING",
                                              "pause_commands": [["sudo", "svc", "stop", "a,b"]],
                                              "resume_commands": [["sudo", "-n", "svc", "start", "a,b"]]}}})
        rule = self.compute("measure", "sudoers", "--host", HOST).stdout
        self.assertIn("NOPASSWD: svc stop a\\,b, \\\n  svc start a\\,b", rule)
        shown = self.compute("measure", "begin", "--host", HOST).stdout
        self.assertIn("sudo -n svc stop", shown)
        self.compute("measure", "end", "--host", HOST)

    # ---- remote execution ---------------------------------------------------

    def test_partial_source_transfer_never_starts_the_job_or_a_local_retry(self):
        stub = Path(self.tmp.name) / "rsync"
        stub.write_text('#!/bin/sh\nexit "$TRANSFER_STATUS"\n')
        stub.chmod(0o755)
        self.env["PATH"] = str(stub.parent) + os.pathsep + self.env["PATH"]
        for code in (23, 24):
            with self.subTest(code=code):
                self.env["TRANSFER_STATUS"] = str(code)
                r = self.compute("run", "--class", "moderate", "--where", HOST, "--sync", str(self.proj),
                                 "--", "echo", "started")
                self.assertEqual(r.returncode, C.EXIT_BROKER, r.stderr)
                self.assertIn(str(code), r.stderr)
                self.assertNotIn("started", r.stdout)
                self.assertEqual(self.pool("shared", 4, remote=True).free_units(), 4)
                self.assertFalse((self.state / "sync-times.json").exists())

    def test_sync_omits_private_files_and_external_links_in_a_reused_job_directory(self):
        job = self.home / "compute/jobs/work/myproj"
        job.mkdir(parents=True)
        for rel in (".env", "src/.env.production", ".env.local", ".local/user"):
            for root in (self.proj, job):
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("private fixture")
        (self.proj / ".env.example").write_text("sample")
        (self.proj / "src/.env.template").write_text("sample")
        (self.proj / "inside").symlink_to("src/a.txt")
        (self.proj / "outside").symlink_to(self.profile)
        r = self.compute("run", "--class", "moderate", "--where", HOST, "--sync", str(self.proj), "--",
                         "sh", "-c", "cat .env.example src/.env.template inside")
        self.assertEqual((r.returncode, r.stdout), (0, "samplesamplea"), r.stderr)
        for rel in (".env", "src/.env.production", ".env.local", ".local", "outside"):
            self.assertFalse(os.path.lexists(job / rel), rel)

    def test_artifact_failure_reports_delivery_separately_and_never_replays(self):
        for code in (0, 7):
            with self.subTest(code=code):
                r = self.compute("run", "--class", "moderate", "--where", HOST, "--sync", str(self.proj),
                                 "--artifacts", "missing.json", "built.txt", "--", "sh", "-c",
                                 f"echo $COMPUTE_HOST; echo artifact > built.txt; exit {code}")
                self.assertEqual(r.returncode, code or C.EXIT_BROKER, r.stderr)
                self.assertIn("missing.json", r.stderr)
                self.assertEqual(r.stdout.splitlines(), [HOST])
                self.assertEqual((self.proj / "built.txt").read_text(), "artifact\n")

    def test_partial_download_after_success_never_replays_the_job(self):
        stub = Path(self.tmp.name) / "rsync"
        stub.write_text('#!/bin/sh\ncase " $* " in *" --files-from=- "*) exit 23 ;; esac\n'
                        'exec "$REAL_RSYNC" "$@"\n')
        stub.chmod(0o755)
        self.env["REAL_RSYNC"] = shutil.which("rsync")
        self.env["PATH"] = str(stub.parent) + os.pathsep + self.env["PATH"]
        r = self.compute("run", "--class", "moderate", "--where", HOST, "--sync", str(self.proj),
                         "--artifacts", "built.txt", "--", "sh", "-c", "echo $COMPUTE_HOST; echo ok > built.txt")
        self.assertEqual(r.returncode, C.EXIT_BROKER, r.stderr)
        self.assertIn("rsync exit 23", r.stderr)
        self.assertEqual(r.stdout.splitlines(), [HOST])
        self.assertFalse((self.proj / "built.txt").exists())

    def test_artifacts_dir_keeps_relative_paths_outside_the_checkout(self):
        dest = Path(self.tmp.name) / "returns"
        r = self.compute("run", "--class", "moderate", "--where", HOST, "--sync", str(self.proj),
                         "--artifacts-dir", str(dest), "--artifacts", "reports/result.txt", "--",
                         "sh", "-c", "mkdir -p reports && echo $COMPUTE_JOBS > reports/result.txt")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((dest / "reports/result.txt").read_text(), "4\n")
        self.assertFalse((self.proj / "reports").exists())

    def test_stale_and_external_artifacts_are_not_delivered(self):
        job = self.home / "compute/jobs/work/myproj"
        (job / "reports").mkdir(parents=True)
        (job / "reports/stale").write_text("prior run")
        dest = Path(self.tmp.name) / "returns"
        r = self.compute("run", "--class", "moderate", "--where", HOST, "--sync", str(self.proj),
                         "--artifacts-dir", str(dest), "--artifacts", "reports/stale", "outside/profile.json",
                         "--", "ln", "-s", self.tmp.name, "outside")
        self.assertEqual(r.returncode, C.EXIT_BROKER, r.stderr)
        self.assertFalse((dest / "reports/stale").exists())
        self.assertFalse((dest / "outside/profile.json").exists())

    def test_local_job_also_delivers_into_the_requested_directory(self):
        dest = Path(self.tmp.name) / "returns"
        r = self.compute("run", "--class", "light", "--where", "local", "--sync", str(self.proj),
                         "--artifacts-dir", str(dest), "--artifacts", "src/a.txt", "--",
                         "sh", "-c", 'echo changed > "$1"', "sh", str(self.proj / "src/a.txt"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((dest / "src/a.txt").read_text(), "changed\n")

    def test_artifact_paths_are_checked_before_running(self):
        for opts in (["--artifacts", "a"], ["--sync", str(self.proj), "--artifacts", "../a"],
                     ["--sync", str(self.proj), "--artifacts", "/a"]):
            with self.subTest(opts=opts):
                r = self.compute("run", "--class", "moderate", "--where", HOST, *opts, "--", "echo", "started")
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertNotIn("started", r.stdout)

    def test_remote_run_syncs_sets_env_returns_artifacts_and_the_exit_code(self):
        env_dir = self.home / "compute/env"
        env_dir.mkdir(parents=True)
        (env_dir / "work.sh").write_text("export FROM_ENV_FILE=yes\n")
        script = ("import os,sys; print(os.getcwd()); print(os.environ['COMPUTE_JOBS'], os.environ['CARGO_TARGET_DIR']);"
                  "print(sorted(os.listdir('.'))); open('built.txt','w').write('artifact');"
                  "print(os.environ.get('FROM_ENV_FILE')); sys.exit(4)")
        r = self.compute("run", "--class", "heavy", "--where", HOST, "--sync", str(self.proj), "--artifacts", "built.txt",
                         "--", sys.executable, "-c", script)
        self.assertEqual(r.returncode, 4, r.stderr)
        lines = r.stdout.splitlines()
        self.assertTrue(lines[0].endswith("/compute/jobs/work/myproj"))
        jobs, target = lines[1].split()
        self.assertEqual(jobs, "14")
        self.assertTrue(target.endswith("/compute/cargo/work/myproj"))
        self.assertIn("src", lines[2])
        self.assertNotIn("target", lines[2])
        self.assertNotIn(".git", lines[2])
        self.assertEqual(lines[3], "yes")
        self.assertEqual((self.proj / "built.txt").read_text(), "artifact")

    def test_remote_arguments_survive_quoting(self):
        r = self.compute("run", "--class", "moderate", "--where", HOST, "--sync", str(self.proj), "--",
                         sys.executable, "-c", "import sys; print(sys.argv[1:])", "a b", "$HOME", "it's")
        self.assertEqual(r.stdout.strip(), "['a b', '$HOME', \"it's\"]")

    def test_compute_sync_file_can_keep_part_of_an_excluded_directory(self):
        (self.proj / ".env.example").write_text("project-private")
        (self.proj / ".compute-sync").write_text("- .env*\n+ .git/\n+ .git/HEAD\n- .git/**\n")
        r = self.compute("run", "--class", "moderate", "--where", HOST, "--sync", str(self.proj), "--",
                         sys.executable, "-c", "import os; print(sorted(os.listdir('.git')))")
        self.assertEqual(r.stdout.strip(), "['HEAD']")
        self.assertFalse((self.home / "compute/jobs/work/myproj/.env.example").exists())

    def test_profile_selects_remote_root_env_dir_and_path(self):
        self.write_profile({"hosts": {HOST: {"python": sys.executable, "root": "~/jobs-root", "env_dir": "~/envs",
                                              "path_prepend": ["/opt/custom/bin"]}}})
        (self.home / "envs").mkdir()
        (self.home / "envs/work.sh").write_text("export FROM_PROFILE_ENV=1\n")
        legacy_helper = self.home / "jobs-root/bin/compute.py"
        legacy_helper.parent.mkdir(parents=True)
        previous = legacy_helper.with_name("compute-resources-v1.py")
        previous.write_text("running helper")
        legacy_helper.write_text("# helper used by older clients\n")
        r = self.compute("run", "--class", "moderate", "--where", HOST, "--sync", str(self.proj), "--",
                         sys.executable, "-c",
                         "import os; print(os.getcwd()); print(os.environ['PATH'].split(':')[0], os.environ.get('FROM_PROFILE_ENV'))")
        lines = r.stdout.splitlines()
        self.assertTrue(lines[0].endswith("/jobs-root/jobs/work/myproj"), r.stderr)
        self.assertEqual(lines[1], "/opt/custom/bin 1")
        self.assertEqual(legacy_helper.read_text(), "# helper used by older clients\n")
        self.assertEqual(previous.read_text(), "running helper")
        self.assertEqual(legacy_helper.with_name("compute-resources-v2.py").read_bytes(), SCRIPT.read_bytes())

    def test_auto_overflows_only_a_synced_job_when_local_slots_are_busy(self):
        holder = self.popen("run", "--class", "heavy", "--", "sleep", "4")
        time.sleep(0.8)
        r = self.compute("run", "--class", "heavy", "--sync", str(self.proj), "--", "sh", "-c", "echo $COMPUTE_HOST")
        self.assertEqual(r.stdout.strip(), HOST)
        local = self.compute("run", "--class", "heavy", "--", "sh", "-c", "echo $COMPUTE_HOST")
        self.assertEqual(local.stdout.strip(), "local")
        self.assertIn("queued behind 1 jobs", local.stderr)
        holder.wait(timeout=10)

    def test_a_job_running_remotely_does_not_block_the_local_queue(self):
        holder = self.popen("run", "--class", "heavy", "--", "sleep", "3")
        time.sleep(0.8)
        x = self.popen("run", "--class", "heavy", "--sync", str(self.proj), "--", "sleep", "6")  # overflows
        time.sleep(2)
        t0 = time.time()
        y = self.compute("run", "--class", "heavy", "--", "echo", "y", timeout=30)
        holder.wait(timeout=10)
        self.assertEqual((y.returncode, y.stdout.strip()), (0, "y"))
        self.assertLess(time.time() - t0, 5.5)
        self.assertIsNone(x.poll())
        x.wait(timeout=20)

    def test_remote_slots_hold_two_heavy_jobs_and_wait_status_is_not_repeated(self):
        jobs = [self.popen("run", "--class", "heavy", "--where", HOST, "--sync", str(self.proj), "--name", f"d{i}",
                           "--", "sleep", "3") for i in range(2)]
        holder = self.popen("run", "--class", "heavy", "--", "sleep", "3")
        time.sleep(2)
        pools = json.loads(self.compute("status", "--json").stdout)["hosts"][HOST]["pools"]["shared"]
        self.assertEqual(pools["free"], 0)
        q = self.compute("run", "--class", "heavy", "--sync", str(self.proj), "--", "true", timeout=30)
        self.assertLessEqual(q.stderr.count("queued behind"), 1)
        self.assertLessEqual(q.stderr.count("slots busy"), 1)
        for p in jobs + [holder]:
            p.wait(timeout=15)

    def test_unreachable_host_falls_back_to_the_local_queue_unless_forbidden(self):
        r = self.compute("run", "--class", "heavy", "--where", HOST, "--sync", str(self.proj), "--",
                         "sh", "-c", "echo $COMPUTE_HOST", ssh=self.bad)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "local"))
        self.assertIn("unreachable", r.stderr)
        r = self.compute("run", "--class", "heavy", "--where", HOST, "--no-fallback", "--sync", str(self.proj), "--",
                         "true", ssh=self.bad)
        self.assertEqual(r.returncode, C.EXIT_BROKER)
        status = self.compute("status", ssh=self.bad)
        self.assertEqual(status.returncode, 0)
        self.assertIn("unreachable", status.stdout)

    def test_ctrl_c_stops_the_remote_job_and_frees_its_units(self):
        pidfile = Path(self.tmp.name) / "pid"
        p = self.popen("run", "--class", "heavy", "--where", HOST, "--sync", str(self.proj), "--",
                       "sh", "-c", f"echo $$ > {pidfile}; sleep 120")
        pid = int(wait_for(pidfile))
        p.send_signal(signal.SIGINT)
        p.wait(timeout=30)
        self.assertEqual(p.returncode, 128 + signal.SIGINT)
        end = time.time() + 10
        while C.pid_alive(pid) and time.time() < end:
            time.sleep(0.1)
        self.assertFalse(C.pid_alive(pid))
        self.assertEqual(self.pool("shared", 4, remote=True).free_units(), 4)

    def test_a_dead_client_connection_stops_the_remote_job(self):
        pidfile = Path(self.tmp.name) / "pid2"
        p = self.popen("run", "--class", "moderate", "--where", HOST, "--sync", str(self.proj), "--",
                       "sh", "-c", f"echo $$ > {pidfile}; sleep 120")
        pid = int(wait_for(pidfile))
        p.kill()  # no client-side cleanup runs; the helper must notice the closed stdin itself
        end = time.time() + 10
        while C.pid_alive(pid) and time.time() < end:
            time.sleep(0.1)
        self.assertFalse(C.pid_alive(pid))


class BundleCarriesComputeSettings(ComputeCase):
    def test_a_bundle_built_with_a_private_profile_schedules_with_its_settings(self):
        spec = importlib.util.spec_from_file_location("dsstack_cli", ROOT / "scripts/dsstack.py")
        ds = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ds)
        policy = Path(self.tmp.name) / "policy"
        policy.mkdir()
        (policy / "resource-profile.json").write_text(json.dumps({"compute": {
            "local": {"slots": {"shared": 3}}, "hosts": {HOST: {"python": sys.executable}}}}))
        dest = Path(self.tmp.name) / "bundle"
        ds.bundle(ROOT, dest, policy, apply=True)
        env = {k: v for k, v in self.env.items() if k != "COMPUTE_PROFILE"}
        env["COMPUTE_SSH"] = self.bad
        out = subprocess.run([sys.executable, "-B", str(dest / "skills/ds-resources/scripts/compute.py"), "status", "--json"],
                             env=env, capture_output=True, text=True)
        status = json.loads(out.stdout)
        self.assertEqual(status["local"]["pools"]["shared"]["units"], 3)
        self.assertEqual(list(status["hosts"]), [HOST])
        self.assertTrue(status["hosts"][HOST]["unreachable"])


def snap(name, load, cpus, speed=1.0, free=6, units=6, arch="arm64", recent=0.0, reserve=0, measuring=None, down=False,
         jobs=None, local=None):
    """A host snapshot with pinned numbers, as the planner sees it."""
    jobs = jobs or ({"heavy": 10, "moderate": 4, "light": 2} if name == "local" else {"heavy": 12, "moderate": 6, "light": 2})
    return {"name": name, "local": name == "local" if local is None else local, "down": down, "cpus": cpus, "load1": load,
            "recent_threads": recent, "norm_load": (load + recent) / cpus, "arch": arch, "speed": speed,
            "speed_source": "profile", "pools": {"shared": {"units": units, "free": free}}, "running": [],
            "measuring": measuring, "max_norm_load": None, "reserve": reserve, "jobs": jobs,
            "classes": {"heavy": ["shared", 2], "moderate": ["shared", 1]}}


def rank(snaps, cls="moderate", latency=None, arch="any", work=None, sync=None, bal=None):
    bal = bal or C.default_balance()
    latency = latency or ("batch" if cls == "heavy" else "interactive")
    job = {"class": cls, "latency": latency, "arch": arch, "work": work or bal["work_seconds"][cls], "sync": sync or {}}
    return C.rank_hosts(job, snaps, bal)


def first(result):
    return result["order"][0]["host"] if result["order"] else None



class HiddenRunnerTests(ComputeCase):
    def setUp(self):
        super().setUp()
        self.sources = {"orgs/acme": ["linux-1", "linux-2"], "repos/acme/site": ["site"]}
        self.write_profile({"hosts": {HOST: {"ci_units": 2, "ci_min_units": 2,
                                              "github_runners": self.sources, "slots": {"shared": 7}}}})
        self.cfg = C.load_config(str(self.profile))
        self.facts = {"cpus": 16, "pools": {"shared": {"units": 7, "free": 5}}, "ci_workers": []}

    def snapshot(self, runners):
        def api(args, **kw):
            scope = args[-1].split("/actions/")[0]
            if scope not in runners:
                raise subprocess.TimeoutExpired("gh", 3)
            return subprocess.CompletedProcess(args, 0, json.dumps({"runners": runners[scope]}))
        with patch.object(C.Remote, "probe", return_value=self.facts), patch.object(C.subprocess, "run", api):
            return C.remote_snapshot(self.cfg, HOST, str(self.state), {})

    def test_hidden_workers_hold_back_heavy_only_and_do_not_count_windows_twice(self):
        host = self.snapshot({"orgs/acme": [{"name": n, "busy": True} for n in ("linux-1", "linux-2", "windows")],
                              "repos/acme/site": [{"name": "site", "busy": False}]})
        self.assertEqual((host["ci_workers"], host["ci_reserved"], host["ci_unknown"]), (2, 4, 0))
        self.assertIsNone(first(rank([host], "heavy")))
        self.assertEqual(first(rank([host], "moderate")), HOST)

    def test_idle_floor_allows_development_and_uses_shared_cache(self):
        host = self.snapshot({scope: [{"name": n, "busy": False} for n in names]
                              for scope, names in self.sources.items()})
        self.assertEqual((host["ci_workers"], host["ci_reserved"]), (0, 2))
        self.assertEqual(first(rank([host], "heavy")), HOST)
        self.assertEqual(self.snapshot({})["ci_unknown"], 0)
        with patch.object(C.time, "time", return_value=time.time() + 60):
            stale = self.snapshot({})
        self.assertEqual((stale["ci_workers"], stale["ci_unknown"], stale["ci_reserved"]), (0, 3, 6))
        self.assertIsNone(first(rank([stale], "moderate")))

    def test_missing_runner_and_failed_scope_are_reserved_without_duplicating_visible_worker(self):
        self.facts["ci_workers"] = ["visible"]
        host = self.snapshot({"orgs/acme": [{"name": "linux-1", "busy": True}]})
        self.assertEqual((host["ci_workers"], host["ci_unknown"], host["ci_reserved"]), (1, 2, 6))

    def test_invalid_runner_configuration_is_rejected(self):
        for change in ({"ci_min_units": -1}, {"github_runners": {"orgs/a/other": ["runner"]}},
                       {"github_runners": {"orgs/a": ["runner", "runner"]}}):
            self.write_profile({"hosts": {HOST: {"ci_units": 2, **change}}})
            with self.assertRaises(SystemExit):
                C.load_config(str(self.profile))


class AdmissionTests(unittest.TestCase):
    def test_runner_pressure_reduces_available_capacity_without_stopping_workers(self):
        machine = C.default_machine({"ci_units": 2, "adaptive": True})
        facts = {"cpus": 16, "ci_workers": ["runner 1", "runner 2"]}
        pools = {"shared": {"units": 7, "free": 5}}
        host = C.build_snapshot("mbp", machine, facts, pools, [], None, C.default_config(), {})
        self.assertIsNone(first(rank([host], "heavy")))
        self.assertEqual(first(rank([host], "moderate")), "mbp")
        self.assertEqual(pools["shared"]["free"], 5)

    def test_wait_for_fast_host_is_bounded_and_respects_architecture(self):
        a = snap("local", 2, 12, free=0)
        a["running"] = [{"start": time.time(), "expected": 20, "weight": 2, "pool": "shared"}]
        b = snap("mbp", 12, 16, speed=0.45, arch="x86_64")
        job = {"work": 300, "class": "heavy", "latency": "interactive", "arch": "any", "sync": {}}
        bal = dict(C.default_balance(), wait_seconds=45)
        self.assertIsNone(first(C.rank_hosts(job, [a, b], bal)))
        self.assertEqual(first(C.rank_hosts(dict(job, arch="x86_64"), [a, b], bal)), "mbp")
        self.assertEqual(first(C.rank_hosts(dict(job, waited=46), [a, b], bal)), "mbp")
        a["running"][0]["expected"] = 600
        self.assertEqual(first(C.rank_hosts(job, [a, b], bal)), "mbp")

    def test_urgent_job_can_pass_batch_but_an_aged_job_keeps_its_turn(self):
        with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as root:
            early = C.Waiter(root, "shared", {"since": time.time(), "priority": "background"})
            late = C.Waiter(root, "shared", {"since": time.time(), "priority": "immediate"})
            try:
                self.assertEqual(late.ahead(), 0)
                self.assertEqual(early.ahead(), 1)
                early.update(since=time.time() - 1800)
                self.assertEqual(late.ahead(), 1)
                self.assertEqual(early.ahead(), 0)
            finally:
                early.close()
                late.close()


    def test_adaptive_ranking_penalizes_pressure_even_with_a_warm_history(self):
        a = snap("local", 48, 12)
        b = snap("mbp", 0, 16, speed=0.45)
        job = {"class": "moderate", "latency": "interactive", "arch": "any", "work": 45,
               "sync": {}, "predictions": {"local": 40, "mbp": 55}}
        self.assertEqual(first(C.rank_hosts(job, [a, b], C.default_balance())), "mbp")

    def test_memory_pressure_reduces_new_work_and_critical_blocks(self):
        m = C.default_machine({"adaptive": True}, local=True)
        def sample(level):
            return C.build_snapshot("local", m, {"cpus": 8, "memory_pressure": level},
                                    {"shared": {"units": 4, "free": 4}}, [], None, C.default_config(), {})
        self.assertIsNone(first(rank([sample("critical")], "heavy")))
        self.assertLess(sample("warning")["jobs"]["heavy"], sample("normal")["jobs"]["heavy"])
        self.assertEqual(first(rank([sample("normal")], "heavy")), "local")


class PortableChecks(ComputeCase):
    def setUp(self):
        super().setUp()
        self.repo = self.home / "Workspaces/org/example"
        self.repo.mkdir(parents=True)
        self.git("init", "-q")
        (self.repo / ".gitignore").write_text(".scratch.json\n.cargo/\n")
        (self.repo / "src").mkdir()
        (self.repo / "src/ok").write_text("tracked")
        self.git("add", ".")
        (self.repo / ".scratch.json").write_text("ignored")
        (self.repo / ".cargo").mkdir()
        (self.repo / ".cargo/config.toml").write_text("ignored")
        self.cmd = ["sh", "-c", 'echo "$COMPUTE_HOST"; cat src/ok; test ! -e .scratch.json && test ! -e .cargo']
        self.configure()
        self.set_loads(60, 0)

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True)

    def configure(self, tools=None):
        self.write_profile({"hosts": {HOST: {"python": sys.executable}},
                            "portable_checks": [{"root": "~/Workspaces/org/example", "argv": self.cmd,
                                                 "tools": tools or []}]})

    def launch(self, *opts, command=None):
        return subprocess.run([sys.executable, str(SCRIPT), "run", "--class", "moderate", *opts,
                               "--", *(command or self.cmd)], cwd=self.repo, env=self.env,
                              text=True, capture_output=True, timeout=15)

    def test_registered_check_can_overflow_without_transferring_host_config(self):
        r = self.launch()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), HOST + "\ntracked")
        original = (self.repo / "src/ok").stat().st_mtime_ns
        (self.repo / "src/ok").write_text("updated")
        os.utime(self.repo / "src/ok", ns=(original, original))
        self.git("rm", "-q", "-f", ".gitignore")
        (self.repo / ".git/info/exclude").write_text(".scratch.json\n.cargo/\n")
        r = self.launch()
        self.assertEqual(r.stdout.strip(), HOST + "\nupdated", r.stderr)
        mirror, = (self.home / "compute/jobs/example").glob("tracked-*")
        self.assertFalse((mirror / ".gitignore").exists())
        row = json.loads(self.compute("history", "--json").stdout)[0]
        self.assertEqual(row["project"], "example")

    def test_never_promotes_pins_other_commands_or_unknown_inputs(self):
        for opts, cmd in [(("--where", "local"), None), ((), self.cmd + ["extra"])]:
            r = self.launch("--dry-run", *opts, command=cmd)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertNotIn(HOST, r.stdout)
        (self.repo / "new.py").write_text("new")
        r = self.launch("--dry-run")
        self.assertNotIn(HOST, r.stdout)
        self.assertIn("untracked", r.stderr)
        self.git("add", "new.py")
        (self.repo / ".env").write_text("private")
        self.git("add", ".env")
        self.assertNotIn(HOST, self.launch("--dry-run").stdout)

    def test_prerequisites_and_route_reason_are_visible_without_running(self):
        self.configure(["unavailable-check-tool"])
        r = self.launch("--dry-run")
        self.assertIn("missing unavailable-check-tool", r.stdout)
        self.assertIn("tracked", r.stdout)
        self.assertIn("no sync", self.launch("--dry-run", command=["true"]).stdout)
        self.assertIn("pinned", self.launch("--where", "local", "--dry-run").stdout)
        self.assertFalse((self.home / "compute/jobs/example").exists())

    def test_linked_or_unregistered_sources_stay_local(self):
        (self.repo / "src/ok").unlink()
        (self.repo / "src/ok").symlink_to(self.profile)
        self.assertNotIn(HOST, self.launch("--dry-run").stdout)
        self.write_profile({"hosts": {HOST: {"python": sys.executable}}})
        self.assertNotIn(HOST, self.launch("--dry-run").stdout)

    def test_nested_worktree_keeps_the_project_name_for_reports(self):
        root = self.home / "Workspaces/voicebox/.worktrees/ui"
        root.mkdir(parents=True)
        (root / ".git").write_text("gitdir: ../../.git/worktrees/ui\n")
        (root.parents[1] / ".git/worktrees/ui").mkdir(parents=True)
        r = subprocess.run([sys.executable, str(SCRIPT), "run", "--class", "moderate", "--", "true"],
                           cwd=root, env=self.env, text=True, capture_output=True, timeout=10)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(self.compute("history", "--json").stdout)[0]["project"], "voicebox")


class AdoptionTests(ComputeCase):
    def test_caps_worker_pools_on_both_hosts_after_environment_setup(self):
        self.write_profile({"hosts": {HOST: {"python": sys.executable, "jobs": {"moderate": 4}}},
                            "job_limits": {"myproj": {"EXAMPLE_WORKERS": 3}}})
        self.env.update(CARGO_BUILD_JOBS="99", RUST_TEST_THREADS="1", RAYON_NUM_THREADS="0", VITEST_MAX_WORKERS="99")
        envdir = self.home / "compute/env"
        envdir.mkdir(parents=True)
        (envdir / "default.sh").write_text("export CARGO_BUILD_JOBS=16 COMPUTE_JOBS=30 EXAMPLE_WORKERS=8\n")
        for host in ("local", HOST):
            r = self.compute("run", "--class", "moderate", "--where", host, "--sync", str(self.proj),
                             "--", "sh", "-c", 'echo "$COMPUTE_JOBS $CARGO_BUILD_JOBS $RUST_TEST_THREADS '
                             '$RAYON_NUM_THREADS $EXAMPLE_WORKERS $VITEST_MAX_WORKERS"')
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout.strip(), "4 4 1 4 3 4")
        r = self.compute("run", "--class", "moderate", "--where", "local", "--", "sh", "-c",
                         'echo "$EXAMPLE_WORKERS"')
        self.assertEqual(r.stdout.strip(), "")

    def test_project_and_workload_labels_do_not_record_arguments(self):
        for flag in ("private-one", "private-two"):
            r = self.compute("run", "--class", "moderate", "--where", "local", "--sync", str(self.proj / "src"),
                             "--", "sh", "-c", "true", flag)
            self.assertEqual(r.returncode, 0, r.stderr)
        rows = json.loads(self.compute("history", "--json").stdout)
        self.assertEqual([row["project"] for row in rows], ["myproj", "myproj"])
        self.assertNotEqual(rows[0]["workload"], rows[1]["workload"])
        for row in rows:
            self.assertRegex(row["workload"], r"^sh-[0-9a-f]{16}$")
        self.assertTrue(C.workload_label(["cargo", "test", "private"]).startswith("cargo-test-"))
        self.assertNotIn("private", C.workload_label(["/private/binary", "private"]))

    def test_checks_direct_tools_before_sync(self):
        (self.home / "compute/env").mkdir(parents=True)
        (self.home / "compute/env/default.sh").write_text("export PATH=/nonexistent\n")
        r = self.compute("run", "--class", "moderate", "--where", HOST, "--sync", str(self.proj),
                         "--dry-run", "--", "cargo", "test")
        self.assertIn("missing cargo", r.stderr + r.stdout)
        self.assertFalse((self.home / "compute/jobs/work/myproj").exists())

    def test_invalid_job_limit_is_rejected(self):
        for key, value in (("PATH", 2), ("TEST_JOBS", 0), ("TEST_JOBS", True)):
            self.write_profile({"job_limits": {"myproj": {key: value}}})
            self.assertIn("job_limits", self.compute("status").stderr)


class SchedulingTests(ComputeCase):
    def test_reserve_is_enforced_at_final_slot_acquisition(self):
        pool = self.pool("shared", 4)
        first = pool.try_acquire(2, {"id": "one"}, reserve=1)
        self.assertIsNotNone(first)
        try:
            self.assertIsNone(pool.try_acquire(2, {"id": "two"}, reserve=1))
            third = pool.try_acquire(1, {"id": "three"}, reserve=1)
            self.assertIsNotNone(third)
            third.release()
        finally:
            first.release()

    def test_adaptive_command_respects_thread_limit(self):
        self.write_profile({"local": {"adaptive": True}})
        self.set_loads(9, 0)
        r = self.compute("run", "--class", "heavy", "--", "sh", "-c", "echo $COMPUTE_JOBS")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "3")

    def test_dry_run_does_not_execute_or_sync(self):
        result = self.home / "unexpected"
        r = self.compute("run", "--class", "heavy", "--dry-run", "--sync", str(self.proj),
                         "--", "touch", str(result))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("local", r.stdout)
        self.assertFalse(result.exists())
        self.assertFalse((self.home / "compute/jobs").exists())

    def test_history_is_private_and_workload_specific(self):
        cmd = ("run", "--class", "moderate", "--workload", "unit", "--project", "example")
        for code in (0, 0, 0, 7):
            r = self.compute(*cmd, "--", "sh", "-c", "exit " + str(code), "private-argument")
            self.assertEqual(r.returncode, code, r.stderr)
        r = self.compute("history", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("private-argument", r.stdout)
        rows = json.loads(r.stdout)
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0]["project"], "example")
        self.assertEqual(rows[0]["rc"], 7)
        self.assertIn("history", self.compute(*cmd, "--dry-run", "--", "true").stdout)
        self.assertNotIn("history", self.compute(*cmd, "--dry-run", "--expect", "25", "--", "true").stdout)

    def test_remote_timing_and_preflight_respect_project_environment(self):
        env_dir = self.home / "compute/env"
        env_dir.mkdir(parents=True)
        (env_dir / "default.sh").write_text('test "$COMPUTE_DIRNAME" = myproj || exit 1\n')
        (env_dir / "sample.sh").write_text('export PATH="$HOME/my-tools:$PATH"\n')
        tool = self.home / "my-tools/broker-helper"
        tool.parent.mkdir()
        tool.write_text('#!/bin/sh\necho "$COMPUTE_HOST:$COMPUTE_JOBS"\n')
        tool.chmod(0o755)
        self.write_profile({"hosts": {HOST: {"python": sys.executable, "adaptive": True}}})
        self.set_loads(0, 13)
        r = self.compute("run", "--class", "heavy", "--sync", str(self.proj), "--project", "sample",
                         "--require-tool", "broker-helper", "--where", HOST, "--", "broker-helper")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "builder:3")
        row = json.loads(self.compute("history", "--json").stdout)[0]
        self.assertEqual(row["host"], HOST)
        self.assertEqual(row["threads"], 3)
        self.assertGreater(row["sync"], 0)

    def test_verified_resync_updates_equal_size_and_timestamp(self):
        args = ("run", "--class", "moderate", "--sync", str(self.proj), "--where", HOST)
        original = self.proj / "src/a.txt"
        stamp = int(original.stat().st_mtime)
        os.utime(original, (stamp, stamp))
        initial = self.compute(*args, "--", "cat", "src/a.txt")
        self.assertEqual(initial.stdout, "a", initial.stderr)
        original.write_text("b")
        os.utime(original, (stamp, stamp))
        result = self.compute(*args, "--checksum", "--", "cat", "src/a.txt")
        self.assertEqual(result.stdout, "b", result.stderr)

    def test_priority_aging_releases_batch_reserve(self):
        self.write_profile({"local": {"interactive_reserve": 2, "slots": {"shared": 2}},
                            "hosts": {HOST: {"python": sys.executable}}})
        a, b = snap("local", 1, 12, reserve=2, free=2), snap("mbp", 1, 16, free=0)
        job = {"work": 120, "class": "heavy", "latency": "batch", "arch": "any",
               "sync": {}, "waited": 900, "priority": "overnight"}
        self.assertEqual(first(C.rank_hosts(job, [a, b], C.default_balance())), "local")
        b["measuring"] = a["measuring"] = {"reason": "benchmark"}
        self.assertIsNone(first(C.rank_hosts(job, [a, b], C.default_balance())))

    def test_history_error_preserves_exit_code(self):
        (self.state / "history.sqlite3").write_text("not a database")
        r = self.compute("run", "--class", "moderate", "--", "sh", "-c", "exit 11")
        self.assertEqual(r.returncode, 11, r.stderr)
        self.assertIn("history unavailable", r.stderr)

    def test_usage_distinguishes_wait_and_runtime(self):
        r = self.compute("run", "--class", "moderate", "--project", "a", "--", "true")
        self.assertEqual(r.returncode, 0, r.stderr)
        report = self.compute("usage", "--json", "--project", "a")
        self.assertEqual(report.returncode, 0, report.stderr)
        row = json.loads(report.stdout)[0]
        self.assertEqual((row["jobs"], row["failures"], row["host"]), (1, 0, "local"))
        self.assertIn("p95_queue", row)
        self.assertIn("median_total", row)

    def test_missing_remote_tool_does_not_transfer_or_execute(self):
        r = self.compute("run", "--class", "moderate", "--where", HOST, "--sync", str(self.proj),
                         "--require-tool", "absent-test-tool-873", "--", "echo", "BAD")
        self.assertEqual(r.returncode, 125, r.stderr)
        self.assertIn("absent-test-tool-873", r.stderr)
        self.assertNotIn("BAD", r.stdout)
        self.assertFalse((self.home / "compute/jobs").exists())


class PlacementTests(unittest.TestCase):
    """The ranking function with fake loads: M2 = speed 1.0 per core, the older Intel host = 0.45 per thread."""

    def test_busy_but_less_loaded_fast_host_beats_a_swamped_slow_one(self):
        r = rank([snap("local", 15, 12), snap("mbp", 100, 16, speed=0.45, free=4, units=4)], "heavy")
        self.assertEqual(first(r), "local")

    def test_idle_hosts_tie_goes_to_the_faster_local_machine(self):
        for cls in ("moderate", "heavy"):
            r = rank([snap("local", 0, 12), snap("mbp", 0, 16, speed=0.45, free=4, units=4)], cls)
            self.assertEqual(first(r), "local")

    def test_slow_host_gets_work_only_when_it_finishes_sooner(self):
        slow_idle = snap("mbp", 0, 16, speed=0.45, free=4, units=4)
        self.assertEqual(first(rank([snap("local", 60, 12), slow_idle])), "mbp")      # local swamped
        self.assertEqual(first(rank([snap("local", 14, 12), slow_idle])), "local")    # local merely busy

    def test_small_jobs_pay_the_sync_cost(self):
        local, remote = snap("local", 20, 12), snap("mbp", 0, 16, speed=0.45, free=4, units=4)
        tiny = rank([local, remote], "light", work=5, sync={"mbp": 10})
        self.assertEqual(first(tiny), "local")
        free_sync = rank([local, remote], "light", work=5, sync={"mbp": 0.1})
        self.assertGreater(free_sync["order"][0]["finish"], 0)
        big = rank([snap("local", 40, 12), remote], "moderate", work=300, sync={"mbp": 10})
        self.assertEqual(first(big), "mbp")

    def test_batch_work_keeps_off_the_interactive_reserve_but_interactive_does_not(self):
        local = snap("local", 3, 12, free=3, reserve=2)  # a heavy job (2 units) would leave 1 < reserve
        remote = snap("mbp", 0, 16, speed=0.45, free=4, units=4)
        self.assertEqual(first(rank([local, remote], "heavy", latency="batch")), "mbp")
        self.assertEqual(first(rank([local, remote], "heavy", latency="interactive")), "local")
        self.assertEqual(first(rank([snap("local", 3, 12, free=6, reserve=2), remote], "heavy", latency="batch")), "local")

    def test_reserve_is_waived_when_the_other_host_is_far_slower_or_absent(self):
        local = snap("local", 3, 12, free=3, reserve=2)
        crawling = snap("mbp", 400, 16, speed=0.45, free=4, units=4)
        self.assertEqual(first(rank([local, crawling], "heavy", latency="batch")), "local")
        self.assertEqual(first(rank([local], "heavy", latency="batch")), "local")
        down = snap("mbp", 0, 16, speed=0.45, free=4, units=4, down=True)
        self.assertEqual(first(rank([local, down], "heavy", latency="batch")), "local")

    def test_batch_waits_rather_than_taking_reserved_units_while_the_other_host_is_merely_full(self):
        local = snap("local", 3, 12, free=3, reserve=2)
        full = snap("mbp", 0, 16, speed=0.45, free=0, units=4)
        r = rank([local, full], "heavy", latency="batch")
        self.assertEqual(r["order"], [])
        self.assertFalse(r["local_contending"])  # held back, so not ahead of anyone in the local queue
        self.assertEqual({o["host"]: o["why"] for o in r["options"]}, {"local": "reserved", "mbp": "full"})

    def test_arch_pin_only_allows_matching_hosts_even_if_slower(self):
        local, remote = snap("local", 0, 12), snap("mbp", 50, 16, speed=0.45, free=4, units=4, arch="x86_64")
        self.assertEqual(first(rank([local, remote], arch="x86_64")), "mbp")
        self.assertEqual(first(rank([local, remote], arch="arm64")), "local")
        r = rank([local, remote], arch="x86_64")
        self.assertEqual({o["host"]: o["why"] for o in r["options"]}, {"local": "arch", "mbp": None})
        self.assertFalse(r["local_contending"])  # a job pinned elsewhere must not hold up the local queue

    def test_measurement_window_and_unreachable_hosts_are_skipped_not_global(self):
        local = snap("local", 0, 12, measuring={"reason": "bench"})
        remote = snap("mbp", 0, 16, speed=0.45, free=4, units=4)
        self.assertEqual(first(rank([local, remote])), "mbp")
        self.assertEqual(first(rank([snap("local", 0, 12), snap("mbp", 0, 16, down=True, free=4, units=4)])), "local")
        both = rank([local, snap("mbp", 0, 16, free=4, units=4, measuring={"reason": "x"})])
        self.assertEqual(both["order"], [])
        ignored = C.rank_hosts({"class": "moderate", "latency": "interactive", "arch": "any", "work": 60, "sync": {},
                                "ignore_measure": True}, [local], C.default_balance())
        self.assertEqual(first(ignored), "local")

    def test_saturated_hosts_leave_the_job_queued(self):
        r = rank([snap("local", 0, 12, free=0), snap("mbp", 0, 16, free=0, units=4)], "heavy")
        self.assertEqual(r["order"], [])
        self.assertTrue(r["local_contending"])

    def test_recently_started_jobs_count_before_the_load_average_catches_up(self):
        a, b = snap("local", 5, 12), snap("local", 5, 12, recent=30)
        self.assertLess(rank([a])["order"][0]["finish"], rank([b])["order"][0]["finish"])
        remote = snap("mbp", 0, 16, speed=0.45, free=4, units=4)
        self.assertEqual(first(rank([b, remote], "moderate", work=300)), "mbp")

    def test_max_norm_load_takes_a_host_out(self):
        loaded = snap("local", 30, 12)
        loaded["max_norm_load"] = 2.0
        r = rank([loaded, snap("mbp", 0, 16, speed=0.45, free=4, units=4)])
        self.assertEqual(first(r), "mbp")

    def test_calibrated_speed_is_used_only_for_auto(self):
        calib = {"local": {"score": 2000.0}, "mbp": {"score": 900.0}}
        self.assertEqual(C.resolve_speed({"speed": "auto"}, "mbp", calib), (0.45, "calibrated"))
        self.assertEqual(C.resolve_speed({"speed": 0.5}, "mbp", calib), (0.5, "profile"))
        self.assertEqual(C.resolve_speed({"speed": "auto"}, "mbp", {})[0], 1.0)

    def test_recent_threads_decay_over_the_window(self):
        now = time.time()
        bal = C.default_balance()
        fresh = C.recent_threads([{"threads": 10, "start": now}], bal, now)
        older = C.recent_threads([{"threads": 10, "start": now - 45}], bal, now)
        gone = C.recent_threads([{"threads": 10, "start": now - 200}], bal, now)
        self.assertAlmostEqual(fresh, 10, places=1)
        self.assertAlmostEqual(older, 5, places=1)
        self.assertEqual(gone, 0)


@unittest.skipUnless(shutil.which("rsync"), "rsync is required")
class BalancingTests(ComputeCase):
    def host_of(self, *extra, cls="moderate"):
        r = self.compute("run", "--class", cls, *extra, "--", "sh", "-c", "echo $COMPUTE_HOST")
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip(), r

    def test_auto_sends_the_job_to_the_less_loaded_host_and_logs_why(self):
        self.set_loads(15, 100)
        where, r = self.host_of("--sync", str(self.proj))
        self.assertEqual(where, "local")
        self.assertIn("placement:", r.stderr)
        self.set_loads(80, 0)
        where, _ = self.host_of("--sync", str(self.proj))
        self.assertEqual(where, HOST)
        status = self.compute("status").stdout
        self.assertIn("recent placements", status)
        self.assertIn("-> builder", status)

    def test_batch_leaves_the_local_reserve_free_for_interactive_work(self):
        self.write_profile({"local": {"slots": {"shared": 4}, "interactive_reserve": 2},
                            "hosts": {HOST: {"python": sys.executable, "speed": 0.45, "slots": {"shared": 4}}},
                            "default_host": HOST})
        holder = self.popen("run", "--class", "moderate", "--", "sleep", "3")
        time.sleep(0.8)  # 3 of 4 units free; a heavy job would take 2 and leave 1 < reserve
        where, _ = self.host_of("--sync", str(self.proj), cls="heavy")
        self.assertEqual(where, HOST)
        where, _ = self.host_of("--sync", str(self.proj), "--latency", "interactive", cls="heavy")
        self.assertEqual(where, "local")
        holder.wait(timeout=10)

    def test_arch_pins_hosts_for_every_class_and_needs_sync_to_leave_local(self):
        self.assertEqual(self.host_of("--sync", str(self.proj), "--arch", "x86_64")[0], HOST)
        self.assertEqual(self.host_of("--sync", str(self.proj), "--arch", "x86_64", cls="light")[0], HOST)
        self.assertEqual(self.host_of("--sync", str(self.proj), "--arch", "arm64")[0], "local")
        self.assertEqual(self.host_of("--where", HOST, "--sync", str(self.proj), "--arch", "x86_64")[0], HOST)
        r = self.compute("run", "--class", "moderate", "--arch", "x86_64", "--", "true")
        self.assertEqual(r.returncode, 2)
        self.assertIn("--sync", r.stderr)
        r = self.compute("run", "--class", "moderate", "--where", HOST, "--sync", str(self.proj), "--arch", "arm64", "--", "true")
        self.assertEqual(r.returncode, 2)

    def test_a_job_pinned_elsewhere_does_not_hold_up_the_local_queue(self):
        holder = self.popen("run", "--class", "heavy", "--", "sleep", "3")
        time.sleep(0.8)
        remote_job = self.popen("run", "--class", "heavy", "--sync", str(self.proj), "--arch", "x86_64", "--", "sleep", "5")
        time.sleep(1.5)
        t0 = time.time()
        y = self.compute("run", "--class", "heavy", "--", "echo", "y", timeout=30)
        self.assertEqual((y.returncode, y.stdout.strip()), (0, "y"))
        self.assertLess(time.time() - t0, 3.5)
        holder.wait(timeout=10)
        remote_job.wait(timeout=20)

    def test_local_measurement_drains_one_host_and_auto_uses_the_other(self):
        self.assertEqual(self.compute("measure", "begin", "--host", "local", "--reason", "m2 bench").returncode, 0)
        where, _ = self.host_of("--sync", str(self.proj))
        self.assertEqual(where, HOST)
        # without --sync there is nowhere else to go, so the job waits for the window
        q = self.popen("run", "--class", "moderate", "--", "echo", "after")
        time.sleep(1)
        self.assertIsNone(q.poll())
        self.compute("measure", "end", "--host", "local")
        out, err = q.communicate(timeout=15)
        self.assertIn("after", out)
        self.assertIn("measurement window", err)

    def test_measure_wait_and_status_see_locks_from_pools_the_profile_no_longer_defines(self):
        slots = self.state / "slots"
        slots.mkdir()
        (slots / "heavy.0.info").write_text(json.dumps({"id": "old", "class": "heavy", "project": "p", "pid": 1,
                                                        "start": time.time(), "cmd": "old job"}))
        code = ("import fcntl,os,sys,time;fd=os.open(sys.argv[1],os.O_CREAT|os.O_RDWR);"
                "fcntl.flock(fd,fcntl.LOCK_EX);print('held',flush=True);time.sleep(30)")
        holder = subprocess.Popen([sys.executable, "-c", code, str(slots / "heavy.0.lock")], stdout=subprocess.PIPE, text=True)
        self.procs.append(holder)
        holder.stdout.readline()
        status = json.loads(self.compute("status", "--json").stdout)
        self.assertEqual(len([h for h in status["local"]["pools"]["heavy"]["holders"] if h]), 1)
        r = self.compute("measure", "begin", "--host", "local", "--wait", "2")
        self.assertNotIn("host drained", r.stdout)
        self.assertEqual(r.returncode, 3)
        self.compute("measure", "end", "--host", "local")

    def test_balance_lists_per_host_load_and_the_placement_it_would_make(self):
        self.set_loads(15, 100)
        out = self.compute("balance").stdout
        self.assertIn("normalized 1.25", out)
        self.assertIn("normalized 6.25", out)
        self.assertIn("heavy/batch: local", out)
        data = json.loads(self.compute("balance", "--json").stdout)
        self.assertEqual(data["hosts"]["local"]["cpus"], 12)
        self.assertEqual({p["class"] + "/" + p["latency"]: p["chosen"] for p in data["plan"]}["moderate/interactive"], "local")

    def test_old_pool_format_in_the_profile_fails_with_a_clear_message(self):
        self.profile.write_text(json.dumps({"compute": {"local": {"slots": {"heavy": 1, "moderate": 2}}}}))
        r = self.compute("status")
        self.assertEqual(r.returncode, C.EXIT_BROKER)
        self.assertIn("old separate heavy/moderate pools", r.stderr)

    def test_calibrate_records_scores_and_auto_speed_uses_them(self):
        r = self.compute("calibrate", "--seconds", "0.2", timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        calib = json.loads((self.state / "calibration.json").read_text())
        self.assertEqual(sorted(calib), ["builder", "local"])
        self.write_profile({"local": {"speed": 1.0}, "hosts": {HOST: {"python": sys.executable, "speed": "auto"}},
                            "default_host": HOST})
        data = json.loads(self.compute("balance", "--json").stdout)
        self.assertEqual(data["hosts"][HOST]["speed_source"], "calibrated")


class WindowExpiryTests(unittest.TestCase):
    def sleeper(self):
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        return p

    def test_window_status_covers_owner_liveness_maximum_and_foreign_hosts(self):
        p = self.sleeper()
        marker = C.window_info("t", 3600, p.pid)
        self.assertEqual(C.window_status(marker)["owner"], "alive")
        self.assertIsNone(C.window_status(marker)["ended"])
        p.kill()
        p.wait()
        gone = C.window_status(marker)
        self.assertEqual(gone["owner"], "exited")
        self.assertIn("exited", gone["ended"])
        late = C.window_info("t", 60, None)
        self.assertIn("maximum", C.window_status(late, now=time.time() + 120)["ended"])
        self.assertEqual(C.window_status(late)["owner"], "untracked")
        foreign = dict(C.window_info("t", 3600, 1), owner_host="some-other-host")
        st = C.window_status(foreign)
        self.assertTrue(st["owner"].startswith("unknown"))
        self.assertIsNone(st["ended"])  # another host's pid cannot be judged, only the maximum applies
        self.assertIn("maximum", C.window_status(foreign, now=time.time() + 7200)["ended"])

    def test_a_reused_pid_does_not_keep_a_window_alive(self):
        marker = C.window_info("t", 3600, os.getpid())
        marker["owner_start"] = "Mon Jan  1 00:00:00 1990"
        self.assertEqual(C.window_status(marker)["owner"], "exited")

    def test_markers_without_expiry_fields_end_after_the_default_maximum(self):
        old = {"reason": "legacy", "since": time.time() - C.DEFAULT_WINDOW_SECONDS - 10}
        self.assertIn("maximum", C.window_status(old)["ended"])
        self.assertIsNone(C.window_status({"reason": "legacy", "since": time.time()})["ended"])

    def test_durations_need_a_unit(self):
        self.assertEqual((C.parse_duration("90s"), C.parse_duration("45m"), C.parse_duration("3h")), (90, 2700, 10800))
        for bad in ("3", "", "h", "-1h", "3 days"):
            with self.assertRaises(ValueError):
                C.parse_duration(bad)


@unittest.skipUnless(shutil.which("rsync"), "rsync is required")
class WindowLifecycleTests(ComputeCase):
    def owner(self):
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        self.procs.append(p)
        return p

    def test_local_window_clears_when_its_owner_exits_and_queued_jobs_proceed(self):
        owner = self.owner()
        r = self.compute("measure", "begin", "--host", "local", "--reason", "smoke", "--owner-pid", str(owner.pid))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"pid {owner.pid}", r.stdout)
        marker = self.state / "measure/local.json"
        info = json.loads(marker.read_text())
        self.assertEqual((info["owner_pid"], info["max_seconds"]), (owner.pid, 3 * 3600))
        q = self.popen("run", "--class", "moderate", "--", "echo", "unblocked")
        time.sleep(1)
        self.assertIsNone(q.poll())
        status = self.compute("measure", "status", "--host", "local").stdout
        self.assertIn("alive", status)
        owner.kill()
        owner.wait()
        out, err = q.communicate(timeout=15)
        self.assertIn("unblocked", out)
        self.assertIn(f"owner pid {owner.pid} exited", err)
        self.assertFalse(marker.exists())

    def test_remote_window_clears_both_markers_when_its_owner_exits(self):
        owner = self.owner()
        self.compute("measure", "begin", "--host", HOST, "--owner-pid", str(owner.pid))
        remote_marker = self.home / "bench/MEASURING"
        self.assertTrue(remote_marker.exists())
        q = self.popen("run", "--class", "moderate", "--where", HOST, "--sync", str(self.proj), "--", "echo", "remote-ok")
        time.sleep(1.5)
        self.assertIsNone(q.poll())
        owner.kill()
        owner.wait()
        out, err = q.communicate(timeout=30)
        self.assertIn("remote-ok", out)
        self.assertFalse(remote_marker.exists())
        self.assertFalse((self.state / f"measure/{HOST}.json").exists())

    def test_max_duration_ends_a_window_and_status_reports_it(self):
        self.assertEqual(self.compute("measure", "begin", "--host", "local", "--max", "2s", "--owner-pid", "none").returncode, 0)
        status = self.compute("status").stdout
        self.assertIn("MEASURING", status)
        self.assertIn("no owner tracked", status)
        time.sleep(2.5)
        r = self.compute("run", "--class", "moderate", "--", "echo", "free", timeout=20)
        self.assertEqual(r.stdout.strip(), "free")
        self.assertIn("maximum", r.stderr)
        self.assertFalse((self.state / "measure/local.json").exists())

    def test_begin_replaces_an_ended_window_without_force_and_rejects_a_live_one(self):
        owner = self.owner()
        self.assertEqual(self.compute("measure", "begin", "--host", "local", "--owner-pid", str(owner.pid)).returncode, 0)
        again = self.compute("measure", "begin", "--host", "local")
        self.assertNotEqual(again.returncode, 0)
        self.assertIn("alive", again.stderr)
        owner.kill()
        owner.wait()
        fresh = self.compute("measure", "begin", "--host", "local", "--reason", "second", "--owner-pid", "none")
        self.assertEqual(fresh.returncode, 0, fresh.stderr)
        self.assertEqual(json.loads((self.state / "measure/local.json").read_text())["reason"], "second")
        self.compute("measure", "end", "--host", "local")

    def test_a_shell_caller_is_not_tracked_but_a_program_caller_is(self):
        env = dict(self.env)
        cmd = f"{sys.executable} {SCRIPT} measure begin --host local; true"  # the trailing command keeps sh as the parent
        r = subprocess.run(["sh", "-c", cmd], env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("owner not tracked", r.stderr)
        self.assertIsNone(json.loads((self.state / "measure/local.json").read_text())["owner_pid"])
        self.compute("measure", "end", "--host", "local")
        self.compute("measure", "begin", "--host", "local")  # parent is this test process
        self.assertEqual(json.loads((self.state / "measure/local.json").read_text())["owner_pid"], os.getpid())
        self.compute("measure", "end", "--host", "local")

    def test_bad_max_is_a_usage_error(self):
        r = self.compute("measure", "begin", "--host", "local", "--max", "3")
        self.assertEqual(r.returncode, 2)
        self.assertIn("unit", r.stderr)


if __name__ == "__main__":
    unittest.main()
