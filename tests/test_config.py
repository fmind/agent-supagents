"""Tests for config.py — defaults, loading, XDG resolution, overrides."""

from pathlib import Path
from typing import Any

import pytest

from supagents.config import (
    DEFAULT_TARGETS,
    Config,
    ConfigError,
    TargetConfig,
    detect_scope,
    output_dir,
    source_root,
    user_config_path,
)


def test_load_with_no_file_uses_defaults() -> None:
    config = Config.load()
    assert set(config.targets) == set(DEFAULT_TARGETS)
    assert config.targets["CLAUDE"].filename_suffix == ".md"
    assert config.targets["COPILOT"].filename_suffix == ".agent.md"


def test_default_targets_and_config_targets_are_immutable() -> None:
    cfg = Config(targets=DEFAULT_TARGETS)
    with pytest.raises(TypeError):
        DEFAULT_TARGETS["EXTRA"] = DEFAULT_TARGETS["CLAUDE"]  # ty: ignore[invalid-assignment]
    with pytest.raises(TypeError):
        cfg.targets["EXTRA"] = DEFAULT_TARGETS["CLAUDE"]  # ty: ignore[invalid-assignment]


def test_default_targets_cover_all_ten_bundled_clis() -> None:
    assert set(DEFAULT_TARGETS) == {
        "AGY",
        "CLAUDE",
        "CODEX",
        "GEMINI",
        "GROK",
        "COPILOT",
        "CURSOR",
        "OPENCODE",
        "KILO",
        "PI",
    }


@pytest.mark.parametrize(
    ("target", "global_path", "project_path"),
    [
        ("CURSOR", Path("~/.cursor/agents"), Path(".cursor/agents")),
        ("OPENCODE", Path("~/.config/opencode/agents"), Path(".opencode/agents")),
        ("KILO", Path("~/.config/kilo/agents"), Path(".kilo/agents")),
        ("PI", Path("~/.pi/agent/agents"), Path(".pi/agents")),
    ],
)
def test_new_default_targets_have_expected_paths(target: str, global_path: Path, project_path: Path) -> None:
    cfg = DEFAULT_TARGETS[target]
    assert cfg.global_path == global_path
    assert cfg.project_path == project_path
    assert cfg.filename_suffix == ".md"


def test_load_user_overrides_per_field(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        "targets:\n  claude:\n    global_path: /custom/claude\n",
        encoding="utf-8",
    )
    config = Config.load(cfg_file)
    assert config.targets["CLAUDE"].global_path == Path("/custom/claude")
    assert config.targets["CLAUDE"].project_path == Path(".claude/agents")


def test_load_user_can_add_new_target(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        "targets:\n  mytool:\n    global_path: ~/.mytool/agents\n    project_path: .mytool/agents\n",
        encoding="utf-8",
    )
    config = Config.load(cfg_file)
    assert "MYTOOL" in config.targets
    assert config.targets["MYTOOL"].filename_suffix == ".md"


def test_load_rejects_case_colliding_target_keys(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        "targets:\n  claude:\n    project_path: .a\n  CLAUDE:\n    project_path: .b\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="duplicate target"):
        Config.load(cfg_file)

    with pytest.raises(ValueError, match="duplicate target"):
        Config(targets={"claude": DEFAULT_TARGETS["CLAUDE"], "CLAUDE": DEFAULT_TARGETS["CLAUDE"]})


@pytest.mark.parametrize("kind", ["broken_symlink", "directory"])
def test_load_implicit_default_fails_closed_on_non_regular_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str
) -> None:
    cfg_path = tmp_path / "supagents" / "config.yaml"
    cfg_path.parent.mkdir(parents=True)
    if kind == "broken_symlink":
        cfg_path.symlink_to(tmp_path / "missing.yaml")
    else:
        cfg_path.mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    with pytest.raises(ConfigError, match="not a regular file"):
        Config.load()


