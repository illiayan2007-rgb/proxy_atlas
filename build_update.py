"""Publisher utility: build a local manifest-based UPDATE package for future releases.

Usage: python build_update.py 1.5.1 1.5.0
Change code and release notes *before* generating the package. This utility
is not a trust/signature mechanism; publish ZIP SHA-256 through a trusted channel.
"""
import hashlib
import json
import sys
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

import local_updater


def main(argv):
    if len(argv) != 3:
        raise SystemExit("Usage: python build_update.py NEW_VERSION MIN_VERSION")
    _, new, minimum = argv
    if not local_updater.version_tuple(minimum) < local_updater.version_tuple(new):
        raise SystemExit("New version must be greater than minimum version")
    root = Path(__file__).resolve().parent
    files = {}
    for name in ("proxy_atlas.py", "README.txt", "CHANGELOG.txt", "assets/proxy_atlas.ico", "assets/proxy_atlas_tray.png"):
        content = (root / name).read_bytes()
        files[name] = content
    manifest = {"version": new, "min_version": minimum,
                "files": {k: hashlib.sha256(v).hexdigest() for k, v in files.items()}}
    output_dir = root / "release"
    output_dir.mkdir(exist_ok=True)
    output = output_dir / f"ProxyAtlas_Update_{new}.zip"
    if output.exists():
        raise SystemExit("Package already exists; remove the previous file before rebuilding")
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False))
        for name, content in files.items():
            archive.writestr(name, content)
    print("Package:", output)
    print("SHA-256 ZIP:", hashlib.sha256(output.read_bytes()).hexdigest())


if __name__ == "__main__":
    main(sys.argv)
