"""CLI interface and scripted live demo runner for the Kirana Store Agent."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from kirana.agent import KiranaAgent
from kirana.db import get_connection, seed_database
from kirana.mcp_hub import KiranaMCPHub, ToolCallRecord


def _summarize_outcome(outcome: dict[str, Any]) -> str:
    if "matches" in outcome:
        skus = [m["sku"] for m in outcome["matches"]]
        return f"matches={len(skus)} {skus}"
    if "substitutes" in outcome:
        skus = [s["sku"] for s in outcome["substitutes"]]
        return f"substitutes={skus}"
    if "last_order_id" in outcome:
        return f"resolved={outcome['sku']} stock={outcome['current_stock']}"
    if "total_amount" in outcome and "order_id" in outcome:
        return (
            f"order={outcome['order_id']} total=Rs{outcome['total_amount']} "
            f"replayed={outcome.get('already_processed', False)}"
        )
    if "total_amount" in outcome:
        return f"quote_total=Rs{outcome['total_amount']} lines={len(outcome.get('lines', []))}"
    if "draft_id" in outcome:
        return f"draft={outcome['draft_id']} sku={outcome['sku']} +{outcome['suggested_qty']}"
    if "low_stock_items" in outcome:
        return f"low_stock={[x['sku'] for x in outcome['low_stock_items']]}"
    if "product" in outcome:
        p = outcome["product"]
        return f"sku={p['sku']} price=Rs{p['unit_price']} stock={p['stock_qty']}"
    return json.dumps(outcome)[:100]


def _make_trace_printer(console: Console):
    def _on_trace(rec: ToolCallRecord) -> None:
        status = "[green]OK[/green]" if rec.ok else "[red]BLOCKED/ERR[/red]"
        args_str = json.dumps(rec.arguments, ensure_ascii=False)
        console.print(
            f"  [cyan][MCP][/cyan] {rec.server}.{rec.tool}({args_str}) -> {status} "
            f"[dim]({rec.duration_ms} ms)[/dim] | {_summarize_outcome(rec.outcome)}"
        )

    return _on_trace


def _print_inventory_table(console: Console, db_path: Path, title: str) -> None:
    table = Table(title=title)
    table.add_column("SKU")
    table.add_column("Product")
    table.add_column("Price (INR)", justify="right")
    table.add_column("Stock", justify="right")
    table.add_column("Threshold", justify="right")
    with get_connection(db_path) as conn:
        rows = conn.execute("SELECT * FROM products ORDER BY sku;").fetchall()
        for r in rows:
            stock_style = "red" if r["stock_qty"] <= r["reorder_threshold"] else "green"
            table.add_row(
                r["sku"],
                r["name"],
                f"{r['unit_price']:.2f}",
                f"[{stock_style}]{r['stock_qty']}[/{stock_style}]",
                str(r["reorder_threshold"]),
            )
    console.print(table)


async def run_scripted_demo(
    db_path: Path,
    drafts_dir: Path,
    turns: list[str],
    title: str,
    console: Console,
) -> list[ToolCallRecord]:
    seed_database(db_path, reset=True)
    console.print(Panel(f"[bold]{title}[/bold]\nDB: {db_path}", expand=False))
    _print_inventory_table(console, db_path, "Initial Seed Inventory")

    async with KiranaMCPHub(
        db_path=db_path,
        drafts_dir=drafts_dir,
        on_trace=_make_trace_printer(console),
    ) as hub:
        console.print("[bold magenta]Discovered MCP Servers & Tools:[/bold magenta]")
        for srv, tools in hub.discovered_tools.items():
            console.print(f"  - {srv}: {tools} | resources={hub.discovered_resources[srv]}")

        agent = KiranaAgent(hub=hub)
        for idx, msg in enumerate(turns, start=1):
            console.print(f"\n[bold yellow]Customer (Turn {idx}):[/bold yellow] {msg}")
            result = await agent.handle_message(msg)
            console.print(
                f"[bold green]Kirana Agent[/bold green] [dim](state={result.state}, nlu={result.nlu_source})[/dim]:\n{result.reply}"
            )

        _print_inventory_table(console, db_path, "Final Inventory After Demo")

        drafts = await hub.call_tool("supplier_comms", "list_restock_drafts", {})
        if drafts.get("drafts"):
            console.print("\n[bold blue]Supplier Restock Drafts:[/bold blue]")
            for d in drafts["drafts"]:
                console.print(Panel(d["message"], title=f"{d['draft_id']} ({d['file_path']})", expand=False))

        console.print(f"\n[bold]Total MCP Tool Calls Recorded:[/bold] {len(hub.trace)}")
        return list(hub.trace)


async def run_interactive(db_path: Path, drafts_dir: Path, reset: bool, console: Console) -> None:
    if reset or not db_path.exists():
        seed_database(db_path, reset=True)
    console.print(Panel("[bold]Kirana Store Agent (Interactive Hinglish CLI)[/bold]\nCommands: /stock, /drafts, /trace, /reset, /quit", expand=False))

    async with KiranaMCPHub(
        db_path=db_path,
        drafts_dir=drafts_dir,
        on_trace=_make_trace_printer(console),
    ) as hub:
        console.print("[bold magenta]Connected 4 MCP Servers:[/bold magenta]", ", ".join(hub.discovered_tools.keys()))
        agent = KiranaAgent(hub=hub)
        while True:
            try:
                user_input = console.input("\n[bold yellow]Customer>[/bold yellow] ").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if not user_input:
                continue
            if user_input in ("/quit", "/exit"):
                break
            if user_input == "/stock":
                _print_inventory_table(console, db_path, "Current Inventory")
                continue
            if user_input == "/drafts":
                drafts = await hub.call_tool("supplier_comms", "list_restock_drafts", {})
                console.print(json.dumps(drafts, indent=2))
                continue
            if user_input == "/trace":
                for i, rec in enumerate(hub.trace, 1):
                    console.print(f"{i}. {rec.server}.{rec.tool} ({rec.duration_ms}ms) ok={rec.ok}")
                continue
            if user_input == "/reset":
                seed_database(db_path, reset=True)
                agent = KiranaAgent(hub=hub)
                console.print("[green]Database and conversation reset.[/green]")
                continue

            result = await agent.handle_message(user_input)
            console.print(
                f"[bold green]Kirana Agent[/bold green] [dim](state={result.state}, nlu={result.nlu_source})[/dim]:\n{result.reply}"
            )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Kirana Store Agent CLI powered by 4 MCP servers & Ollama qwen2.5:7b")
    parser.add_argument("--db", type=Path, default=Path("data/kirana.db"), help="Path to SQLite database")
    parser.add_argument("--drafts-dir", type=Path, default=Path("data/supplier_drafts"), help="Directory for supplier draft files")
    parser.add_argument("--reset", action="store_true", help="Reset and re-seed SQLite database")
    parser.add_argument("--demo", action="store_true", help="Run full scripted Hinglish E2E demo (with repeat-confirm check)")
    parser.add_argument("--decline-demo", action="store_true", help="Run substitute-decline demo verifying stock stays unchanged")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    console = Console()

    if args.demo:
        turns = [
            "Bhaiya, 2 Maggi, ek doodh, aur woh wala biscuit jo pichli baar liya tha.",
            "500ml",
            "Haan, Good Day de do",
            "Haan confirm kar do",
            "Haan confirm kar do",
        ]
        asyncio.run(
            run_scripted_demo(
                args.db,
                args.drafts_dir,
                turns,
                "Kirana Store Agent — End-to-End Live Demo (Substitute + Low Stock + Idempotent Confirm)",
                console,
            )
        )
        return 0

    if args.decline_demo:
        turns = [
            "Bhaiya, woh wala biscuit jo pichli baar liya tha.",
            "Nahi, rehne do",
        ]
        asyncio.run(
            run_scripted_demo(
                args.db,
                args.drafts_dir,
                turns,
                "Kirana Store Agent — Substitute Decline Demo (Stock Unchanged)",
                console,
            )
        )
        return 0

    if args.reset:
        seed_database(args.db, reset=True)
        console.print(f"[green]Reset & seeded SQLite database at {args.db}[/green]")
        _print_inventory_table(console, args.db, "Seeded Inventory")
        return 0

    asyncio.run(run_interactive(args.db, args.drafts_dir, reset=False, console=console))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
