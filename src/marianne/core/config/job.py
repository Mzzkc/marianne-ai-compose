"""Job and sheet configuration models.

Defines the top-level JobConfig, SheetConfig, and PromptConfig models.
"""

from __future__ import annotations

import re
import warnings
from collections.abc import Mapping
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal

import yaml
from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationInfo,
    field_validator,
    model_validator,
)

if TYPE_CHECKING:
    from marianne.core.fan_out import FanOutMetadata  # noqa: F401

from marianne.core.config.a2a import AgentCard
from marianne.core.config.backend import BridgeConfig
from marianne.core.config.execution import (
    CircuitBreakerConfig,
    CodeExecutionConfig,
    CostLimitConfig,
    ParallelConfig,
    RateLimitConfig,
    RetryConfig,
    SkipWhenCommand,
    StaleDetectionConfig,
    ValidationRule,
)
from marianne.core.config.flow import (
    MAX_LOOP_ITERATIONS,
    FlowConfigError,
    FlowIssue,
    LoopConfig,
    SheetSpan,
    SheetTriggerConfig,
    canonical_span,
    span_bounds,
    span_range,
)
from marianne.core.config.instrument_settings import InstrumentSettings
from marianne.core.config.judgment import JudgmentConfig
from marianne.core.config.learning import (
    CheckpointConfig,
    GroundingConfig,
    LearningConfig,
)
from marianne.core.config.memory import MemoryConfig
from marianne.core.config.orchestration import (
    ConcertConfig,
    ConductorConfig,
    NotificationConfig,
    PostSuccessHookConfig,
    ScheduleConfig,
)
from marianne.core.config.schema_walk import UnknownScoreField, strip_unknown_score_fields
from marianne.core.config.spec import SpecCorpusConfig
from marianne.core.config.techniques import TechniqueConfig
from marianne.core.config.workspace import (
    AIReviewConfig,
    CrossSheetConfig,
    FeedbackConfig,
    IsolationConfig,
    LogConfig,
    WorkspaceLifecycleConfig,
    default_workspace_for,
)
from marianne.core.constants import DEFAULT_INSTRUMENT_NAME, FLOW_RESERVED_NAMES, STATE_DB_FILENAME
from marianne.core.expressions import ExpressionError, parse_expression
from marianne.core.validation_condition import check_validation_condition
from marianne.telemetry.config import TelemetryConfig

MAX_VARIABLE_FAN_OUT_WIDTH: Final[int] = 1000
"""Upper bound on a fan-out width resolved from a prompt variable (#569)."""

_VARIABLE_INTEGER_REF: Final[re.Pattern[str]] = re.compile(
    r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)\s*\}\}"
)
_WHOLE_NUMBER: Final[re.Pattern[str]] = re.compile(r"[0-9]+")

_ECHO_LIMIT: Final[int] = 10**10
"""An out-of-range value is echoed in a message only below this; beyond it, described."""


def _significant_digits(value: object) -> str | None:
    """The significant digits of a digit string, or ``None`` when it is not one.

    ``""`` means zero. Judging by text is what keeps the resolver total: CPython
    raises ``ValueError`` instead of converting a digit run longer than
    ``sys.get_int_max_str_digits()`` (4300 by default), so whether a string is
    a number cannot be left to ``int()``. Leading zeroes carry no magnitude and
    are dropped here, so a valid value survives any number of them.
    """
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not _WHOLE_NUMBER.fullmatch(stripped):
        return None
    return stripped.lstrip("0")


def _not_a_reference(value: object, *, noun: str, check: str) -> FlowIssue:
    """The value is neither an integer nor a bare ``{{ name }}`` reference."""
    return FlowIssue(
        check=check,
        span=None,
        message=f"{value!r} is not a {noun} or a '{{{{ variable }}}}' reference",
        hint="Use an integer or '{{ variable }}' naming a prompt.variables entry",
    )


def _not_declared(name: str, *, check: str) -> FlowIssue:
    """No ``prompt.variables`` entry answers this reference."""
    return FlowIssue(
        check=check,
        span=None,
        message=f"variable {name!r} is not declared in prompt.variables",
        hint="Declare it under prompt.variables",
    )


def _not_a_whole_number(name: str, value: object, *, noun: str, check: str) -> FlowIssue:
    """The variable is declared, but its value is not an integer."""
    return FlowIssue(
        check=check,
        span=None,
        message=f"variable {name!r} is {value!r}; a {noun} must be a whole number",
    )


def _out_of_range(name: str, number: int | None, *, bound: int, noun: str, check: str) -> FlowIssue:
    """The value is a whole number outside ``1..bound``.

    ``number`` is the value, or ``None`` when it is too long to convert or to
    show. A number is echoed only while it is short: CPython raises for an
    ``int`` it cannot format (beyond ``sys.get_int_max_str_digits()``), and
    a 300-digit value is not worth reading even where it converts. ``abs()``
    and a comparison never format anything.
    """
    if number is not None and abs(number) < _ECHO_LIMIT:
        found = f"resolves to {number}"
    else:
        found = "is out of range"
    return FlowIssue(
        check=check,
        span=None,
        message=f"variable {name!r} {found}; a {noun} must be 1-{bound}",
    )


def resolve_variable_integer(
    value: object,
    variables: Mapping[str, object],
    *,
    bound: int,
    noun: str,
    check: str,
) -> int | FlowIssue:
    """Resolve one integer field that may be a bare ``{{ name }}`` reference (#569, #568).

    A literal integer is returned unchanged and is left for the model field's
    own validation. The caller's ``bound`` applies only to variable
    references. A boolean or any other non-string value returns an issue
    saying the value is not a ``noun``.

    A string must be exactly one bare ``{{ name }}`` reference, optionally
    dotted (``{{ a.b }}``) and padded with whitespace. The ``variables``
    mapping is walked along that name; a missing step, or a step whose value
    is ``None``, is ``_not_declared``. What is found must be an integer or a
    string of ASCII digits (no sign), in ``1..bound``:

    - an integer is echoed in the out-of-range message when its absolute
      value is below ``10**10``;
    - a digit string is judged by its significant digits, so leading zeroes
      never count against it. Surrounding whitespace is ignored. Up to the
      bound's own digit count it is converted and echoed like an integer;
      longer values return an out-of-range issue without conversion or
      echoing the value. This avoids CPython's integer-conversion limit.
    - any other value (a float, a ``bool``, other text, an empty string) is
      ``_not_a_whole_number``.

    Args:
        value: One field value, e.g. from ``sheet.fan_out`` or a loop cap.
        variables: The declared ``prompt.variables`` mapping.
        bound: The inclusive upper bound for a resolved value.
        noun: What the field is called in messages ("width", "loop cap").
        check: The flow check id stamped on every issue.

    Returns:
        The integer, or one ``FlowIssue`` naming the reason. The issue
        carries no span: the caller supplies it. Invalid values return
        issues rather than raising validation errors.
    """
    cap_digits = len(str(bound))
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if not isinstance(value, str):
        return _not_a_reference(value, noun=noun, check=check)
    match = _VARIABLE_INTEGER_REF.fullmatch(value.strip())
    if match is None:
        return _not_a_reference(value, noun=noun, check=check)
    name = match.group(1)
    found: object = variables
    for part in name.split("."):
        if not isinstance(found, Mapping) or found.get(part) is None:
            return _not_declared(name, check=check)
        found = found[part]
    if isinstance(found, bool):
        return _not_a_whole_number(name, found, noun=noun, check=check)
    if isinstance(found, int):
        number: int | None = found
    else:
        digits = _significant_digits(found)
        if digits is None:
            return _not_a_whole_number(name, found, noun=noun, check=check)
        if not digits:
            number = 0  # every digit is a zero: a whole number, and out of range
        elif len(digits) <= cap_digits:
            number = int(digits)  # at most the bound's own digit count: always convertible
        else:
            # More significant digits than the bound has, so out of range;
            # also too long for int() to convert or for a message to show.
            number = None
    if number is None or not 1 <= number <= bound:
        return _out_of_range(name, number, bound=bound, noun=noun, check=check)
    return number


def resolve_fan_out_width(width: object, variables: Mapping[str, object]) -> int | FlowIssue:
    """Resolve one ``sheet.fan_out`` value to an integer width (#569).

    A literal integer is returned unchanged and is left for ``SheetConfig``
    to validate. The ``1..MAX_VARIABLE_FAN_OUT_WIDTH`` bound applies only
    to variable references. A boolean or any other non-string value returns
    an invalid-width issue.

    A string must be exactly one bare ``{{ name }}`` reference, optionally
    dotted (``{{ a.b }}``) and padded with whitespace. The ``variables``
    mapping is walked along that name; a missing step, or a step whose value
    is ``None``, is ``_not_declared``. What is found must be an integer or a
    string of ASCII digits (no sign), in ``1..MAX_VARIABLE_FAN_OUT_WIDTH``:

    - an integer is echoed in the out-of-range message when its absolute
      value is below ``10**10``;
    - a digit string is judged by its significant digits, so leading zeroes
      never count against it. Surrounding whitespace is ignored. Up to the
      cap's own digit count it is converted and echoed like an integer;
      longer values return an out-of-range issue without conversion or
      echoing the value. This avoids CPython's integer-conversion limit.
    - any other value (a float, a ``bool``, other text, an empty string) is
      ``_not_a_whole_number``.

    Args:
        width: One value from ``sheet.fan_out``.
        variables: The declared ``prompt.variables`` mapping.

    Returns:
        The width, or one ``FlowIssue`` (``V-FLOW-25``) naming the reason.
        The issue carries no span: the caller supplies the stage. Invalid
        widths return issues rather than raising validation errors.
    """
    return resolve_variable_integer(
        width,
        variables,
        bound=MAX_VARIABLE_FAN_OUT_WIDTH,
        noun="width",
        check="V-FLOW-25",
    )


