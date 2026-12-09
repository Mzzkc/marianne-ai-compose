"""Validation check implementations.

This module contains all the built-in validation checks organized by category:
- jinja: Template syntax and undefined variable checks
- paths: File and directory existence checks
- config: Configuration structure and value checks
"""

from marianne.validation.checks.best_practices import (
    FanOutMessagingCheck,
    FanOutWithoutDependenciesCheck,
    FanOutWithoutParallelCheck,
    FileExistsOnlyCheck,
    FormatSyntaxInTemplateCheck,
    JinjaInValidationPathCheck,
    NoValidationsCheck,
    PlaceholderQuotingCheck,
    SkipWhenArchiveFreshCheck,
    SkipWhenSheetRangeCheck,
    VariableShadowingCheck,
)
from marianne.validation.checks.capability_classes import (
    AliasSelectCheck,
    AliasShadowsClassCheck,
    ClassAliasProfileCheck,
    ClassChainAvailabilityCheck,
    ClassChainSummaryCheck,
    ClassesFileValidCheck,
    ClassModelConfigCheck,
    ClassNameResolutionCheck,
    CliSchemaShapeCheck,
    SchemaSheetInteractiveCheck,
)
from marianne.validation.checks.cli import (
    CliRawPromptBashCheck,
    FanOutAssignmentCoverageCheck,
    PromptValidationContractCheck,
)
from marianne.validation.checks.config import (
    CodeExecutionSandboxCheck,
    EmptyPatternCheck,
    FoldedCommandScalarCheck,
    InstrumentFallbackCheck,
    InstrumentNameCheck,
    InteractiveSupportCheck,
    NoUsableInstrumentCheck,
    RegexPatternCheck,
    ServedContextCheck,
    TimeoutRangeCheck,
    ValidationTypeCheck,
    VersionReferenceCheck,
)
from marianne.validation.checks.distinct_models import DistinctModelsCheck
from marianne.validation.checks.instrument_effort import SheetEffortCheck
from marianne.validation.checks.instrument_model_pin import UnpinnedModelCheck
from marianne.validation.checks.instrument_tools import SheetToolsCheck
from marianne.validation.checks.jinja import (
    BashArrayLengthCheck,
    FanOutStringFilterCheck,
    JinjaSyntaxCheck,
    JinjaUndefinedVariableCheck,
)
from marianne.validation.checks.memory import (
    MemoryAccessInvalidCheck,
    MemoryCamSettingsCheck,
    MemoryCapsInvalidCheck,
    MemoryGrantUnknownCheck,
    MemoryPhasesInvalidCheck,
    MemoryProvenanceOffNote,
    MemoryScopeInvalidCheck,
    MemorySystemUnknownCheck,
)
from marianne.validation.checks.paths import (
    AbsoluteHomePathCheck,
    CadenzaOrderingCheck,
    InjectionSizeCheck,
    PreludeCadenzaFileCheck,
    TemplateFileExistsCheck,
    ValidationPathScopeCheck,
    WorkspaceParentExistsCheck,
)
from marianne.validation.checks.reserved import (
    DeprecatedSpellingCheck,
    EnabledSettingsWarningCheck,
    ReservedKeyUseCheck,
)
from marianne.validation.checks.techniques import (
    TechniqueMcpInstrumentCheck,
    TechniqueSkillPathCheck,
)

__all__ = [
    "MemoryAccessInvalidCheck",
    "MemoryCamSettingsCheck",
    "MemoryCapsInvalidCheck",
    "MemoryGrantUnknownCheck",
    "MemoryPhasesInvalidCheck",
    "MemoryProvenanceOffNote",
    "MemoryScopeInvalidCheck",
    "MemorySystemUnknownCheck",
    "DeprecatedSpellingCheck",
    "EnabledSettingsWarningCheck",
    "ReservedKeyUseCheck",
    "CadenzaOrderingCheck",
    "CodeExecutionSandboxCheck",
    # Jinja checks
    "JinjaSyntaxCheck",
    "JinjaUndefinedVariableCheck",
    "FanOutStringFilterCheck",
    "BashArrayLengthCheck",
    "CliRawPromptBashCheck",
    "FanOutAssignmentCoverageCheck",
    "PromptValidationContractCheck",
    # Path checks
    "WorkspaceParentExistsCheck",
    "AbsoluteHomePathCheck",
    "TemplateFileExistsCheck",
    "InjectionSizeCheck",
    "PreludeCadenzaFileCheck",
    "ValidationPathScopeCheck",
    # Config checks
    "FoldedCommandScalarCheck",
    "RegexPatternCheck",
    "ValidationTypeCheck",
    "TimeoutRangeCheck",
    "EmptyPatternCheck",
    "VersionReferenceCheck",
    "InstrumentFallbackCheck",
    "NoUsableInstrumentCheck",
    "ServedContextCheck",
    "InstrumentNameCheck",
    "InteractiveSupportCheck",
    "DistinctModelsCheck",
    "ClassNameResolutionCheck",
    "ClassChainAvailabilityCheck",
    "ClassAliasProfileCheck",
    "AliasShadowsClassCheck",
    "AliasSelectCheck",
    "CliSchemaShapeCheck",
    "SchemaSheetInteractiveCheck",
    "SheetEffortCheck",
    "UnpinnedModelCheck",
    "SheetToolsCheck",
    "ClassModelConfigCheck",
    "ClassesFileValidCheck",
    "ClassChainSummaryCheck",
    # Best-practice checks
    "JinjaInValidationPathCheck",
    "PlaceholderQuotingCheck",
    "FormatSyntaxInTemplateCheck",
    "NoValidationsCheck",
    "FileExistsOnlyCheck",
    "FanOutMessagingCheck",
    "FanOutWithoutDependenciesCheck",
    "FanOutWithoutParallelCheck",
    "VariableShadowingCheck",
    "SkipWhenSheetRangeCheck",
    "SkipWhenArchiveFreshCheck",
    # Technique checks
    "TechniqueSkillPathCheck",
    "TechniqueMcpInstrumentCheck",
]
