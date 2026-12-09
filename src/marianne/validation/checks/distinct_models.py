"""Declared model independence check (V352, GH #607).

``sheet.distinct_models`` declares that some sheets must run on DISTINCT
effective models: a maker and its judge, or every voice of a fanned-out
stage. Dispatch refuses to seat two sheets of a group on one model and waits,
so a declaration nothing can satisfy would wait for ever. This check refuses
what it can see before the score runs:

- a group names a stage that is not a sheet of this score (never fires);
- a group names fewer than two sheets (nothing to be distinct from);
- a sheet sits in two groups (the two claims could contradict);
- no assignment of the sheets' chains gives every member its own model, so
  the wait could never end.

The chains are built through the one sheet builder with the class snapshot,
exactly as the other class-aware checks do (the V336 pattern), and "the same
model" is the key dispatch uses (``effective_model_key``): the model a chain
entry names, or its profile when it names none.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from marianne.core.config import JobConfig
from marianne.validation.base import ValidationIssue, ValidationSeverity
from marianne.validation.checks._helpers import find_line_in_yaml
from marianne.validation.checks.capability_classes import _load_context


def _satisfiable(chains: list[list[str]]) -> bool:
    """Whether each of ``chains`` can take a different model (Hopcroft-Karp-free).

    With at most a handful of sheets in a group, augmenting-path matching is
    exact and a few microseconds: try to seat each sheet in turn, and let a
    later sheet displace an earlier one when that is what makes room.
    """
    holder: dict[str, int] = {}

    def seat(sheet: int, seen: set[str]) -> bool:
        for model in chains[sheet]:
            if model in seen:
                continue
            seen.add(model)
            previous = holder.get(model)
            if previous is None or seat(previous, seen):
                holder[model] = sheet
                return True
        return False

    return all(seat(sheet, set()) for sheet in range(len(chains)))


class DistinctModelsCheck:
    """V352 (ERROR): a ``sheet.distinct_models`` declaration that cannot hold."""

    @property
    def check_id(self) -> str:
        return "V352"

    @property
    def severity(self) -> ValidationSeverity:
        return ValidationSeverity.ERROR

    @property
    def description(self) -> str:
        return "Checks that a sheet.distinct_models group can be satisfied"

    def check(
        self,
        config: JobConfig,
        config_path: Path,  # noqa: ARG002 (protocol shape)
        raw_yaml: str,
    ) -> list[ValidationIssue]:
        groups: list[list[int]] = config.sheet.distinct_models
        if not groups:
            return []
        issues: list[ValidationIssue] = []
        line = find_line_in_yaml(raw_yaml, "distinct_models")

        def refuse(message: str, suggestion: str, metadata: dict[str, str]) -> None:
            issues.append(
                ValidationIssue(
                    check_id=self.check_id,
                    severity=self.severity,
                    message=message,
                    line=line,
                    context="distinct_models",
                    suggestion=suggestion,
                    metadata=metadata,
                )
            )

        total = config.sheet.total_sheets
        membership: dict[int, list[int]] = {}
        for index, group in enumerate(groups):
            if len(group) < 2:
                refuse(
                    f"sheet.distinct_models group {index + 1} names {len(group)} sheet(s) "
                    f"({group[0]}), so there is nothing for it to be distinct from",
                    "name at least two sheets in the group, or remove the declaration",
                    {"group": str(index), "sheets": ",".join(map(str, group))},
                )
            for stage in group:
                if not 1 <= stage <= total:
                    refuse(
                        f"sheet.distinct_models names sheet {stage}, which this score does "
                        f"not have (it has {total}); the requirement would never apply",
                        f"name sheets 1–{total}, or adjust total_items / fan-out",
                        {"group": str(index), "sheets": str(stage)},
                    )
                membership.setdefault(stage, []).append(index)
        for stage, owners in sorted(membership.items()):
            if len(owners) > 1:
                names = ", ".join(f"{owner + 1}" for owner in owners)
                refuse(
                    f"sheet.distinct_models puts sheet {stage} in groups {names}; "
                    "a sheet belongs to at most one group",
                    "keep sheet in one group and remove it from the others",
                    {"group": ",".join(map(str, owners)), "sheets": str(stage)},
                )
        if issues:
            return issues  # the shape is wrong; matching it would only mislead

        try:
            from marianne.core.sheet import build_sheets, effective_model_key

            ctx = _load_context(self.check_id)
            snapshot = None
            if ctx is not None:
                used = ctx.used_classes(config)
                snapshot = ctx.class_map.snapshot(set(used)) if used else None
            sheets = {s.num: s for s in build_sheets(config, classes=snapshot)}
        except Exception:  # noqa: BLE001 — an unbuildable score is another check's finding
            return []
        if not any(stage in sheets for group in groups for stage in group):
            return []  # no named sheet exists here; the range arm above said so

        for index, group in enumerate(groups):
            chains: list[list[str]] = []
            for stage in group:
                sheet = sheets.get(stage)
                if sheet is None:
                    continue
                entries: list[tuple[str, Any]] = [(sheet.instrument_name, sheet.instrument_config)]
                entries.extend(
                    zip(sheet.instrument_fallbacks, sheet.instrument_fallback_configs, strict=False)
                )
                keys: list[str] = []
                for profile_name, entry_config in entries:
                    key = effective_model_key(profile_name, entry_config.get("model"))
                    if key not in keys:
                        keys.append(key)
                chains.append(keys)
            if chains and not _satisfiable(chains):
                offered = [
                    f"sheet {stage}: {' or '.join(keys)}"
                    for stage, keys in zip(group, chains, strict=False)
                ]
                models = "; ".join(offered)
                this_group = f"[{', '.join(map(str, group))}]"
                refuse(
                    f"sheet.distinct_models group {index + 1} ({this_group}) cannot be satisfied: "
                    f"no assignment of the sheets' chains gives every sheet its own model "
                    f"({models}). Dispatch would never seat them",
                    "give at least one sheet of the group another chain entry on a model "
                    "the others do not use, or remove the declaration",
                    {"group": str(index), "sheets": ",".join(map(str, group))},
                )
        return issues
