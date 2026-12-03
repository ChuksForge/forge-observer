"""
packages/tracing/exporters/stdout_exporter.py

Development exporter — pretty-prints spans to stdout/stderr.
Use this during local development to see traces without running the full stack.

    forge.init(api_key="local", project="dev", debug=True)
    # → uses StdoutExporter automatically when FORGE_ENV=development
"""

from __future__ import annotations

import json
import sys
from datetime import datetime

from ..span import Span, SpanStatus

# ANSI colors
GREEN = "\033[92m"
YELLOW = "\033[93m"
RED = "\033[91m"
CYAN = "\033[96m"
PURPLE = "\033[95m"
RESET = "\033[0m"
DIM = "\033[2m"
BOLD = "\033[1m"


class StdoutExporter:
    """
    Pretty-prints each span to stderr so it doesn't pollute stdout.
    Includes color coding by status.
    """

    def __init__(self, pretty: bool = True, include_prompt: bool = False):
        self.pretty = pretty
        self.include_prompt = include_prompt

    async def export(self, span: Span) -> None:
        self._print(span)

    def export_sync(self, span: Span) -> None:
        self._print(span)

    def _print(self, span: Span) -> None:
        if not self.pretty:
            print(json.dumps(span.to_dict(), default=str), file=sys.stderr)
            return

        status_color = {
            SpanStatus.OK: GREEN,
            SpanStatus.ERROR: RED,
            SpanStatus.TIMEOUT: YELLOW,
        }.get(span.status, DIM)

        cost_str = f"${span.cost_usd:.6f}" if span.cost_usd > 0 else "—"
        tokens_str = (
            f"{span.token_counts.input_tokens}→{span.token_counts.output_tokens}"
            if span.token_counts.total_tokens > 0
            else "—"
        )

        lines = [
            f"\n{BOLD}{'─' * 60}{RESET}",
            f"{CYAN}[FORGE SPAN]{RESET}  {span.name}  {status_color}● {span.status.value.upper()}{RESET}",
            f"  {DIM}trace_id :{RESET}  {span.trace_id}",
            f"  {DIM}span_id  :{RESET}  {span.span_id}",
            f"  {DIM}project  :{RESET}  {span.project_id}",
            f"  {DIM}model    :{RESET}  {PURPLE}{span.model}{RESET}",
            f"  {DIM}latency  :{RESET}  {span.latency_ms}ms",
            f"  {DIM}tokens   :{RESET}  {tokens_str}",
            f"  {DIM}cost     :{RESET}  {cost_str}",
        ]

        if span.prompt_version:
            lines.append(f"  {DIM}prompt_v :{RESET}  {span.prompt_version}")

        if span.error:
            lines.append(f"  {RED}error    :{RESET}  {span.error}")

        if self.include_prompt and span.prompt:
            prompt_preview = span.prompt[:200] + "..." if len(span.prompt) > 200 else span.prompt
            lines.append(f"  {DIM}prompt   :{RESET}  {prompt_preview}")

        if span.metadata:
            lines.append(f"  {DIM}metadata :{RESET}  {json.dumps(span.metadata)}")

        lines.append(f"{DIM}{'─' * 60}{RESET}")

        print("\n".join(lines), file=sys.stderr)
