"""V353: a model the score names can read a dated reset but has no clock.

Regex intent is undecidable in general. Probe supported unzoned dated-reset
wordings against their reset-clause-free controls. Generic quota patterns and
patterns requiring an explicit text zone therefore do not earn this warning.
"""

import re
from pathlib import Path

from marianne.core.config import JobConfig
from marianne.core.config.instruments import InstrumentProfile
from marianne.validation.base import ValidationIssue, ValidationSeverity
from marianne.validation.checks._helpers import find_line_in_yaml
from marianne.validation.checks.capability_classes import _load_context
from marianne.validation.sheets import sheets_for

# (dated witness, same refusal without its reset clause).
_DATED_WITNESSES = (
    ("Your limit will reset at 2026-12-09 07:34:25", ""),
    (
        "Usage limit reached for 5 hour. Your limit will reset at 2026-12-09 07:34:25",
        "Usage limit reached for 5 hour.",
    ),
    ("Limit Exhausted. Your limit will reset at 2026-12-09 07:34:25", "Limit Exhausted."),
    ("Rate limit reached; resets on 2026-12-09T07:34:25", "Rate limit reached;"),
    ("quota exceeded; reset at 2026-12-09 07:34", "quota exceeded;"),
)


def _recognises_unzoned_date(profile: InstrumentProfile, model: str | None = None) -> bool:
    """True when ``profile`` can read a dated reset but has no clock for ``model``.

    The clock is the model's when its row declares one, else the profile's.
    ``model`` None is the profile's default model.
    """
    if profile.reset_timezone_for(model) is not None or profile.model_states_no_dated_resets(model):
        return False
    patterns: list[str] = []
    if profile.kind == "cli" and profile.cli is not None:
        patterns.extend(profile.cli.errors.rate_limit_patterns)
        if profile.cli.interactive is not None:
            patterns.extend(profile.cli.interactive.rate_limit_screen_patterns)
    elif profile.http is not None:
        patterns.extend(profile.http.errors.rate_limit_patterns)
    for pattern in patterns:
        regex = re.compile(pattern, re.IGNORECASE)
        if any(
            regex.search(witness) and not regex.search(control)
            for witness, control in _DATED_WITNESSES
        ):
            return True
    return False


class ResetTimezoneCheck:
    """Warn once per resolved used profile, including alias/class fallbacks."""

    @property
    def check_id(self) -> str:
        return "V353"

    @property
    def severity(self) -> ValidationSeverity:
        return ValidationSeverity.WARNING

    @property
    def description(self) -> str:
        return "Warns when a dated reset pattern has no declared provider timezone"

    def check(
        self,
        config: JobConfig,
        config_path: Path,
        raw_yaml: str,
    ) -> list[ValidationIssue]:
        ctx = _load_context(self.check_id)
        if ctx is None:
            return []
        try:
            used = ctx.used_classes(config)
            sheets = sheets_for(
                config, classes=ctx.class_map.snapshot(set(used)) if used else None
            )
        except Exception:  # noqa: BLE001 — unbuildable scores belong to other checks
            return []
        # Each chain entry runs one model, and the clock may differ per model.
        # Only a model the score names is judged: that is the one choice the
        # score's author can change. An entry that names none runs the
        # profile's default or the harness's own, which the profile owns.
        routes: set[tuple[str, str]] = set()
        for sheet in sheets:
            entries = [(sheet.instrument_name, sheet.instrument_config)]
            entries += list(
                zip(sheet.instrument_fallbacks, sheet.instrument_fallback_configs, strict=False)
            )
            for name, entry_config in entries:
                model = (entry_config or {}).get("model")
                if model:
                    routes.add((name, str(model)))
        issues = []
        warned: set[str] = set()
        for name, model in sorted(routes):
            profile = ctx.profiles.get(name)
            if name in warned or profile is None or not _recognises_unzoned_date(profile, model):
                continue
            warned.add(name)
            on_model = f" for model '{model}'"
            key = f"{profile.kind if profile.kind == 'http' else 'cli'}.errors.reset_timezone"
            issues.append(
                ValidationIssue(
                    check_id=self.check_id,
                    severity=self.severity,
                    message=(
                        f"Instrument '{name}' recognises dated reset times but declares no "
                        f"provider timezone{on_model}; unzoned dates trigger a 60-second "
                        "wait and recheck."
                    ),
                    line=find_line_in_yaml(raw_yaml, "instrument"),
                    context=name,
                    suggestion=(
                        f"Set reset_timezone on the model's entry in the profile's models, or "
                        f"{key} for every model, to the provider's IANA zone or signed HH:MM "
                        "offset."
                    ),
                )
            )
        return issues
