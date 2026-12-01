# Windows Browser Service Node Setup Guide

## 1. Prerequisites

- **OS:** Windows 10 x64 or Windows 11 x64 with interactive desktop login (RDP / Console).
- **Network:** Only **outbound HTTPS / WSS (TCP 443)** to the central platform is required. **All inbound ports on the Windows VM MAY remain blocked.**
- **Python / Runtime:** `uv` and the workspace wheel / `rbp-windows-worker` package installed on `PATH`, plus pinned **Chrome for Testing `157.0.8103.78`**.

> [!IMPORTANT]
> The worker **must not** run as a Session 0 Windows Service (`LocalSystem`). Visible Chrome instances and DPAPI user-scoped encryption (`node-credential.bin`) require an **InteractiveToken** scheduled task inside an active user logon session.

## 2. Automated Installation

Run PowerShell as Administrator:

```powershell
.\deploy\windows\install-worker.ps1 `
  -ControlApiUrl "https://browser.example.com" `
  -ControlWsUrl "wss://browser.example.com/ws/v1/nodes/control" `
  -EnrollToken "<ONE_TIME_ENROLL_TOKEN>" `
  -CftZipPath "C:\Downloads\chrome-win64-157.0.8103.78.zip" `
  -CaBundlePath "C:\Downloads\rbp-ca.crt" `
  -MaxInstances 4
```

This creates:
- Low-privilege local user `browser-runner` (or specified `-RunnerUser`).
- Locked-down directory structure under `C:\RBP-Worker\{cft,profiles,downloads,logs,certs}` (`icacls` restricted to `SYSTEM`, `Administrators`, and `browser-runner`).
- Hot-reloadable `C:\RBP-Worker\runtime.yaml`.
- Scheduled Task `RBP-Browser-Worker` (`LogonType Interactive`, `RunLevel Limited`, automatic 1-minute restart on crash).

## 3. Enrollment & DPAPI Credential Binding

Log in interactively (e.g. via RDP) as `browser-runner` so the DPAPI credential is bound to that user account:

```powershell
rbp-worker enroll `
  --token "<ONE_TIME_ENROLL_TOKEN>" `
  --api-url "https://browser.example.com" `
  --data-dir "C:\RBP-Worker" `
  --ca-bundle "C:\RBP-Worker\certs\ca.crt"

Start-ScheduledTask -TaskName "RBP-Browser-Worker"
```

Verify the node is `ONLINE` via the central Admin API or console:

```bash
curl -H "Authorization: Bearer $ADMIN_KEY" https://browser.example.com/api/v1/nodes
```

## 3.5 Pre-Deployment Node Benchmark & Auto-Configuration

Before putting a new Windows node into production, run the deployment benchmark tool to measure real Chrome startup latency, CDP page/screenshot latency, process-tree RSS memory per browser, and CPU headroom, and automatically emit recommended `runtime.yaml` + central policy settings:

```powershell
# Using installed CLI:
rbp-worker benchmark --data-dir "C:\RBP-Worker" --chrome-path "C:\RBP-Worker\cft\chrome.exe" `
  --write-runtime-yaml "C:\RBP-Worker\runtime.yaml" `
  --report-out "C:\RBP-Worker\logs\benchmark-report.md"

# Or directly from a repository checkout:
uv run python deploy\scripts\benchmark-worker.py `
  --chrome-path "C:\RBP-Worker\cft\chrome.exe" `
  --write-runtime-yaml "C:\RBP-Worker\runtime.yaml" `
  --json-out "C:\RBP-Worker\logs\benchmark-report.json"
```

Apply the printed `control_plane_policy` JSON (`policy_max_instances`, `cpu_soft_limit_percent`, `min_free_memory_mb`) in the Admin Console **Nodes -> Policy** panel or via `PATCH /api/v1/nodes/{node_id}/policy`.

## 4. Disconnecting RDP Safely

To preserve the interactive desktop session when closing RDP, disconnect rather than signing out (closing the RDP client window or running `tscon` / `tsdiscon` keeps Chrome visible and responsive). Signing out or rebooting stops all Chrome instances cleanly; on next login, the worker reconciles and reports a clean empty snapshot.