def _declared_prompt_variables(data: dict[str, object]) -> Mapping[str, object]:
    """The declared ``prompt.variables`` of a raw ``JobConfig`` payload (#569, #568).

    A ``mode="before"`` validator receives whichever shape the caller
    passed: the raw mapping from YAML, or a ``PromptConfig`` an embedder
    built first. Both declare variables; read them from either, or the
    model form reports every variable as "not declared".
    """
    prompt = data.get("prompt")
    if isinstance(prompt, PromptConfig):
        declared: object = prompt.variables
    elif isinstance(prompt, dict):
        declared = prompt.get("variables")
    else:
        declared = None
    return declared if isinstance(declared, Mapping) else {}


class InjectionCategory(str, Enum):
    """Category for injected content in prelude/cadenza system.

    Determines WHERE in the prompt the injected content appears:
    - context: Background knowledge, after template body
    - skill: Methodology/instructions, after preamble
    - tool: Available actions, after preamble
    """

    CONTEXT = "context"
    SKILL = "skill"
    TOOL = "tool"


class InjectionItem(BaseModel):
    """A single injection item referencing a file or directory with a category.

    Used in prelude (all sheets) and cadenzas (per-sheet) to inject
    file content into prompts at category-appropriate locations.

    Supports two mutually exclusive modes:
    - ``file``: inject a single file's content
    - ``directory``: inject all files in a directory (directory cadenza)
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    file: str | None = Field(
        default=None,
        description="Path to a single file to inject. Supports Jinja templating.",
    )
    directory: str | None = Field(
        default=None,
        description="Path to a directory. All files in the directory are injected. "
        "Text files are injected inline. Binary files are injected as "
        "structured read instructions with absolute paths. "
        "Supports Jinja templating.",
    )
    as_: InjectionCategory = Field(
        alias="as",
        description="Category determining prompt placement: "
        "'context' (background), 'skill' (methodology), or 'tool' (actions).",
    )
    required: bool = Field(
        default=False,
        description=(
            "Fail the sheet before execution when this attachment cannot be read. "
            "Persistent-agent identity, memory, and active cadenza attachments "
            "should set this true; legacy optional context remains false by default."
        ),
    )
    max_bytes: int | None = Field(
        default=None,
        gt=0,
        description=(
            "Cap on the bytes this item injects (a directory sums its text files). "
            "Unset = no cap. Over the cap, a required item fails the sheet before "
            "execution with the measured size, and an optional item is dropped with "
            "a warning — never silently shipped as an over-sized prompt. A cadenza "
            "ledger that grows with every sheet (an `active/` directory, a memory "
            "file) needs this, or the token warning fires only after assembly (GH #474)."
        ),
    )

    @model_validator(mode="after")
    def exactly_one_source(self) -> InjectionItem:
        """Ensure exactly one of file or directory is specified."""
        if self.file and self.directory:
            raise ValueError("Specify 'file' or 'directory', not both.")
        if not self.file and not self.directory:
            raise ValueError("One of 'file' or 'directory' is required.")
        return self


class MovementCadenzaItem(InjectionItem):
    """A cadenza declared on a movement, so it reaches every voice of that stage (#571).

    Same shape as an :class:`InjectionItem` (``file`` or ``directory``,
    ``as``, ``required``, ``max_bytes``), plus ``voice`` to narrow the item
    to one voice of the fan-out instead of every voice. Legal only under
    ``movements.<n>.cadenzas``; a ``voice`` spelled under ``sheet.prelude``
    or ``sheet.cadenzas`` is an unknown field there: it is stripped and
    reported as V010 (a warning that names ``movements.cadenzas.voice``).
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    voice: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Deliver this item to one voice of the movement only — the "
            "fan-out instance number, 1-based (movement cadenzas only). "
            "Unset (the default) reaches every voice of the movement. "
            "Compare with the `{{ voice }}` template variable, which "
            "renders per voice inside a path (1 on a movement with a single "
            "voice). A voice the movement does not have reaches nobody "
            "(V216 reports it)."
        ),
    )


AliasSelect = Literal["cycle", "spread", "cheapest", "widest", "balance"]


class AliasEntry(BaseModel):
    """One entry of a multi-entry alias chain: a profile and its settings."""

    model_config = ConfigDict(extra="forbid")

    profile: str = Field(
        min_length=1,
        description="Name of the registered instrument profile this entry binds",
    )
    config: InstrumentSettings = Field(
        default_factory=InstrumentSettings,
        description="Settings for this entry (model, timeout_seconds, ...), merged "
        "over the profile's defaults when the entry is the one dispatched.",
    )

    @model_validator(mode="before")
    @classmethod
    def _accept_bare_profile(cls, value: object) -> object:
        return {"profile": value} if isinstance(value, str) else value


class InstrumentDef(BaseModel):
    """A named instrument definition within a score.

    Allows a score to declare reusable instrument aliases that reference
    registered instrument profiles with optional configuration overrides.
    These aliases can then be referenced by name in per-sheet or per-movement
    instrument assignments.

    An alias binds ONE profile (``profile`` + ``config``) or an ordered
    ``chain`` of entries with ``select`` modifiers that decide which entry a
    given sheet starts on; the rest of the chain follows as that sheet's
    fallbacks. Build-time modifiers order the chain per sheet; ``balance`` is
    applied by the conductor at dispatch.

    Example YAML::

        instruments:
          fast-writer:
            profile: gemini-cli
            config:
              model: gemini-2.5-flash
              timeout_seconds: 300
          reviewer:
            chain:
              - {profile: codex-cli, config: {model: gpt-6-astra}}
              - {profile: claude-code, config: {model: claude-opus-5-5}}
              - {profile: opencode, config: {model: zai-coding-plan/glm-5.3-flash}}
            select: [spread, balance]
    """

    model_config = ConfigDict(extra="forbid")

    profile: str | None = Field(
        default=None,
        min_length=1,
        description="Name of the registered instrument profile, e.g. 'gemini-cli'. "
        "Required unless `chain` is given, in which case it is derived from the "
        "chain's first entry and is read-only.",
    )
    config: InstrumentSettings = Field(
        default_factory=InstrumentSettings,
        description="Configuration overrides for this instrument definition. "
        "Typed instrument settings merged with the profile's defaults; "
        "unknown keys warn as V010/V011. With `chain`, these settings apply to "
        "every entry beneath that entry's own `config`.",
    )
    chain: list[AliasEntry] | None = Field(
        default=None,
        min_length=1,
        description="Ordered entries this alias can bind, each a profile with its "
        "own settings (a bare string is a profile with none). Without `select` "
        "the first entry is every sheet's primary and the rest are its "
        "fallbacks, exactly like instrument_fallbacks. Two entries with the "
        "same profile and model are refused. Mutually exclusive with `profile`.",
    )
    select: list[AliasSelect] = Field(
        default_factory=list,
        description="Modifiers that decide which chain entry a sheet starts on; "
        "the remaining entries follow as that sheet's fallbacks. `cycle`: each "
        "use of the alias, in sheet order, starts one entry further along "
        "(wrapping), so consecutive sheets rotate through the chain. `spread`: "
        "like cycle but the rotation restarts at each movement, so the voices "
        "of one fan-out get distinct entries while the next movement starts "
        "again at the top. `cheapest`: order entries by the profile's "
        "cost_per_1k_input for the entry's model, ascending. `widest`: order by "
        "context_window, descending. `balance`: at dispatch the conductor "
        "starts the sheet on the chain entry with the lowest live occupancy "
        "(running sheets over its concurrency cap), ties kept in order; the "
        "conductor records the choice in the sheet's fallback history. "
        "Modifiers compose in the order written: cheapest/widest sort first, "
        "cycle/spread rotate that order, balance chooses among the result at "
        "dispatch. Requires `chain` with at least two entries (V330 warns "
        "otherwise).",
    )

    @model_validator(mode="after")
    def _profile_or_chain(self) -> InstrumentDef:
        if self.chain is None:
            if self.profile is None:
                raise ValueError("instrument alias needs `profile` or `chain`")
            if self.select:
                raise ValueError(
                    "`select` modifiers need a `chain` of at least two entries; "
                    "a single `profile` has nothing to choose between"
                )
            return self
        if self.profile is not None and self.profile != self.chain[0].profile:
            raise ValueError(
                "instrument alias sets both `profile` and `chain`; keep the chain "
                "(its first entry is the profile) or the single profile"
            )
        seen: set[tuple[str, str | None]] = set()
        for entry in self.chain:
            key = (entry.profile, entry.config.get("model"))
            if key in seen:
                raise ValueError(
                    f"alias chain lists the same entry twice: {entry.profile}"
                    + (f"/{key[1]}" if key[1] else "")
                )
            seen.add(key)
        if "cycle" in self.select and "spread" in self.select:
            raise ValueError("`select` cannot combine cycle and spread; choose one rotation")
        if "cheapest" in self.select and "widest" in self.select:
            raise ValueError("`select` cannot combine cheapest and widest; choose one order")
        object.__setattr__(self, "profile", self.chain[0].profile)
        return self

    @property
    def entries(self) -> list[AliasEntry]:
        """The alias's ordered entries: the chain, or the single profile."""
        if self.chain is not None:
            return list(self.chain)
        assert self.profile is not None
        return [AliasEntry(profile=self.profile, config=self.config)]


