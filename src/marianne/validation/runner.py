"""Validation runner that orchestrates all checks.

The ValidationRunner collects all registered checks, runs them against
a configuration, and aggregates the results.
"""

from pathlib import Path

from marianne.core.config import JobConfig
from marianne.validation.base import ValidationCheck, ValidationIssue, ValidationSeverity
from marianne.validation.checks import (
    AbsoluteHomePathCheck,
    AliasSelectCheck,
    AliasShadowsClassCheck,
    BashArrayLengthCheck,
    CadenzaOrderingCheck,
    ClassAliasProfileCheck,
    ClassChainAvailabilityCheck,
    ClassChainSummaryCheck,
    ClassesFileValidCheck,
    ClassModelConfigCheck,
    ClassNameResolutionCheck,
    CliRawPromptBashCheck,
    CliSchemaShapeCheck,
    CodeExecutionSandboxCheck,
    DeprecatedSpellingCheck,
    EmptyPatternCheck,
    EnabledSettingsWarningCheck,
    FanOutAssignmentCoverageCheck,
    FanOutMessagingCheck,
    FanOutStringFilterCheck,
    FanOutWithoutDependenciesCheck,
    FanOutWithoutParallelCheck,
    FileExistsOnlyCheck,
    FoldedCommandScalarCheck,
    FormatSyntaxInTemplateCheck,
    InjectionSizeCheck,
    InstrumentFallbackCheck,
    InstrumentNameCheck,
    InteractiveSupportCheck,
    JinjaInValidationPathCheck,
    JinjaSyntaxCheck,
    JinjaUndefinedVariableCheck,
    MemoryAccessInvalidCheck,
    MemoryCamSettingsCheck,
    MemoryCapsInvalidCheck,
    MemoryGrantUnknownCheck,
    MemoryPhasesInvalidCheck,
    MemoryProvenanceOffNote,
    MemoryScopeInvalidCheck,
    MemorySystemUnknownCheck,
    NoUsableInstrumentCheck,
    NoValidationsCheck,
    PlaceholderQuotingCheck,
    PreludeCadenzaFileCheck,
    PromptValidationContractCheck,
    RegexPatternCheck,
    ReservedKeyUseCheck,
    ResetTimezoneCheck,
    SchemaSheetInteractiveCheck,
    ServedContextCheck,
    SheetEffortCheck,
    SheetToolsCheck,
    SkipWhenArchiveFreshCheck,
    SkipWhenSheetRangeCheck,
    TechniqueMcpInstrumentCheck,
    TechniqueSkillPathCheck,
    TemplateFileExistsCheck,
    TimeoutRangeCheck,
    UnpinnedModelCheck,
    ValidationPathScopeCheck,
    ValidationTypeCheck,
    VariableShadowingCheck,
    VersionReferenceCheck,
    WorkspaceParentExistsCheck,
)
from marianne.validation.checks.flow import (
    BypassedRecoveryCheck,
    ConstantUntilCheck,
    FlowConcertTargetCheck,
    ForwardGotoFanOutCheck,
    GotoCycleCheck,
    JinjaFilePathCheck,
    JinjaLoopCollisionCheck,
    LegacyConditionCheck,
    MixedFanOutKeyingCheck,
    RunOrphanReapingScopeCheck,
    UndefinedFlowVariableCheck,
    ZeroCostLoopLimitCheck,
)
from marianne.validation.checks.schema import UnknownFieldCheck
from marianne.validation.checks.structure import (
    AmbiguousFileReferenceCheck,
    CadenzaTargetCheck,
    ConcertTargetCheck,
    DependencyCycleCheck,
    FanOutCoherenceCheck,
    UnreachableSheetCheck,
    UnusedVariableCheck,
    VariableCoverageCheck,
)
from marianne.validation.sheets import sharing_sheets


class ValidationRunner:
    """Orchestrates validation checks against a configuration.

    The runner collects issues from all checks, sorts them by severity,
    and provides summary information for reporting.
    """

    def __init__(self, checks: list[ValidationCheck] | None = None):
        """Initialize with a list of checks.

        Args:
            checks: List of validation checks to run. If None, uses default checks.
        """
        self._checks: list[ValidationCheck] = checks or []

    def add_check(self, check: ValidationCheck) -> None:
        """Add a check to the runner."""
        self._checks.append(check)

    def validate(
        self,
        config: JobConfig,
        config_path: Path,
        raw_yaml: str,
    ) -> list[ValidationIssue]:
        """Run all validation checks against the configuration.

        Args:
            config: Parsed JobConfig object
            config_path: Path to the config file
            raw_yaml: Raw YAML text for line number extraction

        Returns:
            List of all issues found, sorted by severity (errors first)
        """
        all_issues: list[ValidationIssue] = []

        # One validation builds each distinct sheet list once (GH #642); the
        # lists are dropped when this block exits.
        with sharing_sheets(config):
            for check in self._checks:
                try:
                    issues = check.check(config, config_path, raw_yaml)
                    all_issues.extend(issues)
                except Exception as e:  # noqa: BLE001 — failed check becomes an ERROR finding while other checks continue
                    # Don't let one check failure break all validation
                    all_issues.append(
                        ValidationIssue(
                            check_id=check.check_id,
                            severity=ValidationSeverity.ERROR,
                            message=f"Check {check.check_id} failed to execute: {e}",
                            suggestion="This may be a bug in Marianne validation",
                        )
                    )

        # Sort by severity (ERROR > WARNING > INFO)
        severity_order = {
            ValidationSeverity.ERROR: 0,
            ValidationSeverity.WARNING: 1,
            ValidationSeverity.INFO: 2,
        }
        all_issues.sort(key=lambda i: severity_order.get(i.severity, 3))

        return all_issues

    def get_exit_code(self, issues: list[ValidationIssue], *, strict: bool = False) -> int:
        """Determine exit code based on issues found.

        Returns:
            0: No errors (warnings/info OK)
            1: One or more ERROR-severity issues
        """
        return (
            1
            if self.has_errors(issues)
            or (strict and any(i.severity == ValidationSeverity.WARNING for i in issues))
            else 0
        )

    def has_errors(self, issues: list[ValidationIssue]) -> bool:
        """Check if any issues are errors."""
        return any(i.severity == ValidationSeverity.ERROR for i in issues)

    def count_by_severity(self, issues: list[ValidationIssue]) -> dict[ValidationSeverity, int]:
        """Count issues by severity level."""
        counts: dict[ValidationSeverity, int] = {
            ValidationSeverity.ERROR: 0,
            ValidationSeverity.WARNING: 0,
            ValidationSeverity.INFO: 0,
        }
        for issue in issues:
            counts[issue.severity] += 1
        return counts


