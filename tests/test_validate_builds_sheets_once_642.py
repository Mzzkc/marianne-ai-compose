"""GH #642: one validation builds each distinct sheet list once.

``build_sheets`` is the expensive step of validation (about 0.6 s per call
for a 10,000-sheet score). Eleven checks each rebuilt the list, so one
``mzt validate`` cost eleven builds. The builds are now shared for the
duration of one validation, keyed by the class snapshot they were built
with, and never kept past it.

The floor is one build for a score that names no capability class, and two
for one that does: ``CliRawPromptBashCheck`` deliberately builds WITHOUT a
class snapshot (a class-bound sheet keeps its class name there, so it is not
inspected as a raw-shell sheet), and every other consumer builds WITH the
snapshot of the classes the score uses. Those are two different lists.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

import marianne.core.sheet as sheet_module
from marianne.cli import app
from marianne.core.config import JobConfig
from marianne.core.sheet import build_sheets
from marianne.validation import ValidationRunner, create_default_checks
from marianne.validation.sheets import sharing_sheets, sheets_for

runner = CliRunner()

_PLAIN_SCORE = """\
name: plain-642
workspace: ./workspaces/plain-642
instrument: claude-code
sheet:
  size: 1
  total_items: {items}
prompt:
  template: "Work on item {{{{ sheet_num }}}}"
validations:
  - type: file_exists
    path: "{{workspace}}/out-{{sheet_num}}.md"
