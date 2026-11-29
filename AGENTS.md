# AGENTS.md

`agent-supagents` (`supagents`) compiles one Markdown source into native subagent files across Antigravity, Claude Code, Codex, Gemini CLI, GitHub Copilot, Grok, Cursor, OpenCode, and Kilo Code.

## Principles

- **Small, minimal core**: Keep runtime dependencies minimal (`ruamel.yaml` and `tomli-w`, stdlib `argparse` and frozen `dataclasses`) with no I/O outside documented source and output paths.
- **Focused diffs and self-contained skills**: Source-only changes must never touch generated outputs from other repos. Keep `skills/supagent/SKILL.md` concise (`<= 110` lines) and self-contained without `../` links outside its folder.
- **Strict offline gates**: Cover normal, boundary, and failure paths offline; never bypass Lefthook hooks with `--no-verify`.

## Commands

- **Install**: `mise run install`
- **Focused test**: `uv run --locked pytest -q tests/<file>.py`
- **Format**: `mise run format`
- **Full gate**: `mise run all` (checks, tests, build, docs; list all via `mise tasks`).
- **Targets & releases**: Follow [harnesses](.agents/skills/harnesses/SKILL.md) (`mise run check:hosts`) and [release](.agents/skills/release/SKILL.md).

## Layout

- **`src/supagents/` & `tests/`**: CLI/compiler package and isolated offline test suite.
- **`docs/`, `skills/`, & `examples/`**: Zensical single-page docs site, user `/supagent` skill (`skills/supagent/SKILL.md`), harness manifests (`.claude-plugin/`, `gemini-extension.json`, `plugin.json`), and portable example.
- **`scripts/` & `.agents/skills/`**: Host discovery, isolated wheel smoke test, release verification, and repo workflows (`harnesses`, `release`).
- **Docs & policies**: [README.md](README.md) owns user quickstart; contribution, conduct, and security defaults inherit from `fmind/.github`.
