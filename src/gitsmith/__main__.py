"""Run gitsmith as `python -m gitsmith` (verify-cli probes hit this path)."""

from .cli import main

if __name__ == "__main__":
    main()
