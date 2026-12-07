# Changelog

All notable changes to this project are documented in this file.

## [2.1.0] - 2026-12-07

### 🚀 Features

- Add bundled `PI` target (`~/.pi/agent/agents/` and `.pi/agents/`, Markdown `.md`) across target defaults, [examples/reviewer.md](examples/reviewer.md), host probes, manifests, tests, docs, and the `/supagent` skill (#3).
- Include all configured custom targets when running `supagents init` without `--target` and emit absolute `path` values consistently in `init --json`.
- Publish `Home`, `Usage`, and `Compatibility` pages plus `llms.txt` and Copy-as-Markdown in the Zensical documentation site.

### ⚠️ Breaking Changes

- Reject `OUTPUT:` frontmatter directives that resolve outside the selected scope as hard errors instead of warnings, and reject empty, whitespace-only, or NUL `OUTPUT:` values.
- Reject YAML aliases (`*alias`) in source frontmatter and configuration files (always using pure-Python parsing in `ruamel.yaml`), and update `.pre-commit-hooks.yaml` to run `supagents build --project --strict`.

### 🐛 Bug Fixes

- Fail closed on symlinked source or output directories escaping the selected scope across `build`, `check`, `list`, `clean`, and `init`, and reject non-regular source symlink targets (such as FIFOs) without blocking.
- Use `O_NOFOLLOW | O_NONBLOCK` with `fstat` when reading outputs and orphans, and re-verify generated ownership markers immediately before `clean` unlinks files.
- Fix `--verbose` mislabeling aborted or failed build plans as `unchanged`, propagate true failing output paths and `orphan_scan_skipped` when `check` or `clean` orphan scanning fails, and complete `clean` unlinks before stdout writes under `BrokenPipeError`.
- Defer `~` expansion in `TargetConfig` until path use so `--project` builds succeed when `$HOME` is unset or unmapped, replace fail-open `os.umask(0)` in `atomic_write`, and make `DEFAULT_TARGETS` and `Config.targets` immutable mappings.

### 🧹 Miscellaneous

- Extract focused CLI, frontmatter, and rendering modules under 450 LOC with lazy imports for faster `--help`/`--version` startup, drop redundant internal facade plumbing, and exercise an end-to-end compile cycle in `scripts/smoke_wheel.py`.
- Consolidate GitHub Pages deployment into tag-gated `cd.yml` (with SemVer downgrade protection and release-synced deploys), adopt shared `fmind/.github/actions/setup-mise`, lock `mise.lock` checks in `check:tasks`, harden `security.yml`, and upgrade development tooling (`ty` 1.2, `pytest-randomly`, `jactionlint` 2.7, `dprint` 0.66, `lefthook` 2.3).

## [2.0.0] - 2026-11-22

### ⚠️ Breaking Changes

- Separate CLI exit codes cleanly: exit `1` for operational, config, source, partial, drift, strict-warning, and I/O failures; reserve exit `2` for CLI usage errors (`argparse` / invalid flags / missing subcommand); exit `130` on `SIGINT`.
- Require `--global`, `--yes` (`-y`), or interactive TTY confirmation before `clean` removes auto-detected global orphans (`--no-input` disables prompts).
- Replace `typer`, `rich`, and `pydantic` with stdlib `argparse`, TTY/`NO_COLOR`/`TERM=dumb`-aware ANSI styling, and frozen `dataclasses`, leaving `ruamel.yaml` and `tomli-w` as the only runtime dependencies.
- Rebalance source/partial parsing into `supagents.sources` (replacing internal `supagents.partials`).

### 🚀 Features

- Add `--json` structured output and `-q`/`--quiet` across `build`, `check`, `clean`, `init`, and `list`, plus `-h` help, `-n`/`--dry-run` on `init`, and clean `BrokenPipeError` handling that preserves non-zero failure exit codes.
- Surface causal failing source paths and a `supagents check --strict` hint when `clean` aborts.

### 🐛 Bug Fixes

- Eliminate Rich `:shortcode:` emoji corruption in `--diff` and path output.
- Deduplicate orphans by resolved path so symlinked or aliased target directories never crash `clean` on duplicate unlink.
- Expand `~` on `project_path` in `output_dir`, fail closed on broken default config symlinks/directories/permission errors, and reject empty paths, case-colliding target keys, unhashable `format` values, and non-regular output files (including FIFOs).
- Add `fsync`, `finally`-guarded `umask`, and `BaseException` temp-file cleanup in `atomic_write`, fix `BuildSummary.error_count` to count all target errors, and ensure malformed child target blocks suppress inherited partial targets.
- Treat unconfigured mise shims as unavailable in `scripts/check_hosts.py` and reject duplicate version headings or invalid UTF-8 in `scripts/verify_release.py`.

### 🧹 Miscellaneous

- Align `mise.toml`, `lefthook.yml`, `.betterleaks.toml`, `zensical.toml`, and GitHub Actions workflows with current standards: pin `shellcheck`, add `deptry`/`pytest-socket`/`pytest-timeout`, make `mise run all` strictly read-only, smoke-test built wheels with hash-locked runtime dependencies, and add weekly `check:actions:online` + lowest-direct checks.
- Refresh `README.md`, `docs/usage.md`, `docs/compatibility.md`, `AGENTS.md`, and `/supagent` + maintainer skills.

## [1.6.0] - 2026-11-16

### 🚀 Features

- Add `_*.md` partial inheritance via `extends` (single partial or left-to-right list, deduplicated post-order DAG linearization), `{{BODY}}` slot placement (preserving open slots across non-slot sibling partials), chained target `APPEND_BODY`, and `TARGET: false` opt-outs.

### ⚠️ Breaking Changes

- Reserve lowercase top-level `extends` for partial inheritance (omitted from emitted Markdown/TOML outputs; non-`_*` values now fail with `ParseError`).
- Exclude `_*.md` partial files from `supagents.core.list_sources` (add `iter_markdown_files(root, partial=...)` for callers needing both concrete sources and partials) and fail closed on warnings/errors inside `_*.md` partials.

### 🐛 Bug Fixes

- Match `_*.md` partial files in `.pre-commit-hooks.yaml` (`supagents-build`).
- Catch `RecursionError` cleanly as `ParseError` / `ConfigError` on deeply nested YAML frontmatter/configs and cyclic `CommentedMap` TOML/YAML renders.

## [1.5.0] - 2026-11-15

### 🚀 Features

- Replace `/use-agent-supagents` with standalone `/supagent` skill and add repository maintenance skills (`harnesses`, `release`).
- Publish a single-page README documentation site via Zensical on GitHub Pages (`https://fmind.github.io/agent-supagents/`).

### 🐛 Bug Fixes

- Preserve canonical sources during cleanup when source and output directories overlap.
- Quote scaffold names and custom target keys correctly; reject target names without an uppercase form.
- Reject unencodable output before writing and remove temporary files after encoding failures.
- Keep compatibility probes independent of personal Supagents output configuration.
- Isolate `ruamel.yaml` round-trip parser/dumper state per call so YAML directives cannot leak across rendered outputs.
- Detect generated ownership markers across CRLF line endings and expand `~` on `--config` and `--source-dir`.
- Align Antigravity reviewer example tools with current `agy` registry names and update the OpenCode 2.x discovery probe (`opencode debug agents --standalone`).

### 🧹 Miscellaneous

- Refresh the development toolchain (`uv_build`, `jactionlint`, `betterleaks`, `dprint`, `uv`), Python dependencies (including `typer` 0.29), `linux-arm64` lockfile support, and pinned GitHub Actions; automate tag-driven PyPI/GitHub releases, Docs deployment, and weekly security scans across Python 3.12, 3.14, and 3.15.

## [1.4.1] - 2026-10-06

### 🐛 Bug Fixes

- _(cli)_ Print paths and diagnostics verbatim

### 🧹 Miscellaneous

- _(deps)_ Upgrade mise tools to latest
- _(deps)_ Upgrade python dependencies to latest
- _(deps)_ Upgrade github actions to latest
- _(deps)_ Upgrade dprint plugins to latest
- Align metadata and task descriptions
- Remove unreferenced hero image

## [1.4.0] - 2026-09-27

### 🚀 Features

- Add strict verification and clearer agent onboarding

### 🐛 Bug Fixes

- Preserve long paths and diagnostics in CLI output

## [1.3.0] - 2026-09-27

### 🚀 Features

- Compile native subagents safely across coding harnesses

### 🧹 Miscellaneous

- Add skill source URLs to metadata and bump minor version

## [1.1.0] - 2026-05-31

### 🚀 Features

- Add support for OpenCode

### 🐛 Bug Fixes

- Move image position on README.md

### 📚 Documentation

- _(readme)_ Add hero image at the top

## [1.0.0] - 2026-05-07

### 🚀 Features

- Initial release of supagents v1.0.0

### 🐛 Bug Fixes

- _(ci)_ Pin astral-sh/setup-uv to v8.1.0
