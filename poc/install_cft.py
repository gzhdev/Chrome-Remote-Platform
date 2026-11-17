"""Download and extract Chrome for Testing (Stable win64) into poc/.cft/."""

from __future__ import annotations

import json
import urllib.request
import zipfile
from pathlib import Path

CFT_JSON_URL = (
    "https://googlechromelabs.github.io/chrome-for-testing/"
    "last-known-good-versions-with-downloads.json"
)


def main() -> None:
    poc_dir = Path(__file__).resolve().parent
    cft_root = poc_dir / ".cft"
    cft_root.mkdir(parents=True, exist_ok=True)

    with urllib.request.urlopen(CFT_JSON_URL, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    stable = data["channels"]["Stable"]
    version = stable["version"]
    downloads = stable["downloads"]["chrome"]
    win64 = next(item for item in downloads if item["platform"] == "win64")
    url = win64["url"]

    target_dir = cft_root / f"chrome-win64-{version}"
    chrome_exe = target_dir / "chrome-win64" / "chrome.exe"
    if chrome_exe.exists():
        print(f"CfT already installed: {chrome_exe} (version={version})")
        (cft_root / "CURRENT_VERSION.txt").write_text(version, encoding="utf-8")
        return

    zip_path = cft_root / f"chrome-win64-{version}.zip"
    print(f"Downloading Chrome for Testing {version} from {url} ...")
    urllib.request.urlretrieve(url, zip_path)
    print(f"Extracting {zip_path} ...")
    with zipfile.ZipFile(zip_path, "r") as zf:
        zf.extractall(target_dir)
    zip_path.unlink(missing_ok=True)
    (cft_root / "CURRENT_VERSION.txt").write_text(version, encoding="utf-8")
    print(f"Installed CfT {version} at {chrome_exe}")


if __name__ == "__main__":
    main()
