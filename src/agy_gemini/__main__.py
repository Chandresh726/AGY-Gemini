"""Allow `python -m agy_gemini`."""

import sys

from agy_gemini.cli.main import main

if __name__ == "__main__":
    sys.exit(main())
