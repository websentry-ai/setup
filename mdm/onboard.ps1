<#
.SYNOPSIS
    Unbound MDM onboarding PowerShell wrapper for Windows

.DESCRIPTION
    Downloads and executes the Python-based MDM onboarding script (onboard.py)
    that performs all five setup steps:

      1. Claude Code MDM setup
      2. Cursor MDM setup
      3. Codex MDM setup
      4. GitHub Copilot MDM setup
      5. Coding-discovery scan

    Use -Backfill to seed historical transcripts for Claude Code, Codex and GitHub Copilot.

    This PowerShell wrapper:
    - Checks for Python availability (py, python3, python)
    - Downloads the onboard.py script from GitHub
    - Executes it with all provided parameters
    - Provides clear errors if Python is missing

    Python 3 is required because the underlying MDM setup scripts are Python-based.

.PARAMETER ApiKey
    The MDM admin API key (required unless -Clear is specified)

.PARAMETER DiscoveryKey
    Deprecated and ignored. The discovery scan authenticates as the device's owner,
    resolved from the hardware serial. Still accepted so existing MDM policies keep working.

.PARAMETER BackendUrl
    Backend URL override for tenant deployments (default: https://backend.getunbound.ai)

.PARAMETER GatewayUrl
    Gateway URL override for MDM tools (default: https://api.getunbound.ai)

.PARAMETER FrontendUrl
    Frontend URL override (default: https://gateway.getunbound.ai). Persisted into
    each user's ~/.unbound/config.json so unbound-cli works without further setup.

.PARAMETER Backfill
    Enable backfill of historical transcripts for Claude Code, Codex and GitHub Copilot (opt-in, disabled by default)

.PARAMETER SkipManagedSettings
    Claude Code only: install the hook script but leave managed-settings.json alone,
    for orgs whose Claude Code policy is managed remotely from the Anthropic admin console

.PARAMETER SkipCowork
    Leave Claude Cowork content capture off. Onboarding turns it on in Claude Desktop's
    machine policy by default

.PARAMETER IncludeCowork
    Deprecated and ignored: Cowork content capture is on by default. Still accepted so
    existing MDM policies keep working.

.PARAMETER IncludeBrowserExtension
    Also force-install the Unbound extension in Chrome and its native host (off by default).
    Every -Clear removes them, with or without this switch

.PARAMETER Clear
    Remove MDM configuration for all four tools (no discovery scan, no backfill)

.PARAMETER SetCron
    Deprecated and ignored. The console's Windows command briefly carried it; schedule
    runs with your MDM instead. Still accepted so existing MDM policies keep working.

.EXAMPLE
    # Standard onboarding
    Invoke-WebRequest -Uri "https://getunbound.ai/setup/mdm/windows/onboard" -OutFile onboard.ps1; .\onboard.ps1 -ApiKey YOUR_ADMIN_KEY

.EXAMPLE
    # With backfill of historical transcripts (opt-in)
    Invoke-WebRequest -Uri "https://getunbound.ai/setup/mdm/windows/onboard" -OutFile onboard.ps1; .\onboard.ps1 -ApiKey YOUR_ADMIN_KEY -Backfill

.EXAMPLE
    # Tenant deployment with custom URLs
    Invoke-WebRequest -Uri "https://getunbound.ai/setup/mdm/windows/onboard" -OutFile onboard.ps1; .\onboard.ps1 -ApiKey YOUR_ADMIN_KEY -BackendUrl "https://backend.example.com" -GatewayUrl "https://api.example.com"

.EXAMPLE
    # Clear MDM setup
    Invoke-WebRequest -Uri "https://getunbound.ai/setup/mdm/windows/onboard" -OutFile onboard.ps1; .\onboard.ps1 -Clear

.NOTES
    Requires: Windows, Python 3, Administrator privileges.
    On macOS or Linux use the Python onboarding command instead:
      sudo python3 -c "$(curl -fsSL https://getunbound.ai/setup/mdm/onboard)" --api-key YOUR_ADMIN_API_KEY
    URL: https://raw.githubusercontent.com/websentry-ai/setup/main/mdm/onboard.py
#>

# Named parameters only: a leftover placeholder or a misspelled switch must fail the
# run, not bind to another parameter and onboard with the default URLs.
[CmdletBinding(PositionalBinding = $false)]
param(
    [string]$ApiKey,
    [string]$DiscoveryKey,
    [string]$BackendUrl,
    [string]$GatewayUrl,
    [string]$FrontendUrl,
    [switch]$Backfill,
    [switch]$SkipManagedSettings,
    [switch]$SkipCowork,
    [switch]$IncludeCowork,
    [switch]$IncludeBrowserExtension,
    [switch]$Clear,
    [switch]$SetCron
)

$ErrorActionPreference = "Stop"

# Constants
$ONBOARD_PY_URL = "https://raw.githubusercontent.com/websentry-ai/setup/main/mdm/onboard.py"

# Output helpers
function Exit-WithError { param([string]$Message, [int]$Code = 1) Write-Error $Message; exit $Code }

# Check if running as Administrator
function Test-Administrator {
    $currentUser = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($currentUser)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

# Find Python executable
function Find-Python {
    $pythonCommands = @("py", "python3", "python")

    foreach ($cmd in $pythonCommands) {
        try {
            $null = & $cmd --version 2>&1
            if ($LASTEXITCODE -eq 0) {
                return $cmd
            }
        } catch {
            # Command not found, continue to next candidate
            continue
        }
    }

    return $null
}

# Download the Python onboard script
function Get-OnboardScript {
    param([string]$Url)

    try {
        $response = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 30

        if ([string]::IsNullOrWhiteSpace($response.Content)) {
            Exit-WithError "Failed to download onboard.py: empty response"
        }

        return $response.Content
    } catch {
        Exit-WithError "Failed to download onboard.py: $_"
    }
}

# Main execution
function Main {
    # Windows only. Test-Administrator calls WindowsIdentity, which PowerShell 7 on
    # macOS/Linux rejects with "Windows Principal functionality is not supported on
    # this platform" - a stack trace that hides the real problem (wrong installer
    # for the OS). Windows PowerShell 5.1 has no Platform key, so the guard is a
    # no-op there; PowerShell 7 reports Win32NT on Windows and Unix elsewhere.
    if ($PSVersionTable.Platform -and $PSVersionTable.Platform -ne 'Win32NT') {
        $unixHint = 'sudo python3 -c "$(curl -fsSL https://getunbound.ai/setup/mdm/onboard)" --api-key YOUR_ADMIN_API_KEY'
        Exit-WithError ("onboard.ps1 is the Windows installer but this is PowerShell on $($PSVersionTable.Platform). On macOS or Linux run: " + $unixHint)
    }

    # Check administrator privileges
    if (-not (Test-Administrator)) {
        Exit-WithError "This script requires administrator privileges. Right-click PowerShell -> Run as Administrator, then rerun."
    }

    # Validate parameters (unless -Clear is specified)
    if (-not $Clear) {
        if ([string]::IsNullOrWhiteSpace($ApiKey)) {
            Exit-WithError "-ApiKey is required. Usage: & ([scriptblock]::Create((iwr 'https://getunbound.ai/setup/mdm/windows/onboard' -UseBasicParsing).Content)) -ApiKey YOUR_KEY"
        }
    }

    if (-not [string]::IsNullOrWhiteSpace($DiscoveryKey)) {
        Write-Warning "-DiscoveryKey is deprecated and ignored - the scan uses the device owner's key, resolved from the hardware serial."
    }

    if ($SetCron) {
        Write-Warning "-SetCron is deprecated and ignored - schedule the run with your MDM instead."
    }

    # Find Python
    $pythonCmd = Find-Python
    if ($null -eq $pythonCmd) {
        Exit-WithError "Python 3 is required but not found in PATH. Install from https://www.python.org/downloads/ and ensure 'Add Python to PATH' is checked."
    }

    # Download the Python script
    $scriptContent = Get-OnboardScript -Url $ONBOARD_PY_URL

    # Create a temporary file for the Python script
    $tempFile = [System.IO.Path]::GetTempFileName()
    $tempPyFile = [System.IO.Path]::ChangeExtension($tempFile, ".py")

    try {
        # Write the Python script to temp file
        [System.IO.File]::WriteAllText($tempPyFile, $scriptContent, [System.Text.Encoding]::UTF8)

        # Build arguments for the Python script
        $pythonArgs = @($tempPyFile)

        if ($Clear) {
            $pythonArgs += "--clear"
            $pythonArgs += "--initiated-by"
            $pythonArgs += "mdm"
            # The admin key goes to the clear in env, never argv; onboard.py takes it out of env.
            if (-not [string]::IsNullOrWhiteSpace($ApiKey)) {
                $env:UNBOUND_MDM_KEY = $ApiKey
            }
        } else {
            $pythonArgs += "--api-key"
            $pythonArgs += $ApiKey
        }

        # URL overrides apply to both normal and clear modes
        if (-not [string]::IsNullOrWhiteSpace($BackendUrl)) {
            $pythonArgs += "--backend-url"
            $pythonArgs += $BackendUrl
        }

        if (-not [string]::IsNullOrWhiteSpace($GatewayUrl)) {
            $pythonArgs += "--gateway-url"
            $pythonArgs += $GatewayUrl
        }

        if (-not [string]::IsNullOrWhiteSpace($FrontendUrl)) {
            $pythonArgs += "--frontend-url"
            $pythonArgs += $FrontendUrl
        }

        # Add backfill flag if explicitly requested (has no effect with -Clear)
        if ($Backfill -and -not $Clear) {
            $pythonArgs += "--backfill"
        }

        # Claude Code only; onboard.py routes it to that tool alone
        if ($SkipManagedSettings -and -not $Clear) {
            $pythonArgs += "--skip-managed-settings"
        }

        # Claude Code's installer reads it; the other tools ignore it
        if ($SkipCowork -and -not $Clear) {
            $pythonArgs += "--skip-cowork"
        }

        # Not sent with -Clear: every clear removes the extension
        if ($IncludeBrowserExtension -and -not $Clear) {
            $pythonArgs += "--include-browser-extension"
        }

        # Execute the Python script and capture exit code.
        # Windows PowerShell 5.1 turns each stderr line of a native command into a
        # NativeCommandError when the output is redirected into a pipeline, which is
        # terminating under the Stop preference set above. onboard.py logs to stderr,
        # so the first log line would abort onboarding for any caller that pipes us.
        # Pipe the child's stdout to the host so it reaches the console but never
        # enters this function's output stream. Otherwise every stdout line would be
        # returned by Main alongside the status, and `$exitCode = Main` would capture
        # an object array instead of the integer - making a failed run exit 0.
        $prevEap = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            & $pythonCmd @pythonArgs | Out-Host
            $exitCode = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $prevEap
        }

    } finally {
        Remove-Item Env:UNBOUND_MDM_KEY -ErrorAction SilentlyContinue
        # Clean up temporary files
        if (Test-Path $tempFile) {
            Remove-Item $tempFile -ErrorAction SilentlyContinue
        }
        if (Test-Path $tempPyFile) {
            Remove-Item $tempPyFile -ErrorAction SilentlyContinue
        }
    }

    # Return the exit code
    return $exitCode
}

# Entry point - capture exit code from Main
$exitCode = Main

# Self-destruct: Remove this script file after execution completes
# This allows users to run without manual cleanup: Invoke-WebRequest ... -OutFile onboard.ps1; .\onboard.ps1 -ApiKey ...
if ($MyInvocation.MyCommand.Path) {
    Remove-Item -LiteralPath $MyInvocation.MyCommand.Path -Force -ErrorAction SilentlyContinue
}

# Exit with the Python script's exit code
exit $exitCode
