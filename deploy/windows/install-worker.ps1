#Requires -RunAsAdministrator
<#
.SYNOPSIS
Installs and configures the RBP Windows Browser Service Worker on a Windows 10/11 node.
#>
param(
    [Parameter(Mandatory = $true)][string]$ControlApiUrl,
    [Parameter(Mandatory = $true)][string]$ControlWsUrl,
    [string]$TunnelWsUrl = "",
    [Parameter(Mandatory = $true)][string]$EnrollToken,
    [string]$DataDir = "C:\RBP-Worker",
    [string]$RunnerUser = "browser-runner",
    [string]$RunnerPassword = "",
    [string]$CftVersion = "157.0.8103.78",
    [string]$CftZipPath = "",
    [string]$CaBundlePath = "",
    [int]$MaxInstances = 4
)

$ErrorActionPreference = "Stop"

if (-not $TunnelWsUrl) {
    $TunnelWsUrl = $ControlWsUrl -replace "/control/?$", "/tunnel"
}

# 1. Create dedicated low-privilege user account if missing
if (-not (Get-LocalUser -Name $RunnerUser -ErrorAction SilentlyContinue)) {
    if ($RunnerPassword) {
        $secPass = ConvertTo-SecureString $RunnerPassword -AsPlainText -Force
    } elseif ([Environment]::UserInteractive) {
        $secPass = Read-Host -AsSecureString "Enter password for new local worker user '$RunnerUser'"
        if (-not $secPass -or $secPass.Length -eq 0) {
            throw "A non-empty password is required when creating user '$RunnerUser'."
        }
    } else {
        throw "Local user '$RunnerUser' does not exist and -RunnerPassword was not provided in non-interactive mode."
    }
    New-LocalUser -Name $RunnerUser -Password $secPass -PasswordNeverExpires -Description "RBP Browser Worker low-privilege runner" | Out-Null
    Write-Host "Created local user $RunnerUser (use this password to log in interactively for DPAPI enrollment)"
}

# 2. Create isolated directory layout
$dirs = @(
    $DataDir,
    "$DataDir\cft",
    "$DataDir\profiles",
    "$DataDir\downloads",
    "$DataDir\logs",
    "$DataDir\certs"
)
foreach ($d in $dirs) {
    New-Item -ItemType Directory -Path $d -Force | Out-Null
}

# Restrict DataDir ACL using locale-independent built-in SIDs (SYSTEM, Administrators) + RunnerUser
icacls $DataDir /inheritance:r | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "Failed to disable ACL inheritance on $DataDir (icacls exit code $LASTEXITCODE)"
}
icacls $DataDir /grant "*S-1-5-18:(OI)(CI)F" "*S-1-5-32-544:(OI)(CI)F" "${RunnerUser}:(OI)(CI)M" | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "Failed to grant ACL permissions on $DataDir (icacls exit code $LASTEXITCODE)"
}

# 3. Install pinned Chrome for Testing (from local archive or official endpoint)
$chromeExe = "$DataDir\cft\chrome.exe"
if (-not (Test-Path $chromeExe)) {
    if ($CftZipPath -and (Test-Path $CftZipPath)) {
        $tmpExtract = "$env:TEMP\cft-extract"
        Expand-Archive -Path $CftZipPath -DestinationPath $tmpExtract -Force
        $found = Get-ChildItem -Path $tmpExtract -Filter "chrome.exe" -Recurse | Select-Object -First 1
        if (-not $found) { throw "chrome.exe not found inside $CftZipPath" }
        Copy-Item -Path "$($found.DirectoryName)\*" -Destination "$DataDir\cft" -Recurse -Force
        Remove-Item -Path $tmpExtract -Recurse -Force
    } else {
        Write-Host "Install Chrome for Testing $CftVersion into $DataDir\cft\ (or pass -CftZipPath)."
    }
}

# 4. Copy optional private CA bundle
$caArg = @()
if ($CaBundlePath -and (Test-Path $CaBundlePath)) {
    $destCa = "$DataDir\certs\ca.crt"
    Copy-Item -Path $CaBundlePath -Destination $destCa -Force
    $caArg = @("--ca-bundle", $destCa)
}

# 5. Write runtime.yaml
$runtimeYaml = @"
max_instances: $MaxInstances
cpu_soft_limit_percent: 85.0
min_free_memory_mb: 2048
log_level: INFO
"@
Set-Content -Path "$DataDir\runtime.yaml" -Value $runtimeYaml -Encoding UTF8

# 6. Write runner wrapper script preserving InteractiveToken + DPAPI credential ownership
$caEnvLine = ""
if (Test-Path "$DataDir\certs\ca.crt") {
    $caEnvLine = "set RBP_WORKER_CA_BUNDLE_PATH=$DataDir\certs\ca.crt`r`n"
}
$runnerCmd = @"
@echo off
set RBP_WORKER_DATA_DIR=$DataDir
set RBP_WORKER_CHROME_PATH=$DataDir\cft\chrome.exe
set RBP_WORKER_PUBLIC_BASE_URL=$ControlApiUrl
set RBP_WORKER_CONTROL_WS_URL=$ControlWsUrl
set RBP_WORKER_TUNNEL_WS_URL=$TunnelWsUrl
${caEnvLine}rbp-worker run --data-dir "$DataDir"
"@
Set-Content -Path "$DataDir\run-worker.cmd" -Value $runnerCmd -Encoding ASCII

# 7. Register InteractiveToken Scheduled Task running as $RunnerUser (auto-restart on failure)
$taskName = "RBP-Browser-Worker"
$action = New-ScheduledTaskAction -Execute "cmd.exe" -Argument "/c `"$DataDir\run-worker.cmd`"" -WorkingDirectory $DataDir
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $RunnerUser
$principal = New-ScheduledTaskPrincipal -UserId $RunnerUser -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit (New-TimeSpan -Days 0)

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null

Write-Host "Registered Scheduled Task '$taskName' (InteractiveToken, RestartOnFailure)."
Write-Host "Next: Log on interactively as $RunnerUser (RDP) and run:"
Write-Host "  rbp-worker enroll --token <ENROLL_TOKEN> --api-url $ControlApiUrl --data-dir $DataDir $($caArg -join ' ')"
Write-Host "  Start-ScheduledTask -TaskName $taskName"
