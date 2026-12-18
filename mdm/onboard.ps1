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

# SYSTEM and Administrators, by SID so a localized Windows resolves them too.
$PRIVATE_DIR_SIDS = @("S-1-5-18", "S-1-5-32-544")

# Why the folder is not ours alone, or $null if only SYSTEM and Administrators may use it:
# no inherited ACE (Users may add files under a subfolder of %TEMP%), no other account.
function Get-PrivateDirectoryProblem {
    param([string]$Path)

    # .NET, not Get-Item/Get-Acl: an MDM agent or a pwsh parent can hand us a PSModulePath
    # whose Microsoft.PowerShell.Security this PowerShell cannot load.
    $dir = New-Object System.IO.DirectoryInfo($Path)
    if (-not $dir.Exists) { return "is not a directory" }
    # A junction in its place would send the write and the run somewhere else.
    if (($dir.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) { return "is a reparse point" }
    if ($PSVersionTable.PSEdition -eq "Core") {
        $acl = [System.IO.FileSystemAclExtensions]::GetAccessControl($dir)
    } else {
        $acl = $dir.GetAccessControl()
    }
    $sidType = [System.Security.Principal.SecurityIdentifier]
    if (-not $acl.AreAccessRulesProtected) { return "inherits its parent's ACL" }
    # Whoever owns the folder can rewrite its ACL, so one another user made is refused.
    $owner = $acl.GetOwner($sidType).Value
    $owners = $PRIVATE_DIR_SIDS + [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    if ($owners -notcontains $owner) { return "is owned by $owner" }
    $rules = @($acl.GetAccessRules($true, $true, $sidType))
    if ($rules.Count -eq 0) { return "has no access rules" }
    foreach ($rule in $rules) {
        $sid = $rule.IdentityReference.Value
        if ($rule.IsInherited -or $rule.AccessControlType -ne [System.Security.AccessControl.AccessControlType]::Allow -or
            $PRIVATE_DIR_SIDS -notcontains $sid) { return "has an unexpected access rule for $sid" }
    }
    return $null
}

# Create the folder with its final ACL in the create call itself, so there is no moment
# when another local user could plant a module next to the script this runs as admin.
# Throws, with the reason, unless the folder is new and ours alone.
function New-PrivateDirectory {
    param([string]$Path)

    $core = $PSVersionTable.PSEdition -eq "Core"
    if ($core) {
        # .NET Core keeps the ACL types out of the default set PowerShell loads.
        try { Add-Type -AssemblyName System.IO.FileSystem.AccessControl } catch { }
    }
    $sec = New-Object System.Security.AccessControl.DirectorySecurity
    $sec.SetAccessRuleProtection($true, $false)
    $inherit = [System.Security.AccessControl.InheritanceFlags]"ContainerInherit, ObjectInherit"
    foreach ($sid in $PRIVATE_DIR_SIDS) {
        $sec.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule(
            (New-Object System.Security.Principal.SecurityIdentifier($sid)),
            [System.Security.AccessControl.FileSystemRights]::FullControl, $inherit,
            [System.Security.AccessControl.PropagationFlags]::None,
            [System.Security.AccessControl.AccessControlType]::Allow)))
    }
    # CreateDirectory succeeds on a folder that is already there, without touching its ACL.
    if (Test-Path -LiteralPath $Path) { throw "$Path already exists" }
    if ($core) {
        [System.IO.FileSystemAclExtensions]::Create((New-Object System.IO.DirectoryInfo($Path)), $sec)
    } else {
        $null = [System.IO.Directory]::CreateDirectory($Path, $sec)
    }
    # Catches someone else's folder taking the name between the check and the create.
    # A check that throws is a refusal too, so the folder is removed on every path out.
    try {
        $problem = Get-PrivateDirectoryProblem -Path $Path
    } catch {
        $problem = "could not be checked: $_"
    }
    if ($problem) {
        # Nothing is in it yet. Not Remove-Item -Recurse: through a junction that would delete the target's files.
        try {
            [System.IO.Directory]::Delete($Path)
        } catch {
            throw "$Path $problem. It was not removed ($_); delete it by hand."
        }
        throw "$Path $problem"
    }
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

    # A private folder with an unguessable name, so no other local user can plant or swap
    # the installer this runs as admin.
    $tempDir = Join-Path ([System.IO.Path]::GetTempPath()) ("unbound-onboard-" + [System.IO.Path]::GetRandomFileName())
    try {
        New-PrivateDirectory -Path $tempDir
    } catch {
        Exit-WithError "Failed to create a private temporary directory: $_"
    }
    $tempPyFile = Join-Path $tempDir "onboard.py"

    try {
        # CreateNew: fail rather than write into a file that is already there
        $stream = [System.IO.File]::Open($tempPyFile, [System.IO.FileMode]::CreateNew, [System.IO.FileAccess]::Write, [System.IO.FileShare]::None)
        $writer = New-Object System.IO.StreamWriter($stream, [System.Text.Encoding]::UTF8)
        try {
            $writer.Write($scriptContent)
        } finally {
            $writer.Dispose()
        }

        # Build arguments for the Python script. -I (isolated): the script's folder is not
        # on sys.path and PYTHON* variables are ignored; onboard.py imports only the stdlib.
        $pythonArgs = @("-I", $tempPyFile)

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
        # Clean up the private temp directory and the script in it
        Remove-Item -LiteralPath $tempDir -Recurse -Force -ErrorAction SilentlyContinue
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
