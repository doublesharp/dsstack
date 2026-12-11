# Rust build caching and cleanup

Use these rules when configuring build wrappers, diagnosing compiler cache reuse, or cleaning up Rust targets.

- **With `cargo-steward`:** check the active wrapper with `cargo steward doctor --json`. Preserve it and select inner wrappers through `CARGO_STEWARD_INNER`. Check `cargo steward shim explain --json` in the build environment. Rely on automatic target routing only when both `proxy.active` and `target_dir.routed` are true. Otherwise follow the project's output policy. Check temporary output separately.
- **Without `cargo-steward`:** use available `sccache` through the project wrapper or `RUSTC_WRAPPER=sccache`, preserving existing wrapper chains, and give concurrent builds separate targets.
- **Cacheable builds:** set `CARGO_INCREMENTAL=0` because incremental `rustc` output is not cacheable; preserve an explicitly required incremental workflow. Keep the target directory, profile, features, target triple, and `RUSTFLAGS` stable. Compare `sccache --show-stats` before and after an actual build to verify reuse; do not clean warm output just to demonstrate cache hits.
- **Cleanup:** when a task or worktree finishes or is superseded, remove unused targets and temporary output while preserving shared caches, required artifacts, and unmerged work.
  - With `cargo-steward`, preview `cargo steward remove --worktree <dir> --json`, verify ownership, then run again with `--apply` before retiring the worktree. Check skipped paths and preserve busy or shared targets. Reserve machine-wide garbage collection for machine-wide maintenance.
  - Without `cargo-steward`, check active processes before removing task-exclusive targets.
