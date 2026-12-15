# compute: shared slots for heavy work

`scripts/compute.py` is a standard-library scheduler and load balancer. Slots are `flock` semaphores in a state directory, so a crashed job frees its slot at once. With remote hosts configured in the resource profile, `--where auto` places each portable job on whichever host would finish it soonest, over ssh and rsync. It only governs jobs started through it. Python 3.9+; the remote host needs only `python3`, `ssh`, and `rsync`.

## Capacity, slots, and `COMPUTE_JOBS`

Each host (the local machine included) has a pool of slot **units**; a heavy job takes 2 units, a moderate job 1, a light job none (profile `classes` can change the weights). With no profile, `compute` is local-only with one heavy or two moderate jobs per four CPUs. `COMPUTE_JOBS` is the thread count a job of that class should use on that host: CPUs minus 2 for heavy, a third of the CPUs for moderate, 2 for light by default; a profile sets it per host and class.

Both hosts cap `CARGO_BUILD_JOBS`, `RUST_TEST_THREADS`, `RAYON_NUM_THREADS`, `CMAKE_BUILD_PARALLEL_LEVEL`, `CTEST_PARALLEL_LEVEL`, `VITEST_MAX_WORKERS`, and `GOMAXPROCS` at the allocation. Smaller positive integer settings survive. For project-specific controls, set e.g. `"job_limits": {"example": {"UNIT_WORKERS": 4}}` under `compute`. The key is the checkout name, including when launched in a subdirectory. Variable names must end in `_JOBS`, `_THREADS`, or `_WORKERS`. Each value is a positive integer ceiling.

**Explicit worker flags can override environment settings.** Pass `-j "$COMPUTE_JOBS"` to make, ninja, cargo (`--jobs`), and test runners (`--test-threads`, `-n`, `--jobs`); a command that spawns its own all-core pool oversubscribes the host however few slots are in use. Size units and jobs together: units times threads per job can exceed the CPU count on purpose, but then the host runs hot.

## Registered checks

You can opt a reviewed command into automatic placement in your private resource profile. For example, add this under `compute`.

```json
"portable_checks": [
  {"root": "~/Workspaces/example", "argv": ["./scripts/check.sh"], "tools": ["cargo", "python3"]}
]
```

From that exact checkout root, `compute run --class heavy --where auto -- ./scripts/check.sh` now considers both hosts. Use checks that need only regular tracked files, write disposable output outside the checkout, and need no private inputs, Git metadata or returned artifacts. Review tracked content before registering a command. There is no wildcard or shell expansion. Use `--where local` to stay local.

The broker sends current tracked contents, including unstaged edits, to a separate mirror with checksum comparisons. Unknown untracked inputs, links, submodules, a custom sync file, and unsupported names keep automatic runs local. Ignored files are omitted. Other commands still need explicit `--sync DIR` for remote eligibility. Custom sync names, filters, resources and artifacts use the normal explicit transfer rules. Dry runs and recent decisions show whether placement was pinned, tracked, explicitly synced, or local without sync.

## Placement

`--where auto` ranks every eligible host by **estimated finish time** and takes the best one with a free slot; if none has a free slot (or all are in a measurement window) the job queues. For each host: `finish = sync + work x max(1, (load + recent starts + job threads) / cpus) / speed`.

