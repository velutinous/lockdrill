from pathlib import Path

import pytest

from lockdrill.config import load_config, parse_config, parse_duration
from lockdrill.errors import ConfigError


def test_durations():
    assert parse_duration("250ms", "x") == 0.25
    assert parse_duration("2s", "x") == 2
    assert parse_duration("5m", "x") == 300
    assert parse_duration(3, "x") == 3
    with pytest.raises(ConfigError):
        parse_duration("soon", "x")


def test_minimal_config(tmp_path):
    cfg = parse_config({"migrations": {"dir": "m"}}, tmp_path)
    assert cfg.postgres.image == "postgres:17" and cfg.workload.clients == 0
    assert cfg.recovery == ["transaction", "down", "restore"]


@pytest.mark.parametrize(
    "raw",
    [
        {"bogus": 1},
        {"postgres": {"settings": {"shared_buffers": "1GB; DROP"}}},
        {"postgres": {"image": "postgres:17 --privileged"}},
        {"apps": [{"name": "a"}]},
        {"apps": [{"name": "a", "command": "python app.py"}]},
        {"workload": {"operations": [{"name": "x"}]}},
        {"recovery": ["teleport"]},
        {"limits": {"sample_interval": "1ms"}},
        {"redaction": {"patterns": ["("]}},
        {"version": 2},
    ],
)
def test_invalid_configs(tmp_path, raw):
    with pytest.raises(ConfigError):
        parse_config(raw, tmp_path)


def test_extends_merges_mappings(tmp_path):
    (tmp_path / "base.yaml").write_text("version: 1\nname: base\nlimits: {total_timeout: 5m, max_lock_wait: 1s}\nmigrations: {dir: a}\n")
    (tmp_path / "lab.yaml").write_text("extends: base.yaml\nname: child\nlimits: {total_timeout: 1m}\n")
    cfg = load_config(tmp_path / "lab.yaml")
    assert cfg.name == "child" and cfg.limits.total_timeout == 60 and cfg.limits.max_lock_wait == 1
    assert cfg.migrations.dir == Path("a")


def test_extends_loop_detected(tmp_path):
    (tmp_path / "a.yaml").write_text("extends: b.yaml\n")
    (tmp_path / "b.yaml").write_text("extends: a.yaml\n")
    with pytest.raises(ConfigError):
        load_config(tmp_path / "a.yaml")


def test_examples_parse():
    root = Path(__file__).resolve().parents[1] / "examples" / "orders"
    for f in sorted(root.glob("[0-9]-*.yaml")):
        cfg = load_config(f)
        assert cfg.workload.operations and cfg.dataset["tables"]
