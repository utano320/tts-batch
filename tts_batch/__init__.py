"""Batch Text-to-Speech toolkit."""

__all__ = ["main"]

def main() -> None:
    """Entry point placeholder for `python -m tts_batch`.

    Real implementation lives in `tts_batch.cli`.
    """
    from .cli import main as cli_main

    cli_main()


if __name__ == "__main__":
    main()
