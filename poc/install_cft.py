"""Download and extract Chrome for Testing (Stable win64) into poc/.cft/."""

from __future__ import annotations

import argparse
import json
import urllib.request
import zipfile
from pathlib import Path

CFT_JSON_URL = (
    "https://googlechromelabs.github.io/chrome-for-testing/"
    "last-known-good-versions-with-downloads.json"
)
PINNED_CFT_VERSION = "157.0.8103.78"


def _resolve_url(version_arg: str | None) -> tuple[str, str]:
    if version_arg:
        return (
            version_arg,
            f"https://storage.googleapis.com/chrome-for-testing-public/{version_arg}/win64/chrome-win64.zip",
        )
    with urllib.request.urlopen(CFT_JSON_URL, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    stable = data["channels"]["Stable"]
    version = str(stable["version"])
    downloads = stable["downloads"]["chrome"]
    win64 = next(item for item in downloads if item["platform"] == "win64")
    return version, str(win64["url"])


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Download and extract Chrome for Testing (win64).")
    parser.add_argument(
        "--version",
        default=None,
        help=f"Optional pinned CfT version (e.g. {PINNED_CFT_VERSION}); defaults to current Stable.",
    )
    args = parser.parse_args(argv)

    poc_dir = Path(__file__).resolve().parent
    cft_root = poc_dir / ".cft"
    cft_root.mkdir(parents=True, exist_ok=True)

    version, url = _resolve_url(args.version)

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