- `load` is the 1-minute load average, sampled on the host and reused for `balance.cache_seconds` (5 s) by every process. `recent starts` adds the threads of jobs the broker started in the last `balance.recent_seconds` (90 s), fading linearly, because the load average lags and agents starting together would otherwise all pick the same host.
- `speed` is a per-logical-CPU factor from the profile (the fast machine 1.0, an older machine perhaps 0.45), or `"auto"` to use `compute calibrate` results. The profile number always wins over a calibration.
- `work` is the expected runtime on an idle speed-1.0 host: `--expect SECONDS`, else `balance.work_seconds` (light 5, moderate 60, heavy 600). Remote hosts add `sync`: the last measured rsync time for that job directory, else `balance.sync_default_seconds`, so small jobs stay local.
- The local estimate is multiplied by `balance.local_bias` (0.8 interactive, 0.9 batch), so near-ties go local.
- **`--latency interactive|batch`** (default interactive for moderate and light, batch for heavy). Interactive work, which an agent is waiting on, takes the fastest estimate. Batch work (full suites, fuzz campaigns, proofs, overnight sweeps, toolchain builds) leaves a host's `interactive_reserve` units free for interactive jobs, so it moves to the other host when the fast one is busy; the reserve is waived when the other host is `balance.batch_remote_ratio` (6) times slower or unusable.
- **`--arch any|arm64|x86_64`** (default any) restricts the job to hosts of that CPU architecture (`arch` in the profile; the local machine's is detected). A job pinned to another host's architecture needs `--sync`. Use `--arch` rather than naming a host so the broker can still balance among matching hosts. `--where HOST` and `--where local` constrain placement to that host. Its admission limits still apply.
- An optional `max_norm_load` per host removes it while load per CPU is above that value.
- A host in a measurement window, or unreachable (retried after `balance.down_seconds`), is skipped; other hosts keep working.

`compute balance` shows each host's load (raw and per CPU), speed, free capacity (free CPUs times speed), running jobs with their thread counts, and where a new heavy/batch, moderate/interactive, and heavy/interactive job would go and why. `compute status` shows the same hosts plus queues and the last placements (also in the state directory's `placements.jsonl`).

## Scheduling repeated work

Give a repeated task a stable, non-sensitive label such as `--workload rust-test`. By default the scheduler prefixes the argument hash with recognized tool and action names. Reports use the enclosing checkout name unless you specify `--project`. This leaves remote environment and cache paths unchanged. After three successful runs within seven days on the same host, workspace, workload and class, the median of up to nine recent successes replaces the default runtime for that host. This captures the effects of warm builds indirectly. Current CPU contention and synchronization still count. Use `--expect` to override history.

Use `--dry-run` on a run command to see the placement decision before queue contention. This probes configured hosts and can refresh the helper, but sends no workspace or job. The broker checks direct invocations of common build tools such as cargo, pnpm, and make on PATH. Repeat `--require-tool NAME` for dependencies inside shell commands and scripts. This check sources remote project environment files before transfer, so use it with repeatable environment scripts. A missing tool excludes a host. Use `--checksum` with `--sync` to catch equal-size edits with unchanged timestamps at the cost of reading more data.

- Set `adaptive` on a host to scale new moderate and heavy jobs to CPU headroom, with a floor of two threads unless configured lower. macOS memory warnings halve the configured maximum. Critical memory pressure pauses admission. An unavailable memory reading leaves CPU controls in effect.
- Set a remote host's `ci_units` per busy worker and `ci_min_units` for idle headroom. For workers hidden in VMs, add `"github_runners": {"orgs/acme": ["linux-1"], "repos/acme/site": ["site"]}`. The coordinator uses its own `gh` access and shares counts for 20 seconds. List each runner once and exclude VMs that already hold pool units. The larger of the GitHub busy count and visible `busy_pattern` count wins. Missing or unreadable entries (including runners beyond the first 100 per scope) reserve capacity until verified. Existing jobs keep their slots.
- Set `balance.wait_seconds` from 0 (default) to 600. When running leases predict a faster finish by waiting briefly for a full host, the scheduler may defer an available alternative for at most that interval from submission. Unknown and expired release times do not trigger a wait. Other constraints may still queue work.
- `compute history` lists recent completions. `compute usage` groups elapsed time, 95th percentile wait, sync time, and failures by host and project. Both accept `--project`, `--json`, and `--limit` up to 10000. The local SQLite history in the shared state directory drops rows older than 30 days on writes. It stores labels and timings without raw command arguments. Queue time includes setup through worker admission, and runtime includes artifact delivery. Local light commands bypass the queue and history.

## Choosing a class

Heavy is a whole-workspace build or test run, fuzzing, or formal verification. Moderate is one package or test shard, a lint, or a typecheck. Light is a quick check. Slots count only jobs started through `compute`.

## Commands

```sh
compute run --class heavy --sync . -- sh -c 'cargo test --workspace -j "$COMPUTE_JOBS"'
compute run --class moderate --sync . --artifacts-dir "${OUTPUT:?set disposable destination}" --artifacts reports/out.json -- ./report.sh
compute run --class moderate --sync . --arch x86_64 -- pnpm test      # any host with that CPU type
compute run --class heavy --latency batch --expect 7200 --sync . -- ./fuzz.sh
compute status [--json]
compute balance [--arch A] [--json]
compute run --dry-run --class moderate --sync . --require-tool cargo --workload rust-check -- cargo check
compute history --limit 10
compute usage --json
compute check-profile PATH
compute calibrate [--host HOST]
compute measure begin --host HOST --reason "baseline" --wait 1800     # later: compute measure end --host HOST
```