"""


class _Spy:
    """Counts calls to ``marianne.core.sheet.build_sheets`` with their snapshot digest."""

    def __init__(self) -> None:
        self.digests: list[str | None] = []
        self._real = sheet_module.build_sheets

    def __call__(self, config: JobConfig, *, classes: Any = None) -> Any:
        self.digests.append(None if classes is None else classes.digest)
        return self._real(config, classes=classes)


@pytest.fixture
def spy(monkeypatch: pytest.MonkeyPatch) -> _Spy:
    import sys

    counter = _Spy()
    real = sheet_module.build_sheets
    # Modules that did ``from marianne.core.sheet import build_sheets`` at import
    # time hold their own reference; patch those too so no call escapes the count.
    for name, module in list(sys.modules.items()):
        if name.startswith("marianne") and getattr(module, "build_sheets", None) is real:
            monkeypatch.setattr(module, "build_sheets", counter)
    return counter


def _write_plain(tmp_path: Path, items: int) -> Path:
    path = tmp_path / "plain.yaml"
    path.write_text(_PLAIN_SCORE.format(items=items))
    return path


def _init_score(tmp_path: Path, items: int | None = None) -> Path:
    runner.invoke(app, ["init", "--path", str(tmp_path)])
    path = tmp_path / "my-score.yaml"
    if items is not None:
        content = yaml.safe_load(path.read_text())
        content["sheet"]["total_items"] = items
        path.write_text(yaml.dump(content))
    return path


class TestBuildCountPerValidation:
    def test_score_without_classes_builds_once(self, tmp_path: Path, spy: _Spy) -> None:
        score = _write_plain(tmp_path, items=3)
        result = runner.invoke(app, ["validate", str(score)])
        assert "Traceback" not in result.stdout
        assert len(spy.digests) == 1, spy.digests

    def test_score_using_a_class_builds_once_per_distinct_list(
        self, tmp_path: Path, spy: _Spy
    ) -> None:
        """The ``mzt init`` score names a capability class: two lists, never eleven."""
        score = _init_score(tmp_path)
        result = runner.invoke(app, ["validate", str(score)])
        assert "Traceback" not in result.stdout
        assert len(spy.digests) == 2, spy.digests
        # One list without a class snapshot (the raw-shell check), one with it.
        assert sorted(spy.digests, key=lambda d: d is not None).count(None) == 1
        assert len(set(spy.digests)) == 2

    def test_count_does_not_grow_with_sheet_count(self, tmp_path: Path, spy: _Spy) -> None:
        score = _init_score(tmp_path, items=500)
        runner.invoke(app, ["validate", str(score)])
        assert len(spy.digests) == 2, spy.digests

    def test_runner_alone_builds_each_distinct_list_once(
        self, tmp_path: Path, spy: _Spy
    ) -> None:
        """The dashboard calls the runner without the CLI: the checks alone share."""
        score = _init_score(tmp_path)
        config = JobConfig.from_yaml(score)
        ValidationRunner(create_default_checks()).validate(
            config, score, score.read_text()
        )
        assert len(spy.digests) == len(set(spy.digests)), spy.digests


class TestSharedListsAreTheListsEachCheckSawBefore:
    def test_shared_list_equals_a_direct_build(self, tmp_path: Path) -> None:
        score = _init_score(tmp_path, items=7)
        config = JobConfig.from_yaml(score)
        direct = build_sheets(config)
        with sharing_sheets(config):
            first = sheets_for(config)
            second = sheets_for(config)
        assert first is second
        assert [s.model_dump() for s in first] == [s.model_dump() for s in direct]

    def test_distinct_snapshots_get_distinct_lists(self, tmp_path: Path) -> None:
        from marianne.instruments.classes import load_class_map
        from marianne.instruments.loader import load_all_profiles

        score = _init_score(tmp_path, items=3)
        config = JobConfig.from_yaml(score)
        class_map = load_class_map(profile_names=set(load_all_profiles()))
        snapshot = class_map.snapshot(set(class_map.classes))
        with sharing_sheets(config):
            without = sheets_for(config)
            with_classes = sheets_for(config, classes=snapshot)
            again = sheets_for(config, classes=class_map.snapshot(set(class_map.classes)))
        assert without is not with_classes
        assert again is with_classes  # equal digest, same list
        assert [s.model_dump() for s in with_classes] == [
            s.model_dump() for s in build_sheets(config, classes=snapshot)
        ]


class TestScopeHygiene:
    def test_nothing_is_kept_after_the_scope_closes(self, tmp_path: Path, spy: _Spy) -> None:
        config = JobConfig.from_yaml(_write_plain(tmp_path, items=2))
        with sharing_sheets(config):
            sheets_for(config)
        sheets_for(config)  # outside any scope: builds fresh
        assert len(spy.digests) == 2

    def test_calls_outside_any_scope_always_build(self, tmp_path: Path, spy: _Spy) -> None:
        config = JobConfig.from_yaml(_write_plain(tmp_path, items=2))
        sheets_for(config)
        sheets_for(config)
        assert len(spy.digests) == 2

    def test_a_different_config_inside_a_scope_is_not_served_the_cached_list(
        self, tmp_path: Path
    ) -> None:
        one = JobConfig.from_yaml(_write_plain(tmp_path, items=2))
        other = one.model_copy(deep=True)
        other.sheet.total_items = 5
        with sharing_sheets(one):
            assert len(sheets_for(one)) == 2
            assert len(sheets_for(other)) == 5

    def test_scope_closes_when_a_check_raises(self, tmp_path: Path, spy: _Spy) -> None:
        config = JobConfig.from_yaml(_write_plain(tmp_path, items=2))
        with pytest.raises(RuntimeError), sharing_sheets(config):
            sheets_for(config)
            raise RuntimeError("boom")
        sheets_for(config)
        assert len(spy.digests) == 2

    def test_failed_build_is_not_cached(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = JobConfig.from_yaml(_write_plain(tmp_path, items=2))
        real = sheet_module.build_sheets
        attempts: list[int] = []

        def flaky(cfg: JobConfig, *, classes: Any = None) -> Any:
            attempts.append(1)
            if len(attempts) == 1:
                raise ValueError("first build fails")
            return real(cfg, classes=classes)

        monkeypatch.setattr("marianne.core.sheet.build_sheets", flaky)
        with sharing_sheets(config):
            with pytest.raises(ValueError):
                sheets_for(config)
            assert len(sheets_for(config)) == 2
        assert len(attempts) == 2

    def test_validating_a_mutated_config_again_sees_the_mutation(self, tmp_path: Path) -> None:
        """No list survives from one validation to the next."""
        score = _write_plain(tmp_path, items=2)
        config = JobConfig.from_yaml(score)
        checks = create_default_checks()
        raw = score.read_text()
        ValidationRunner(checks).validate(config, score, raw)
        config.sheet.total_items = 4
        seen: list[int] = []
        with sharing_sheets(config):
            seen.append(len(sheets_for(config)))
        assert seen == [4]

    def test_nested_scope_for_the_same_config_reuses_the_outer_lists(
        self, tmp_path: Path, spy: _Spy
    ) -> None:
        """The CLI opens a scope around the runner, which opens its own."""
        config = JobConfig.from_yaml(_write_plain(tmp_path, items=2))
        with sharing_sheets(config):
            sheets_for(config)
            with sharing_sheets(config):
                sheets_for(config)
        assert len(spy.digests) == 1
