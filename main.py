import sys
import asyncio
from src.console import describe_error, utf8_output
from src.run import main_async

def main() -> None:
    """Entry point for the project.
    - If any command‑line arguments are supplied, forward them to the CLI implementation
      (`src.run`).
    - If no arguments are given, launch the full‑screen Tkinter GUI defined in
      `src.gui`.
    """
    utf8_output()
    if len(sys.argv) > 1:
        # CLI mode – keep existing behaviour
        try:
            asyncio.run(main_async())
        except KeyboardInterrupt:
            sys.exit(0)
        except Exception as exc:
            print(f"❌ Error: {describe_error(exc)}")
            sys.exit(1)
    else:
        # GUI mode – launch the Tkinter interface
        try:
            from src.gui import main as gui_main
            gui_main()
        except Exception as exc:
            print(f"❌ GUI failed: {exc}")
            sys.exit(1)

if __name__ == "__main__":
    main()
