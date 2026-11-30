"""``vg harness``: the Strands agent harness (a tool-using assistant over the stored history)."""

from typing import Annotated

import typer

from vendorguard.cli.common import console, guarded, load, open_memory

harness_app = typer.Typer(help="Strands agent harness: tools, guardrails, verification.")


@harness_app.command("ask")
@guarded
def harness_ask(
    vendor: Annotated[str, typer.Argument(help="Vendor id, e.g. nimbara-hr.")],
    question: Annotated[str, typer.Argument(help="Your question about the vendor's history.")],
) -> None:
    """Answer with a Strands agent that calls read-only tools (needs `uv sync --group harness`)."""
    from vendorguard.harness.service import answer_with_harness

    settings = load()
    with open_memory(settings) as memory:
        answer = answer_with_harness(settings, memory, vendor, question)
    console.print(answer.text, markup=False, soft_wrap=True)
    cited = [*answer.cited_run_ids, *answer.cited_control_ids]
    if cited:
        console.print(f"cited: {', '.join(cited)}", markup=False, soft_wrap=True)


__all__ = ["harness_app"]