class MovementDef(BaseModel):
    """Declaration of a movement within a score.

    Movements are sequential execution phases. Each movement can specify
    a name, an instrument (overriding the score default), instrument config,
    and a voice count (shorthand for fan-out). A movement can also declare
    cadenzas — context injected into every voice of the movement (GH #571).

    Example YAML::

        movements:
          1:
            name: Planning
            instrument: claude-code
          2:
            name: Implementation
            voices: 3
            instrument: gemini-cli
            cadenzas:
              - {file: "{{ workspace }}/shared-plan.md", as: context}
              - {voice: 2, file: "{{ workspace }}/only-voice-2.md", as: context}
          3:
            name: Review
    """

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(
        default=None,
        description="Human-readable name for this movement",
    )
    instrument: str | None = Field(
        default=None,
        min_length=1,
        description="Instrument for all sheets in this movement. "
        "Overrides the score-level instrument: but is overridden "
        "by per-sheet assignments.",
    )
    instrument_config: InstrumentSettings = Field(
        default_factory=InstrumentSettings,
        description="Typed instrument settings for this movement; unknown "
        "keys warn as V010/V011 and override score settings.",
    )
    voices: int | None = Field(
        default=None,
        ge=1,
        description="Number of parallel voices in this movement. For size=1 "
        "and start_item=1, this expands like sheet.fan_out at the same "
        "movement; an explicit fan_out count takes precedence.",
    )
    produces: list[str] = Field(
        default_factory=list,
        description="Files this movement produces, relative to the workspace or "
        "prefixed with {workspace}. Each fan-out voice declares these outputs; "
        "use {sheet_num} for a separate file per voice. Declares ownership for "
        "cadenza ordering and foreign-artifact checks; does not create or validate files.",
    )
    instrument_fallbacks: list[str] = Field(
        default_factory=list,
        description="Default fallback chain for sheets in this movement. "
        "Overrides score-level instrument_fallbacks for sheets in this movement. "
        "An explicit empty list means these sheets have no fallback at all: an "
        "instrument alias's own later chain entries and a class's later entries "
        "are not added back, and no admission modifier moves them.",
    )
    cadenzas: list[MovementCadenzaItem] = Field(
        default_factory=list,
        description=(
            "Context injections for every voice of this movement (GH #571). "
            "Each item is a prelude-shaped InjectionItem (file or directory, "
            "as, required, max_bytes); an optional `voice` narrows one item "
            "to a single fan-out voice, and paths may template on "
            "`{{ voice }}`. Read before the sheet.cadenzas items of each "
            "voice, and never copied into sheet.cadenzas. Movement numbers "
            "are stages: a cadenza on a movement that has no sheet, or with "
            "a voice the movement does not have, is V216."
        ),
    )


