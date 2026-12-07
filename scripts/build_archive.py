"""Build and verify the ZIP to extract into Home Assistant's config directory."""

import argparse
import json
import re
import zipfile
from pathlib import Path
from string import Formatter


ROOT = Path(__file__).resolve().parents[1]
DOMAIN = "netgear_ms108eup"
COMPONENT = Path("custom_components") / DOMAIN
REQUIRED = {
    "__init__.py",
    "config_flow.py",
    "sensor.py",
    "binary_sensor.py",
    "switch.py",
    "gs108tv3.py",
    "gs_snmp.py",
    "manifest.json",
    "strings.json",
    "translations/en.json",
}


def translation_fields(node, path=()):
    """Return all translation keys and the format arguments required at each."""
    if isinstance(node, dict):
        fields = {}
        for key, value in node.items():
            fields.update(translation_fields(value, (*path, key)))
        return fields
    if not isinstance(node, str) or not node.strip():
        raise ValueError(f"Expected a translation for {'.'.join(path)}")
    args = sorted(arg for _, arg, _, _ in Formatter().parse(node) if arg is not None)
    return {path: args}


def collect_files(root, tag=None):
    directory = root / COMPONENT
    files = sorted(
        [*directory.glob("*.py"), directory / "manifest.json", directory / "strings.json",
         *directory.glob("translations/*.json")],
        key=lambda path: path.relative_to(root).as_posix(),
    )
    names = {path.relative_to(directory).as_posix() for path in files if path.is_file()}
    if missing := REQUIRED - names:
        raise ValueError(f"Missing integration files: {', '.join(sorted(missing))}")

    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    version = manifest.get("version")
    if manifest.get("domain") != DOMAIN or not isinstance(version, str):
        raise ValueError("Invalid domain or missing version in manifest.json")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError(f"Expected a three-part release version, found {version!r}")
    if tag and tag != f"v{version}":
        raise ValueError(f"Release tag {tag} differs from manifest version {version}")

    strings = translation_fields(json.loads((directory / "strings.json").read_text(encoding="utf-8")))
    for path in directory.glob("translations/*.json"):
        translated = translation_fields(json.loads(path.read_text(encoding="utf-8")))
        if translated != strings:
            raise ValueError(f"Translation keys or placeholders differ in {path.name}")
    return version, files


def build(root=ROOT, tag=None):
    version, files = collect_files(root, tag)
    archive = root / "dist" / f"ha-netgear-ms108eup-v{version}.zip"
    archive.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive, "w") as package:
        for path in files:
            name = path.relative_to(root).as_posix()
            # ZipInfo's fixed 1980 timestamp and fixed permissions make builds reproducible.
            entry = zipfile.ZipInfo(name)
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            package.writestr(entry, path.read_bytes(), compress_type=zipfile.ZIP_DEFLATED)

    with zipfile.ZipFile(archive) as package:
        if package.testzip() is not None:
            raise ValueError("Archive failed its CRC check")
        if package.namelist() != [path.relative_to(root).as_posix() for path in files]:
            raise ValueError("Unexpected installation paths in the archive")
    return archive


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", help="Verify a release tag, for example v0.1.0")
    args = parser.parse_args()
    print(build(tag=args.tag))