- **Queueing:** Local waiters use `--priority immediate|interactive|background|overnight`, with FIFO ties. Interactive latency defaults to interactive priority and batch to background. An explicit priority sets the corresponding latency unless overridden. Each two minutes of waiting promotes a job one level. Fully aged batch jobs can use the interactive reserve. Architecture, capacity, CI, resource locks, and measurement windows still apply. Ctrl-C or TERM releases the slot and signals the job's process group. If the broker itself is killed, the job keeps its slot until it exits.
- **Where a job runs:** `--where auto` (default) uses Placement above; without `--sync` a job can only run locally. `--where local` never leaves this machine. `--where HOST` waits for that host's slot and falls back to the local queue if the host is unreachable, unless `--no-fallback`. Light jobs run locally unless `--arch` requires another host.
- **Portable jobs** can run on a different CPU architecture. Use `--arch` for native binaries. Let the job shell expand `COMPUTE_JOBS` after placement.
- **Artifacts:** `--artifacts` names output paths relative to `--sync DIR`. Pick fresh paths. Set `OUTPUT` to a disposable directory and use `--artifacts-dir "$OUTPUT"` to collect them there, preserving relative paths. The default destination is `DIR`. On local runs the command writes its outputs before collection, so use a disposable source directory if needed. The broker collects available outputs even on job failure. Missing, unchanged, linked, or uncopyable files cause a delivery error. The command's nonzero exit takes precedence, otherwise delivery failure exits 125. Check the result before retrying the command.
- **Exclusive resources:** Pass `--resource NAME` for a moderate or heavy job that needs an exclusive cache or service on its chosen host. The broker tries the resource before reserving CPU slots, and releases it if admission fails or the job exits. A host profile can also declare `command_resources`, a map from a distinctive literal command fragment to a resource name. The remote helper also reads `command-resources.json` under its configured root so it can enforce the same rule for older clients. Use the same name for all jobs that share the underlying resource. `compute status` shows held resources, and waiting jobs log when the resource is busy. Keep the underlying tool's own lock in place for jobs launched outside the broker.
- **Remote runs** mirror `DIR` with rsync `--delete` to `<root>/jobs/<project>/<dir-name>/`. The command starts only after a complete sync, in the matching subdirectory with stdin from `/dev/null`. Project and dir-name come from `~/Workspaces/<project>/...` or `~/Workspaces/worktrees/<project>/<name>`, else from the parent and directory names. Override with `--project` and `--name`.
- **Sync scope:** Inspect inputs before sending them. Rsync skips absolute and escaping links. If a previous sync materialized those targets, use a fresh `--name` to avoid stale copies. Defaults hide `.env`, `.env.*` (except `.env.example`, `.env.sample`, and `.env.template`), `.envrc`, `.direnv/`, `.local`, Git metadata, dependencies, and common build directories. Command-line `--include` and `--exclude` take precedence, then `DIR/.compute-sync`, then defaults. Review include rules for private files. Put one rsync rule per line in the project file, e.g. `+ .git/`, `+ .git/HEAD`, `- .git/**` to send just HEAD from Git.
- **Remote environment:** `CARGO_TARGET_DIR=<root>/cargo/<project>/<dir-name>`, `TMPDIR=<root>/tmp/<project>/<dir-name>`, `COMPUTE_JOBS`, `COMPUTE_CLASS`, `COMPUTE_HOST`, `COMPUTE_PROJECT`, `COMPUTE_JOBDIR`, and `path_prepend` entries in front of `PATH`. Then `<env_dir>/default.sh` and `<env_dir>/<project>.sh` on the remote host are sourced (with `set -a`), so a project can set its toolchain: `printf '%s\n' 'export RUSTUP_TOOLCHAIN=1.91.0' > <env_dir>/<project>.sh`. Job directories persist for incremental builds; delete finished ones by literal path.
- **Measurement windows:** `begin` writes the host's `measure_marker` (remote) and a local marker, and reports running jobs and processes matching `busy_pattern`; `--wait SECONDS` blocks until they drain (exit 3 on timeout; plain `begin` also exits 3 while jobs run; an unreachable host never counts as drained). While a window is open, `--where auto` routes new heavy and moderate jobs to the other hosts (they queue only if none is left); jobs pinned with `--where` wait; light jobs and `--ignore-measure` jobs are unaffected. Locks left by an older profile's pools still count as running jobs. `end` removes both markers. Use `--ignore-measure` only in the job that owns the window.
- **Windows expire by themselves.** `begin` records the owner (`--owner-pid PID`, default the calling process unless it is a shell, whose exit would end the window at once; `none` disables) and a maximum (`--max 90m`, default 3h, units required). A window whose owner has exited (checked on the host it was recorded on, with the process start time guarding against pid reuse) or that passed its maximum counts as ended: the next `compute` command logs it and clears the local and remote markers, and `begin` replaces an ended window without `--force`. `status`, `balance`, and `measure status` show the owner's liveness and the time left. A window recorded on another host is judged by its maximum only.
- **Pausing other services** on a host (for example CI runners) is optional. `pause_commands` and `resume_commands` in the profile are run over ssh by `begin --pause` and `end --resume`; `sudo` always gets `-n`, so no password is ever requested or sent. `compute measure sudoers --host HOST` prints a NOPASSWD rule covering exactly those commands for the owner to review and install.