def create_default_checks() -> list[ValidationCheck]:
    """Create the default set of validation checks.

    Returns all built-in checks in recommended execution order.
    """
    # Note: We return instances, not classes
    # The type checker sees these as ValidationCheck protocol implementations
    checks: list[ValidationCheck] = [
        UnknownFieldCheck(),
        UndefinedFlowVariableCheck(),
        BypassedRecoveryCheck(),
        MixedFanOutKeyingCheck(),
        ConstantUntilCheck(),
        JinjaLoopCollisionCheck(),
        JinjaFilePathCheck(),
        ZeroCostLoopLimitCheck(),
        FlowConcertTargetCheck(),
        ForwardGotoFanOutCheck(),
        GotoCycleCheck(),
        LegacyConditionCheck(),
        RunOrphanReapingScopeCheck(),
        DependencyCycleCheck(),
        FanOutCoherenceCheck(),
        CadenzaTargetCheck(),
        ConcertTargetCheck(),
        VariableCoverageCheck(),
        UnusedVariableCheck(),
        AmbiguousFileReferenceCheck(),
        UnreachableSheetCheck(),
        # Jinja checks (most common issues)
        JinjaSyntaxCheck(),
        JinjaUndefinedVariableCheck(),
        FanOutStringFilterCheck(),
        BashArrayLengthCheck(),
        CliRawPromptBashCheck(),
        # Path checks
        WorkspaceParentExistsCheck(),
        TemplateFileExistsCheck(),
        PreludeCadenzaFileCheck(),
        InjectionSizeCheck(),
        CadenzaOrderingCheck(),
        ValidationPathScopeCheck(),
        AbsoluteHomePathCheck(),
        # Config checks
        RegexPatternCheck(),
        ValidationTypeCheck(),
        FanOutAssignmentCoverageCheck(),
        PromptValidationContractCheck(),
        TimeoutRangeCheck(),
        TechniqueSkillPathCheck(),
        TechniqueMcpInstrumentCheck(),
        MemorySystemUnknownCheck(),
        MemoryPhasesInvalidCheck(),
        MemoryScopeInvalidCheck(),
        MemoryCapsInvalidCheck(),
        MemoryProvenanceOffNote(),
        MemoryAccessInvalidCheck(),
        MemoryGrantUnknownCheck(),
        MemoryCamSettingsCheck(),
        ReservedKeyUseCheck(),
        DeprecatedSpellingCheck(),
        EnabledSettingsWarningCheck(),
        EmptyPatternCheck(),
        VersionReferenceCheck(),
        FoldedCommandScalarCheck(),
        CodeExecutionSandboxCheck(),
        # Instrument checks
        InstrumentNameCheck(),
        InstrumentFallbackCheck(),
        NoUsableInstrumentCheck(),
        ServedContextCheck(),
        InteractiveSupportCheck(),
        # Capability-class checks (V-CLS frame; class state via the one loader)
        ClassNameResolutionCheck(),
        ClassChainAvailabilityCheck(),
        ClassAliasProfileCheck(),
        AliasShadowsClassCheck(),
        ClassModelConfigCheck(),
        AliasSelectCheck(),
        SchemaSheetInteractiveCheck(),
        CliSchemaShapeCheck(),
        SheetEffortCheck(),
        UnpinnedModelCheck(),
        ResetTimezoneCheck(),
        SheetToolsCheck(),
        ClassesFileValidCheck(),
        ClassChainSummaryCheck(),
        # Best-practice checks
        JinjaInValidationPathCheck(),
        PlaceholderQuotingCheck(),
        FormatSyntaxInTemplateCheck(),
        NoValidationsCheck(),
        FileExistsOnlyCheck(),
        FanOutMessagingCheck(),
        FanOutWithoutDependenciesCheck(),
        FanOutWithoutParallelCheck(),
        VariableShadowingCheck(),
        SkipWhenSheetRangeCheck(),
        SkipWhenArchiveFreshCheck(),
    ]
    return checks
