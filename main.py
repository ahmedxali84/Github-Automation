import sys
import asyncio
from src.console import describe_error, utf8_output
from src.run import main_async

def main() -> None:
    """Entry point for the project.
    - With arguments: run that command (`src.run`).
    - Without arguments: open the terminal prompt (`src.chat`), the same as `gitauto`.
    """
    utf8_output()
    try:
        if len(sys.argv) > 1:
            asyncio.run(main_async())
        else:
            from src.chat import interactive

            asyncio.run(interactive())
    except KeyboardInterrupt:
        sys.exit(0)
    except Exception as exc:
        print(f"❌ Error: {describe_error(exc)}")
        sys.exit(1)

if __name__ == "__main__":
    main()
