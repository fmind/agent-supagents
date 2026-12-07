---
name: release
description: "Prepare, tag, publish, and verify a supagents release to PyPI, GitHub Releases, and GitHub Pages when authorized."
license: MIT
metadata:
  kind: task
  author: Médéric HURIER (Fmind)
  source: github.com/fmind/agent-supagents/tree/main/.agents/skills/release
  created: "2026-11-15"
  updated: "2026-12-07"
---

# Release

Repo-specific checklist for **explicitly authorized** `supagents` releases; generic SemVer, tag immutability, and verification rules live in global `git-delivery` (`release`). `cd.yml` owns PyPI Trusted Publishing, attestations, GitHub Releases, and tag-synced GitHub Pages deployment (the `github-pages` environment must restrict deployments to `v*` tags).

## Workflow

1. **Bump manifests in lockstep**: run `uv version X.Y.Z` (`pyproject.toml` + `uv.lock`), set `"version": "X.Y.Z"` in `.claude-plugin/plugin.json`, `gemini-extension.json`, and `plugin.json`, and curate `CHANGELOG.md` (`## [X.Y.Z] - YYYY-MM-DD`; never `git-cliff -o`).
1. **Qualify locally**: run `uv run --locked python scripts/verify_release.py "vX.Y.Z"`, `mise run all`, `mise run check:hosts` (update `docs/compatibility.md` if observed host versions changed), and `mise run clean`.
1. **Commit, push, and gate CI**: commit `chore(release): vX.Y.Z` (let Lefthook run; no `--no-verify`), push `origin main`, and wait for exact-HEAD CI to pass.
1. **Tag to publish**: tag with `-m` (keeps git tag signing enabled) and watch `cd.yml`:

   ```bash
   git tag "vX.Y.Z" -m "vX.Y.Z" "$(git rev-parse HEAD)"
   git push origin "refs/tags/vX.Y.Z"
   ```

1. **Verify publication**: confirm peeled remote tag, PyPI `supagents` + PEP 740 provenance, immutable GitHub Release + `gh attestation verify` (`fmind/agent-supagents/.github/workflows/cd.yml`), live Pages (`https://fmind.github.io/agent-supagents/`), and `uvx --refresh supagents@X.Y.Z --version`. Rerun transient CD errors via `gh run rerun <id> --failed`.
