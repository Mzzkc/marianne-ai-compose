"""V353: a selected profile recognises a dated reset but declares no clock.

Regex intent is undecidable in general. Probe supported unzoned dated-reset
wordings against their reset-clause-free controls. Generic quota patterns and
patterns requiring an explicit text zone therefore do not earn this warning.
"""

import re
from pathlib import Path

from marianne.core.config import JobConfig
from marianne.core.config.instruments import InstrumentProfile
from marianne.core.sheet import build_sheets
from marianne.validation.base import ValidationIssue, ValidationSeverity
from marianne.validation.checks._helpers import find_line_in_yaml
from marianne.validation.checks.capability_classes import _load_context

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


def _recognises_unzoned_date(profile: InstrumentProfile) -> bool:
    if profile.reset_timezone is not None:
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
            sheets = build_sheets(
                config, classes=ctx.class_map.snapshot(set(used)) if used else None
            )
        except Exception:  # noqa: BLE001 — unbuildable scores belong to other checks
            return []
        names = {
            name
            for sheet in sheets
            for name in (
                sheet.instrument_name,
                *sheet.instrument_fallbacks,
            )
        }
        issues = []
        for name in sorted(names):
            profile = ctx.profiles.get(name)
            if profile is None or not _recognises_unzoned_date(profile):
                continue
            key = f"{profile.kind if profile.kind == 'http' else 'cli'}.errors.reset_timezone"
            issues.append(
                ValidationIssue(
                    check_id=self.check_id,
                    severity=self.severity,
                    message=(
                        f"Instrument '{name}' recognises dated reset times but declares no "
                        "provider timezone; unzoned dates trigger a 60-second wait and recheck."
                    ),
                    line=find_line_in_yaml(raw_yaml, "instrument"),
                    context=name,
                    suggestion=f"Set {key} to the provider's IANA zone or signed HH:MM offset.",
                )
            )
        return issues
