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

_STUB = ('import os, sys\nprint("STUB-RAN " + " ".join(sys.argv[1:]))\n'
         'print("STUB-KEY " + os.environ.get("UNBOUND_MDM_KEY", "<unset>"))\n')


def _run_onboard(tmp_path, args: str, as_scriptblock: bool = False) -> tuple[int, str]:
    ps1 = tmp_path / "onboard.ps1"  # the script deletes itself, so run a copy
    shutil.copy(REPO / "mdm" / "onboard.ps1", ps1)
    stub = tmp_path / "stub.py"
    stub.write_text(_STUB)
    # The documented one-liner fallback runs the downloaded text as a script block.
    target = f"([scriptblock]::Create((Get-Content -Raw -LiteralPath '{ps1}')))" if as_scriptblock else f"'{ps1}'"
    runner = tmp_path / "runner.ps1"
    runner.write_text(
        # Only the python download is faked; everything else is the shipped script.
        "function Invoke-WebRequest { param([string]$Uri, [int]$TimeoutSec, [switch]$UseBasicParsing)\n"
        f"  [pscustomobject]@{{ Content = (Get-Content -Raw -LiteralPath '{stub}') }} }}\n"
        "$ErrorActionPreference = 'Stop'\n"
        f"try {{ & {target} {args} }} catch {{ Write-Output \"ERROR-ID $($_.FullyQualifiedErrorId)\"; exit 1 }}\n"
        "exit $LASTEXITCODE\n"
    )
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(runner)],
        capture_output=True, text=True, timeout=120, check=False,
    )
    return proc.returncode, proc.stdout + proc.stderr


def _forwarded(out: str) -> list[str]:
    return [line[len("STUB-RAN "):].strip() for line in out.splitlines() if line.startswith("STUB-RAN")]


_B, _G, _F = "https://b.example", "https://g.example", "https://f.example"


@pytest.mark.parametrize("as_scriptblock", [False, True], ids=["file", "scriptblock"])
@pytest.mark.parametrize("args, error_id", [
    ("-ApiKey test-key YOUR_SWITCHES", "PositionalParameterNotFound"),
    (f"-ApiKey test-key -BackendUrl {_B} -FrontendUri {_F}", "NamedParameterNotFound"),
], ids=["placeholder-left-in", "misspelled-switch"])
def test_unknown_argument_fails_before_anything_runs(tmp_path, args, error_id, as_scriptblock):
    code, out = _run_onboard(tmp_path, args, as_scriptblock)
    assert code != 0, out
    assert f"ERROR-ID {error_id}" in out, out
    assert "STUB-RAN" not in out, out


# Every form a console, doc or already-deployed MDM policy has passed must keep onboarding.
@pytest.mark.parametrize("args, forwarded", [
    (f"-ApiKey test-key -BackendUrl {_B} -GatewayUrl {_G} -FrontendUrl {_F}",
     f"--api-key test-key --backend-url {_B} --gateway-url {_G} --frontend-url {_F}"),
    (f"-ApiKey test-key -BackendUrl {_B} -GatewayUrl {_G} -FrontendUrl {_F} -Backfill",
     f"--api-key test-key --backend-url {_B} --gateway-url {_G} --frontend-url {_F} --backfill"),
    ("-ApiKey test-key", "--api-key test-key"),
    ("-ApiKey test-key -Backfill", "--api-key test-key --backfill"),
    ("-ApiKey test-key -SkipManagedSettings", "--api-key test-key --skip-managed-settings"),
    ("-ApiKey test-key -SkipCowork", "--api-key test-key --skip-cowork"),
    ("-Clear -SkipCowork", "--clear --initiated-by mdm"),
    ("-ApiKey test-key -IncludeCowork", "--api-key test-key"),
    ("-ApiKey test-key -IncludeBrowserExtension", "--api-key test-key --include-browser-extension"),
    ("-Clear -IncludeBrowserExtension", "--clear --initiated-by mdm --include-browser-extension"),
    ("-Clear", "--clear --initiated-by mdm"),
    (f"-Clear -BackendUrl {_B}", f"--clear --initiated-by mdm --backend-url {_B}"),
    ("-ApiKey test-key -DiscoveryKey STALE", "--api-key test-key"),
    (f"-ApiKey test-key -DiscoveryKey STALE -BackendUrl {_B} -GatewayUrl {_G} -Backfill -SetCron",
     f"--api-key test-key --backend-url {_B} --gateway-url {_G} --backfill"),
    ("-ApiKey test-key -DiscoveryKey STALE -SetCron", "--api-key test-key"),
], ids=["configure", "configure-backfill", "default-tenant", "intune", "skip-managed-settings",
        "skip-cowork", "clear-ignores-skip-cowork", "old-include-cowork-ignored", "browser-extension",
        "clear-browser-extension", "clear", "clear-with-url", "stale-discovery-key", "june-2026-console-cron", "june-2026-default-cron"])
def test_deployed_forms_still_onboard_with_the_same_arguments(tmp_path, args, forwarded):
    code, out = _run_onboard(tmp_path, args)
    assert code == 0, out
    assert _forwarded(out) == [forwarded], out


def test_deployed_form_still_onboards_as_a_scriptblock(tmp_path):
    code, out = _run_onboard(tmp_path, f"-ApiKey test-key -BackendUrl {_B}", as_scriptblock=True)
    assert code == 0, out
    assert _forwarded(out) == [f"--api-key test-key --backend-url {_B}"], out


@pytest.mark.parametrize("args, key", [
    ("-Clear -ApiKey test-key", "test-key"),
    ("-Clear", "<unset>"),
    ("-ApiKey test-key", "<unset>"),
], ids=["clear-with-key", "clear-without-key", "setup"])
def test_only_a_clear_hands_the_admin_key_to_python_in_env(tmp_path, args, key):
    code, out = _run_onboard(tmp_path, args)
    assert code == 0, out
    assert [line[len("STUB-KEY "):].strip() for line in out.splitlines() if line.startswith("STUB-KEY")] == [key]
    if "-Clear" in args:
        assert _forwarded(out) == ["--clear --initiated-by mdm"], "the key is never on argv"
