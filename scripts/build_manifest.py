#!/usr/bin/env python3
"""Verify a successful plugin build and record a deterministic sync manifest.

The manifest (asf-sync.json) is committed together with the synced submodule
and toolchain configuration. It records exactly which ASF stable release,
.NET SDK, target framework and package versions were compiled and the SHA-256
of the plugin assembly that was verified by the sync workflow. Actual build
artifacts are uploaded as workflow artifacts and are intentionally not
committed to the repository.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Dict, Optional, Sequence

import sync_asf
from verified_manifest import artifact_paths


class ManifestError(RuntimeError):
    pass


def verify_repo_state(repo: Path, asf_dir: Path, tag: str, commit: str, target_framework: str, packages: Dict[str, str]) -> Dict[str, str]:
    head = sync_asf.submodule_head(asf_dir)
    if head != commit:
        raise ManifestError(f"ASF submodule HEAD {head} does not match expected commit {commit}")

    props = sync_asf.parse_asf_build_props(asf_dir / "Directory.Build.props")
    if props["Version"] != tag:
        raise ManifestError(f"ASF source version {props['Version']!r} does not match tag {tag!r}")
    if props["TargetFramework"] != target_framework:
        raise ManifestError(f"ASF target framework {props['TargetFramework']!r} does not match plugin {target_framework!r}")

    asf_packages = sync_asf.parse_asf_packages(asf_dir / "Directory.Packages.props")
    csproj_path = repo / "rin-asf-bot/ArchiSteamFarm.CustomPlugins.Rin.csproj"
    csproj_text = csproj_path.read_text(encoding="utf-8-sig")
    plugin_packages = sync_asf.parse_plugin_packages(csproj_text)

    expected_packages = {name: asf_packages[name] for name in sync_asf.MANAGED_PACKAGES if name in plugin_packages}
    if plugin_packages != expected_packages:
        raise ManifestError(
            f"Plugin package versions {plugin_packages!r} are not aligned with ASF central versions {expected_packages!r}"
        )
    if f"<TargetFramework>{target_framework}</TargetFramework>" not in csproj_text:
        raise ManifestError("Plugin csproj TargetFramework is not aligned with ASF")
    if not sync_asf.manifest_consistent_with_repo(repo, {
        "asfVersion": tag, "asfCommit": commit, "targetFramework": target_framework,
        "langVersion": props["LangVersion"], "packages": plugin_packages,
    }, tag, commit):
        raise ManifestError("Repository toolchain is not aligned with ASF")
    return props


def find_plugin_artifacts(repo: Path, target_framework: str) -> tuple[Path, Path]:
    paths = artifact_paths(target_framework)
    plugin_dll = repo / paths["plugin"]
    asf_dll = repo / paths["asf"]
    if not plugin_dll.is_file() or plugin_dll.stat().st_size < 4096:
        raise ManifestError(f"Plugin assembly missing or suspiciously small: {plugin_dll}")
    if not asf_dll.is_file() or asf_dll.stat().st_size < 4096:
        raise ManifestError(f"ASF assembly missing or suspiciously small: {asf_dll}")
    return plugin_dll, asf_dll


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_manifest(repo: Path, asf_dir: Path, tag: str, commit: str, dotnet_version: str, configuration: str = "Release") -> dict:
    csproj_path = repo / "rin-asf-bot/ArchiSteamFarm.CustomPlugins.Rin.csproj"
    csproj_text = csproj_path.read_text(encoding="utf-8-sig")
    plugin_packages = sync_asf.parse_plugin_packages(csproj_text)
    props = sync_asf.parse_asf_build_props(asf_dir / "Directory.Build.props")
    target_framework = props["TargetFramework"]
    if configuration != "Release":
        raise ManifestError("Only Release builds are recorded in the sync manifest")

    verify_repo_state(repo, asf_dir, tag, commit, target_framework, plugin_packages)
    plugin_dll, asf_dll = find_plugin_artifacts(repo, target_framework)

    manifest = {
        "schema": 1,
        "asfVersion": tag,
        "asfCommit": commit,
        "targetFramework": target_framework,
        "langVersion": props["LangVersion"],
        "dotnetSdk": dotnet_version,
        "packages": {name: plugin_packages[name] for name in sorted(plugin_packages)},
        "verifiedArtifacts": {
            "plugin": {
                "file": plugin_dll.name,
                "path": plugin_dll.relative_to(repo).as_posix(),
                "sha256": sha256_file(plugin_dll),
                "size": plugin_dll.stat().st_size,
            },
            "asf": {
                "file": asf_dll.name,
                "path": asf_dll.relative_to(repo).as_posix(),
                "sha256": sha256_file(asf_dll),
                "size": asf_dll.stat().st_size,
            },
        },
    }
    return manifest


def write_manifest(repo: Path, manifest: dict) -> bool:
    path = repo / sync_asf.MANIFEST_PATH
    content = json.dumps(manifest, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    if path.is_file() and path.read_text(encoding="utf-8") == content:
        return False
    path.write_bytes(content.encode("utf-8"))
    return True


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=".")
    parser.add_argument("--asf-dir", default="ArchiSteamFarm")
    parser.add_argument("--asf-tag", required=True)
    parser.add_argument("--asf-commit", required=True)
    parser.add_argument("--dotnet-version", required=True)
    parser.add_argument("--configuration", default="Release")
    args = parser.parse_args(argv)

    repo = Path(args.repo).resolve()
    asf_dir = (repo / args.asf_dir).resolve()
    manifest = build_manifest(repo, asf_dir, args.asf_tag, args.asf_commit, args.dotnet_version, args.configuration)
    changed = write_manifest(repo, manifest)
    print(f"Manifest {'written' if changed else 'unchanged'}: {repo / sync_asf.MANIFEST_PATH}")
    print(f"ASF: {manifest['asfVersion']} ({manifest['asfCommit']}), TFM: {manifest['targetFramework']}, SDK: {manifest['dotnetSdk']}")
    print(f"Plugin artifact SHA-256: {manifest['verifiedArtifacts']['plugin']['sha256']}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (sync_asf.SyncError, ManifestError, OSError, subprocess.CalledProcessError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        raise SystemExit(1)
