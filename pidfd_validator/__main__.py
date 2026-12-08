"""Module entry point: ``python -m pidfd_validator``."""

from .cli import main


if __name__ == "__main__":
    raise SystemExit(main())
