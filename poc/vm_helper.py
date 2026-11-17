"""Shared VMware vmrun helpers for running PoC-2 and PoC-4 on Windows VM 192.168.123.128."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

VMRUN = r"C:\Program Files\VMware\VMware Workstation\vmrun.exe"
DEFAULT_VMX = r"C:\Users\devman\Documents\vms\machines\Windows 10 x64\Windows 10 x64.vmx"
DEFAULT_USER = "devman"
DEFAULT_PASS = "0000"


class VMClient:
    def __init__(self, vmx: str = DEFAULT_VMX, user: str = DEFAULT_USER, password: str = DEFAULT_PASS) -> None:
        self.vmx = vmx
        self.user = user
        self.password = password

    def _base(self) -> list[str]:
        return [VMRUN, "-T", "ws", "-gu", self.user, "-gp", self.password]

    def copy_to_guest(self, host_path: Path, guest_path: str) -> None:
        subprocess.run(
            [*self._base(), "CopyFileFromHostToGuest", self.vmx, str(host_path.resolve()), guest_path],
            check=True,
        )

    def copy_from_guest(self, guest_path: str, host_path: Path) -> None:
        host_path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [*self._base(), "CopyFileFromGuestToHost", self.vmx, guest_path, str(host_path.resolve())],
            check=True,
        )

    def run_cmd(self, program: str, args: str, *, wait: bool = True, interactive: bool = False) -> int:
        flags: list[str] = []
        if not wait:
            flags.append("-noWait")
        if interactive:
            flags.append("-interactive")
        res = subprocess.run(
            [*self._base(), "runProgramInGuest", self.vmx, *flags, program, args],
            capture_output=True,
            text=True,
            check=False,
        )
        return res.returncode

    def run_ps(self, ps_script: str, host_tmp_dir: Path, name: str = "task", *, interactive: bool = False) -> str:
        host_tmp_dir.mkdir(parents=True, exist_ok=True)
        local_ps = host_tmp_dir / f"{name}.ps1"
        local_log = host_tmp_dir / f"{name}.log"
        local_ps.write_text(ps_script, encoding="utf-8-sig")

        guest_ps = rf"C:\Windows\Temp\rbp_{name}.ps1"
        guest_log = rf"C:\Windows\Temp\rbp_{name}.log"
        self.copy_to_guest(local_ps, guest_ps)
        rc = self.run_cmd(
            r"C:\Windows\System32\cmd.exe",
            rf'/c powershell -NoProfile -ExecutionPolicy Bypass -File "{guest_ps}" > "{guest_log}" 2>&1',
            wait=True,
            interactive=interactive,
        )
        try:
            self.copy_from_guest(guest_log, local_log)
            output = local_log.read_text(encoding="utf-8", errors="replace")
        except Exception:
            output = ""
        if rc != 0:
            raise RuntimeError(f"Guest PS {name} failed rc={rc}:\n{output}")
        return output

    def ensure_poc_bundle(self, poc_dir: Path) -> None:
        runtime = poc_dir / ".runtime"
        self.run_cmd(
            r"C:\Windows\System32\cmd.exe",
            r"/c if not exist C:\RBP-PoC mkdir C:\RBP-PoC && if not exist C:\RBP-PoC\certs mkdir C:\RBP-PoC\certs",
        )
        uv_exe = Path(r"C:\Users\devman\.local\bin\uv.exe")
        cft_zip = runtime / "cft.zip"

        # Check if already provisioned
        chk = self.run_ps(
            """
$hasPy = Test-Path 'C:\\RBP-PoC\\.venv\\Scripts\\python.exe'
$hasWs = $false
if ($hasPy) {
    & 'C:\\RBP-PoC\\.venv\\Scripts\\python.exe' -c "import websockets" 2>$null
    if ($LASTEXITCODE -eq 0) { $hasWs = $true }
}
$hasCft = Test-Path 'C:\\RBP-PoC\\.cft\\CURRENT_VERSION.txt'
Write-Output "READY=$($hasPy -and $hasWs -and $hasCft)"
""",
            runtime,
            "check_bundle",
        )
        self.copy_to_guest(poc_dir / "node_forwarder.py", r"C:\RBP-PoC\node_forwarder.py")
        self.copy_to_guest(poc_dir / "cft_launcher.py", r"C:\RBP-PoC\cft_launcher.py")
        self.copy_to_guest(poc_dir / "certs" / "ca.crt", r"C:\RBP-PoC\certs\ca.crt")

        if "READY=True" in chk:
            return

        self.copy_to_guest(uv_exe, r"C:\RBP-PoC\uv.exe")
        self.copy_to_guest(runtime / "vm_pyproject.toml", r"C:\RBP-PoC\pyproject.toml")
        if not cft_zip.exists():
            raise FileNotFoundError(f"Missing {cft_zip}")

        # Copy cft.zip only if not already extracted
        has_cft = self.run_ps(
            "Write-Output \"CFT=$(Test-Path 'C:\\RBP-PoC\\.cft\\CURRENT_VERSION.txt')\"",
            runtime,
            "check_cft",
        )
        if "CFT=False" in has_cft:
            self.copy_to_guest(cft_zip, r"C:\RBP-PoC\cft.zip")

        self.run_ps(
            """
Set-Location C:\\RBP-PoC
if (-not (Test-Path 'C:\\RBP-PoC\\.cft\\CURRENT_VERSION.txt')) {
    New-Item -ItemType Directory -Force 'C:\\RBP-PoC\\.cft' | Out-Null
    Expand-Archive -Path 'C:\\RBP-PoC\\cft.zip' -DestinationPath 'C:\\RBP-PoC\\.cft' -Force
}
Remove-Item -Recurse -Force 'C:\\RBP-PoC\\.venv' -ErrorAction SilentlyContinue
& 'C:\\RBP-PoC\\uv.exe' sync --python 3.13 --default-index https://pypi.tuna.tsinghua.edu.cn/simple
""",
            runtime,
            "install_bundle",
        )
