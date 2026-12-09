# Score Writing Guide

A Marianne **score** is a YAML configuration file that orchestrates multi-stage
AI execution — the same way a musical score orchestrates instruments through
a composition. Each score defines what work to do, which instrument to use,
how to validate outputs, and how to recover from failures. Marianne supports
multiple instruments (Claude CLI, Gemini CLI, Codex CLI, Aider, Goose, and
more) — run `mzt instruments list` to see what's available.

This guide covers everything you need to author your own scores, from minimal
examples to complex parallel fan-out workflows.

---

## Table of Contents

- [What is a Score?](#what-is-a-score)
- [The 6 Score Archetypes](#the-6-score-archetypes)
- [Anatomy of a Score](#anatomy-of-a-score)
- [Template Variables Reference](#template-variables-reference)
- [Expressive Templates](#expressive-templates)
- [Fan-Out Patterns](#fan-out-patterns)
- [Movements and Multi-Instrument Scores](#movements-and-multi-instrument-scores)
- [Instrument Fallbacks](#instrument-fallbacks)
- [Philosophy of Score Design](#philosophy-of-score-design)
- [Validation Types](#validation-types)
- [Fan-Out and Dependencies](#fan-out-and-dependencies)
- [Cross-Sheet Context](#cross-sheet-context)
- [Prelude and Cadenza (Context Injection)](#prelude-and-cadenza-context-injection)
- [Specification Corpus](#specification-corpus)
- [Grounding Hooks](#grounding-hooks)
- [Concert Chaining and Hooks](#concert-chaining-and-hooks)
- [Testing Your Score](#testing-your-score)
- [Best Practices](#best-practices)
- [Migrating from backend: to instrument:](#migrating-from-backend-to-instrument)

---

## What is a Score?

A score is a YAML file that defines:

1. **What to do** — A Jinja2 prompt template describing the work for each sheet
2. **Which instrument** — The AI tool to execute with (Claude CLI, Gemini, Codex, Aider, etc.)
3. **How to structure** — Sheet sizing, dependencies, and parallel execution
4. **How to validate** — Rules that verify each sheet's output
5. **How to recover** — Retry logic, rate limit handling, and partial completion

Marianne reads the score, divides the work into **sheets** (numbered stages),
executes each sheet by sending a rendered prompt to the instrument, validates
the output, and retries on failure. Sheets can run sequentially, in parallel
based on a dependency DAG, or as fan-out instances of the same logical stage
(called **movements** and **voices** in Marianne's orchestral vocabulary).

### Minimal Example

The simplest possible score (`examples/simple-sheet.yaml`):

```yaml
name: "simple-sheet"
description: "Minimal example showing core Marianne features"
workspace: "../workspaces/simple-workspace"

instrument: claude-code
instrument_config:
  timeout_seconds: 600

sheet:
  size: 5
  total_items: 10    # 2 sheets (10 items / 5 per sheet)

prompt:
  template: |
    Process sheet {{ sheet_num }} of {{ total_sheets }}.
    Items: {{ start_item }} to {{ end_item }}
    Create a file at {{ workspace }}/sheet{{ sheet_num }}.md summarizing your work.

validations:
  - type: file_exists
    path: "{workspace}/sheet{sheet_num}.md"
    description: "Sheet output file must exist"
```

This creates 2 sheets, each processing 5 items, with a file-existence validation
after each sheet.

---

## The 6 Score Archetypes

Every Marianne score follows one of these patterns. Real examples are provided
from the `examples/` directory.

### 1. Linear Pipeline

**Pattern:** Sequential stages where each sheet builds on the previous one.

**Example:** `examples/sheet-review.yaml` — Reviews commits in batches of 10,
with each sheet writing 3 expert reports and updating tracking documents.

```yaml
sheet:
  size: 10
  total_items: 552     # 56 sheets, processed sequentially
```

**When to use:** Simple batch processing where order matters and each sheet
is independent but contributes to shared tracking files.

### 2. Parallel Research (Fan-Out)

**Pattern:** A setup stage fans out into parallel instances, which fan back
into a synthesis stage.

**Example:** `examples/research/parallel-research-fanout.yaml` — Searches 3 domains
in parallel, then synthesizes findings.

```
Stage 1: Setup (1 sheet)
    ├── Stage 2: Search x3 (3 parallel sheets)
    └── Stage 3: Synthesis (1 sheet, waits for all 3)
```

```yaml
sheet:
  size: 1
  total_items: 3
  fan_out:
    2: 3               # Stage 2 creates 3 instances
  dependencies:
    2: [1]              # All instances depend on setup
    3: [2]              # Synthesis depends on all instances (fan-in)

parallel:
  enabled: true
  max_concurrent: 3
```

**When to use:** Tasks that benefit from multiple independent perspectives
or searches that can run simultaneously.

### 3. Quality Assurance

**Pattern:** Expert reviews (parallel) → Issue discovery → Batched fixes →
Verification → Commit. Self-chains for continuous improvement.

**Example:** `examples/engineering/quality-continuous.yaml` — 14 stages, 18 concrete
sheets after fan-out. Five expert reviews run in parallel, issues are
discovered and batched into 3 remediation groups, then committed.

```yaml
sheet:
  size: 1
  total_items: 14
  fan_out:
    2: 5               # 5 parallel expert reviews
  dependencies:
    2: [1]              # Reviews depend on setup
    3: [2]              # Discovery depends on all reviews (fan-in)
    4: [3]              # Synthesis depends on discovery
    # ... linear chain through fix batches, verification, commit

on_success:
  - type: run_job
    job_path: "examples/engineering/quality-continuous.yaml"
    fresh: true         # Clear state for next iteration

concert:
  enabled: true
  max_chain_depth: 10
```

**When to use:** Automated code quality improvement, continuous
integration-style workflows.

### 4. Content Generation

**Pattern:** Progressive elaboration through multiple phases, each building
on previous outputs. Typically linear with validation gates.

**Example:** `examples/nonfiction-book.yaml` — 8-phase Snowflake Method
for book authoring: Premise → Synopsis → Outline → Entity Bible → Drafts →
Consistency Review → Revision → Final Polish.

**Example:** `examples/strategic-plan.yaml` — Multi-framework strategic
planning using PESTEL, Porter's Five Forces, and SWOT.

```yaml
sheet:
  size: 1
  total_items: 8       # 8 phases

prompt:
  variables:
    book_title: "The Deliberate Amateur"
    chapter_count: "10"
    target_word_count: "50000"
  template: |
    {% if sheet_num == 1 %}
    ## Phase 1: Premise & Pitch
    ...
    {% elif sheet_num == 2 %}
    ## Phase 2: Expanded Synopsis
    ...
    {% endif %}
```

**When to use:** Long-form content creation, research reports, technical
documentation, any multi-phase creative workflow.

### 5. Code Automation

**Pattern:** Targeted code modifications with parallel independent fixes,
phased commits, and automated code review.

**Example:** `examples/issue-solver.yaml` — Roadmap-driven 17-stage issue
solver with fan-out reviewers and self-chaining. Demonstrates parallel
code review, dependency-aware execution, and automated issue resolution.

**Example:** `examples/issue-fixer.yaml` — Picks one open GitHub issue,
investigates it, and either fixes it directly or generates a subordinate
Marianne score for complex fixes. Self-chains to the next issue.

```yaml
instrument: claude-code
instrument_config:
  timeout_seconds: 3600

sheet:
  size: 1
  total_items: 16
  per_sheet_instrument_config:
    7: {timeout_seconds: 28800}  # 8 hours for monitoring subordinate jobs
  fan_out:
    15: 3               # 3 parallel code reviewers
  dependencies:
    5: [1, 2, 3, 4]     # Bug fix depends on all test fixes
    14: [11, 12, 13]    # Commit depends on all structural changes
    15: [14]            # Code review after commit (fan-out)
    16: [15]            # Final cleanup after reviews (fan-in)
```

**When to use:** Automated bug fixing, code migration, refactoring campaigns,
CI/CD pipeline tasks.

### 6. Self-Documenting (Meta)

**Pattern:** A score that generates documentation about the system it runs on,
including its own documentation.

**Example:** `examples/docs-generator.yaml` — 14-stage pipeline that
inventories the codebase, performs gap analysis, writes new documentation
(including this very guide), generates a browsable doc site, verifies
every claim against source code, and commits.

**When to use:** Automated documentation generation, codebase audits,
self-describing systems.

---

## Anatomy of a Score

Every score is built from these top-level sections. Required fields are
marked with **(required)**.

### Top-Level Fields

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `name` | str | **(required)** | Unique score identifier. Used in status commands and state files. |
| `description` | str | `null` | Human-readable description of what this score does. |
| `workspace` | Path | `./workspace` | Output directory. Resolved to absolute path at parse time. |
| `state_backend` | `"json"` \| `"sqlite"` | `"sqlite"` | Legacy; job state lives in the conductor registry, not the workspace. Omit. |
| `state_path` | Path | `null` | Legacy companion to `state_backend`; omit. |
| `pause_between_sheets_seconds` | int | `2` | Seconds to wait between sheets (rate limit courtesy). |
| `instruments` | dict[str, InstrumentDef] | `{}` | Named instrument definitions local to this score. See [Multi-Instrument Scores](#multi-instrument-scores). |
| `movements` | dict[int, MovementDef] | `{}` | Movement declarations with names, instruments, voice counts, and cadenzas (context for every voice of the movement). See [Multi-Instrument Scores](#multi-instrument-scores). |
| `instrument_fallbacks` | list[str] | `[]` | Fallback instrument chain when the primary instrument is unavailable. See [Instrument Fallbacks](#instrument-fallbacks). |

### `instrument`

Controls which AI instrument executes sheets. Any named instrument from
`mzt instruments list` works — built-in profiles, or your own CLI tools
wrapped as YAML profiles. If unset, defaults to `claude-code`.

```yaml
instrument: claude-code
```

> The legacy `backend:` block was removed — scores containing one fail at
> parse time. See [Migrating from `backend:` to `instrument:`](#migrating-from-backend-to-instrument).

### `instrument_config`

Score-level overrides for the resolved instrument's defaults. Functional
keys:

| Key | Description |
|-----|-------------|
| `model` | Model override. `null` uses the profile default. A profile with no `default_model` (`claude-code`, `codex-cli`) then runs on the harness's own default, which follows the operator's CLI settings: pin the model on every model seat (V336 warns). |
| `timeout_seconds` | Per-sheet execution timeout (seconds). |
| `interactive` | Force interactive (tmux-driven) or headless execution. Unset uses the profile default. |
| `interactive_max_nudges` | Consecutive-idle nudge budget for interactive sheets. |
| `interactive_nudge_message` | Custom continuation message, also used as fallback if a model nudge fails. |
| `interactive_nudge_policy` | `static` (default) or `model` for screen-aware continuation. |
| `interactive_nudge_instrument` | Registered headless instrument to call when the policy is `model`. |
| `interactive_nudge_timeout_seconds` | Finite positive model-call timeout; defaults to 30 seconds, within the sheet deadline. |
| `tools` | The harness tools the sheet may use (GH #534), by the harness's own names (Claude Code: `Bash`, `Read`, `Edit`, `Write`, `Grep`, `Glob`). `[]` = no tools; omit or `null` = harness default. A profile with no `tools:` mapping, or a name outside its `known` list, is refused (V337). |
| `effort` | Reasoning effort for the sheet (GH #535), in one vocabulary for every instrument: `minimal`, `low`, `medium`, `high`, `xhigh`, `max`. The resolved profile maps it to its harness's word (`claude-code` and `antigravity` `--effort`, `codex-cli` `-c model_reasoning_effort=…`, `opencode` `--variant` and `crush` `--reasoning-effort` per model). Omit or `null` keeps the profile default. A level the profile or model does not map, or a profile with no mapping, is refused (V335). |
| `first_output_timeout_seconds` | CLI-only first-output silence bound (GH #502). Omit to inherit the profile, a finite positive number to override, `null` to disable. Capped by `timeout_seconds`; inert after the first output byte. |

Unknown keys are silently ignored — don't rely on keys outside this table.

```yaml
instrument: claude-code
instrument_config:
  model: claude-sonnet-4-6
  timeout_seconds: 3600
```

Per-sheet overrides use `sheet.per_sheet_instrument_config`:

```yaml
sheet:
  per_sheet_instrument_config:
    7:
      timeout_seconds: 28800   # sheet 7 gets eight hours
```

#### Narrowing a sheet's toolset

`tools` limits which tool definitions the harness gives a sheet's model. On
Claude Code, a one-turn probe measured a first request of 28.8k tokens with 29
tools and 14.0k with four, and tool definitions are about half the fixed prefix
every request pays. A paired check on one small read-only task, three runs per
arm, showed about 40% lower cost with four tools. Read that as direction, not
size: it is one task. Nothing is claimed for other harnesses.

```yaml
instrument_config:
  tools: [Read, Grep, Glob]            # reviewers and recon sheets
sheet:
  per_sheet_instrument_config:
    3:
      tools: [Bash, Read, Edit, Write] # the sheet that changes files
    5:
      tools: []                        # pure text work: summarise, judge
```

Name tools the way the harness does; Marianne has no shared vocabulary for them.
A sheet that sets nothing keeps the harness default, so a build movement needs no
key. `mzt validate` refuses the key on a profile with no `tools:` mapping and a
name outside the profile's `known` list (V337). A sheet whose prompt asks it to
run a command or edit a file must keep the tool that does it.

#### Reasoning effort per sheet

`effort` lowers or raises how much a sheet's model reasons, in one vocabulary
whatever the instrument: `minimal`, `low`, `medium`, `high`, `xhigh`, `max`.
Reasoning is most of a Claude sheet's output tokens (about nine tenths over 245
musician sessions in November 2026) and the `claude-code` profile asks for
`max` on every headless sheet, so this is where a recon or release sheet can
stop paying build-sheet prices. Set it at any `instrument_config` scope, or on
an alias or class entry so every score that names the seat picks it up:

```yaml
instrument: claude-code
movements:
  1:
    name: Recon
    instrument_config:
      effort: low              # read and list; no design decisions
  3:
    name: Review
    instrument: reviewer
sheet:
  per_sheet_instrument_config:
    9:
      effort: low              # release sheet: tag, changelog, publish
instruments:
  reviewer:
    chain:
      - {profile: claude-code, config: {effort: medium}}
      - {profile: codex-cli, config: {effort: medium}}
```

A class entry in `~/.marianne/classes.yaml` or `.marianne/classes.yaml` carries
it the same way, so every score that names the class gets the level:

```yaml
classes:
  review:
    - {profile: codex-cli, config: {effort: medium}}
    - {profile: claude-code, config: {model: claude-sonnet-5-5, effort: medium}}
```

On the primary entry, a score, movement or sheet `effort` wins over the class's.

Sheets that set nothing keep the profile default, so a build or design movement
needs no key. Each profile maps the vocabulary to its harness's own word, and
not every instrument has every level: `minimal` runs at `low` on Claude Code,
Antigravity and Codex; `opencode` and `crush` accept levels only on the models
whose rows list them; `gemini-cli`, `aider`, `goose` and HTTP `ollama` have no
mapping. The [instrument guide](instrument-guide.md#reasoning-effort-one-vocabulary-each-profile-maps-it)
has the table. `mzt validate` refuses a level the resolved profile or model does
not map (V335) and names the ones it does, so a wrong guess costs one validate
run. On a schema sheet (`response_format`) `claude-code` accepts `minimal` to
`high` only.

What is measured: one small task, three runs per level. On Sonnet 5.5 `max`
spent about 2.3 times the reasoning tokens of `high`; `low`, `medium` and
`high` did not differ; Haiku showed no usable effect. Nothing else is measured,
on Claude or on any other harness, so treat a lowered sheet as a hypothesis its
validations must still pass.

### Multi-Instrument Scores

Marianne can assign different instruments to different parts of a score — use a
powerful instrument for complex reasoning and a fast one for routine work. The
`instruments:`, `movements:`, `sheet.per_sheet_instruments`, and
`sheet.instrument_map` fields work together for this. See
[Movements and Multi-Instrument Scores](#movements-and-multi-instrument-scores)
for full details with examples and resolution precedence.

### `sheet`

Defines how work is divided into sheets.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `size` | int | **(required)** | Items per sheet. Must be ≥1. |
| `total_items` | int | **(required)** | Total items to process. `total_sheets = ceil((total_items - start_item + 1) / size)`. |
| `start_item` | int | `1` | First item number (1-indexed). |
| `dependencies` | dict[int, list[int]] | `{}` | Sheet/stage dependency DAG. See [Fan-Out and Dependencies](#fan-out-and-dependencies). |
| `fan_out` | dict[int, int \| str] | `{}` | Stage → instance count; a count may be `'{{ variable }}'`, resolved from `prompt.variables` at load (1-1000, V338). See [Fan-Out and Dependencies](#fan-out-and-dependencies). |
| `skip_when` | dict[int, SkipWhenCommand] | `{}` | Command-based conditional skip rules (#119, formerly `skip_when_command`). Shell command exit 0 = skip, non-zero = run. See [Conditional Sheet Skipping](#conditional-sheet-skipping). |
| `stdout_to` | dict[int, str] | `{}` | Per-sheet file (workspace-relative or `{workspace}/...`) the musician writes the instrument's full stdout to before validations run. The way a sheet on an `http` profile, which has no filesystem, produces a file. |
| `prelude` | list[InjectionItem] | `[]` | Shared file injections for ALL sheets. See [Prelude and Cadenza](#prelude-and-cadenza-context-injection). |
| `cadenzas` | dict[int, list[InjectionItem]] | `{}` | Per-sheet file injections, keyed by concrete sheet number (also under fan-out). See [Prelude and Cadenza](#prelude-and-cadenza-context-injection). |
| `per_sheet_instruments` | dict[int, str] | `{}` | Per-sheet instrument overrides. See [Multi-Instrument Scores](#multi-instrument-scores). |
| `per_sheet_instrument_config` | dict[int, dict] | `{}` | Per-sheet instrument config overrides. |
| `instrument_map` | dict[str, list[int]] | `{}` | Batch instrument assignment. See [Multi-Instrument Scores](#multi-instrument-scores). |
| `descriptions` | dict[int, str] | `{}` | Human-readable labels for sheets, displayed in `mzt status`. |
| `spec_tags` | dict[int, list[str]] | `{}` | Per-sheet spec corpus tag filters. Only matching fragments are injected. |
| `prompt_extensions` | dict[int, list[str]] | `{}` | Per-sheet additional prompt directives (inline text or file paths). |

### `prompt`

Controls prompt template rendering.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `template` | str | `null` | Inline Jinja2 template. Mutually exclusive with `template_file`. |
| `template_file` | Path | `null` | Path to external `.j2` template file. |
| `variables` | dict[str, Any] | `{}` | Static variables available in the template. |
| `stakes` | str | `null` | Motivational section appended to prompts. Available as `{{ stakes }}`. |
| `thinking_method` | str | `null` | Thinking methodology injected into prompts. Available as `{{ thinking_method }}`. |

### `parallel`

Enables concurrent sheet execution when the dependency DAG permits.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | bool | `false` | Enable parallel sheet execution. |
| `max_concurrent` | int | `3` | Maximum sheets to run concurrently (1-10). |
| `fail_fast` | bool | `true` | Stop starting new sheets when one fails. |
| `stagger_delay_ms` | int | `0` | Delay in milliseconds between launching parallel sheets (0-5000). Reduces rate limit surge when many sheets hit the same API simultaneously. |

### `retry`

Controls retry behavior and partial completion recovery.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `max_retries` | int | `3` | Maximum retry attempts per sheet. |
| `base_delay_seconds` | float | `10.0` | Initial delay between retries. |
| `max_delay_seconds` | float | `3600.0` | Maximum delay (1 hour). |
| `exponential_base` | float | `2.0` | Backoff multiplier. |
| `jitter` | bool | `true` | Add randomness to delays. |
| `max_completion_attempts` | int | `5` | Completion prompt attempts before full retry. |
| `completion_delay_seconds` | float | `5.0` | Delay between completion attempts. |
| `completion_threshold_percent` | float | `50.0` | Minimum pass % to trigger completion mode. |

### `rate_limit`

Reserved. No runtime code reads this section: rate limits are detected by the
instrument profile (`cli.errors.rate_limit_patterns`, or HTTP 429) and the
wait is the provider's retry window or 60 seconds. `mzt validate` warns (V327)
when a score sets it. The keys below are accepted so older scores still
parse; a new score should omit the section.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `detection_patterns` | list[str] | `["rate.?limit", "usage.?limit", "quota", "too many requests", "429", "capacity", "try again later"]` | Reserved. Validated as regex (V007) but not consulted at runtime. |
| `wait_minutes` | int | `60` | Reserved: no runtime reader. |
| `max_waits` | int | `24` | Reserved: no runtime reader. |
| `max_quota_waits` | int | `48` | Reserved: no runtime reader. |

### `cross_sheet`

Enables passing outputs and files between sheets for multi-phase workflows.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `auto_capture_stdout` | bool | `false` | Include previous sheets' stdout in context. Templates access `{{ previous_outputs[1] }}`. |
| `max_output_chars` | int | `2000` | Maximum characters per previous sheet output. |
| `lookback_sheets` | int | `3` | Number of previous sheets to include (0 = all). |
| `capture_files` | list[str] | `[]` | File path patterns to read between sheets. Supports Jinja2 templating. |

### `validations`

List of rules checked after each sheet execution. See [Validation Types](#validation-types).

### `memory`

Declares named memory attachments. At dispatch the conductor opens a gateway session per attachment active in the sheet's phase and hands the musician six memory tools through an MCP shim; the instrument must accept an MCP config (not `cli`), or the dispatch is refused with `memory_delivery_unsupported`. `mzt validate` checks the shape (V340-V347, V350). A score without `memory:` runs exactly as before. Backends: `files` and `cam` (a separate program reached only over its HTTP API; a `cam` attachment names an `endpoint` the operator configured under `memory_backends.cam`, and never carries an address or a key); only `access: inherit` is available. A misconfigured `cam` attachment — an `endpoint` the conductor does not have, a key other than `endpoint` and `timeout_seconds`, or an `endpoint` that is not a name — fails its sheet at once with `E301` (`MEMORY_CONFIG_ERROR`): it is not retried and does not move to another instrument, because no instrument can deliver a misconfigured attachment.

```yaml
memory:
  backends:
    main:
      system: files
      scope: person/legion
      access: inherit
      phases: ["all"]
  defaults: {recall_cap_bytes: 32768, provenance: required}
```

See the [configuration reference](configuration-reference.md#memory) for every field.

### `notifications`

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `type` | `"desktop"` \| `"slack"` \| `"webhook"` \| `"email"` | **(required)** | Notification channel. |
| `on_events` | list[str] | `["job_complete", "job_failed"]` | Events: `job_start`, `sheet_start`, `sheet_complete`, `sheet_failed`, `job_complete`, `job_failed`, `job_paused`. |
| `config` | dict | `{}` | Channel-specific configuration. |

---

## Template Variables Reference

Marianne uses [Jinja2](https://jinja.palletsprojects.com/) for prompt templating.
Templates have access to both core variables (computed by Marianne) and
user-defined variables (from `prompt.variables`).

### Core Variables

These are always available in every template:

| Variable | Type | Description |
|----------|------|-------------|
| `sheet_num` | int | Current sheet number (1-indexed). |
| `total_sheets` | int | Total number of sheets (after fan-out expansion). |
| `start_item` | int | First item number for this sheet. |
| `end_item` | int | Last item number for this sheet. |
| `workspace` | str | Absolute path to the workspace directory. |
| `instrument_name` | str | Name of the instrument executing this sheet (e.g., `claude-code`). |
| `instrument_alias` | str | The score alias (`instruments:` key) the sheet was bound through, or `""` when bound to a profile or class directly. A seat census that joins answers against a roster of alias names joins on this; `instrument_name` is the profile the alias resolved to and changes on fallback. |

### Native Execution Context

Conductor-managed sheet templates, including raw CLI templates, can read
`native_execution.job_id`, `native_execution.schedule_id`, and
`native_execution.scheduled_due_at`. The latter is the original native child
due time in Unix seconds, not the current time. These facts are checkpointed
before sheet registration and reused on resume; retries do not mint a new child.
No clock-based reconstruction is performed for old checkpoints.

The job ID is the actual registered child ID. Schedule fields are nullable:
legacy checkpoints have neither, and an ordinary manual job has no scheduled
due time (it may still belong to a registered schedule). Check for `none` before
treating a run as a scheduled tick. Direct standalone renderers without a job
context leave this namespace absent. Existing templates that do not use it keep
their output unchanged.

While native context is supplied, `prompt.variables`, sheet variables and
runtime `--var` values cannot replace the `native_execution` namespace. This
is execution metadata, **not authorization, a signature, or an exactly-once
side-effect guarantee**. Trusted CLI scores must still quote arguments safely;
these values do not create a shell sandbox or a provider trust boundary.

### Fan-Out Variables

Available when `fan_out` is configured. When no fan-out is used, these default
to identity values (`stage` = `sheet_num`, `instance` = 1, `fan_count` = 1).

| Variable | Alias | Type | Description |
|----------|-------|------|-------------|
| `stage` | `movement` | int | Logical stage number (1-indexed). Multiple sheets can share the same stage. |
| `instance` | `voice` | int | Instance within the fan-out group (1-indexed). |
| `fan_count` | `voice_count` | int | Total instances in this stage's fan-out group. |
| `total_stages` | `total_movements` | int | Original stage count before fan-out expansion. |

The aliases `movement`, `voice`, `voice_count`, and `total_movements` are
equivalent to their originals — use whichever reads better in your score.
Marianne's mental model draws from orchestral music: a score has movements
(sequential phases) and voices (parallel instances within a movement).

**Example usage in templates:**

```yaml
prompt:
  template: |
    {% if stage == 1 %}
    ## Setup Stage
    {% elif stage == 2 %}
    ## Search Instance {{ instance }} of {{ fan_count }}
    Domain: {{ search_domains[instance] }}
    {% elif stage == 3 %}
    ## Synthesis (reading all {{ fan_count }} search outputs)
    {% endif %}
```

### Cross-Sheet Variables

Available when `cross_sheet` is configured:

| Variable | Type | Description |
|----------|------|-------------|
| `previous_outputs` | dict[int, str] | Stdout from previous sheets. Keys are sheet numbers. Skipped upstream sheets appear as `[SKIPPED]` (or their recorded stdout if skipped as unchanged) instead of being silently omitted. |
| `previous_files` | dict[str, str] | File contents captured between sheets. Keys are file paths. |
| `skipped_upstream` | list[int] | Sheet numbers of upstream sheets that were skipped via command `skip_when`. Upstream sheets skipped as unchanged provide their recorded output and do not create a gap. |

**Example usage:**

```yaml
cross_sheet:
  auto_capture_stdout: true
  max_output_chars: 3000
  lookback_sheets: 5
  capture_files:
    - "{{ workspace }}/*.md"

prompt:
  template: |
    {% if previous_outputs %}
    ## Context from Previous Sheets
    {% for sheet_key, output in previous_outputs.items() %}
    ### Sheet {{ sheet_key }}
    {{ output[:600] }}
    {% endfor %}
    {% endif %}
```

### User-Defined Variables

Defined in `prompt.variables` and available in templates by name.

> **Warning:** User variables are merged directly into the template context and can
> silently shadow core variables like `sheet_num`, `workspace`, or `stage`. Avoid
> naming your variables with the same names as core variables listed above.

**Per-invocation overrides (`--var`).** To reuse one generic score across
many inputs without editing it, pass `mzt run score.yaml --var key=value`
(repeatable). CLI values merge into `prompt.variables`, overriding YAML on
collision, and persist across resume. Values are strings — keep typed or
structured variables (lists, maps, ints) in YAML. Example:

```bash
mzt run scores/port-toolkit.yaml \
  --var target=ovrm --var source_lang=C --var dest_lang=Rust
```

```yaml
prompt:
  variables:
    project_name: "Marianne AI Compose"
    review_types:
      1: "Architecture"
      2: "Test Coverage"
      3: "Code Debt"
    skill_files:
      - /path/to/skill1.md
      - /path/to/skill2.md
  template: |
    Working on {{ project_name }}.
    Review type: {{ review_types[instance] }}
    {% for skill in skill_files %}
    - {{ skill }}
    {% endfor %}
```

### Special Prompt Fields

The `stakes` and `thinking_method` fields are available as template variables
and are also automatically appended when no template is provided:

```yaml
prompt:
  template: |
    Produce the implementation report for {{ project_name }}.
    {{ stakes }}
    {{ thinking_method }}
  stakes: |
    STAKES: This report determines whether the release can proceed.
  thinking_method: |
    Review the acceptance criteria, implementation evidence, and residual risks before writing.
```

---

## Expressive Templates

The [Template Variables Reference](#template-variables-reference) above catalogs what's
available. This section teaches you how to compose with it — how to turn flat YAML
into multi-stage, data-driven programs that generate precise instructions for minds.

Each subsection builds on the last. By the end, your templates will look less like
config and more like compositions.

### Arithmetic and Inline Expressions

Jinja2 evaluates expressions inside `{{ }}`. This is more useful than it sounds —
computed ranges, percentages, and ternary decisions all work inline.

```yaml
prompt:
  variables:
    batch_size: 10
  template: |
    Process batch {{ instance }} of {{ fan_count }}.
    Items {{ (instance - 1) * batch_size + 1 }} to {{ instance * batch_size }}.

    You are {{ ((instance / fan_count) * 100) | round }}% through the total workload.
```

**Ternary expressions** for inline decisions (no `{% if %}` blocks needed):

```yaml
prompt:
  template: |
    {{ "FINAL STAGE — be thorough and complete." if stage == total_stages else "Intermediate stage — focus on your specific task." }}

    Priority: {{ "HIGH" if instance == 1 else "NORMAL" }}
```

One line per decision. Use this when the conditional is small enough to stay readable
inline. Reach for full `{% if %}` blocks when it isn't.

### Conditionals (The Multi-Stage Backbone)

The `{% if stage == N %}` pattern is how a single template becomes a multi-stage
composition. Each stage gets its own instructions, but they share the same
variable context and macro definitions:

```yaml
prompt:
  template: |
    {% if stage == 1 %}
    RESEARCH: Find all relevant sources on {{ topic }}.
    Write findings to {{ workspace }}/01-research.md
    {% elif stage == 2 %}
    ANALYZE: Read the research from stage 1 and identify patterns.
    Write analysis to {{ workspace }}/02-analysis.md
    {% elif stage == 3 %}
    SYNTHESIZE: Combine analysis into a coherent narrative.
    Write final report to {{ workspace }}/03-synthesis.md
    {% endif %}
```

**Nested conditionals** for fan-out specialization — when each parallel instance
needs distinct instructions:

```yaml
prompt:
  variables:
    perspectives:
      1: "economic"
      2: "environmental"
      3: "social"
  template: |
    {% if stage == 2 %}
    Analyze from the {{ perspectives[instance] }} perspective.

    {% if instance == 1 %}
    Focus on costs, ROI, market dynamics.
    {% elif instance == 2 %}
    Focus on ecological impact, sustainability, externalities.
    {% elif instance == 3 %}
    Focus on equity, access, community effects.
    {% endif %}
    {% endif %}
```

This is where scores start feeling like programs. Each fan-out instance gets tailored
instructions from the same template — the outer conditional selects the stage, the
inner conditional specializes each instance.

### Custom Variables as Data Structures

The `prompt.variables` dict is your data layer. It holds anything YAML can express —
lists, nested dicts, lookup tables — and templates become views into that data:

```yaml
prompt:
  variables:
    guests:
      - name: "Alice"
        dietary: "vegetarian"
        interests: ["jazz", "architecture"]
      - name: "Bob"
        dietary: "none"
        interests: ["hiking", "wine"]
      - name: "Carol"
        dietary: "gluten-free"
        interests: ["photography", "cooking"]

    courses:
      1: "appetizer"
      2: "main"
      3: "dessert"

    wine_pairings:
      appetizer: "Sauvignon Blanc or sparkling"
      main: "Pinot Noir or Syrah"
      dessert: "Late harvest Riesling or Port"

  template: |
    Plan the {{ courses[instance] }} course.

    Dietary requirements to accommodate:
    {% for guest in guests %}
    - {{ guest.name }}: {{ guest.dietary }}{% if guest.dietary == "none" %} (no restrictions){% endif %}
    {% endfor %}

    Wine suggestion for this course: {{ wine_pairings[courses[instance]] }}
```

Change the data, the prompts change. The logic stays the same. This separation of
concerns is what makes scores maintainable — when the guest list changes or you
add a fourth course, the template doesn't need to change.

### Loops

#### Iterating over lists

```yaml
prompt:
  variables:
    checkpoints:
      - "All functions have docstrings"
      - "No unused imports"
      - "Test coverage above 80%"
      - "No hardcoded secrets"
  template: |
    Review this code against the following checklist:

    {% for check in checkpoints %}
    {{ loop.index }}. {{ check }}{% if loop.last %} (MOST CRITICAL){% endif %}
    {% endfor %}
```

The `loop` variable provides `loop.index` (1-based), `loop.index0` (0-based),
`loop.first`, `loop.last`, and `loop.length`.

#### Iterating over dicts

This is how synthesis stages consume fan-out results — the `previous_outputs` dict
is keyed by sheet number:

```yaml
prompt:
  template: |
    {% if stage == 3 %}
    Synthesize findings from all previous stages:

    {% for sheet_key, output in previous_outputs.items() %}
    --- Stage {{ sheet_key }} output ---
    {{ output | truncate(1500) }}

    {% endfor %}
    {% endif %}
```

#### Range-based loops with concatenation

```yaml
prompt:
  template: |
    Generate {{ fan_count }} test scenarios:

    {% for i in range(1, fan_count + 1) %}
    Scenario {{ i }}: {{ "happy path" if i == 1 else "edge case " ~ (i - 1) }}
    {% endfor %}
```

The `~` operator concatenates strings. `range()` works like Python's. Together
they let you build dynamic numbered lists without hardcoding the count.

### Filters

Filters transform values inline with `|`. They are Jinja2's equivalent of Unix pipes.

**Useful filters:**

| Filter | What It Does | Example |
|--------|-------------|---------|
| `upper` / `lower` / `title` | Case conversion | `{{ name \| title }}` |
| `trim` | Strip whitespace | `{{ text \| trim }}` |
| `truncate(n)` | Limit length | `{{ long_text \| truncate(500) }}` |
| `default(val)` | Fallback if undefined/empty | `{{ x \| default("N/A") }}` |
| `replace(old, new)` | String substitution | `{{ s \| replace(" ", "_") }}` |
| `join(sep)` | Join a list | `{{ items \| join(", ") }}` |
| `length` | Count items | `{{ list \| length }}` |
| `round` | Round numbers | `{{ 3.7 \| round }}` |
| `int` / `float` | Type conversion | `{{ "42" \| int }}` |
| `first` / `last` | List endpoints | `{{ items \| first }}` |
| `sort` | Sort a list | `{{ names \| sort }}` |
| `unique` | Deduplicate | `{{ tags \| unique }}` |
| `reject` / `select` | Filter items | `{{ items \| reject("none") }}` |
| `map(attribute=x)` | Extract attribute | `{{ guests \| map(attribute="name") \| join(", ") }}` |
| `batch(n)` | Group into chunks | `{% for chunk in items \| batch(5) %}` |
| `wordcount` | Count words | `{{ text \| wordcount }}` |

**Chaining** is where filters shine — compose them left to right like a pipeline:

```yaml
prompt:
  template: |
    Guest list: {{ guests | map(attribute="name") | sort | join(", ") }}

    Dietary needs: {{ guests | map(attribute="dietary") | reject("equalto", "none") | unique | join(", ") }}

    Previous output (trimmed):
    {{ previous_outputs[1] | default("No previous output") | truncate(800) }}
```

### Macros (Reusable Prompt Blocks)

Macros are the most underused Jinja2 feature in scores — and arguably the most
powerful. They let you define reusable prompt fragments with consistent formatting:

```yaml
prompt:
  template: |
    {% macro output_spec(filename, format) %}
    ## Output Specification
    - **File**: {{ workspace }}/{{ filename }}
    - **Format**: {{ format }}
    - **Encoding**: UTF-8
    - If the parent directory doesn't exist, create it.
    {% endmacro %}

    {% macro quality_bar(level) %}
    ## Quality Standard
    {% if level == "high" %}
    This is a high-stakes deliverable. Triple-check accuracy. Cite sources.
    No hedging language. Be definitive where evidence supports it.
    {% elif level == "draft" %}
    This is a working draft. Prioritize coverage over polish.
    Mark uncertainties with [?]. Flag areas needing human review with [REVIEW].
    {% endif %}
    {% endmacro %}

    {% if stage == 1 %}
    Research the topic thoroughly.
    {{ output_spec("01-research.md", "markdown with source citations") }}
    {{ quality_bar("draft") }}

    {% elif stage == 2 %}
    Write the final analysis.
    {{ output_spec("02-analysis.md", "structured markdown report") }}
    {{ quality_bar("high") }}
    {% endif %}
```

Define once, use everywhere. When you change your output spec format, you change
it in one place. When you add a new stage, you compose it from existing blocks.

**Parameterized macros with defaults** for maximum flexibility:

```yaml
prompt:
  template: |
    {% macro section(title, instructions, output_file, critical=false) %}
    # {{ title }}{{ " [CRITICAL]" if critical else "" }}

    {{ instructions }}

    Save your work to: {{ workspace }}/{{ output_file }}
    {% if critical %}

    WARNING: This section's output feeds directly into downstream stages.
    Errors here cascade. Be precise.
    {% endif %}
    {% endmacro %}

    {% if stage == 1 %}
    {{ section(
        "Data Collection",
        "Gather all primary sources. Verify each one.",
        "01-data.md"
    ) }}
    {% elif stage == 2 %}
    {{ section(
        "Analysis",
        "Identify the three strongest patterns in the data.",
        "02-analysis.md",
        critical=true
    ) }}
    {% endif %}
```

Macros are your house style encoded as code. New stages inherit your standards
automatically.

### Fan-Out + Jinja2

Fan-out gives you parallel execution. Jinja2 gives you per-instance specialization.
Together, they create parallel cognition — multiple independent minds, each with
a distinct voice, converging on one question:

```yaml
sheet:
  size: 1
  total_items: 3
  fan_out:
    2: 4    # Stage 2 runs 4 parallel instances
  dependencies:
    2: [1]
    3: [2]  # Fan-in: stage 3 waits for all 4

prompt:
  variables:
    lenses:
      1:
        name: "historian"
        voice: "You are a historian. Ground everything in precedent and trajectory."
        focus: "How did we get here? What patterns recur?"
      2:
        name: "engineer"
        voice: "You are a systems thinker. Focus on mechanisms and feedback loops."
        focus: "What are the moving parts? Where are the leverage points?"
      3:
        name: "poet"
        voice: "You are a poet. Attend to what's felt but unsaid."
        focus: "What's the emotional truth? What metaphor captures this?"
      4:
        name: "skeptic"
        voice: "You are a skeptic. Challenge every assumption, including your own."
        focus: "What are we wrong about? What evidence would change our mind?"

  template: |
    {% if stage == 1 %}
    Frame the question. What are we actually asking?
    Define scope, assumptions, and what a good answer looks like.

    Save to {{ workspace }}/00-framing.md

    {% elif stage == 2 %}
    {{ lenses[instance].voice }}

    Read the framing: {{ workspace }}/00-framing.md

    Your focus: {{ lenses[instance].focus }}

    Write your perspective. Be authentic to your role. Don't try to be
    balanced — that's the synthesis stage's job. Lean into your lens.

    Save to {{ workspace }}/02-{{ lenses[instance].name }}.md

    {% elif stage == 3 %}
    You have {{ fan_count }} perspectives to synthesize:

    {% for i in range(1, fan_count + 1) %}
    - **{{ lenses[i].name | title }}**: {{ lenses[i].focus }}
    {% endfor %}

    {% if previous_outputs %}
    {% for key, output in previous_outputs.items() %}
    --- {{ lenses[loop.index].name | title if loop.index <= fan_count else "Unknown" }} ---
    {{ output | truncate(2000) }}

    {% endfor %}
    {% endif %}

    Don't average the perspectives. Find the tensions between them.
    The interesting insight is usually where two lenses disagree.

    Save to {{ workspace }}/03-synthesis.md
    {% endif %}
```

Four parallel minds, each with a distinct voice, all examining the same question.
The synthesis stage doesn't summarize — it's told to find the *tensions*. That's
where the interesting thinking happens.

### Advanced Patterns

#### Progressive Difficulty

Use stage-indexed data structures to scale complexity across the pipeline:

```yaml
prompt:
  variables:
    difficulty:
      1: { depth: "surface", time: "5 minutes", standard: "draft" }
      2: { depth: "moderate", time: "15 minutes", standard: "review-ready" }
      3: { depth: "thorough", time: "30 minutes", standard: "publication" }
  template: |
    {% set diff = difficulty[stage] | default(difficulty[3]) %}

    Analyze at {{ diff.depth }} depth.
    Target effort: {{ diff.time }}.
    Quality standard: {{ diff.standard }}.
```

#### Conditional Validation Hints

Tell the agent what format validations expect — then your `content_contains`
and `content_regex` rules will find what they're looking for:

```yaml
prompt:
  template: |
    {% if stage <= 3 %}
    Save your output as markdown to {{ workspace }}/{{ "%02d" | format(stage) }}-output.md
    {% else %}
    Save your output as JSON to {{ workspace }}/{{ "%02d" | format(stage) }}-output.json

    The JSON must validate against this schema:
    ```json
    {"type": "object", "required": ["findings", "confidence", "sources"]}
    ```
    {% endif %}
```

#### Cross-Sheet Selective Recall

Only include substantial previous outputs. Skip empty or trivial ones to
save context window:

```yaml
prompt:
  template: |
    {% if previous_outputs %}
    ## Context from Previous Stages
    {% for key, output in previous_outputs.items() %}
    {% if output | length > 100 %}

    ### Stage {{ key }} ({{ output | wordcount }} words)
    {{ output | truncate(1000) }}
    {% else %}
    *Stage {{ key }}: minimal output, skipping.*
    {% endif %}
    {% endfor %}
    {% endif %}
```

#### Self-Documenting Stages

Encode stage metadata in variables so each prompt explains its own place
in the pipeline to the agent as it runs:

```yaml
prompt:
  variables:
    stages:
      1: { name: "Research", verb: "researching" }
      2: { name: "Draft", verb: "drafting" }
      3: { name: "Review", verb: "reviewing" }
      4: { name: "Publish", verb: "publishing" }
  template: |
    {% set current = stages[stage] %}
    {% set progress = ((stage / total_stages) * 100) | round %}

    # {{ current.name }} (Stage {{ stage }}/{{ total_stages }}, {{ progress }}% complete)

    You are {{ current.verb }} as part of a {{ total_stages }}-stage pipeline.

    {% if stage > 1 %}
    Previous stage ({{ stages[stage - 1].name }}) output:
    {{ previous_outputs[stage - 1] | default("Not available") | truncate(1500) }}
    {% endif %}

    Save to {{ workspace }}/{{ "%02d" | format(stage) }}-{{ current.name | lower }}.md
```

### Template Limitations

A few things that will not work:

1. **No `{% include %}` or `{% extends %}`** — Templates are loaded via
   `from_string()`, not from a filesystem loader. No file inclusion or
   template inheritance.

2. **No side effects** — Jinja2 is a rendering engine, not a programming
   language. You cannot make HTTP calls, read files, or execute commands
   from inside a template. That's what the agent does.

3. **Fan-out width is fixed at load time** — A `fan_out:` count may name a
   `prompt.variables` entry (`2: '{{ chapter_count }}'`) and is resolved to
   an integer when the YAML is parsed. Templates cannot compute it, and
   `--var` cannot change it: the structure is fixed per run; only the
   content is dynamic.

4. **Validation paths use different syntax** — Validation `path` fields use
   `{single_brace}` Python format strings (`{workspace}`, `{sheet_num}`),
   not Jinja2 `{{ double_brace }}` syntax. Don't mix them.

---

## Fan-Out Patterns

Fan-out is not just parallelism — it's structured pluralism. The pattern you
choose shapes what kind of thinking the fan-out produces. Six patterns have
emerged from real scores:

| Pattern | What It Does | Example Scores |
|---------|-------------|----------------|
| **Adversarial** | Independent critiques of the same position | [dialectic.yaml](https://github.com/Mzzkc/marianne-score-playspace/blob/main/scores/dialectic.yaml), [parallel-research-fanout.yaml](https://github.com/Mzzkc/marianne-ai-compose/blob/main/examples/research/parallel-research-fanout.yaml) |
| **Perspectival** | Same question, different analytical frameworks | [thinking-lab.yaml](https://github.com/Mzzkc/marianne-score-playspace/blob/main/scores/thinking-lab.yaml) |
| **Functional** | Same goal, different planning domains | [dinner-party.yaml](https://github.com/Mzzkc/marianne-score-playspace/blob/main/scores/dinner-party.yaml) |
| **Graduated** | Same content, different difficulty levels | [skill-builder.yaml](https://github.com/Mzzkc/marianne-score-playspace/blob/main/scores/skill-builder.yaml) |
| **Generative** | Same seed, different creative lenses | [worldbuilder.yaml](https://github.com/Mzzkc/marianne-score-playspace/blob/main/scores/worldbuilder.yaml) |
| **Expert** | Same codebase, different review specializations | [quality-continuous.yaml](https://github.com/Mzzkc/marianne-ai-compose/blob/main/examples/engineering/quality-continuous.yaml) |

The synthesis stage that follows fan-out is where emergence happens. Independent
outputs produce tensions, convergences, and combinations that no single perspective
would generate alone. The pattern you choose determines the *kind* of emergence:
adversarial finds hidden agreements, perspectival finds blind spots, generative
finds unexpected coherence.

> For creative examples with real output, see the
> [Marianne Score Playspace](https://github.com/Mzzkc/marianne-score-playspace).

---

## Movements and Multi-Instrument Scores

Marianne scores can use multiple instruments in a single score. Different movements or
individual sheets can each use the instrument best suited to their task — a planning
phase on a deep-reasoning model, parallel implementation on a fast code model, review
on a different provider entirely.

### Declaring Movements

The `movements:` key lets you name and configure each sequential phase of your score.
Movement numbers correspond to stage numbers (the logical phases before fan-out
expansion).

```yaml
name: multi-instrument-pipeline
workspace: ../workspaces/multi-instrument

instrument: claude-code    # default instrument

movements:
  1:
    name: Architecture
    instrument: claude-code
    instrument_config:
      timeout_seconds: 600
  2:
    name: Implementation
    voices: 3                          # equivalent to fan_out: {2: 3}
    instrument: gemini-cli
    instrument_config:
      model: gemini-2.5-flash
  3:
    name: Review

sheet:
  size: 1
  total_items: 3
  dependencies:
    2: [1]
    3: [2]
```

Movement names appear in `mzt status` output, making large scores readable:

```
multi-instrument-pipeline: RUNNING (2/3 movements)

  ✓ Movement 1: Architecture        [completed, 2m 10s]   claude-code
  ► Movement 2: Implementation      [1/3 complete]         gemini-cli
      ✓ Voice 1                     [completed, 4m 22s]
      ► Voice 2                     [running, 3m 15s]
      · Voice 3                     [waiting]
  · Movement 3: Review              [waiting]              claude-code
```

The `voices:` field is shorthand for `fan_out: {N: voices}` — they produce the same
result.

### Declaring Movement Outputs

A movement can declare the files it writes with `produces:` (GH #384):

```yaml
movements:
  2:
    name: Implementation
    voices: 3
    produces:
      - "{workspace}/implementation-{sheet_num}.md"
```

Paths are workspace-relative or `{workspace}`-prefixed; `{sheet_num}` expands to
each concrete sheet number, so every fan-out voice declares its own output. This
is an ownership declaration, not a guarantee: it neither creates files nor
verifies success — keep output validations (`file_exists`, `content_regex`, …)
to check the result. The declaration feeds cadenza ordering and the
foreign-artifact guard: for the same path, explicit `produces:` takes
precedence over `sheet.stdout_to`, which takes precedence over a sheet-gated
`file_exists` proxy; a shared path belongs to every voice that declares it.
See the [configuration reference](configuration-reference.md#movements) for
the full field semantics.

### Declaring Movement Cadenzas

A movement can also declare `cadenzas:` — context injected into every voice of
that movement. Under fan-out this replaces listing each expanded sheet number
under `sheet.cadenzas`; an optional `voice:` narrows one item to one voice, and
a path may template on `{{ voice }}`. See
[Stage-Level Cadenzas](#stage-level-cadenzas-movementsncadenzas).

### Named Instrument Definitions

For scores that reference the same instrument configuration in multiple places, declare
reusable aliases with `instruments:`:

```yaml
instruments:
  fast-writer:
    profile: gemini-cli
    config:
      model: gemini-2.5-flash
      timeout_seconds: 300
  deep-thinker:
    profile: claude-code
    config:
      timeout_seconds: 3600

movements:
  1:
    name: Planning
    instrument: deep-thinker       # references the alias above
  2:
    name: Drafting
    voices: 4
    instrument: fast-writer        # references the alias above
  3:
    name: Synthesis
    instrument: deep-thinker
```

Each alias has a `profile:` (the registered instrument name from `mzt instruments list`)
and an optional `config:` (overrides merged with the profile's defaults).

An alias may instead carry a `chain` of entries with `select` modifiers (GH #473):
`spread` casts a fan-out's voices on distinct entries (a starting cast, not a guarantee: declare `sheet.distinct_models` to require it), `cycle` rotates
across sheets, `cheapest`/`widest` order by the profile's model table, and
`balance` starts each sheet on the least-loaded entry at dispatch. The chain's
other entries are that sheet's fallbacks, so one alias states the route and its
recovery together. See the
[configuration reference](configuration-reference.md#instruments) for the
exact semantics and composition order.

```yaml
instruments:
  reviewer:
    chain: [codex-cli, antigravity, claude-code]
    select: [spread, balance]

movements:
  2:
    name: Reviews
    voices: 3
    instrument: reviewer           # three voices, three different models
```

`spread` separates voices *within* one alias, and only in the authored cast.
A maker/judge pair (one analyst and one reviewer, one builder and one verdict)
spans two aliases, so `spread` cannot keep them apart at all, and a capability
class on either seat resolves per venue and can land both on one model. Two
chains in opposite orders are NOT a guarantee either: they start on different
models while every head is free, and capacity fallback seats both on the same
model as soon as one head is full. Independence is declared, never inferred:

```yaml
instruments:
  analyst:
    chain: [claude-code, codex-cli, antigravity, opencode]
  reviewer:
    chain: [antigravity, opencode, codex-cli, claude-code]

sheet:
  distinct_models: [[2, 3]]   # the analyst and its reviewer never share a model
```

Dispatch then refuses to seat the two on one model: the second moves to a free
entry of its own chain or waits until the first releases its model. The same
key declares a fan-out's independence (`distinct_models: [[5]]` for every voice
of stage 5). Without the declaration, capacity fallback applies.

A release sheet that reads both seats' context receipts
(`.marianne/context-receipts/<job>/sheet-00NN-attempt-00M.yaml`, field
`instrument`) can still refuse a same-instrument review as a last line.
`examples/engineering/artifact-analysis.yaml` is the shipped shape: the
declaration up front, the receipt check behind it.

### Per-Sheet Instrument Assignment

For fine-grained control, assign instruments to individual sheets:

```yaml
sheet:
  size: 1
  total_items: 6
  # Batch assignment: multiple sheets to one instrument
  instrument_map:
    gemini-cli: [1, 2, 3]
    claude-code: [4, 5, 6]
  # Per-sheet override (highest precedence)
  per_sheet_instruments:
    5: codex-cli
  per_sheet_instrument_config:
    5:
      timeout_seconds: 1800
```

**Resolution precedence** (highest wins):
1. `per_sheet_instruments` — explicit per-sheet override
2. `instrument_map` — batch assignment
3. `movements.N.instrument` — per-movement default
4. Top-level `instrument:` — score default
5. `claude-code` — built-in default

### When to Use Multi-Instrument

Use different instruments when the task demands different capabilities:

- **Planning + coding**: Deep reasoning (Opus/Pro) for architecture, fast coding (Sonnet/Flash) for implementation
- **Cross-provider verification**: Write code with one provider, review with another for independent perspective
- **Cost optimization**: Expensive models for critical sheets, cheaper models for routine work
- **Capability matching**: Tools that support MCP for integration sheets, simple models for text generation

Bind per role, not one alias for the whole score: `instrument: strong` on every
sheet is the wrong pattern. Recon, build, review and synthesis want different
models, and the score is where that is said — give each role its own alias or
class and bind it on the movements that play that role. A single-role score can
stay single-instrument.

### Instrument Fallbacks

When an instrument hits rate limits or becomes unavailable, Marianne can automatically
try fallback instruments in order. Specify fallback chains at the score, movement,
or per-sheet level:

```yaml
instrument: claude-code
instrument_fallbacks: [gemini-cli, codex-cli]

movements:
  2:
    name: Implementation
    voices: 3
    instrument: gemini-cli
    # Movement-level fallbacks override score-level
    instrument_fallbacks: [claude-code]

sheet:
  size: 1
  total_items: 5
  # Per-sheet fallback override (replaces, does not merge)
  per_sheet_fallbacks:
    4: [aider]
```

When a ready sheet's primary model is at its concurrency limit, a sheet that
has not attempted in its current dispatch epoch and is still on its primary
starts on the first authored fallback that is eligible: loaded, neither
rate-limited nor circuit-open, under its own limit, and not another ready
sheet's own primary. The fallback history records `capacity`, and the chosen
entry keeps its complete config, including model, effort and tools. Every
rewind (a flow reopen, a retry reset) restores the chain exactly as authored,
so a reopened loop member runs the primary with the primary's own effort and
tools. An explicit empty fallback list (`per_sheet_fallbacks: {2: []}`) pins the
sheet: nothing moves it and it waits for its primary. If no eligible fallback
has capacity, the sheet waits, and `mzt status` shows the blocked model.

Fallback chains resolve from most specific to least specific:
1. `per_sheet_fallbacks[N]` — per-sheet override
2. `movements.N.instrument_fallbacks` — per-movement
3. `instrument_fallbacks` — score-level default

Per-sheet fallbacks **replace** inherited chains rather than merging with them.
If sheet 4 specifies `[aider]`, it will only fall back to aider — not to the
movement-level or score-level chain.

`mzt validate` reports V211 ERROR when a fallback name doesn't match a known instrument
profile or score alias.

---

## Philosophy of Score Design

Five principles for score authors.

### 1. Scores Are Programs for Minds, Not Machines

A shell script tells bash exactly what to do. A score tells a mind what to
*accomplish*. The template is the specification; the agent is the implementation.
Design accordingly — be clear about outcomes, flexible about methods.

### 2. Fan-Out Is Parallel Cognition

When you fan out a stage, you're not running the same thing faster. You're creating
multiple independent perspectives. The synthesis stage is where the magic happens —
where those perspectives collide, contradict, and combine into something none of
them could reach alone.

### 3. Macros Are Your House Style

Every team has implicit standards — how to format output, what quality level to
expect, how to cite sources. Encode these as macros. New scores inherit your
standards automatically. Update them in one place.

### 4. Data in Variables, Logic in Templates

Keep your `prompt.variables` as the source of truth for domain-specific data
(guest lists, review criteria, stage definitions). Keep your template as the logic
that processes that data. When the data changes, the template doesn't need to.

### 5. The Workspace Is Shared Memory

Files in `{{ workspace }}` are how stages communicate beyond `previous_outputs`.
Write structured output — JSON, markdown with consistent headers — so downstream
stages can parse it reliably. The workspace is the score's memory; treat it with
the same care you'd give a database schema.

---

## Validation Types

Validations run after each sheet execution. If any validation fails, the sheet
is retried (up to `retry.max_retries`). When more than
`completion_threshold_percent` of validations pass, Marianne enters **completion
mode** — sending a focused prompt that tells Claude what passed and what
still needs to be done.

All validation types share these common fields:

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `description` | str | `null` | Human-readable description (shown in completion prompts). |
| `stage` | int | `1` | Validation stage (1-10). Lower stages run first. If a stage fails, higher stages are skipped. |
| `condition` | str | `null` | When this validation applies. Supports: `"sheet_num >= N"`, `"sheet_num == N"`, `"stage == N"`, `"stage == N and instance == M"`. If `null`, always applies. |
| `retry_count` | int | `3` | Retry attempts for file-based validations (handles filesystem race conditions). |
| `retry_delay_ms` | int | `200` | Delay between validation retries in milliseconds. |

### `file_exists`

Checks that a file exists at the specified path.

```yaml
validations:
  - type: file_exists
    path: "{workspace}/sheet{sheet_num}.md"
    description: "Sheet output file must exist"
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `path` | str | yes | File path. Supports `{workspace}`, `{sheet_num}`, `{instance}` placeholders. |

Marianne knows which sheet produces a file from three signals, in descending
ownership priority for the same path: movement `produces:` declarations
(`movements: {2: {produces: ['{workspace}/report-{sheet_num}.md']}}` — see
[Movements](#movements-and-multi-instrument-scores)), `sheet.stdout_to`
capture targets, and — as the legacy proxy — a `file_exists` validation gated
to one sheet (`condition: "sheet_num == N"`). Independent paths from all
three are combined into one producer map. Two things read that map:
`mzt validate` (V108 stops warning that a declared cadenza output is missing
before the run — prelude inputs must already exist; V109 warns when a cadenza
reads a file before its producer is guaranteed to have run) and the conductor
at run time — a
sheet that writes a file some later, non-ancestor sheet is declared to
produce gets an `artifact:` warning in `mzt status` / `mzt diagnose`
(GH #386). A musician that "helpfully" writes the whole downstream pipeline
is planting content later sheets will read as upstream input; the warning
names the file so the composer can quarantine it before those sheets run —
or set `workspace_lifecycle.foreign_artifacts: quarantine` and the conductor
moves it to `$MARIANNE_SCRATCH/quarantine/sheet-<N>/` the moment the attempt
ends, before any downstream sheet is dispatched (the warning then says where
it went; the owner sheet still writes its own file).
Gate each stage's own output with a sheet-scoped `file_exists` and that
guard works for free.

### `file_modified`

Checks that a file was modified during sheet execution (mtime comparison).

```yaml
validations:
  - type: file_modified
    path: "{workspace}/TRACKING.md"
    description: "Tracking document must be updated"
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `path` | str | yes | File path to check for modification. |

### `content_contains`

Checks that a file contains a specific string or pattern.

```yaml
validations:
  - type: content_contains
    path: "{workspace}/01-setup.md"
    pattern: "SETUP_COMPLETE"
    description: "Setup must be marked complete"
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `path` | str | yes | File path to search. |
| `pattern` | str | yes | Text that must appear in the file. |

### `content_regex`

Checks that a file contains content matching a regular expression.

```yaml
validations:
  - type: content_regex
    path: "{workspace}/02-search-{instance}.md"
    pattern: "SEARCH_\\d+_COMPLETE"
    description: "Search marked complete"
    condition: "stage == 2"
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `path` | str | yes | File path to search. |
| `pattern` | str | yes | Regex pattern that must match. |

### `command_succeeds`

Runs a shell command and checks that it exits with code 0.

```yaml
validations:
  - type: command_succeeds
    command: "pytest -x -q --tb=no 2>&1 | tail -1 | grep -E 'passed'"
    description: "Tests must pass"
    condition: "sheet_num >= 11"
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `command` | str | yes | Shell command to execute. |
| `working_directory` | str | no | Working directory for the command (defaults to workspace). |

Every `{placeholder}` is substituted shell-quoted as **one word** (`{workspace}`
with a space in it stays one argument). A space-separated `prompt.variables`
value therefore cannot be written as a bash array literal — `cats=({categories})`
is one element; split it inside the shell instead:
`read -r -a cats <<< {categories}` (GH #477).

### `path_in_scope`

Checks that a path resolves inside an allowed root after canonical path
resolution. This catches traversal and symlink escapes before a score treats a
path as safe.

```yaml
validations:
  - type: path_in_scope
    path: "{workspace}/reports/summary.md"
    path_scope: "{workspace}"
    description: "Report path must stay inside the workspace"
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `path` | str | yes | Path to canonicalize and check. |
| `path_scope` | str | no | Allowed root; defaults to `{workspace}`. |

### `field_match`

Compares a JSON/YAML field against a literal value or the same field in another
JSON/YAML file.

```yaml
validations:
  - type: field_match
    path: "{workspace}/summary.json"
    field_path: "decision.approved"
    expected_value: true
```

### `file_sha256`

Pins an input or handoff file to a known SHA-256 digest.

```yaml
validations:
  - type: file_sha256
    path: "{workspace}/inputs/manifest.json"
    sha256: "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
```

### `csv_unique_key`

Checks that a CSV column has no duplicate values.

```yaml
validations:
  - type: csv_unique_key
    path: "{workspace}/trades.csv"
    key_field: "client_order_id"
```

**Advanced example** — checking completion percentage from a file:

```yaml
validations:
  - type: command_succeeds
    command: |
      FILE="{workspace}/06-batch1-fixes.md"
      if [ ! -f "$FILE" ]; then echo "file missing"; exit 1; fi
      COMPLETION=$(grep -oE 'Completion.*[0-9]+%' "$FILE" | grep -oE '[0-9]+' | head -1)
      if [ -n "$COMPLETION" ] && [ "$COMPLETION" -ge 70 ]; then
        echo "Batch 1 completion: ${COMPLETION}% - PASSED"
      else
        echo "Batch 1 completion: ${COMPLETION:-unknown}% - FAILED"
        exit 1
      fi
    description: "Batch 1 must have >=70% completion rate"
    condition: "stage >= 5"
```

### Staged Validations

Use the `stage` field to run validations in order. If any validation in
stage 1 fails, stage 2+ validations are skipped (fail-fast):

```yaml
validations:
  # Stage 1: Syntax checks (run first)
  - type: command_succeeds
    command: "ruff check src/"
    description: "Lint must pass"
    stage: 1

  # Stage 2: Tests (run only if lint passes)
  - type: command_succeeds
    command: "pytest -x -q --tb=no"
    description: "Tests must pass"
    stage: 2

  # Stage 3: Security (run only if tests pass)
  - type: command_succeeds
    command: "pip-audit"
    description: "No known vulnerabilities"
    stage: 3
```

---

## Fan-Out and Dependencies

Fan-out lets a single logical stage expand into multiple parallel instances.
Combined with the dependency DAG and parallel execution, this enables
complex workflows like parallel expert reviews with synthesis.

### How Fan-Out Works

Fan-out is a **compile-time expansion** — stages expand to concrete sheets
when the YAML is parsed, not at runtime. After expansion, the `fan_out` field
is cleared to prevent re-expansion on resume.

**Constraints:**
- `sheet.size` must be `1` (each stage maps to one logical sheet)
- `sheet.start_item` must be `1`
- `sheet.total_items` equals the number of logical stages

**Example:** 3 stages, stage 2 fans out to 3 instances:

```yaml
sheet:
  size: 1
  total_items: 3        # 3 logical stages
  fan_out:
    2: 3                # Stage 2 → 3 parallel instances
  dependencies:
    2: [1]              # Stage 2 depends on stage 1
    3: [2]              # Stage 3 depends on stage 2
```

**Expansion result** (5 concrete sheets):

| Sheet | Stage | Instance | Fan Count |
|-------|-------|----------|-----------|
| 1 | 1 | 1 | 1 |
| 2 | 2 | 1 | 3 |
| 3 | 2 | 2 | 3 |
| 4 | 2 | 3 | 3 |
| 5 | 3 | 1 | 1 |

#### Width from a variable

A count may be a reference to one `prompt.variables` entry instead of a
literal. It resolves when the score loads, so the width is fixed per run:

```yaml
prompt:
  variables:
    chapter_count: "10"     # an integer, or a string of digits
sheet:
  size: 1
  total_items: 3
  fan_out:
    2: '{{ chapter_count }}'   # stage 2 runs 10 voices
```

- The reference is a bare `{{ name }}` or a dotted `{{ book.count }}` — no
  filters, arithmetic or comparisons (`{{ n + 1 }}` is V338).
- Quote the reference and put it on the count; the key stays a numeric stage
  (`2: '{{ chapter_count }}'`). An unquoted reference is a YAML error, and a
  named stage key such as `draft` is a schema error; both exit 2 without V338.
- The variable must be an integer or a string of ASCII digits, `1` to `1000`.
  Surrounding whitespace and leading zeroes in the string are ignored
  (`" 004 "` is `4`); signs are refused. A float, a boolean, `null`, other text,
  or an undeclared name is `V338`.
- It reads only the YAML's own `prompt.variables`. `mzt run --var` merges
  after the width is resolved and cannot change it.
- Literal counts are not capped and behave as before.

**Address later keys by stage.** Every concrete sheet number *after* a
variable-width stage shifts with the width. A score that hard-codes sheet
numbers in `cadenzas`, `per_sheet_fallbacks`, `prompt_extensions`,
`per_sheet_instruments` or `per_sheet_instrument_config` after such a stage
re-points them when the variable changes (`loops` is not one of them — its
spans are already stage keys under fan-out). Keep the width constant for
those scores, or keep those maps on stages before it. Cadenzas have the
stage-keyed form: declare shared context on the movement,
`movements.<N>.cadenzas`, and every voice of the stage reads it however wide
the stage becomes (GH #571).

### Dependency Expansion Patterns

Dependencies declared at the stage level are automatically expanded to
sheet-level dependencies. The expansion follows these patterns:

| Pattern | Source → Target | Behavior |
|---------|-----------------|----------|
| **1→N (fan-out)** | 1 sheet → N sheets | Each target instance depends on the single source |
| **N→1 (fan-in)** | N sheets → 1 sheet | Single target depends on ALL source instances |
| **N→N (instance-match)** | N sheets → N sheets | Target[i] depends on source[i] |
| **N→M (cross-fan)** | N sheets → M sheets (N≠M) | All-to-all (conservative) |

**Expanded dependencies for the example above:**

```
Sheet 2 depends on [1]    # fan-out: each instance depends on single source
Sheet 3 depends on [1]
Sheet 4 depends on [1]
Sheet 5 depends on [2, 3, 4]  # fan-in: synthesis depends on ALL instances
```

### Dependency Syntax

Dependencies are declared as `{sheet_or_stage: [prerequisite_list]}`:

```yaml
sheet:
  dependencies:
    2: [1]              # Sheet/stage 2 requires sheet/stage 1
    3: [1]              # Sheet/stage 3 also requires 1
    4: [2, 3]           # Sheet/stage 4 requires both 2 and 3
```

Sheets without dependency entries are independent and can run immediately
(or after the default sequential order if parallel execution is disabled).

### Parallel Execution

To actually run independent sheets concurrently, enable parallel execution:

```yaml
parallel:
  enabled: true
  max_concurrent: 3     # Up to 3 sheets at once
  fail_fast: true       # Stop on first failure
  stagger_delay_ms: 150 # 150ms between launches to reduce rate limit surge
```

Without `parallel.enabled: true`, sheets run sequentially even if the
dependency DAG would allow parallelism.

The `stagger_delay_ms` option adds a small delay between launching parallel sheets. This prevents all sheets from hitting the same API simultaneously, which can trigger rate limits on providers with per-minute quotas. Values between 100-500ms are typical.

### Conditional Sheet Skipping

`skip_when` conditionally skips sheets based on either shell command exit codes or whether inputs are unchanged since the last pass (#119, GH #570).

A rule takes **exactly one** predicate:
- `command`: shell command to evaluate. Exit 0 = skip the sheet, non-zero = run the sheet. Supports `{workspace}` template expansion and configurable `timeout_seconds`.
- `unchanged: true`: skip the sheet when it is unchanged since it last passed. Evaluated on fresh runs only; any doubt runs the sheet.

```yaml
sheet:
  skip_when:
    5:
      unchanged: true
      description: "Skip drafting if inputs and products are unchanged"
    6:
      command: 'grep -q "TOTAL_PHASES: 1$" "{workspace}/03-plan.md"'
      description: "Skip phase 2 — plan has only 1 phase"
      timeout_seconds: 10  # default, max 60
    8:
      command: 'grep -q "TOTAL_PHASES: [12]$" "{workspace}/03-plan.md"'
      description: "Skip phase 3 — plan has fewer than 3 phases"
```

#### Skip When Unchanged Since It Last Passed

When a rule specifies `unchanged: true` (GH #570), Marianne checks whether the sheet's prompt, configuration, and declared products match the record of its last successful first attempt.

- **Declared-input contract**: Seen inputs include the prompt and preamble Marianne assembles, the sheet's declared products, and the upstream dependency gate. Unseen inputs (files read by an agent's tools that no cadenza, dependency, or product declares) cannot be detected; sheets reading undeclared files should not carry the rule.
- **Transitive dependency check**: If any upstream dependency of the sheet executed during this run, the sheet runs.
- **Forced re-runs**: To force execution, run `mzt resume --force --from-sheet 1`, remove the rule, or delete `<workspace>/.marianne/pass-ledger/`.
- Records live in `<workspace>/.marianne/pass-ledger/<scope>/` keyed by score file so self-chaining runs and schedule ticks share the ledger.
- A sheet skipped as unchanged provides its recorded `stdout_tail` to downstream `previous_outputs` rather than `[SKIPPED]`.

`SkipWhenCommand` fields:

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `command` | str \| null | `null` | Shell command (one of `command` / `unchanged`). `{workspace}` is expanded. Exit 0 = skip. |
| `unchanged` | bool | `false` | Skip if inputs and declared products are unchanged since last pass (one of `command` / `unchanged`). |
| `description` | str \| null | `null` | Human-readable skip reason (shown in logs). |
| `timeout_seconds` | float | `10.0` | Max seconds to wait for command (0-60). Command rules only; fail-open on timeout. |

**Tip:** to skip based on previous sheet results, have the earlier sheet
write a marker/summary file and grep it — workspace files are the
contract between sheets.

---

## Cross-Sheet Context

Cross-sheet context allows later sheets to access outputs from earlier sheets
without manually reading files. This is essential for multi-phase workflows.

### Configuration

```yaml
cross_sheet:
  auto_capture_stdout: true     # Capture stdout from previous sheets
  max_output_chars: 3000        # Truncate per sheet (prevents prompt bloat)
  lookback_sheets: 5            # Include last 5 sheets (0 = all)
  capture_files:                # Also read file contents between sheets
    - "{{ workspace }}/*.md"
    - "{{ workspace }}/*.yaml"
```

### Accessing Context in Templates

**Previous stdout:**

```jinja2
{% if previous_outputs %}
## Expert Reviews Summary
{% for sheet_key, output in previous_outputs.items() %}
### Sheet {{ sheet_key }}
{{ output[:600] }}
{% endfor %}
{% endif %}
```

**Captured files:**

```jinja2
{% if previous_files %}
{% for path, content in previous_files.items() %}
## {{ path }}
{{ content }}
{% endfor %}
{% endif %}
```

**Handling skipped upstream sheets:**

When upstream sheets are skipped (via `skip_when`),
their entry in `previous_outputs` contains `[SKIPPED]` instead of being
silently omitted. The `skipped_upstream` variable lists which sheet numbers
were skipped, so your template can handle incomplete fan-in data:

```jinja2
{% if skipped_upstream %}
Note: Sheets {{ skipped_upstream | join(', ') }} were skipped.
Synthesize from the {{ previous_outputs | length - skipped_upstream | length }} available outputs.
{% endif %}
```

### Design Considerations

- Set `lookback_sheets` appropriately — for a 14-stage score with fan-out,
  the synthesis stage may need to look back 5+ sheets to see all expert
  review outputs.
- `max_output_chars` prevents prompt bloat. Claude has context limits;
  2000-3000 chars per previous sheet is usually sufficient.
- `capture_files` supports Jinja2 patterns. Use `{{ workspace }}/*.md`
  to capture all markdown files from the workspace.

---

## Prelude and Cadenza (Context Injection)

The prelude/cadenza system provides first-class file injection into sheet
prompts. Instead of manually reading files in your template or relying on
`cross_sheet`, you declare what files to inject and Marianne handles the rest —
reading files at execution time and placing content at the right position
in the prompt.

- **Prelude** — shared context/skills/tools injected into ALL sheets
  (like a musical prelude that sets the tone)
- **Cadenza** — per-sheet specific injections, or per-movement ones that reach
  every voice of the stage (like a soloist's moment in the composition)

### Injection Categories

Each injected file is tagged with a category that controls WHERE it appears
in the final prompt:

| Category | Prompt Position | Use For |
|----------|----------------|---------|
| `context` | After template body | Background knowledge, reference docs, previous outputs |
| `skill` | Before template body (after preamble) | Methodologies, instructions, coding standards |
| `tool` | Before template body (after preamble) | Available actions, tool descriptions |

### Configuration

```yaml
sheet:
  size: 1
  total_items: 5

  # Prelude: injected into every sheet
  prelude:
    - file: docs/architecture.md
      as: context
    - file: .claude/skills/debugging.md
      as: skill
    - file: tools/lint.sh
      as: tool

  # Cadenzas: injected into specific sheets only
  cadenzas:
    3:
      - file: "{{ workspace }}/02-output.md"
        as: context
    5:
      - file: tests/results.json
        as: context
```

### Dynamic Paths with Jinja

File paths support Jinja2 templating, so earlier sheets' outputs can be
injected into later sheets:

```yaml
sheet:
  cadenzas:
    3:
      - file: "{{ workspace }}/phase1-results.md"
        as: context    # Sheet 3 gets phase 1's output
```

Files are read at **sheet execution time**, not when the YAML is parsed.
This means dynamic outputs from earlier sheets are available.

### Stage-Level Cadenzas (movements.N.cadenzas)

Under `fan_out`, `sheet.cadenzas` keys are **concrete** sheet numbers — a
cadenza that should reach every voice of a fanned-out stage would have to
list every expanded sheet number by hand (V225 points this out). Declare it
on the movement instead: `movements.<stage>.cadenzas` reaches **every voice**
of that stage, however wide it is (GH #571):

```yaml
movements:
  7:
    name: Draft
    cadenzas:
      - file: "{{ workspace }}/frozen/outline.json"
        as: context
        required: true
```

Every voice of stage 7 now injects the frozen outline. A voice-specific item
uses the `voice` item field (the fan-out instance number, 1-based), and a
per-voice path templates on `{{ voice }}` — the same positional variable the
template itself exposes:

```yaml
movements:
  11:
    name: Claim check
    cadenzas:
      - file: "{{ workspace }}/units/unit-{{ voice }}.md"
        as: context
        required: true
      - voice: 15
        file: "{{ workspace }}/frozen/outline.json"
        as: context
        required: true
```

Here stage 11 has at least 15 voices; a `voice:` above the movement's voice
count is the V216 error described below.

Two things to know:

- `{{ voice }}` is a **template variable** that renders per voice inside a
  path; `voice:` is an **item field** that selects which voices get the item.
  They compose but are not the same thing.
- A movement with a single voice has voice `1`: there `{{ voice }}` resolves
  to `1` (`unit-{{ voice }}.md` reads `unit-1.md`), and `voice: 1` is
  delivered.

A movement cadenza item may not name a stage the score does not have, or a
voice above the movement's voice count — both are V216 errors, and so is a
concrete `sheet.cadenzas` key outside the expanded range. A sheet reads its
prelude, then its movement's cadenza items, then its own `sheet.cadenzas`
items, in that order. `voice:` spelled on a prelude or `sheet.cadenzas` item
is an unknown field there: it is stripped and reported as a V010 warning that
names `movements.cadenzas.voice` as its home.

### Prelude vs. cross_sheet vs. prompt_extensions

These three features serve different purposes:

| Feature | Scope | Content Source | Prompt Position |
|---------|-------|---------------|-----------------|
| `prelude` / `cadenzas` | All sheets / per-sheet or per-movement | File contents (read at execution time) | Category-dependent (context/skill/tool) |
| `cross_sheet` | Automatic from previous sheets | stdout + captured files | Template variables (`previous_outputs`, `previous_files`) |
| `prompt_extensions` | Score-level or per-sheet | Literal inline strings | Appended by the executor through request-local sheet state; omitted in raw prompt mode |

Use **prelude/cadenzas** when you have specific files to inject with
category-aware placement. Use **cross_sheet** when you want automatic
capture of previous sheet outputs. Use **prompt_extensions** for inline
directives that apply across the score.

Extension strings are not Jinja-rendered or interpreted as file paths. Attach
a file through `prelude` or `cadenzas` when its contents should be injected.

### Validation

`mzt validate` checks static prelude/cadenza file paths (V108 ERROR)
but skips Jinja-templated paths that can't be resolved before execution.
Movement cadenza items are checked the same way, once per stage and item, and
reported as `cadenza (stage N)`.

V109 compares file names as written: the file name of a cadenza path against
each producer declaration's. A per-voice path such as `unit-{{ voice }}.md`
therefore matches only a producer declared under that same name — one spelled
`unit-{instance}.md` gives no signal and no warning.

---

## Specification Corpus

The specification corpus lets you inject project-level context — goals, conventions,
constraints, quality standards — into every agent prompt automatically. Instead of
copying the same context into every score's prelude, you maintain it once in a
directory and Marianne injects relevant fragments per sheet.

### Setting Up a Spec Corpus

Create a directory with YAML or Markdown spec files:

```
.marianne/spec/
├── intent.yaml        # Goals, trade-offs, decision authority
├── conventions.yaml   # Code patterns, naming, testing rules
├── constraints.yaml   # Must-do and must-not rules
├── quality.yaml       # Test requirements, review checklists
└── architecture.yaml  # System layers, invariants
```

Each YAML spec file follows this structure:

```yaml
name: conventions
tags: [code, style, patterns]
kind: structured
content: |
  ## Code Patterns
  - Async throughout. All I/O uses asyncio.
  - Pydantic v2 for all config models.
  - Every field has Field(description=...).
data:
  language: python
  test_framework: pytest
```

Markdown files are loaded as text fragments with tags derived from their filename.

### Enabling Spec Injection

Add the `spec:` section to your score:

```yaml
spec:
  spec_dir: ".marianne/spec"        # Path to spec directory (relative to project root)
  include_claude_md: false        # Also inject CLAUDE.md as a fragment
```

When `spec_dir` is set, Marianne loads all YAML and Markdown files from that
directory at score start and injects their content into agent prompts as an
"Injected Context" section.

### Per-Sheet Tag Filtering

Not every sheet needs every spec fragment. Use `spec_tags` on `sheet:` to
filter which fragments each sheet receives:

```yaml
sheet:
  size: 1
  total_items: 4
  spec_tags:
    1: [goals, architecture]     # Planning sheet gets goals + architecture
    2: [code, style, patterns]   # Coding sheet gets conventions
    3: [testing, quality]        # Testing sheet gets quality standards
    4: [code, testing]           # Review sheet gets both

spec:
  spec_dir: ".marianne/spec"
```

Fragments match if they have **at least one tag** in common with the filter
list. Sheets without a `spec_tags` entry receive **all** fragments. An empty
tag list `[]` also returns all fragments.

### When to Use Spec Corpus vs. Prelude

| Use case | Mechanism |
|----------|-----------|
| Project-wide conventions all agents should follow | Spec corpus |
| Task-specific context for one score | Prelude |
| Per-sheet focused context | Spec corpus with `spec_tags` |
| Files that change between runs | Prelude with Jinja paths |

The spec corpus is for **stable project knowledge** that applies across many
scores. Preludes are for **score-specific context** that varies per score.

---

## Grounding Hooks

Grounding hooks validate sheet outputs against external sources — APIs,
databases, file checksums — to prevent model drift and ensure output quality.
They run **after** standard validations pass, as an additional quality gate.

### Enabling Grounding

> **Reserved.** No runtime code reads `grounding:` today; `mzt validate` warns
> V327 when a score sets it. The retained syntax:

```yaml
grounding:
  enabled: true
  fail_on_grounding_failure: true    # Fail the sheet if grounding fails
  escalate_on_failure: true          # Escalate to composer on failure
  timeout_seconds: 30                # Max wait per hook
  hooks:
    - type: file_checksum
      expected_checksums:
        "critical_file.py": "sha256:abc123..."
```

### How Grounding Works

1. A sheet executes and standard validations pass.
2. Marianne runs each grounding hook against the sheet's output.
3. If a hook fails:
   - `fail_on_grounding_failure: true` → sheet fails (retries apply).
   - `escalate_on_failure: true` → escalates to composer (fermata).
4. If all hooks pass → sheet is marked complete.

### When to Use Grounding

- **Deterministic outputs**: Verify specific files weren't corrupted.
- **Schema compliance**: Check that generated config matches a schema.
- **External validation**: Call an API to verify generated content.
- **Regression prevention**: Ensure key files maintain expected checksums.

Grounding hooks are complementary to validations. Validations check "did the
agent produce output?" Grounding checks "is the output trustworthy?"

See the [Configuration Reference](configuration-reference.md#grounding) for
all grounding hook types and options.

---

## Concert Chaining and Hooks

Concerts enable scores to chain together — each score spawning the next
on success, creating multi-score workflows.

### Post-Success Hooks

The `on_success` field defines hooks that run after all sheets pass validation:

```yaml
on_success:
  # Chain to another score
  - type: run_job
    job_path: "examples/engineering/quality-continuous.yaml"
    description: "Chain to next quality iteration"
    fresh: true             # Clear previous state

  # Run a shell command
  - type: run_command
    command: "curl -X POST https://api.example.com/notify"
    description: "Notify deployment system"

  # Run a script
  - type: run_script
    command: "./deploy.sh"
    description: "Deploy changes"
```

**Hook types:**

| Type | Description | Required Fields |
|------|-------------|-----------------|
| `run_job` | Chain to another Marianne score | `job_path` |
| `run_command` | Execute a shell command | `command` |
| `run_script` | Execute a script file | `command` |

**Hook options:**

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `detached` | bool | `false` | For `run_job`: spawn and don't wait. Routes through daemon IPC when available, falls back to subprocess. |
| `fresh` | bool | `false` | For `run_job`: pass `--fresh` to clear previous state. Required for self-chaining. |
| `inherit_learning` | bool | `true` | Share outcome store with parent score. |
| `on_failure` | `"continue"` \| `"abort"` | `"continue"` | What to do if hook fails. |
| `timeout_seconds` | float | `300.0` | Maximum hook execution time. |

### Concert Configuration

Enable concert mode for multi-score chaining:

```yaml
concert:
  enabled: true
  max_chain_depth: 10       # Maximum number of chained jobs
  cooldown_between_jobs_seconds: 120
  inherit_workspace: true   # Child jobs inherit parent workspace
  abort_concert_on_hook_failure: false
```

**Self-chaining pattern** (from `examples/engineering/quality-continuous.yaml`):

```yaml
on_success:
  - type: run_job
    job_path: "examples/engineering/quality-continuous.yaml"   # Chain to itself
    fresh: true        # CRITICAL: prevents infinite empty-run loop

concert:
  enabled: true
  max_chain_depth: 10  # Safety limit
```

### Conductor Configuration

> **Reserved.** `conductor.identity_context` and `conductor.preferences` have
> no runtime reader (V327 warns); `name` and `role` are read. The retained
> syntax:

```yaml
conductor:
  name: "Quality Improvement Agent"
  role: ai                  # human | ai | hybrid
  identity_context: "Automated quality improvement system"
  preferences:
    prefer_minimal_output: true
    auto_retry_on_transient_errors: true
```

---

## Testing Your Score

### Structural Validation

Validate your score's YAML structure and field values:

```bash
mzt validate my-score.yaml
```

Exit codes:
- `0`: Valid (warnings/info are OK)
- `1`: Invalid (errors found, or unsuppressed warnings with `--strict`)
- `2`: Cannot validate (unreadable/non-score YAML, malformed YAML, genuine schema failure)

Unknown score YAML fields are reported as V010 WARNING with a suggested field
when the name is close, or V011 INFO otherwise. `mzt run` also warns when it
ignores an unknown field. Add `validate: {suppress: [Vxxx]}` only for reviewed
WARN/INFO codes; ERROR codes cannot be suppressed. `--errors-only` filters the
display without changing exit behavior, while `--verbose` shows INFO findings.

For JSON output (CI/CD integration):

```bash
mzt validate my-score.yaml --json
```

### Dry Run

Simulate execution without actually running Claude:

```bash
mzt run my-score.yaml --dry-run
```

Dry run works **without** a running daemon and shows:
- How sheets will be divided
- What prompts will be rendered
- Which validations will run

To read the whole text every musician will receive — not the first 15
lines — dump it:

```bash
mzt validate my-score.yaml --render-prompts prompts.md   # or - for stdout
```

Identical renders are grouped (fan-out voices, loop iterations), so the file
is as long as the score has distinct prompts. Read it before a run that costs
money: a Jinja conditional that picked the wrong branch, a variable that
rendered empty, or a cadenza path that did not resolve shows up here, not in
`mzt validate`'s findings.

### Detached Execution

For long-running scores, use `setsid` to create an independent session:

```bash
# Submit the score to the conductor, then detach your shell if needed
setsid mzt run my-score.yaml &

# Monitor progress
mzt status my-score --watch
mzt logs my-score --follow
```

**Never** wrap Marianne with `timeout` — Marianne handles its own internal
timeouts. External `timeout` causes `SIGKILL`, which corrupts state files.

### Validate All Examples

Verify all bundled examples recursively. Some checked-in YAML files are
archival, templates, or provider-specific, so inspect failures instead of
treating this loop as a release gate by itself:

```bash
find examples -name '*.yaml' -print0 | sort -z | while IFS= read -r -d '' f; do
  echo -n "$f: "
  mzt validate "$f" 2>&1 | tail -1
done
```

### Common Validation Errors

| Error Code | Description | Fix |
|------------|-------------|-----|
| V001 | Jinja syntax error in template | Check `{% %}` and `{{ }}` syntax |
| V002 | Workspace parent directory missing | Create the parent directory or choose a workspace path whose parent exists |
| V003 | Template file not found | Check `prompt.template_file` path |
| V007 | Invalid regex in validation pattern | Fix regex in `content_regex` or `rate_limit.detection_patterns` |
| V101 | Undefined template variable (warning) | Check spelling against the built-ins (`workspace`, `score_dir`, `sheet_num`, loop indices, …) or add the variable to `prompt.variables` |
| V103 | Very short timeout (warning) | Increase `instrument_config.timeout_seconds` |
| V108 | Missing prelude/cadenza file (error) | Check the file path in `sheet.prelude`, `sheet.cadenzas` or `movements.<N>.cadenzas`. Jinja-templated paths are skipped. |
| V336 (info) | A sheet's instrument has no `default_model` and no model is set at any scope: it runs on the harness's own default | Set `instrument_config.model: <id>`, an alias `config: {model: <id>}`, or a chain/class entry `model` |
| V337 | `instrument_config.tools` the resolved profile cannot apply | Name only tools from the list the message gives, bind the sheet to a profile that declares a `tools:` block, run the sheet headless if the mapping is not interactive, or remove `tools` from the scope that reaches that instrument |
| V335 | `instrument_config.effort` the resolved profile or model cannot apply | Use a level the message lists, pick a model whose row maps it, run the sheet headless if the mapping is not interactive, or remove `effort` from the scope that reaches that instrument |
| V305/V307/V308/V309 | Static launch-safety warning | Review the rendered prompt, raw CLI command, fan-out instrument map, or validation prompt labels before running |

---

## Worktree Isolation (opt-in)

For concurrent jobs that modify the same git repository, per-job worktree
isolation gives each job its own checkout so they can't corrupt each
other's working tree:

```yaml
isolation:
  enabled: true            # default false
  mode: worktree
  cleanup_on_success: true # remove the worktree after a clean run
  cleanup_on_failure: false # keep it for debugging on failure
  fallback_on_error: true  # non-git workspace? run without isolation
```

When enabled, Marianne creates one detached worktree per job (under
`workspace/.worktrees/` by default) and runs all the job's sheets there.
Isolation is **per job, not per sheet** — sheets within a job share the
worktree, so cross-sheet context (`previous_outputs`/`previous_files`)
keeps working. The workspace must be a git repository; with
`fallback_on_error: true` (default) a non-repo workspace simply runs
without isolation rather than failing.

## Code Execution (opt-in)

A score can let the agent's output be executed: when `code_execution.enabled`
is set, Marianne classifies each sheet's output and runs any fenced code
blocks (python/bash/node) through a sandbox, appending the real execution
result to the sheet's output so validations can check it.

```yaml
code_execution:
  enabled: true            # default false — agent code never runs unless set
  require_sandbox: false   # default false — see the warning below
  timeout_seconds: 30
```

> **Security:** this executes agent-generated code. It runs in a `bwrap`
> sandbox **when bwrap is installed**. If bwrap is absent, code runs
> **UNSANDBOXED** with full access to your environment — `mzt validate`
> warns loudly (V304) in that case. Set `require_sandbox: true` to fail
> closed (a hard error) instead of running unsandboxed. Default off; enable
> only for scores you trust to run in your environment.

## Best Practices

### Execution

1. **Use `setsid` for long-running scores.** Direct `&` background processes
   die when the terminal session ends.

2. **Set appropriate timeouts per stage.** A 10-minute timeout for a code
   review sheet and an 8-hour timeout for a monitoring sheet are very
   different needs. Use `sheet.per_sheet_instrument_config` for per-sheet control.

3. **Always declare dependencies when using parallel execution.** Without
   a dependency DAG, `parallel.enabled: true` makes ALL sheets immediately
   eligible for concurrent execution (up to `max_concurrent`). If your sheets
   must run in order, add explicit dependencies to control the sequence.

### Prompts

4. **Use a preamble for consistent context.** Put shared instructions in
   `prompt.variables` and reference them at the top of every stage:

   ```yaml
   prompt:
     variables:
       preamble: |
         You are working on Project X.
         Workspace: {{ workspace }}
         Rules: be thorough, verify everything.
     template: |
       {{ preamble }}
       {% if stage == 1 %}
       ...
       {% endif %}
   ```

5. **Put validation markers in prompt instructions.** If your validations
   check for `"SETUP_COMPLETE"` in a file, tell Claude to write that marker:

   ```yaml
   prompt:
     template: |
       Write your output to {{ workspace }}/01-setup.md
       End with: SETUP_COMPLETE
   ```

6. **Use `{% if stage == N %}` for fan-out templates.** When using fan-out,
   branch your template on `stage` rather than `sheet_num`, since sheet
   numbers change after expansion but stage numbers don't.

### Validations

7. **Use `command_succeeds` for project-root file checks.** The `file_exists`
   and `content_contains` types resolve paths relative to the workspace.
   For files outside the workspace (like `setup.sh` at the project root),
   use `command_succeeds` with explicit paths:

   ```yaml
   validations:
     - type: command_succeeds
       command: "test -f ../docs/score-writing-guide.md"
       description: "Score writing guide must exist"
   ```

8. **Use `condition` to scope validations.** Don't check for stage-3 outputs
   during stage 1:

   ```yaml
   validations:
     - type: file_exists
       path: "{workspace}/03-synthesis.md"
       condition: "stage >= 3"
       description: "Synthesis document created"
   ```

9. **Use staged validations for build pipelines.** Run lint before tests,
   tests before security scans. If lint fails, don't waste time on tests.

### Structure

10. **One stage per sheet (`size: 1`) for complex workflows.** When each
    stage has unique instructions, set `size: 1` and `total_items` to the
    number of stages. Use `{% if stage == N %}` blocks in the template.

11. **Batch items per sheet for homogeneous work.** When every sheet does
    the same thing (e.g., reviewing commits), set `size` to a reasonable
    batch size and `total_items` to the total count.

12. **Use `workspace_lifecycle` for self-chaining scores.** Prevent stale
    artifacts from previous iterations:

    ```yaml
    workspace_lifecycle:
      archive_on_fresh: true
      max_archives: 10
    ```

---

## Migrating from `backend:` to `instrument:`

Marianne's original `backend:` syntax was **removed** (#347). A score that
still contains a `backend:` block fails at parse time with
`Unknown field 'backend' — this is not a valid score field.` Use this
section to convert old scores.

### Quick Reference

| Before (`backend:`) | After (`instrument:`) |
|----------------------|-----------------------|
| `backend: { type: claude_cli }` | `instrument: claude-code` |
| `backend: { type: anthropic_api }` | no built-in direct-API replacement; use a current CLI profile or define an appropriate HTTP profile |
| `backend: { type: ollama }` | `instrument: ollama` |
| no `backend:` at all | nothing — `claude-code` is the default |

### Full Example

**Before (now rejected):**

```yaml
name: my-score
workspace: ../workspaces/my-score

backend:
  type: claude_cli
  timeout_seconds: 1800
  skip_permissions: true
  model: claude-sonnet-4-6
  timeout_overrides:
    3: 3600
```

**After:**

```yaml
name: my-score
workspace: ../workspaces/my-score

instrument: claude-code
instrument_config:
  timeout_seconds: 1800
  model: claude-sonnet-4-6
sheet:
  per_sheet_instrument_config:
    3:
      timeout_seconds: 3600
```

### Field Mapping

| `backend:` field | Where it lives now | Notes |
|------------------|--------------------|-------|
| `type` | `instrument:` (top-level) | Backend-era aliases are retired; choose a currently registered profile |
| `timeout_seconds` | `instrument_config.timeout_seconds` | Same name |
| `cli_model` / `model` | `instrument_config.model` | Rename `cli_model` to `model`; the old key is not normalized |
| `timeout_overrides` / `sheet_overrides` | `sheet.per_sheet_instrument_config` | `{3: {timeout_seconds: 3600}}` |
| `skip_permissions` | instrument profile | Built-in profiles already pass the auto-approve flag; drop the key |
| `disable_mcp` | instrument profile | Built-in claude-code profile passes `--strict-mcp-config`; drop the key |
| `output_format` | instrument profile (`output:` block) | Drop the key |
| `allowed_tools`, `system_prompt_file`, `cli_extra_args` | custom instrument profile | Copy a builtin to `~/.marianne/instruments/` and add the flags to its `args` template |
| `max_output_capture_bytes` | — | No score-level equivalent |
| `working_directory` | — | Execution runs in the workspace |

Keys without a score-level equivalent receive V010/V011 when left inside
`instrument_config:` and are ignored. Remove them so the score describes
only behavior it has.

### What You Gain

- **Multi-instrument scores.** `instrument:` supports per-sheet and per-movement
  assignment. `backend:` did not.
- **Plugin instruments.** Custom CLI tools can be added as YAML profiles in
  `~/.marianne/instruments/` or `.marianne/instruments/`.
- **Validation.** `mzt validate` reports V210 ERROR when an instrument name
  cannot resolve. `backend.type` typos failed silently at runtime.
- **Named aliases.** The `instruments:` key lets you declare reusable instrument
  configurations referenced by name across your score.
- **Interactive execution.** Instruments with verified TUI support (claude-code
  by default) run as driven tmux sessions instead of one-shot headless calls.