## Profile

Settings live in the `compute` object of the resource profile (`profiles/default.json` in a bundle; `COMPUTE_PROFILE` selects another file; `COMPUTE_STATE` overrides the state directory). Every field is optional:

```json
{
  "scratch": "/path/to/build-volume",
  "compute": {
    "state": "/path/to/state",
    "default_host": "builder",
    "local": {
      "slots": {"shared": 6},
      "classes": {"heavy": ["shared", 2], "moderate": ["shared", 1]},
      "jobs": {"heavy": 10, "moderate": 4, "light": 2},
      "speed": 1.0,
      "arch": "arm64",
      "interactive_reserve": 2,
      "max_norm_load": null
    },
    "balance": {"local_bias": {"interactive": 0.8, "batch": 0.9}, "cache_seconds": 5, "recent_seconds": 90,
                "batch_remote_ratio": 6, "sync_default_seconds": 10,
                "work_seconds": {"light": 5, "moderate": 60, "heavy": 600}},
    "hosts": {
      "builder": {
        "ssh": "builder",
        "python": "/usr/local/bin/python3",
        "root": "~/compute",
        "env_dir": "~/compute/env",
        "slots": {"shared": 4},
        "classes": {"heavy": ["shared", 2], "moderate": ["shared", 1]},
        "jobs": {"heavy": 12, "moderate": 6, "light": 2},
        "speed": 0.45,
        "arch": "x86_64",
        "path_prepend": ["/usr/local/bin", "~/.cargo/bin"],
        "measure_marker": "~/compute/MEASURING",
        "busy_pattern": "Runner.Worker",
        "pause_commands": [["sudo", "launchctl", "bootout", "system/example.service"]],
        "resume_commands": [["sudo", "launchctl", "bootstrap", "system", "/Library/LaunchDaemons/example.service.plist"]]
      }
    }
  }
}
```

The old `local.slots: {"heavy": 1, "moderate": 2}` format is rejected with a message; use units as above. `speed` may be `"auto"` after `compute calibrate`, a quick pure-Python benchmark in CPU-time that is only a rough guide to compile speed.

State directory order: `COMPUTE_STATE`, `compute.state`, `<scratch>/.compute` (refused if that volume is unavailable), then `$XDG_STATE_HOME/dsstack/compute`. Keep real values in the private profile (`.local/policy/resource-profile.json`), never in the public source. The helper copied to a remote host is this same file, refreshed by hash on use.

`run`, `status`, and `balance` show the resolved profile path and state root. `run` reports when an override or per-user fallback is active. Use the shared profile and state for ordinary work and an explicit separate state for isolated tests. `check-profile` validates a profile without creating state or contacting builders. After moving a host path, verify that affected services have loaded the new path and run a small functional check.

## Limits

Slot admission is cooperative: jobs started outside `compute` still load the machines. Remote waiters poll every 5 seconds, so there is no remote queue order. Remote stdout and stderr use separate ssh channels, so their interleaving can differ from a local run. Remote job directories are never garbage-collected. If ssh drops mid-job the remote job is stopped and the exit code is recovered from `<root>/runs/<id>.json`; a started job is never re-run locally.
