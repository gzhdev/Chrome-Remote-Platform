"""Launch Chrome for Testing (CfT) with dynamic loopback CDP port and verify /json/version."""

from __future__ import annotations

import json
import subprocess
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path


_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


@dataclass
class LaunchedBrowser:
    process: subprocess.Popen[bytes]
    port: int
    ws_url: str
    user_data_dir: Path
    version: str


def find_cft_executable(poc_dir: Path | None = None, chrome_exe: Path | None = None) -> tuple[Path, str]:
    if chrome_exe is not None:
        if not chrome_exe.exists():
            raise FileNotFoundError(f"Chrome executable not found: {chrome_exe}")
        return chrome_exe, "custom"
    if poc_dir is None:
        poc_dir = Path(__file__).resolve().parent
    cft_root = poc_dir / ".cft"
    version_file = cft_root / "CURRENT_VERSION.txt"
    if not version_file.exists():
        raise FileNotFoundError(f"CfT not installed: missing {version_file}. Run poc/install_cft.py first.")
    version = version_file.read_text(encoding="utf-8").strip()
    exe = cft_root / f"chrome-win64-{version}" / "chrome-win64" / "chrome.exe"
    if not exe.exists():
        raise FileNotFoundError(f"CfT executable not found: {exe}")
    return exe, version


def launch_cft(
    profile_dir: Path,
    *,
    poc_dir: Path | None = None,
    chrome_exe: Path | None = None,
    headless: bool = False,
    start_timeout: float = 20.0,
) -> LaunchedBrowser:
    exe, version = find_cft_executable(poc_dir, chrome_exe=chrome_exe)
    profile_dir = profile_dir.resolve()
    profile_dir.mkdir(parents=True, exist_ok=True)
    active_port_file = profile_dir / "DevToolsActivePort"
    active_port_file.unlink(missing_ok=True)

    args = [
        str(exe),
        f"--user-data-dir={profile_dir}",
        "--remote-debugging-port=0",
        "--remote-debugging-address=127.0.0.1",
        "--no-first-run",
        "--no-default-browser-check",
        "--window-size=1280,900",
        "--disable-features=Translate",
        "about:blank",
    ]
    if headless:
        args.insert(-1, "--headless=new")

    proc = subprocess.Popen(
        args,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    deadline = time.monotonic() + start_timeout
    port: int | None = None
    ws_path: str | None = None
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"CfT exited prematurely with code {proc.returncode}")
        if active_port_file.exists():
            lines = active_port_file.read_text(encoding="utf-8").splitlines()
            if len(lines) >= 2 and lines[0].strip().isdigit():
                port = int(lines[0].strip())
                ws_path = lines[1].strip()
                break
        time.sleep(0.1)

    if port is None or ws_path is None:
        proc.kill()
        raise TimeoutError(f"Timed out waiting for DevToolsActivePort in {profile_dir}")

    expected_ws = f"ws://127.0.0.1:{port}{ws_path}"
    version_url = f"http://127.0.0.1:{port}/json/version"
    verified = False
    while time.monotonic() < deadline:
        try:
            with _NO_PROXY_OPENER.open(version_url, timeout=2.0) as resp:
                info = json.loads(resp.read().decode("utf-8"))
                if info.get("webSocketDebuggerUrl") == expected_ws:
                    verified = True
                    break
        except Exception:
            time.sleep(0.1)

    if not verified:
        proc.kill()
        raise RuntimeError(f"Failed to verify /json/version against {expected_ws}")

    return LaunchedBrowser(
        process=proc,
        port=port,
        ws_url=expected_ws,
        user_data_dir=profile_dir,
        version=version,
    )
