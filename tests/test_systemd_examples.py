from __future__ import annotations

from pathlib import Path

from operatingsystembackup.cli import build_parser

ROOT = Path(__file__).resolve().parents[1]
SERVICE = ROOT / "examples" / "systemd" / "osbackup.service"
TIMER = ROOT / "examples" / "systemd" / "osbackup.timer"
DOCS = ROOT / "examples" / "systemd" / "README.md"


def _exec_start_line(text: str) -> str:
    for line in text.splitlines():
        if line.startswith("ExecStart="):
            return line
    raise AssertionError("osbackup.service is missing ExecStart=")


def test_user_service_runs_cli_with_config_and_journal():
    text = SERVICE.read_text(encoding="utf-8")
    assert SERVICE.is_file()
    assert "Type=oneshot" in text
    exec_line = _exec_start_line(text)
    assert "--config" in exec_line
    assert "--yes" in exec_line
    # argparse: --config is a parent flag and must precede the subcommand.
    args = build_parser().parse_args(exec_line.split()[1:])
    assert (args.command, args.yes) == ("backup", True)
    assert "[Install]" not in text  # only the timer is enabled
    assert "StandardOutput=journal" in text
    assert "StandardError=journal" in text
    assert "SyslogIdentifier=osbackup" in text


def test_user_timer_schedules_the_service():
    text = TIMER.read_text(encoding="utf-8")
    assert TIMER.is_file()
    assert "OnCalendar=" in text
    assert "Unit=osbackup.service" in text
    assert "Requires=" not in text  # this would also start a backup together with the timer
    assert "WantedBy=timers.target" in text
    assert "Persistent=true" in text


def test_systemd_example_docs_cover_journal_and_config():
    docs = DOCS.read_text(encoding="utf-8")
    assert "--config" in docs
    assert "journalctl --user -u osbackup.service" in docs
    assert "enable-linger" in docs
    assert "pipx install" in docs
    assert "--full" in docs
    assert "pipx install --force ." in docs  # an update of the clone alone changes nothing
