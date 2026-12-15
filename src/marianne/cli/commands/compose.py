"""The planned compose system's availability and working authoring routes."""

from __future__ import annotations

import typer

from ..output import console


def compose() -> None:
    """The compose system is planned and not built.

    Today, use the composing skill in the Marianne plugin to turn intent into
    scores. Shipped examples: examples/engineering/lovable-generator.yaml and
    examples/engineering/design-to-orchestra.yaml. Use mzt compile for agent configs.
    """
    console.print(
        "\n[yellow]The compose system is planned and not built.[/yellow]\n"
        "Today, use the [bold]composing skill[/bold] in the Marianne plugin to turn intent "
        "into scores. Shipped examples:\n"
        "  examples/engineering/lovable-generator.yaml\n"
        "  examples/engineering/design-to-orchestra.yaml\n"
        "Use [bold]mzt compile[/bold] for agent configs.\n"
    )
    raise typer.Exit(1)


__all__ = ["compose"]
