#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Exercise the backup lifecycle without touching real containers or Restic."""

import os
import shlex
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/backup_noca.sh"


def _executable(path: Path, body: str) -> None:
    """Write a shell executable for an isolated backup dependency."""
    path.write_text("#!/bin/bash\nset -eu\n" + body)
    path.chmod(0o700)


@pytest.mark.parametrize("failure", ["", "cp", "tar", "sha256sum"])
def test_backup_preserves_cut_and_restarts_before_archiving(tmp_path: Path, failure: str) -> None:
    """Post-restart writes stay out of the backup, including linked config."""
    project = tmp_path / "deployment"
    project.mkdir()
    for directory in ("problem_statements", "problem_testcases", "email_log", "email_overrides"):
        (project / directory).mkdir()
        (project / directory / "sample").write_text("before")
    (project / ".env").write_text("")
    crypto = tmp_path / "crypto"
    crypto.write_text("before")
    (project / ".env.crypto").symlink_to(crypto)
    (project / "compose.yml").write_text("services: {}")
    binaries = tmp_path / "bin"
    binaries.mkdir()
    _executable(
        binaries / "docker",
        """
while [[ $# -gt 0 ]]; do
    case "$1" in
        config) printf 'postgres\nvalkey\nweb\n'; exit ;;
        ps) printf 'postgres\nvalkey\nweb\n'; exit ;;
        stop) touch "$NOCA_PROJECT_DIR/stopped"; exit ;;
        up)
            rm -f "$NOCA_PROJECT_DIR/stopped"
            echo restart >> "$NOCA_PROJECT_DIR/events"
            echo after > "$NOCA_PROJECT_DIR/problem_statements/sample"
            echo after > "$NOCA_PROJECT_DIR/.env.crypto"
            exit ;;
        exec) printf 'database snapshot'; exit ;;
        cp) printf 'valkey snapshot' > "${@: -1}"; exit ;;
    esac
    shift
done
exit 1
""",
    )
    _executable(binaries / "restic", 'echo restic >> "$NOCA_PROJECT_DIR/events"\n')
    for command in ("cp", "tar", "sha256sum"):
        real = shutil.which(command)
        assert real is not None
        check = (
            'test -f "$NOCA_PROJECT_DIR/stopped"\n' if command == "cp" else 'test ! -f "$NOCA_PROJECT_DIR/stopped"\n'
        )
        _executable(
            binaries / command,
            check
            + f'echo {command} >> "$NOCA_PROJECT_DIR/events"\n'
            + ("exit 42\n" if failure == command else f'exec {shlex.quote(real)} "$@"\n'),
        )
    environment = {
        **os.environ,
        "PATH": f"{binaries}:{os.environ['PATH']}",
        "NOCA_PROJECT_DIR": str(project),
        "NOCA_BACKUP_DIR": str(project / "backups"),
        "NOCA_RESTIC_BINARY": str(binaries / "restic"),
        **dict.fromkeys(
            ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "RESTIC_REPOSITORY", "RESTIC_PASSWORD", "RESTIC_HOST"),
            "test",
        ),
    }
    result = subprocess.run(["bash", str(SCRIPT)], env=environment, capture_output=True, text=True, timeout=30)
    assert result.returncode == (42 if failure else 0), result.stderr
    assert not (project / "stopped").exists()
    events = (project / "events").read_text().splitlines()
    assert events.count("restart") == 1
    assert not list((project / "backups").glob(".*.tmp.*"))
    if failure:
        assert not (project / "backups/latest").exists()
        return
    assert events.index("restart") < events.index("tar") < events.index("sha256sum")
    backup = project / "backups/latest"
    assert not (backup / "filesystem").exists()
    with tarfile.open(backup / "filesystem.tar") as archive:
        for name in ("problem_statements/sample", ".env.crypto", "email_overrides/sample"):
            member = archive.extractfile(name)
            assert member is not None
            assert member.read() == b"before"
    checksum = shutil.which("sha256sum")
    assert checksum is not None
    subprocess.run([checksum, "--check", "SHA256SUMS"], cwd=backup, check=True, capture_output=True)
