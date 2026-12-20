"""Keep the bridge command available to ACP processes launched before the move."""

from agy_gemini.runtime.bridge import main

if __name__ == "__main__":
    raise SystemExit(main())
