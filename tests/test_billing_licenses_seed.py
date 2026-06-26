"""Tests for the licenses.yaml seed-to-mount migration (Slice 4 of PR #11)."""
from __future__ import annotations

from aeuf.core.billing import ensure_licenses_seed


def test_seed_copies_when_target_missing(tmp_path):
    seed = tmp_path / "image_data" / "licenses.yaml"
    seed.parent.mkdir()
    seed.write_text("billing_transition_date: '2026-06-01'\nvendors: {}\n")
    target = tmp_path / "mount" / "licenses.yaml"
    assert ensure_licenses_seed(target=target, seed_source=seed) is True
    assert target.exists()
    assert target.read_text() == seed.read_text()


def test_seed_is_noop_when_target_present(tmp_path):
    seed = tmp_path / "image_data" / "licenses.yaml"
    seed.parent.mkdir()
    seed.write_text("seed: yes\n")
    target = tmp_path / "mount" / "licenses.yaml"
    target.parent.mkdir()
    target.write_text("mount: keep\n")
    assert ensure_licenses_seed(target=target, seed_source=seed) is False
    assert target.read_text() == "mount: keep\n", "must NOT overwrite admin edits"


def test_seed_handles_missing_source(tmp_path):
    """Image without the seed file shouldn't crash — admin populates via UI."""
    target = tmp_path / "mount" / "licenses.yaml"
    assert ensure_licenses_seed(target=target, seed_source=tmp_path / "absent.yaml") is False
    assert not target.exists()


def test_seed_handles_same_source_and_target(tmp_path):
    """Local-dev edge case: CONFIG_PATH == seed source (i.e., data/licenses.yaml).
    The copy must skip rather than truncating itself."""
    same = tmp_path / "licenses.yaml"
    same.write_text("config: existing\n")
    assert ensure_licenses_seed(target=same, seed_source=same) is False
    assert same.read_text() == "config: existing\n"
