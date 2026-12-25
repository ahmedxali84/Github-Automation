import asyncio
import sys

from src.agent import GroqAgent
from src.console import describe_error, utf8_output

HELP = """
Plain-English GitHub automation

Usage:
  python -m src.entry "<request>"     run one request
  python -m src.entry                 interactive session (remembers earlier requests)

Examples:
  python -m src.entry "Create a private repo called pulse-api"
  python -m src.entry "create repo todo-app with Python gitignore, MIT license, AI README, python CI, and open an issue for the login page"
  python -m src.entry "Delete the branch old-ui of me/project"

How it works:
  1. The request becomes an ordered plan of commands (the tool list comes from the command registry).
  2. You approve, edit or cancel the plan.
  3. Text the plan will write is shown first; destructive steps ask you to type YES.
  4. Steps run in order (later steps can use earlier results), each is checked on GitHub,
     temporary errors are retried, and the run stops at the first failed step with a report.
"""


async def main_async():
    if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help", "help"):
        print(HELP)
        return
    agent = GroqAgent()
    if len(sys.argv) < 2:
        await agent.run_interactive()  # closes the agent itself
        return
    try:
        # Join all arguments to allow spaces without quotes
        await agent.handle(" ".join(sys.argv[1:]))
    finally:
        await agent.mcp.close()


def main():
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