def test_load_rejects_non_dict_top_level(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("- a\n- b\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="mapping"):
        Config.load(cfg_file)


def test_load_rejects_target_value_that_is_not_dict(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("targets:\n  claude: not-a-dict\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="mapping"):
        Config.load(cfg_file)


def test_load_rejects_unknown_top_level_key(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("unknown: oops\ntargets: {}\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        Config.load(cfg_file)


def test_load_raises_config_error_on_malformed_yaml(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("targets: {claude: [\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="invalid YAML"):
        Config.load(cfg_file)


def test_load_rejects_deeply_nested_yaml(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        "targets: " + ("[" * 600) + "1" + ("]" * 600) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="invalid YAML"):
        Config.load(cfg_file)


def test_load_rejects_yaml_aliases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import ruamel.yaml.main as ruamel_main

    # Simulate an environment where ruamel.yaml.clib is installed so pure=True is enforced.
    monkeypatch.setattr(ruamel_main, "CParser", object())
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        "targets:\n  base: &base\n    global_path: ~/.base\n    project_path: .base\n  clone: *base\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="YAML aliases are not supported"):
        Config.load(cfg_file)


def test_target_config_defers_home_expansion_for_project_builds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_cli
) -> None:
    real_expanduser = Path.expanduser

    def broken_home(self: Path) -> Path:
        if str(self).startswith("~"):
            raise RuntimeError("Could not determine home directory.")
        return real_expanduser(self)

    monkeypatch.setattr(Path, "expanduser", broken_home)
    target = TargetConfig(global_path=Path("~/.foo"), project_path=Path(".foo"))
    assert target.global_path == Path("~/.foo")

    cfg_file = tmp_path / "supagents.yaml"
    cfg_file.write_text("targets:\n  CLAUDE:\n    project_path: .claude/agents\n", encoding="utf-8")
    src_dir = tmp_path / ".agents" / "supagents"
    src_dir.mkdir(parents=True)
    (src_dir / "agent.md").write_text("---\nname: agent\nCLAUDE: {}\n---\nBody.\n", encoding="utf-8")

    result = run_cli("build", "--project", "--config", str(cfg_file), cwd=tmp_path)
    assert result.exit_code == 0, result.output
    assert (tmp_path / ".claude" / "agents" / "agent.md").is_file()


def test_target_config_preserves_tilde_for_lazy_expansion() -> None:
    target = TargetConfig(
        global_path=Path("~/.foo"),
        project_path=Path("~/.proj-foo"),
    )
    assert target.global_path == Path("~/.foo")
    assert target.project_path == Path("~/.proj-foo")


def test_output_dir_expands_home_for_both_scopes(isolated_home: Path, tmp_path: Path) -> None:
    target = TargetConfig(
        global_path=Path("~/.foo"),
        project_path=Path("~/.proj-foo"),
    )
    assert output_dir(target, "global") == isolated_home / ".foo"
    assert output_dir(target, "project", tmp_path) == isolated_home / ".proj-foo"


def test_target_config_rejects_unknown_field() -> None:
    with pytest.raises(ValueError, match="unknown target field"):
        TargetConfig.from_mapping(
            {
                "global_path": "~/.foo",
                "project_path": ".foo",
                "unknown": "bad",
            }
        )


@pytest.mark.parametrize(
    "yaml_text",
    [
        'targets:\n  CLAUDE:\n    project_path: ""\n',
        'targets:\n  CLAUDE:\n    global_path: "   "\n',
        "targets:\n  CLAUDE:\n    format: [markdown]\n",
        "targets:\n  CLAUDE:\n    123: bad\n",
    ],
)
def test_load_rejects_empty_paths_unhashable_format_and_nonstring_fields(tmp_path: Path, yaml_text: str) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(yaml_text, encoding="utf-8")
    with pytest.raises(ConfigError, match="invalid config"):
        Config.load(cfg_file)


def test_user_config_path_respects_xdg(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert user_config_path() == tmp_path / "xdg" / "supagents" / "config.yaml"


def test_user_config_path_default_when_xdg_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    path = user_config_path()
    assert path.parts[-3:] == (".config", "supagents", "config.yaml")


def test_detect_scope_project(tmp_path: Path) -> None:
    (tmp_path / ".agents" / "supagents").mkdir(parents=True)
    assert detect_scope(tmp_path) == "project"


def test_detect_scope_global(tmp_path: Path) -> None:
    assert detect_scope(tmp_path) == "global"


def test_source_root_project_relative_to_cwd(tmp_path: Path) -> None:
    assert source_root("project", tmp_path) == tmp_path / ".agents" / "supagents"


def test_output_dir_project_uses_project_path(tmp_path: Path) -> None:
    target = DEFAULT_TARGETS["CLAUDE"]
    assert output_dir(target, "project", tmp_path) == tmp_path / ".claude" / "agents"


def test_default_targets_are_alphabetical() -> None:
    assert list(DEFAULT_TARGETS) == sorted(DEFAULT_TARGETS)


def test_detect_scope_fails_closed_on_non_directory_and_broken_symlink(tmp_path: Path) -> None:
    agents_dir = tmp_path / ".agents"
    agents_dir.mkdir()
    # Normal .agents/ directory without supagents/ (e.g. .agents/skills/) still selects global.
    assert detect_scope(tmp_path) == "global"

    sup = agents_dir / "supagents"
    sup.symlink_to(tmp_path / "missing-target")
    assert detect_scope(tmp_path) == "project"

    sup.unlink()
    sup.write_text("regular file\n", encoding="utf-8")
    assert detect_scope(tmp_path) == "project"

    # Invalid .agents parent itself (broken symlink or regular file) also fails closed to project.
    sup.unlink()
    agents_dir.rmdir()
    agents_dir.symlink_to(tmp_path / "missing-agents")
    assert detect_scope(tmp_path) == "project"

    agents_dir.unlink()
    agents_dir.write_text("file\n", encoding="utf-8")
    assert detect_scope(tmp_path) == "project"


def test_config_and_target_validation_edge_cases(tmp_path: Path) -> None:
    bad_path: Any = 123
    bad_format: Any = "yaml"
    bad_targets_list: Any = []
    bad_targets_val: Any = {"CLAUDE": "not-a-config"}
    with pytest.raises(ValueError, match="NUL"):
        TargetConfig(global_path=Path("~/.foo\0"), project_path=Path(".foo"))
    with pytest.raises(TypeError, match="path string"):
        TargetConfig(global_path=bad_path, project_path=Path(".foo"))
    with pytest.raises(ValueError, match="format must be one of"):
        TargetConfig(global_path=Path("~/.foo"), project_path=Path(".foo"), format=bad_format)
    with pytest.raises(ValueError, match="body_key must be a non-empty string"):
        TargetConfig(global_path=Path("~/.foo"), project_path=Path(".foo"), body_key="")
    with pytest.raises(ValueError, match="requires both global_path and project_path"):
        TargetConfig.from_mapping({"global_path": "~/.foo"})
    with pytest.raises(TypeError, match="filename_suffix must be a string"):
        TargetConfig.from_mapping({"global_path": "~/.foo", "project_path": ".foo", "filename_suffix": 123})
    with pytest.raises(TypeError, match="body_key must be a string"):
        TargetConfig.from_mapping({"global_path": "~/.foo", "project_path": ".foo", "body_key": 123})
    with pytest.raises(TypeError, match="targets must be a mapping"):
        Config(targets=bad_targets_list)
    with pytest.raises(ValueError, match="uppercase form"):
        Config(targets={"123": DEFAULT_TARGETS["CLAUDE"]})
    with pytest.raises(TypeError, match="must be a TargetConfig"):
        Config(targets=bad_targets_val)

    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("targets:\n  claude:\n    global_path: ~/.custom-claude\n", encoding="utf-8")
    loaded = Config.load(cfg_file)
    assert "CLAUDE" not in loaded.explicit_project_targets

    cfg_file.write_text("targets:\n  claude:\n    project_path: .claude/agents\n", encoding="utf-8")
    loaded_proj = Config.load(cfg_file)
    assert "CLAUDE" in loaded_proj.explicit_project_targets
