"""RelayPilot terminal application entry point."""

from terminal.app import RelayPilotApp
from pathlib import Path
from runtime.diagnostics import delivery_diagnostics


def main() -> None:
    with delivery_diagnostics(Path(__file__).resolve().parent):
        RelayPilotApp().run()


if __name__ == "__main__":
    main()