class SheetConfig(BaseModel):
    """Configuration for sheet processing.

    In Marianne's musical theme, a composition is divided into sheets,
    each containing a portion of the work to be performed.

    Fan-out support: When ``fan_out`` is specified, stages are expanded into
    concrete sheets at parse time. For example, ``total_items=7, fan_out={2: 3}``
    produces 9 concrete sheets (stage 2 instantiated 3 times). After expansion,
    ``total_items`` and ``dependencies`` reflect expanded values, and ``fan_out``
    is cleared to ``{}`` to prevent re-expansion on resume.

    A count may name a ``prompt.variables`` entry instead of a literal
    (``'{{ chapter_count }}'``). It is resolved to an integer before this
    model validates, by :func:`resolve_fan_out_width` through
    ``JobConfig``. Resolved references enter this class as integers; the
    field's own type remains ``dict[int, int]``. This
    class does not resolve anything itself: built directly with a
    ``'{{ name }}'`` count, it refuses it as a non-integer. A reference
    that cannot be resolved is V338, raised while the ``JobConfig`` loads.

    A loop's ``max_iterations`` or ``count`` may likewise name a
    ``prompt.variables`` entry (``'{{ max_passes }}'``, dotted paths
    allowed). ``JobConfig`` resolves it to an integer in ``1..10000``
    before this model validates, exactly as it resolves a fan-out width;
    this class resolves nothing itself, and built directly with a
    reference it refuses it as a non-integer. A reference that cannot be
    resolved is V351, raised while the ``JobConfig`` loads.
    """

    model_config = ConfigDict(extra="forbid")

    size: int = Field(
        default=1,
        ge=1,
        description=(
            "Number of items per sheet. Defaults to 1 (one item per sheet), "
            "which is what every shipped example uses and what `fan_out` and "
            "`voices` require; set it higher only to batch items into fewer sheets."
        ),
    )
    total_items: int = Field(ge=1, description="Total number of items to process")
    start_item: int = Field(default=1, ge=1, description="First item number (1-indexed)")

    # Sheet descriptions for status display (GH#75)
    descriptions: dict[int, str] = Field(
        default_factory=dict,
        description=(
            "Human-readable labels for sheets. Map of sheet_num -> description. "
            "Displayed in 'mzt status' output. Sheets without entries show no description. "
            "Example: {1: 'Setup environment', 2: 'Build project', 3: 'Run tests'}"
        ),
    )

    # Sheet dependencies (v17 evolution: Sheet Dependency DAG)
    dependencies: dict[int, list[int]] = Field(
        default_factory=dict,
        description=(
            "Sheet dependency declarations. Map of sheet_num -> list of prerequisite sheets. "
            "Example: {3: [1, 2], 4: [3]} means sheet 3 needs 1 and 2, sheet 4 needs 3. "
            "Sheets without entries are independent (can run immediately or after config order)."
        ),
    )

    # Per-sheet spec corpus tag filtering (Phase 1: Spec Corpus Pipeline)
    spec_tags: dict[int, list[str]] = Field(
        default_factory=dict,
        description=(
            "Per-sheet spec tag filters. Map of sheet_num -> list of tags. "
            "Only spec fragments matching at least one tag are injected for that sheet. "
            "Sheets without entries receive all fragments (no filtering). "
            "Example: {1: ['goals', 'safety'], 3: ['constraints']}"
        ),
    )

    # The reply of a sheet whose instrument has no filesystem (GH #494).
    stdout_to: dict[int, str] = Field(
        default_factory=dict,
        description=(
            "Per-sheet file for the instrument's full stdout. Map of sheet_num -> "
            "workspace-relative path (or a {workspace}-prefixed one). The musician "
            "writes the whole reply there before validations run, so a sheet on an "
            "`http` profile, which has no filesystem, can still produce a file for "
            "`file_exists`/`content_regex` and for later sheets; `stdout_tail` keeps "
            "only the last 500 characters. "
            "Example: {1: 'design.md', 2: '{workspace}/tasks.md'}"
        ),
    )

    distinct_models: list[list[int]] = Field(
        default_factory=list,
        description=(
            "Independence, declared (#607). A list of groups; each group is a list of "
            "stage numbers (like skip_when keys) whose sheets must run on DISTINCT "
            "effective models, the model a sheet's entry names or, when it names none, "
            "its profile. A stage that fans out stands for all of its voices. Dispatch "
            "never seats two sheets of a group on one model: it moves a sheet to a free "
            "entry of its own chain or waits (`mzt status` shows the wait as "
            "model_independence). Use it for a maker and its judge, or for every voice "
            "of a fan-out that must be independent. Chain order, `spread` and `balance` "
            "only spread load; they never guarantee independence. Without this key "
            "capacity fallback may put sheets on one model. `mzt validate` refuses a "
            "group no assignment of the sheets' chains can satisfy (V352). "
            "Example: [[2, 3]] (sheets 2 and 3 on distinct models), [[3]] (every voice "
            "of fanned-out stage 3)."
        ),
    )

    # Conditional execution (#119, formerly skip_when_command / GH#71).
    # The old expression-based skip_when (GH#13) was never evaluated at
    # runtime — command predicates replaced it under the shorter name.
    # GH #570 added the unchanged predicate.
    skip_when: dict[int, SkipWhenCommand] = Field(
        default_factory=dict,
        description=(
            "Conditional skip rules. Map of sheet_num -> SkipWhenCommand. "
            "Supports command predicates (exit 0 = skip, non-zero = run) and "
            "unchanged predicates (skip when inputs and products are unchanged since last pass). "
            "Supports {workspace} template expansion in the command string. "
            "On timeout or error, the sheet runs (fail-open). "
            "Example: {8: {command: 'grep -q \"PHASES: 1\" plan.md', description: 'Skip phase 2'}}"
        ),
    )

    loops: dict[SheetSpan, LoopConfig] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "Do-while loops keyed by inclusive sheet span, or by stage span under "
            "fan-out. A loop's max_iterations or count may be a quoted '{{ name }}' "
            "reference to a prompt.variables entry, resolved by JobConfig at load "
            "(V351 when it cannot be)."
        ),
    )
    triggers: dict[SheetSpan, SheetTriggerConfig] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Per-attempt actions keyed by sheet or fan-out stage span.",
    )

    # Per-sheet prompt extensions (GH#76) — additional directives for specific sheets
    prompt_extensions: dict[int, list[str]] = Field(
        default_factory=dict,
        description=(
            "Per-sheet prompt extensions. Map of sheet_num -> list of extension strings. "
            "Each entry is inline text or a file path (.md/.txt). "
            "Applied in addition to score-level prompt.prompt_extensions. "
            "Example: {2: ['Review the code carefully before making changes']}"
        ),
    )

    # Prelude & Cadenza context injection (GH#53)
    prelude: list[InjectionItem] = Field(
        default_factory=list,
        description=(
            "Shared context injected into ALL sheets. Each item references a file "
            "and a category ('context', 'skill', or 'tool'). File paths support "
            "Jinja templating. Files are read at sheet execution time."
        ),
    )

    cadenzas: dict[int, list[InjectionItem]] = Field(
        default_factory=dict,
        description=(
            "Per-sheet context injections. Map of sheet_num -> list of InjectionItems. "
            "Keys are CONCRETE sheet numbers, also after fan-out expansion "
            "(under fan_out {2: 3} a key 5 names the concrete sheet 5, not "
            "stage 5). Applied in addition to prelude items for the specified "
            "sheet; read after this sheet's movement cadenza items. "
            "To reach every voice of a stage, declare the cadenza on the "
            "movement — movements.<stage>.cadenzas (GH #571). "
            "Example: {2: [{file: 'extra-context.md', as: 'context'}]}"
        ),
    )

    # Fan-out: parameterized stage instantiation
    fan_out: dict[int, int] = Field(
        default_factory=dict,
        description=(
            "Fan-out declarations. Map of stage_num -> instance count. "
            "Stages not listed default to 1 instance. "
            "Example: {2: 3, 4: 3} creates 3 parallel instances of stages 2 and 4. "
            "Requires size=1 and start_item=1. Cleared after expansion. "
            "A count may instead be a prompt variable reference, '{{ name }}', "
            "resolved from prompt.variables at load time to an integer 1-1000 "
            "(V338 otherwise); literal counts are not capped."
        ),
    )

    fan_out_messaging: Literal["file", "none"] = Field(
        default="file",
        description=(
            "Fan-out messaging mode (conceptually fan_out.messaging). "
            "'file' enables scratch-owned inboxes and polling instructions for "
            "concurrent siblings; 'none' omits messaging prompt setup. "
            "A sibling field preserves the existing fan_out stage-to-count mapping."
        ),
    )

    fan_out_stage_map: dict[int, dict[str, int]] | None = Field(
        default=None,
        description=(
            "Per-sheet fan-out metadata, populated by expansion. "
            "Map of sheet_num -> {stage, instance, fan_count}. "
            "Survives serialization for resume support."
        ),
    )

    # Per-sheet instrument assignment (M4: multi-instrument support)
    per_sheet_instruments: dict[int, str] = Field(
        default_factory=dict,
        description=(
            "Per-sheet instrument overrides. Map of sheet_num -> instrument name. "
            "Overrides score-level, movement-level, and instrument_map assignments. "
            "Example: {3: 'gemini-cli', 5: 'codex-cli'}"
        ),
    )

    per_sheet_instrument_config: dict[int, InstrumentSettings] = Field(
        default_factory=dict,
        description=(
            "Per-sheet typed instrument settings; unknown keys warn as V010/V011. "
            "Map of sheet_num -> config dict. "
            "Merged with the resolved instrument's defaults for that sheet. "
            "Example: {3: {model: 'gemini-2.5-flash', timeout_seconds: 300}}"
        ),
    )

    # Per-sheet fallback chains (M5: instrument fallbacks)
    per_sheet_fallbacks: dict[int, list[str]] = Field(
        default_factory=dict,
        description=(
            "Per-sheet instrument fallback overrides. "
            "Map of sheet_num -> list of fallback instrument names. "
            "Replaces (does not merge with) inherited fallback chains. "
            "An empty list explicitly disables fallbacks for that sheet: the "
            "sheet runs only on its primary, an instrument alias's own later chain "
            "entries and a class's later entries are not added back, and no "
            "admission modifier (capacity, balance, independence) moves it. "
            "Example: {3: ['gemini-cli', 'ollama'], 5: []}"
        ),
    )

    # Batch instrument assignment (M4: convenience for large scores)
    instrument_map: dict[str, list[int]] = Field(
        default_factory=dict,
        description=(
            "Batch instrument assignment. Map of instrument_name -> list of sheet numbers. "
            "Overrides score-level instrument for listed sheets. "
            "Overridden by per_sheet_instruments for specific sheets. "
            "Example: {'gemini-cli': [1, 2, 3], 'claude-code': [4, 5, 6]}"
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def strip_computed_fields(cls, data: Any) -> Any:
        """Strip computed properties that users may include in YAML.

        total_sheets is computed from size/total_items, not configurable.
        Accept it silently for backward compatibility — rejecting it would
        break existing scores that include it.

        #119 migration guidance: ``skip_when_command`` was renamed to
        ``skip_when`` (the old expression-based skip_when was never
        evaluated at runtime and is removed). Both legacy shapes fail
        LOUDLY with the fix, instead of a generic pydantic error.
        """
        if isinstance(data, dict):
            for section in ("loops", "triggers"):
                mapping = data.get(section)
                if not isinstance(mapping, dict):
                    continue
                normalized: dict[str, Any] = {}
                original: dict[str, object] = {}
                for raw, value in mapping.items():
                    try:
                        span = canonical_span(raw)
                    except ValueError:
                        # Pydantic reports the invalid key at its normal location.
                        continue
                    if span in normalized:
                        raise FlowConfigError(
                            (
                                FlowIssue(
                                    "V-FLOW-07",
                                    span,
                                    f"{section} keys {original[span]!r} and {raw!r} "
                                    "name the same span",
                                    "merge the two declarations",
                                ),
                            )
                        )
                    normalized[span] = value
                    original[span] = raw
                if len(normalized) == len(mapping):
                    data[section] = normalized
            if "total_sheets" in data:
                data.pop("total_sheets")
            if "skip_when_command" in data:
                raise ValueError(
                    "sheet.skip_when_command was renamed to skip_when (#119). "
                    "Rename the key — the value shape is unchanged "
                    "({sheet_num: {command: ..., description: ...}})."
                )
            skip_when = data.get("skip_when")
            if isinstance(skip_when, dict) and any(isinstance(v, str) for v in skip_when.values()):
                raise ValueError(
                    "Expression-based skip_when was removed (#119) — it was "
                    "never evaluated at runtime. skip_when now takes a "
                    "command predicate per sheet: "
                    "{sheet_num: {command: 'shell command (exit 0 = skip)'}}. "
                    "For skipping when inputs did not change since the last pass, use "
                    "{sheet_num: {unchanged: true}} (GH #570)."
                )
        return data

    @field_validator("per_sheet_instruments")
    @classmethod
    def validate_per_sheet_instruments(
        cls,
        v: dict[int, str],
    ) -> dict[int, str]:
        """Validate per-sheet instrument assignments."""
        for sheet_num, instrument in v.items():
            if not isinstance(sheet_num, int) or sheet_num < 1:
                raise ValueError(
                    f"Per-sheet instrument key must be a positive integer, got {sheet_num}"
                )
            if not instrument:
                raise ValueError(
                    f"Per-sheet instrument name for sheet {sheet_num} must not be empty"
                )
        return v

    @field_validator("distinct_models")
    @classmethod
    def validate_distinct_models(cls, v: list[list[int]]) -> list[list[int]]:
        """Each group names positive stage numbers, each at most once."""
        for group in v:
            if not group:
                raise ValueError("distinct_models: a group must name at least one stage")
            for stage in group:
                if stage < 1:
                    raise ValueError(
                        f"distinct_models: stage numbers are positive integers, got {stage}"
                    )
            if len(set(group)) != len(group):
                raise ValueError(f"distinct_models: group {group} names a stage twice")
        return v

    @field_validator("per_sheet_fallbacks")
    @classmethod
    def validate_per_sheet_fallbacks(
        cls,
        v: dict[int, list[str]],
    ) -> dict[int, list[str]]:
        """Validate per-sheet fallback chain keys are positive integers."""
        for sheet_num in v:
            if not isinstance(sheet_num, int) or sheet_num < 1:
                raise ValueError(
                    f"Per-sheet fallback key must be a positive integer, got {sheet_num}"
                )
        return v

    @field_validator("instrument_map")
    @classmethod
    def validate_instrument_map(
        cls,
        v: dict[str, list[int]],
    ) -> dict[str, list[int]]:
        """Validate instrument_map: no duplicate sheets, valid names."""
        seen_sheets: dict[int, str] = {}
        for instrument, sheets in v.items():
            if not instrument:
                raise ValueError("Instrument name in instrument_map must not be empty")
            for sheet_num in sheets:
                if not isinstance(sheet_num, int) or sheet_num < 1:
                    raise ValueError(
                        f"Sheet number in instrument_map must be a positive "
                        f"integer, got {sheet_num} for instrument '{instrument}'"
                    )
                if sheet_num in seen_sheets:
                    raise ValueError(
                        f"Sheet {sheet_num} assigned to multiple instruments "
                        f"in instrument_map: '{seen_sheets[sheet_num]}' and "
                        f"'{instrument}'"
                    )
                seen_sheets[sheet_num] = instrument
        return v

    @property
    def total_sheets(self) -> int:
        """Calculate total number of sheets."""
        return (self.total_items - self.start_item + 1 + self.size - 1) // self.size

    @property
    def total_stages(self) -> int:
        """Return the original stage count.

        After fan-out expansion, total_items reflects expanded sheet count.
        total_stages preserves the original logical stage count from fan_out_stage_map.
        When no fan-out was used, total_stages == total_sheets (identity).
        """
        if self.fan_out_stage_map:
            return max(meta["stage"] for meta in self.fan_out_stage_map.values())
        return self.total_sheets

    def get_fan_out_metadata(self, sheet_num: int) -> FanOutMetadata:  # noqa: F821
        """Get fan-out metadata for a specific sheet.

        Args:
            sheet_num: Concrete sheet number (1-indexed).

        Returns:
            FanOutMetadata with stage, instance, and fan_count.
            When no fan-out is configured, returns identity metadata
            (stage=sheet_num, instance=1, fan_count=1).
        """
        from marianne.core.fan_out import FanOutMetadata

        if self.fan_out_stage_map and sheet_num in self.fan_out_stage_map:
            meta = self.fan_out_stage_map[sheet_num]
            return FanOutMetadata(
                stage=meta["stage"],
                instance=meta["instance"],
                fan_count=meta["fan_count"],
            )
        return FanOutMetadata(stage=sheet_num, instance=1, fan_count=1)

    @field_validator("fan_out")
    @classmethod
    def validate_fan_out(cls, v: dict[int, int]) -> dict[int, int]:
        """Validate fan_out field values."""
        for stage, count in v.items():
            if not isinstance(stage, int) or stage < 1:
                raise ValueError(f"Fan-out stage must be positive integer, got {stage}")
            if not isinstance(count, int) or count < 1:
                raise ValueError(f"Fan-out count for stage {stage} must be >= 1, got {count}")
        return v

    @field_validator("dependencies")
    @classmethod
    def validate_dependencies(
        cls, v: dict[int, list[int]], info: ValidationInfo
    ) -> dict[int, list[int]]:
        """Validate dependency declarations.

        Note: Full validation (range checks, cycle detection) happens when
        the DependencyDAG is built at runtime, since total_sheets isn't
        available during field validation.
        """
        for sheet_num, deps in v.items():
            if not isinstance(sheet_num, int) or sheet_num < 1:
                raise ValueError(f"Sheet number must be positive integer, got {sheet_num}")
            if not isinstance(deps, list):
                raise ValueError(f"Dependencies for sheet {sheet_num} must be a list")
            for dep in deps:
                if not isinstance(dep, int) or dep < 1:
                    raise ValueError(
                        f"Dependency must be positive integer, got {dep} for sheet {sheet_num}"
                    )
                if dep == sheet_num:
                    raise ValueError(f"Sheet {sheet_num} cannot depend on itself")
        return v

    @model_validator(mode="after")
    def expand_fan_out_config(self) -> SheetConfig:
        """Expand fan_out declarations into concrete sheet assignments.

        This runs after field validators. When fan_out is non-empty:
        1. Validates constraints (size=1, start_item=1)
        2. Calls expand_fan_out() to compute concrete sheet assignments
        3. Overwrites total_items and dependencies with expanded values
        4. Stores metadata in fan_out_stage_map for resume support
        5. Clears fan_out={} to prevent re-expansion on resume
        """
        if not self.fan_out:
            return self

        # Enforce constraints for fan-out
        if self.size != 1:
            raise ValueError(
                f"fan_out requires size=1, got size={self.size}. "
                "Each stage must map to exactly one sheet for fan-out to work."
            )
        if self.start_item != 1:
            raise ValueError(
                f"fan_out requires start_item=1, got start_item={self.start_item}. "
                "Fan-out stages are 1-indexed from the beginning."
            )

        from marianne.core.fan_out import expand_fan_out

        expansion = expand_fan_out(
            total_stages=self.total_items,
            fan_out=self.fan_out,
            stage_dependencies=self.dependencies,
        )

        # Overwrite with expanded values
        self.total_items = expansion.total_sheets
        self.dependencies = expansion.expanded_dependencies

        # Expand skip_when: stage-keyed → sheet-keyed
        if self.skip_when:
            expanded_skip_when: dict[int, SkipWhenCommand] = {}
            for stage, cmd in self.skip_when.items():
                for sheet_num in expansion.stage_sheets.get(stage, [stage]):
                    expanded_skip_when[sheet_num] = cmd
            self.skip_when = expanded_skip_when

        # Expand distinct_models the same way: a stage stands for all of its voices.
        if self.distinct_models:
            self.distinct_models = [
                [num for stage in group for num in expansion.stage_sheets.get(stage, [stage])]
                for group in self.distinct_models
            ]

        # Expand stdout_to the same way; a fanned-out stage's voices would
        # otherwise overwrite one file, so each voice gets its own suffix.
        if self.stdout_to:
            expanded_stdout_to: dict[int, str] = {}
            for stage, target in self.stdout_to.items():
                voices = expansion.stage_sheets.get(stage, [stage])
                for sheet_num in voices:
                    if len(voices) > 1:
                        stem, dot, ext = target.rpartition(".")
                        suffixed = dot and "/" not in ext
                        expanded_stdout_to[sheet_num] = (
                            f"{stem}-{sheet_num}.{ext}" if suffixed else f"{target}-{sheet_num}"
                        )
                    else:
                        expanded_stdout_to[sheet_num] = target
            self.stdout_to = expanded_stdout_to

        def concrete_span(span: str) -> str:
            first_stage, last_stage = span_bounds(span)
            first = expansion.stage_sheets.get(first_stage)
            last = expansion.stage_sheets.get(last_stage)
            if not first or not last:
                return span  # the positioned range check below reports it
            start, end = first[0], last[-1]
            return str(start) if start == end else f"{start}-{end}"

        if self.loops:
            self.loops = {concrete_span(span): loop for span, loop in self.loops.items()}
        if self.triggers:
            expanded_triggers: dict[str, SheetTriggerConfig] = {}
            for span, trigger in self.triggers.items():
                copied = trigger.model_copy(deep=True)
                for actions in (copied.on_success, copied.on_fail):
                    for action in actions or ():
                        if action.goto is not None:
                            stage_sheets = expansion.stage_sheets.get(action.goto)
                            if stage_sheets:
                                action.goto = stage_sheets[0]
                        if action.skip is not None:
                            action.skip = concrete_span(action.skip)
                expanded_triggers[concrete_span(span)] = copied
            self.triggers = expanded_triggers

        # Store serializable metadata for resume
        self.fan_out_stage_map = {
            sheet_num: {
                "stage": meta.stage,
                "instance": meta.instance,
                "fan_count": meta.fan_count,
            }
            for sheet_num, meta in expansion.sheet_metadata.items()
        }

        # Clear fan_out to prevent re-expansion on resume
        self.fan_out = {}

        return self

    @model_validator(mode="after")
    def validate_flow(self) -> SheetConfig:
        """Collect flow load errors once, after stage keys are concrete."""
        if not self.loops and not self.triggers:
            return self
        issues: list[FlowIssue] = []
        total = self.total_sheets
        spans: dict[str, tuple[int, int]] = {}
        names: dict[str, str] = {}
        for section, mapping in (("loops", self.loops), ("triggers", self.triggers)):
            for span in mapping or {}:
                start, end = span_bounds(span)
                if start < 1 or end > total:
                    issues.append(
                        FlowIssue("V-FLOW-06", span, f"{section} span {span} is outside 1-{total}")
                    )
                if section == "loops":
                    spans[span] = (start, end)
        for span, loop in (self.loops or {}).items():
            if loop.count is None and loop.until is None:
                issues.append(
                    FlowIssue("V-FLOW-22", span, f"loop {span} needs until, count, or both")
                )
            if not re.fullmatch(r"[a-z][a-z0-9_]*", loop.index):
                issues.append(
                    FlowIssue(
                        "V-FLOW-10", span, f"loop index {loop.index!r} must be lowercase ASCII"
                    )
                )
            if loop.index in FLOW_RESERVED_NAMES:
                issues.append(
                    FlowIssue(
                        "V-FLOW-10", span, f"loop index {loop.index!r} collides with a built-in"
                    )
                )
            if loop.index in names:
                issues.append(
                    FlowIssue(
                        "V-FLOW-09",
                        span,
                        f"loop index {loop.index!r} is also used by loop {names[loop.index]}",
                    )
                )
            names[loop.index] = span
        for left, (a, b) in spans.items():
            for right, (c, d) in spans.items():
                if left >= right:
                    continue
                if max(a, c) <= min(b, d) and not ((a <= c and d <= b) or (c <= a and b <= d)):
                    issues.append(
                        FlowIssue(
                            "V-FLOW-11", left, f"loops {left} and {right} overlap without nesting"
                        )
                    )
        for span, loop in (self.loops or {}).items():
            if loop.until is None:
                continue
            try:
                refs = parse_expression(loop.until).references()
            except ExpressionError as exc:
                issues.append(FlowIssue("V-FLOW-01", span, f"loop {span}: {exc}", exc.hint))
                continue
            for reserved in refs.reserved:
                issues.append(
                    FlowIssue("V-FLOW-02", span, f"{reserved}() is reserved for a future release")
                )
            own_start, own_end = spans[span]
            for name in refs.loops:
                owner = names.get(name)
                if owner is None or not (
                    spans[owner][0] <= own_start and own_end <= spans[owner][1]
                ):
                    issues.append(
                        FlowIssue("V-FLOW-04", span, f"loop.{name} is unavailable in loop {span}")
                    )
            for num in refs.sheets:
                if not 1 <= num <= total:
                    issues.append(FlowIssue("V-FLOW-05", span, f"sheet({num}) does not exist"))
        for span, trigger in (self.triggers or {}).items():
            for action in (trigger.on_success or []) + (trigger.on_fail or []):
                if action.goto is not None and not 1 <= action.goto <= total:
                    issues.append(
                        FlowIssue(
                            "V-FLOW-08",
                            span,
                            f"goto {action.goto} targets a sheet that does not exist",
                        )
                    )
                if action.skip is not None:
                    start, end = span_bounds(action.skip)
                    if start < 1 or end > total:
                        issues.append(
                            FlowIssue(
                                "V-FLOW-08",
                                span,
                                f"skip {action.skip} targets a sheet that does not exist",
                            )
                        )
        if issues:
            raise FlowConfigError(tuple(issues))
        return self

    @model_validator(mode="after")
    def validate_dependency_range(self) -> SheetConfig:
        """Validate that dependency sheet numbers are within the valid range.

        Runs after fan-out expansion so total_sheets reflects the final count.
        """
        if not self.dependencies:
            return self
        max_sheet = self.total_sheets
        for sheet_num, deps in self.dependencies.items():
            if sheet_num < 1 or sheet_num > max_sheet:
                raise ValueError(
                    f"Dependency key sheet {sheet_num} is out of range (valid: 1-{max_sheet})"
                )
            for dep in deps:
                if dep < 1 or dep > max_sheet:
                    raise ValueError(
                        f"Sheet {sheet_num} depends on sheet {dep}, "
                        f"which is out of range (valid: 1-{max_sheet})"
                    )
        return self


class PromptConfig(BaseModel):
    """Configuration for prompt templating."""

    model_config = ConfigDict(extra="forbid")

    template: str | None = Field(
        default=None,
        description="Inline Jinja2 template",
    )
    template_file: Path | None = Field(
        default=None,
        description="Path to external .j2 template file",
    )
    variables: dict[str, Any] = Field(
        default_factory=dict,
        description="Static variables available in template",
    )
    stakes: str | None = Field(
        default=None,
        description="Motivational stakes section to append",
    )
    thinking_method: str | None = Field(
        default=None,
        description="Thinking methodology to inject into prompt",
    )
    # Prompt extension points (GH#76) — additional directives injected after
    # the default preamble. Can be inline text or file paths.
    prompt_extensions: list[str] = Field(
        default_factory=list,
        description=(
            "Additional prompt directives applied to all sheets in this score. "
            "Each entry is either inline text or a file path ending in .md/.txt. "
            "File paths are resolved relative to the config file location. "
            "Extensions are injected after the Marianne default preamble."
        ),
    )

    @model_validator(mode="after")
    def at_least_one_template(self) -> PromptConfig:
        """Warn when no template source is provided (falls back to default prompt)."""
        if self.template is not None and self.template_file is not None:
            raise ValueError("PromptConfig accepts 'template' or 'template_file', not both")
        if self.template is None and self.template_file is None:
            warnings.warn(
                "PromptConfig has neither 'template' nor 'template_file'. "
                "The default preamble prompt will be used.",
                UserWarning,
                stacklevel=2,
            )
        return self


def _prepare_for_yaml(obj: Any) -> Any:
    """Recursively convert Python objects to YAML-safe types.

    Handles Path → str and Enum → value while preserving dict key types
    (including integer keys from YAML variables).
    """
    if isinstance(obj, dict):
        return {k: _prepare_for_yaml(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_prepare_for_yaml(v) for v in obj]
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, Enum):
        return obj.value
    return obj


def _apply_default_workspace(data: dict[str, Any]) -> bool:
    """Fill an auto-managed workspace into a loaded score that omits one (#58).

    Mutates ``data`` in place. A no-op when ``workspace`` is already set (any
    truthy value), so an explicit path always wins. Requires a ``name`` to
    derive from; if absent, the model's own default applies instead.

    Returns whether a workspace was derived, so a caller that names the run
    (``mzt run --job-id``, GH #505) can re-derive it from the run's name.
    """
    if data.get("workspace"):
        return False
    name = data.get("name")
    if isinstance(name, str) and name.strip():
        ws = default_workspace_for(name)
        # An auto-derived workspace is conductor-managed: deriving it commits us
        # to managing it, so ensure its root exists now. Without this the
        # workspace's parent (the managed root, e.g. ~/workspaces) is missing
        # and preflight's V002 parent-exists check would reject the job — the
        # exact "creation failure caught too late" #58 set out to remove. The
        # leaf dir itself is created at job start, as with any workspace.
        ws.parent.mkdir(parents=True, exist_ok=True)
        data["workspace"] = str(ws)
        return True
    return False


class ValidateConfig(BaseModel):
    """Score-local acknowledgement of advisory validator findings."""

    model_config = ConfigDict(extra="forbid")

    suppress: list[str] = Field(
        default_factory=list,
        description="V-codes whose advisory findings this score acknowledges "
        "and hides (WARN/INFO only; ERROR-tier and unknown codes are refused "
        "by V012).",
    )


class JobConfig(BaseModel):
    """Complete configuration for an orchestration job."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    _unknown_fields: list[UnknownScoreField] = PrivateAttr(default_factory=list)
    _workspace_auto_managed: bool = PrivateAttr(default=False)

    @property
    def unknown_fields(self) -> tuple[UnknownScoreField, ...]:
        """Fields removed by the tolerant score-file loader."""
        return tuple(self._unknown_fields)

    @property
    def workspace_auto_managed(self) -> bool:
        """Whether the loader derived ``workspace`` from ``name`` (#58).

        True only when the score file omits ``workspace:``. A run named with
        ``mzt run --job-id`` (GH #505) then gets ``~/workspaces/<job-id>``
        instead, so two runs of one shipped score never share a workspace.
        """
        return self._workspace_auto_managed

    validation_settings: ValidateConfig = Field(
        default_factory=ValidateConfig,
        alias="validate",
        description="Validator acknowledgements for this score: `suppress` hides "
        "advisory findings by V-code (WARN/INFO only; ERROR can never be suppressed).",
    )

    name: str = Field(
        description="Name of this score — its runs are identified by this name "
        "(the score's run id shown by mzt status)."
    )
    description: str | None = Field(default=None, description="Human-readable description")
    workspace: Path = Field(
        default=Path("./workspace"),
        description="Workspace directory for this score's runs: outputs, logs, "
        "and state live under it.",
    )

    # Instrument plugin system — the only execution-config path
    # (the legacy backend: field was stripped, #347).
    instrument: str | None = Field(
        default=None,
        min_length=1,
        description="Name of a registered instrument profile, e.g. 'gemini-cli'. "
        "Resolved to an InstrumentProfile at job submission. "
        "When omitted, the default instrument (claude-code) executes.",
    )
    instrument_config: InstrumentSettings = Field(
        default_factory=InstrumentSettings,
        description="Score-level overrides for the resolved instrument's defaults. "
        "Typed settings: {model: gemini-2.5-flash, timeout_seconds: 600}; "
        "unknown keys warn as V010/V011. "
        "Only meaningful when instrument: is set.",
    )
    instrument_fallbacks: list[str] = Field(
        default_factory=list,
        description="Score-level default fallback instrument chain. "
        "Tried in order when the primary instrument is unavailable or rate-limited "
        "to exhaustion. Each entry is an instrument name (profile or score alias).",
    )

    # Score-level named instrument definitions (M4: multi-instrument support)
    instruments: dict[str, InstrumentDef] = Field(
        default_factory=dict,
        description="Named instrument definitions local to this score. "
        "Each entry declares a reusable alias referencing a registered "
        "instrument profile with optional configuration overrides. "
        "Referenced by name in per-sheet or per-movement instrument: fields.",
    )

    memory: MemoryConfig | None = Field(
        default=None,
        description="Named memory attachments for this score (backends, scope, access, "
        "trust, phases, caps). The conductor gives each sheet a memory session for "
        "the attachments active in its phase, delivered as an MCP server to "
        "instruments that accept an MCP config; a dispatch to an instrument that "
        "does not is refused (`memory_delivery_unsupported`). A misconfigured "
        "attachment (a `cam` endpoint the conductor does not have, or an "
        "operator-only setting) fails the sheet at once (`MEMORY_CONFIG_ERROR`, "
        "`E301`) — no retry, no fallback move. A dispatch that "
        "opened a session but carries no memory block is refused too "
        "(`memory_manifest_missing`); that one is a conductor defect, not "
        "something a score can cause.",
    )

    # Movement declarations (M4: movement-level instrument and voice config)
    movements: dict[int, MovementDef] = Field(
        default_factory=dict,
        description="Movement declarations. Map of movement_num -> MovementDef. "
        "Each movement can specify a name, instrument, instrument config, "
        "and voice count. Movement instruments override the score-level "
        "instrument: but are overridden by per-sheet assignments.",
    )

    sheet: SheetConfig = Field(
        description="Sheets of this score: how the work divides into numbered "
        "execution units (size, dependencies, fan-out, loops, triggers)."
    )
    prompt: PromptConfig = Field(
        description="Prompt for every sheet: template or template_file, plus "
        "variables, stakes, and thinking method."
    )
    spec: SpecCorpusConfig = Field(
        default_factory=SpecCorpusConfig,
        description="Specification corpus configuration. "
        "Controls where spec fragments are loaded from and how they are "
        "filtered for injection into agent prompts. Opt-in: set spec.spec_dir "
        "to enable.",
    )

    retry: RetryConfig = Field(
        default_factory=RetryConfig,
        description="Retry behaviour for failed sheets: attempts, backoff, "
        "and partial-completion recovery.",
    )
    rate_limit: RateLimitConfig = Field(
        default_factory=RateLimitConfig,
        description="Reserved: no runtime reader of this score section yet "
        "(V327 warns when set). Rate-limit handling was intended to use detection patterns, "
        "wait minutes, and quota waits.",
    )
    circuit_breaker: CircuitBreakerConfig = Field(
        default_factory=CircuitBreakerConfig,
        description="Reserved: no runtime reader of this score section yet "
        "(V327 warns when set). Circuit-breaker behaviour was intended to use failure "
        "thresholds and recovery waits before an instrument is retried.",
    )
    cost_limits: CostLimitConfig = Field(
        default_factory=CostLimitConfig,
        description="Cost limits for this score: per-sheet and per-job caps "
        "in USD, and the token rates used to estimate them.",
    )
    learning: LearningConfig = Field(
        default_factory=LearningConfig,
        description="Learning store for this score: outcome memory fed "
        "forward between sheets and runs.",
    )
    telemetry: TelemetryConfig = Field(
        default_factory=TelemetryConfig,
        description="Default-off community telemetry; requires separate user consent.",
    )
    grounding: GroundingConfig = Field(
        default_factory=GroundingConfig,
        description="Reserved: no runtime reader yet (V327 warns when set). "
        "Grounding for this score: corpus passages intended to keep sheets "
        "on source material.",
    )
    ai_review: AIReviewConfig = Field(
        default_factory=AIReviewConfig,
        description="Reserved: no runtime reader yet (V327 warns when set). "
        "AI review of sheet outputs: a reviewer model pass intended to run "
        "before validation.",
    )
    logging: LogConfig = Field(
        default_factory=LogConfig,
        description="Reserved: no runtime reader of this score section yet "
        "(V327 warns when set). Logging settings were intended to set level, file outputs, and "
        "retention.",
    )
    workspace_lifecycle: WorkspaceLifecycleConfig = Field(
        default_factory=WorkspaceLifecycleConfig,
        description="Workspace lifecycle management. "
        "Controls archival of workspace files on --fresh runs.",
    )
    isolation: IsolationConfig = Field(
        default_factory=IsolationConfig,
        description="Execution isolation configuration. "
        "Enables parallel-safe job execution via git worktrees.",
    )
    code_execution: CodeExecutionConfig = Field(
        default_factory=CodeExecutionConfig,
        description="Opt-in execution of agent-generated code blocks "
        "(#209). Default off — agent code never runs unless enabled.",
    )
    conductor: ConductorConfig = Field(
        default_factory=ConductorConfig,
        description="Deprecated: identity metadata for who conducts this "
        "score. No runtime reader (V327/V328 warn when set); conductor "
        "behaviour is configured in ~/.marianne/conductor.yaml, not here.",
    )
    parallel: ParallelConfig = Field(
        default_factory=ParallelConfig,
        description="Parallel sheet execution configuration. "
        "Enables running independent sheets concurrently.",
    )
    stale_detection: StaleDetectionConfig = Field(
        default_factory=StaleDetectionConfig,
        description="Stale execution detection configuration. "
        "When enabled, fails sheets that produce no output beyond idle_timeout_seconds.",
    )
    checkpoints: CheckpointConfig = Field(
        default_factory=CheckpointConfig,
        validation_alias=AliasChoices("approvals", "checkpoints"),
        serialization_alias="approvals",
        description="Reserved: no runtime reader yet (V327 warns when set). "
        "Approval gates before execution; the old `checkpoints:` spelling "
        "works this release and warns (V328) — write `approvals:`.",
    )
    bridge: BridgeConfig | None = Field(
        default=None,
        description="Reserved: no runtime reader of this score section yet "
        "(V327 warns when set). Bridge settings were intended to connect "
        "Ollama with MCP tool support.",
    )
    cross_sheet: CrossSheetConfig | None = Field(
        default=None,
        description="Cross-sheet context configuration. "
        "Enables passing outputs and files between sheets for multi-phase workflows.",
    )

    # #203: automated FERMATA decider (judgment client). Additive; only
    # meaningful when the run has escalation enabled.
    judgment: JudgmentConfig = Field(
        default_factory=JudgmentConfig,
        description="AI judgment client for FERMATA'd sheets (#203). "
        "Off by default; when enabled, an LLM judge may resolve a sheet "
        "paused for a composer decision (retry/fail by default — never "
        "accept) with confidence gating and a durable per-sheet cap.",
    )
    feedback: FeedbackConfig = Field(
        default_factory=FeedbackConfig,
        description="Reserved: no runtime reader yet (V327 warns when set). "
        "Developer feedback collection configuration (GH#15): intended to "
        "extract structured feedback from agent output after each sheet.",
    )

    # Technique system — composable ECS components for agents
    techniques: dict[str, TechniqueConfig] = Field(
        default_factory=dict,
        description="Technique declarations for this job. "
        "Maps technique name to TechniqueConfig. "
        "Techniques are composable components: skills (text methodology), "
        "MCP (shared server tools), or protocols (A2A).",
    )

    # A2A agent card — registered with conductor for discovery
    agent_card: AgentCard | None = Field(
        default=None,
        description="Agent identity card for A2A protocol discovery. "
        "When set, the conductor registers this card on job start so "
        "other agents can discover and delegate tasks.",
    )

    validations: list[ValidationRule] = Field(
        default_factory=list,
        description="Validations every sheet must pass: the acceptance "
        "criteria that define done for this score.",
    )
    notifications: list[NotificationConfig] = Field(
        default_factory=list,
        description="Notifications for this score's events: channels and the "
        "events that trigger them.",
    )

    # Concert orchestration (job chaining)
    on_success: list[PostSuccessHookConfig] = Field(
        default_factory=list,
        description="Hooks to run after successful job completion. "
        "Enables chaining jobs into a Concert.",
    )
    on_failure: list[PostSuccessHookConfig] = Field(
        default_factory=list,
        description="Hooks to run after terminal job failure. Uses the same actions "
        "and continue-or-abort hook failure policy as on_success hooks.",
    )
    concert: ConcertConfig = Field(
        default_factory=ConcertConfig,
        description="Configuration for concert orchestration (job chaining)",
    )

    state_backend: Literal["json", "sqlite"] = Field(
        default="sqlite",
        description="State storage backend",
    )
    state_path: Path | None = Field(
        default=None,
        description="Reserved: no runtime reader yet (V327 warns when set). "
        "Path for state storage (default: workspace/.marianne-state)",
    )
    source_path: Path | None = Field(
        default=None,
        exclude=True,
        description="Loader-owned (D8): the absolute path of the YAML file "
        "this config was loaded from. Set by from_yaml() only; a score that "
        "sets it is warned (V327). Excluded from serialization — state files "
        "never record it.",
    )

    pause_between_sheets_seconds: int = Field(
        default=2,
        ge=0,
        description="Seconds to wait between sheets",
    )
    schedule: ScheduleConfig | None = Field(
        default=None,
        description="Recurring schedule for this score — when ticks fire "
        "(cron or interval), plus misfire and overlap policy.",
    )
    max_wall_seconds: float | None = Field(
        default=None,
        ge=60.0,
        description="Deprecated: this root spelling remains a runtime reader for "
        "scheduled ticks for one release. Set schedule.max_wall_seconds instead; "
        "one-shot scores use instrument_config.timeout_seconds and stale_detection.",
    )

    @property
    def tick_wall_seconds(self) -> float | None:
        """The tick cap, with the legacy root spelling as a one-release alias."""
        if self.schedule is None:
            return None
        if self.schedule.max_wall_seconds is not None:
            return self.schedule.max_wall_seconds
        return self.max_wall_seconds

    @model_validator(mode="before")
    @classmethod
    def _expand_movement_voices(cls, data: object) -> object:
        """Feed movement voice counts into the existing fan-out expansion."""
        if not isinstance(data, dict):
            return data
        movements = data.get("movements")
        sheet = data.get("sheet")
        if not isinstance(movements, dict) or not isinstance(sheet, dict):
            return data
        if sheet.get("size", 1) != 1 or sheet.get("start_item", 1) != 1:
            return data
        fan_out = dict(sheet.get("fan_out") or {})
        explicit_stages = {str(key) for key in fan_out}
        for key, movement in movements.items():
            voices = (
                movement.get("voices")
                if isinstance(movement, dict)
                else getattr(movement, "voices", None)
            )
            if voices is not None and str(key) not in explicit_stages:
                fan_out[key] = voices
        if fan_out:
            data = dict(data)
            data["sheet"] = {**sheet, "fan_out": fan_out}
        return data

    @model_validator(mode="before")
    @classmethod
    def _resolve_fan_out_widths(cls, data: object) -> object:
        """Turn ``'{{ name }}'`` fan-out widths into integers from prompt.variables (#569)."""
        if not isinstance(data, dict):
            return data
        sheet = data.get("sheet")
        if not isinstance(sheet, dict):
            return data
        fan_out = sheet.get("fan_out")
        if not isinstance(fan_out, dict) or not fan_out:
            return data
        variables = _declared_prompt_variables(data)
        resolved: dict[object, int] = {}
        issues: list[FlowIssue] = []
        for stage, width in fan_out.items():
            if isinstance(width, str) and "{{" in width:
                outcome = resolve_fan_out_width(width, variables)
                if isinstance(outcome, FlowIssue):
                    issues.append(
                        FlowIssue(
                            check=outcome.check,
                            span=str(stage),
                            message=outcome.message,
                            hint=outcome.hint,
                        )
                    )
                else:
                    resolved[stage] = outcome
        if issues:
            raise FlowConfigError(tuple(issues))
        if resolved:
            data = dict(data)
            data["sheet"] = {**sheet, "fan_out": {**fan_out, **resolved}}
        return data

    @model_validator(mode="before")
    @classmethod
    def _resolve_loop_caps(cls, data: object) -> object:
        """Turn ``'{{ name }}'`` loop caps into integers from prompt.variables (#568)."""
        if not isinstance(data, dict):
            return data
        sheet = data.get("sheet")
        if not isinstance(sheet, dict):
            # A SheetConfig model: its loops were already validated as integers.
            return data
        loops = sheet.get("loops")
        if not isinstance(loops, dict) or not loops:
            return data
        variables = _declared_prompt_variables(data)
        resolved: dict[object, dict[str, int]] = {}
        issues: list[FlowIssue] = []
        for key, loop in loops.items():
            if not isinstance(loop, dict):
                # A LoopConfig model, or None for `loops: {1: }`: the schema
                # error is theirs to report, never an AttributeError here.
                continue
            for field in ("max_iterations", "count"):
                value = loop.get(field)
                if not (isinstance(value, str) and "{{" in value):
                    continue  # brace-less strings keep pydantic's behaviour
                outcome = resolve_variable_integer(
                    value,
                    variables,
                    bound=MAX_LOOP_ITERATIONS,
                    noun="loop cap",
                    check="V-FLOW-26",
                )
                if isinstance(outcome, FlowIssue):
                    issues.append(
                        FlowIssue(
                            check=outcome.check,
                            span=str(key),
                            message=f"loop {key} {field}: {outcome.message}",
                            hint=outcome.hint,
                        )
                    )
                else:
                    resolved.setdefault(key, {})[field] = outcome
        if issues:
            raise FlowConfigError(tuple(issues))
        if resolved:
            data = dict(data)
            data["sheet"] = {
                **sheet,
                "loops": {
                    key: ({**loop, **resolved[key]} if key in resolved else loop)
                    for key, loop in loops.items()
                },
            }
        return data

    @field_validator("movements")
    @classmethod
    def _validate_movement_keys(
        cls,
        v: dict[int, MovementDef],
    ) -> dict[int, MovementDef]:
        """Validate movement numbers are positive integers."""
        for movement_num in v:
            if not isinstance(movement_num, int) or movement_num < 1:
                raise ValueError(f"Movement number must be a positive integer, got {movement_num}")
        return v

    @model_validator(mode="after")
    def _resolve_workspace(self) -> JobConfig:
        """Resolve workspace to an absolute path at construction time (#12/#34).

        This eliminates redundant .resolve() calls scattered across consumers.
        """
        self.workspace = self.workspace.expanduser().resolve()
        return self

    @model_validator(mode="after")
    def _validate_flow_variables(self) -> JobConfig:
        """Reject a loop name that escapes its scope or shadows author data."""
        if not self.sheet.loops:
            return self
        from marianne.core.sheet import build_sheets

        issues: list[FlowIssue] = []
        configured = {loop.index: span for span, loop in self.sheet.loops.items()}
        for name, span in configured.items():
            if name in self.prompt.variables:
                issues.append(
                    FlowIssue(
                        "V-FLOW-10",
                        span,
                        f"loop index {name!r} collides with prompt.variables[{name!r}]",
                    )
                )

        sheets = build_sheets(self)
        total_movements = len({sheet.movement for sheet in sheets}) or 1
        for rule in self.validations:
            templates = (rule.path, rule.command, rule.working_directory, rule.pattern)
            used = {
                name
                for template in templates
                if template is not None
                for name in re.findall(r"(?<!\{)\{([A-Za-z][A-Za-z0-9_]*)\}(?!\})", template)
                if name in configured
            }
            for name in used:
                span = configured[name]
                allowed = span_range(span)
                for sheet in sheets:
                    context = sheet.template_variables(
                        total_sheets=len(sheets), total_movements=total_movements
                    )
                    if sheet.num not in allowed and check_validation_condition(
                        rule.condition, context
                    ):
                        label = rule.description or rule.type
                        issues.append(
                            FlowIssue(
                                "V-FLOW-16",
                                span,
                                f"validation {label!r} uses loop index {name!r} "
                                f"but also applies to sheet {sheet.num}, outside loop {span}",
                            )
                        )
                        break
        if issues:
            raise FlowConfigError(tuple(issues))
        return self

    @model_validator(mode="after")
    def _warn_parallel_isolation(self) -> JobConfig:
        """Warn when parallel execution and worktree isolation are both enabled (#29).

        Worktree isolation creates a single worktree for the job, but parallel
        sheets share it.  This combination is safe for read-only parallel sheets
        but risky when parallel sheets both write to the worktree.
        """
        if self.parallel.enabled and self.isolation.enabled:
            warnings.warn(
                "parallel.enabled and isolation.enabled are both set. "
                "Parallel sheets will share the same worktree — ensure "
                "they don't write to overlapping paths.",
                UserWarning,
                stacklevel=2,
            )
        return self

    def to_yaml(self, *, exclude_defaults: bool = False) -> str:
        """Serialize this JobConfig to valid score YAML.

        The output is semantically equivalent to the original config:
        ``from_yaml_string(config.to_yaml())`` produces an equivalent config
        (compared via ``model_dump()``). String-level identity with the
        original YAML file is NOT guaranteed because workspace paths are
        resolved to absolute at parse time and fan-out configs are expanded.

        Args:
            exclude_defaults: If True, omit fields that match their default
                values for cleaner output. Defaults to False (lossless).

        Returns:
            A valid YAML string that ``from_yaml_string()`` can parse.
        """
        data = self.model_dump(
            mode="python",
            by_alias=True,
            exclude_defaults=exclude_defaults,
        )
        data = _prepare_for_yaml(data)
        return yaml.dump(
            data,
            default_flow_style=False,
            sort_keys=False,
            allow_unicode=True,
        )

    @classmethod
    def from_yaml(cls, path: Path | str) -> JobConfig:
        """Load job configuration from a YAML file."""
        path = Path(path)
        with open(path) as f:
            data = yaml.safe_load(f)
        if not isinstance(data, dict):
            raise ValueError(
                "The score file is empty or invalid. "
                "A Marianne score requires at minimum: name, sheet, and prompt sections. "
                "See 'mzt validate --help' or the score writing guide for examples."
            )
        # Pre-resolve relative workspace relative to the score file's parent
        # directory, not the current process CWD (#109).  This is critical when
        # the daemon loads a score whose path differs from the daemon's CWD.
        ws_val = data.get("workspace")
        if ws_val:
            ws = Path(str(ws_val)).expanduser()
            if not ws.is_absolute():
                data["workspace"] = str((path.resolve().parent / ws).resolve())
        auto_managed = False
        if not ws_val:
            # A loaded score that omits workspace gets a conductor-managed one
            # under ~/workspaces/<name> (#58) — workspaces "just work".
            auto_managed = _apply_default_workspace(data)
        clean, unknown = strip_unknown_score_fields(data, cls)
        config = cls.model_validate(clean)
        config._unknown_fields = unknown
        config._workspace_auto_managed = auto_managed
        config.source_path = path.resolve()
        return config

    @classmethod
    def from_yaml_bytes(cls, data: bytes, *, source_path: Path | str) -> JobConfig:
        """Load job configuration from exact bytes, attributed to ``source_path``.

        Semantics match :meth:`from_yaml` (workspace pre-resolution relative
        to the score file's parent, default workspace for omitted workspace,
        ``source_path`` attribution), but the parsed YAML comes from the
        provided bytes rather than a fresh read of the path. Used by the
        daemon's pinned-schedule admission so the config a job executes is
        derived from exactly the bytes whose digest was verified against the
        daemon-owned pin.
        """
        path = Path(source_path)
        parsed = yaml.safe_load(data.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError(
                "The score file is empty or invalid. "
                "A Marianne score requires at minimum: name, sheet, and prompt sections. "
                "See 'mzt validate --help' or the score writing guide for examples."
            )
        ws_val = parsed.get("workspace")
        if ws_val:
            ws = Path(str(ws_val)).expanduser()
            if not ws.is_absolute():
                parsed["workspace"] = str((path.resolve().parent / ws).resolve())
        auto_managed = False
        if not ws_val:
            auto_managed = _apply_default_workspace(parsed)
        clean, unknown = strip_unknown_score_fields(parsed, cls)
        config = cls.model_validate(clean)
        config._unknown_fields = unknown
        config._workspace_auto_managed = auto_managed
        config.source_path = path.resolve()
        return config

    @classmethod
    def from_yaml_string(cls, yaml_str: str) -> JobConfig:
        """Load job configuration from a YAML string."""
        data = yaml.safe_load(yaml_str)
        if not isinstance(data, dict):
            raise ValueError(
                "The score content is empty or invalid. "
                "A Marianne score requires at minimum: name, sheet, and prompt sections."
            )
        # A loaded score that omits workspace gets a conductor-managed one
        # under ~/workspaces/<name> (#58). Explicit relative paths are left to
        # the model's _resolve_workspace (resolved against CWD), as before.
        auto_managed = _apply_default_workspace(data)
        clean, unknown = strip_unknown_score_fields(data, cls)
        config = cls.model_validate(clean)
        config._unknown_fields = unknown
        config._workspace_auto_managed = auto_managed
        return config

    def get_state_path(self) -> Path:
        """Get the resolved state path."""
        if self.state_path:
            return self.state_path
        if self.state_backend == "json":
            return self.workspace / ".marianne-state.json"
        return self.workspace / STATE_DB_FILENAME

    def get_outcome_store_path(self) -> Path:
        """Get the resolved outcome store path for learning."""
        if self.learning.outcome_store_path:
            return self.learning.outcome_store_path
        if self.learning.outcome_store_type == "json":
            return self.workspace / ".marianne-outcomes.json"
        return self.workspace / ".marianne-outcomes.db"

    @property
    def effective_instrument_name(self) -> str:
        """Return the name used to resolve this score's execution instrument.

        The explicit ``instrument:`` field wins when set; otherwise the
        default instrument (claude-code, Marianne's reference instrument)
        is returned. Display and dispatch paths rely on this single
        identifier.
        """
        return self.instrument or DEFAULT_INSTRUMENT_NAME


def movement_cadenzas(config: JobConfig) -> dict[int, list[MovementCadenzaItem]]:
    """Stage-keyed cadenza declarations, as authored (#571).

    Returns the map of stage number to that movement's cadenza items,
    stages ascending, listing only the movements that declare items. The
    movement number is the stage — the same namespace as ``sheet.fan_out``
    keys and loop spans. Nothing is copied into ``sheet.cadenzas``: the
    items are resolved per sheet by :func:`cadenzas_for_sheet`.
    """
    return {
        stage: movement.cadenzas
        for stage, movement in sorted(config.movements.items())
        if movement.cadenzas
    }


def cadenzas_for_sheet(config: JobConfig, sheet_num: int) -> list[InjectionItem]:
    """The cadenza items one concrete sheet reads, in delivery order (#571).

    The movement cadenza items whose ``voice`` is ``None`` or equals the
    sheet's fan-out instance (``1`` on a solo movement), then the sheet's
    own ``sheet.cadenzas[sheet_num]`` items. Pure: it never writes to
    ``config``, so a re-validated dump (resume) never delivers them twice.
    """
    fan_meta = config.sheet.get_fan_out_metadata(sheet_num)
    composed: list[InjectionItem] = []
    movement = config.movements.get(fan_meta.stage)
    if movement is not None:
        for movement_item in movement.cadenzas:
            if movement_item.voice is None or movement_item.voice == fan_meta.instance:
                composed.append(movement_item)
    composed.extend(config.sheet.cadenzas.get(sheet_num, ()))
    return composed


def stage_sheets(config: JobConfig, stage: int) -> list[int]:
    """The concrete sheets of a stage, lowest first (#571).

    Read from ``fan_out_stage_map`` after expansion; a stage without
    fan-out is the sheet of that number; a stage that has no sheet (for
    example a movement number past the last stage) returns ``[]``.
    """
    if config.sheet.fan_out_stage_map:
        return sorted(
            num for num, meta in config.sheet.fan_out_stage_map.items() if meta["stage"] == stage
        )
    if 1 <= stage <= config.sheet.total_sheets:
        return [stage]
    return []


def merge_runtime_variables(
    config: JobConfig,
    runtime_variables: dict[str, str],
) -> JobConfig:
    """Merge per-invocation ``--var`` variables into ``prompt.variables`` (#359).

    CLI variables override YAML on key collision (the documented
    make/terraform contract). No-op when empty. The daemon applies this at
    submit and resume; ``mzt run --dry-run`` applies the same seam so the
    preview renders the score the conductor would run (examples QA, 21 Oct:
    the preview ignored ``--var`` and showed `[CHANGE THIS]` placeholders).
    """
    if not runtime_variables:
        return config
    merged = dict(config.prompt.variables)
    merged.update(runtime_variables)
    return config.model_copy(
        update={"prompt": config.prompt.model_copy(update={"variables": merged})}
    )
