"""Entry point of github-automation-cli.exe: the command line; without arguments it lists the commands."""
import sys

from main import main

if __name__ == "__main__":
    if len(sys.argv) == 1:
        sys.argv.append("help")
    main()
