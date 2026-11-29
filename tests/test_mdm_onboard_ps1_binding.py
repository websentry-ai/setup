"""onboard.ps1 must refuse an argument it does not know instead of running without it.

Workspace ONE admins paste a script body with a `YOUR_SWITCHES` placeholder for the
URL switches. Left in, it must fail the run, not onboard the device with the default
URLs. Runs the real onboard.ps1 in Windows PowerShell with its python stage stubbed.
"""

import os
import shutil
import subprocess

import pytest

from tests.conftest import REPO

pytestmark = pytest.mark.skipif(
    os.name != "nt" or not shutil.which("powershell.exe"),
    reason="onboard.ps1 runs under Windows PowerShell",
)

_STUB = 'import sys\nprint("STUB-RAN " + " ".join(sys.argv[1:]))\n'


def _run_onboard(tmp_path, args: str) -> tuple[int, str]:
    ps1 = tmp_path / "onboard.ps1"  # the script deletes itself, so run a copy
    shutil.copy(REPO / "mdm" / "onboard.ps1", ps1)
    stub = tmp_path / "stub.py"
    stub.write_text(_STUB)
    runner = tmp_path / "runner.ps1"
    runner.write_text(
        # Only the python download is faked; everything else is the shipped script.
        "function Invoke-WebRequest { param([string]$Uri, [int]$TimeoutSec, [switch]$UseBasicParsing)\n"
        f"  [pscustomobject]@{{ Content = (Get-Content -Raw -LiteralPath '{stub}') }} }}\n"
        "$ErrorActionPreference = 'Stop'\n"
        f"try {{ & '{ps1}' {args} }} catch {{ Write-Output \"ERROR-ID $($_.FullyQualifiedErrorId)\"; exit 1 }}\n"
        "exit $LASTEXITCODE\n"
    )
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(runner)],
        capture_output=True, text=True, timeout=120,
    )
    return proc.returncode, proc.stdout + proc.stderr


def test_placeholder_left_in_fails_before_anything_runs(tmp_path):
    code, out = _run_onboard(tmp_path, "-ApiKey test-key YOUR_SWITCHES")
    assert code != 0, out
    assert "ERROR-ID PositionalParameterNotFound" in out, out
    assert "STUB-RAN" not in out, out


def test_misspelled_switch_fails_before_anything_runs(tmp_path):
    code, out = _run_onboard(tmp_path, "-ApiKey test-key -BackendUrl https://b.example -FrontendUri https://f.example")
    assert code != 0, out
    assert "ERROR-ID NamedParameterNotFound" in out, out
    assert "STUB-RAN" not in out, out


def test_configure_command_switches_reach_onboard_py(tmp_path):
    code, out = _run_onboard(
        tmp_path,
        "-ApiKey test-key -BackendUrl https://b.example -GatewayUrl https://g.example "
        "-FrontendUrl https://f.example -Backfill",
    )
    assert code == 0, out
    assert ("STUB-RAN --api-key test-key --backend-url https://b.example --gateway-url https://g.example "
            "--frontend-url https://f.example --backfill") in out, out


def test_stale_discovery_key_is_still_accepted(tmp_path):
    code, out = _run_onboard(tmp_path, "-ApiKey test-key -DiscoveryKey STALE")
    assert code == 0, out
    assert "STUB-RAN --api-key test-key" in out, out
    assert "STALE" not in out.split("STUB-RAN", 1)[1], out
