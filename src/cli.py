import argparse
import asyncio
import sys
from typing import List, Optional

from pydantic import ValidationError

from src.commands import COMMANDS, build_payload, confirm_message, field_specs, format_validation_error, get_command
from src.console import describe_error, utf8_output
from src.run import run_and_print, server_for


def _flag(name: str) -> str:
    return f"-{name}" if len(name) == 1 else "--" + name.replace("_", "-")


def build_parser() -> argparse.ArgumentParser:
    """One sub-command per registry entry; required fields are positional, the rest are options."""
    parser = argparse.ArgumentParser(
        prog="github-automation-cli",
        description="Run a single GitHub automation command via the MCP server.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command in COMMANDS:
        sub = subparsers.add_parser(command.name, aliases=list(command.names), help=command.description)
        if "dry_run" not in command.input_model.model_fields:
            sub.add_argument("--dry-run", dest="global_dry_run", action="store_true",
                             help="Show what would change without changing anything")
        for spec in field_specs(command.input_model):
            if spec.required:
                sub.add_argument(spec.name, help=spec.help)
                continue
            # e.g. auto_init + alias "readme" -> --auto-init/--no-auto-init/--readme/--no-readme
            flags = [_flag(spec.name)] + sorted(
                (_flag(alias) for alias, target in command.aliases.items() if target == spec.name), key=len,
            )
            if spec.kind == "bool":
                sub.add_argument(*flags, dest=spec.name, action=argparse.BooleanOptionalAction,
                                 default=spec.default, help=spec.help)
            else:
                sub.add_argument(*flags, dest=spec.name, type=int if spec.kind == "int" else str,
                                 choices=spec.choices, default=None, help=spec.help)
    return parser


async def main_async(argv: Optional[List[str]] = None) -> None:
    args = build_parser().parse_args(argv)
    command = get_command(args.command)
    data = {s.name: getattr(args, s.name) for s in field_specs(command.input_model) if getattr(args, s.name) is not None}
    try:
        payload = build_payload(command, data)
    except ValidationError as exc:
        print(f"❌ Invalid arguments: {format_validation_error(exc)}")
        return
    dry_run = bool(getattr(args, "global_dry_run", False))
    if command.destructive and not command.preview and not dry_run and not getattr(payload, "confirm", False):
        answer = input(f"⚠️  {confirm_message(command, payload)}. Type 'YES' to proceed: ")
        if answer.strip().upper() != "YES":
            print("🚫 Cancelled.")
            return
        payload.confirm = True

    # Ensure we have a token – trigger device flow if missing.
    mcp = server_for(command)
    try:
        await run_and_print(mcp, command, payload, dry_run_given=bool(data.get("dry_run")), dry_run=dry_run)
    finally:
        await mcp.close()

def main() -> None:
    utf8_output()
    try:
        asyncio.run(main_async())
    except KeyboardInterrupt:
        sys.exit(0)
    except Exception as exc:
        print(f"❌ Error: {describe_error(exc)}")
        sys.exit(1)

if __name__ == "__main__":
    main()
