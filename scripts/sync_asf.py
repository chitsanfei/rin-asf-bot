#!/usr/bin/env python3
"""Sync the ArchiSteamFarm submodule and plugin build toolchain to ASF stable.

Design goals:
  * Only official, non-draft and non-prerelease ASF releases are eligible.
  * The submodule is pinned to the exact commit the stable tag points at.
  * .NET SDK, C# language version, target framework and NuGet dependencies
    mirror the values declared by the selected ASF source tree.
  * The operation is idempotent: unchanged files are not rewritten and the
    script reports ``changed=false`` when everything already matches.
  * No secrets are printed; GitHub API requests use GH_TOKEN/GITHUB_TOKEN when
    present (public read-only access otherwise).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple
from xml.etree.ElementTree import Element

from defusedxml import ElementTree as ET
from defusedxml.common import DefusedXmlException

DEFAULT_ASF_REPO = "JustArchiNET/ArchiSteamFarm"
DEFAULT_API_URL = "https://api.github.com"
MANIFEST_PATH = "asf-sync.json"
SYNC_BRANCH_PREFIX = "automation/asf-sync-"

# Tags such as 7.0.0.12; anything with a suffix (rc/beta/preview) is excluded.
STABLE_TAG_RE = re.compile(r"^[0-9]+(?:\.[0-9]+){1,3}$")
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")

# Package references that are expected to exist in ASF's Directory.Packages.props.
# Every PackageReference in the plugin csproj must be managed here; additional
# unmanaged references fail loudly instead of silently drifting from ASF.
MANAGED_PACKAGES = (
    "JetBrains.Annotations.Sources",
    "SteamKit2",
    "System.Composition.AttributedModel",
    "Microsoft.AspNetCore.OpenApi",
)


class SyncError(RuntimeError):
    """Raised when the repository or upstream state cannot be synced safely."""


# ---------------------------------------------------------------------------
# Release selection
# ---------------------------------------------------------------------------

def parse_version(tag: str) -> Tuple[int, ...]:
    if not STABLE_TAG_RE.fullmatch(tag):
        raise SyncError(f"Not a stable numeric ASF version tag: {tag!r}")
    return tuple(int(part) for part in tag.split("."))


def is_stable_release(release: dict) -> bool:
    if not isinstance(release, dict):
        return False
    if release.get("draft") is not False:
        return False
    if release.get("prerelease") is not False:
        return False
    tag = release.get("tag_name")
    return isinstance(tag, str) and bool(STABLE_TAG_RE.fullmatch(tag))


def select_stable_release(releases: Sequence[dict], requested_tag: Optional[str] = None) -> dict:
    """Pick the requested stable release or the newest stable release.

    Drafts and prereleases are always excluded, even when explicitly requested.
    """
    stable = [release for release in releases if is_stable_release(release)]
    if requested_tag:
        for release in releases:
            if release.get("tag_name") == requested_tag:
                if not is_stable_release(release):
                    raise SyncError(
                        f"Requested ASF tag {requested_tag!r} is a draft or prerelease; refusing to sync it"
                    )
                return release
        raise SyncError(f"Requested ASF tag {requested_tag!r} was not found in published stable releases")
    if not stable:
        raise SyncError("No published stable (non-draft, non-prerelease) ASF release was found")
    return max(stable, key=lambda release: parse_version(release["tag_name"]))


def api_get(url: str, token: Optional[str]) -> dict | list:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "rin-asf-bot-asf-sync",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")[:500]
        raise SyncError(f"GitHub API request failed ({error.code}) for {url}: {detail}") from error
    except urllib.error.URLError as error:
        raise SyncError(f"GitHub API request failed for {url}: {error.reason}") from error


def resolve_stable_release(api_url: str, asf_repo: str, token: Optional[str], requested_tag: Optional[str]) -> dict:
    if requested_tag:
        if not STABLE_TAG_RE.fullmatch(requested_tag):
            raise SyncError(f"Requested ASF tag {requested_tag!r} is not a plain numeric stable version")
        release = api_get(f"{api_url}/repos/{asf_repo}/releases/tags/{requested_tag}", token)
        if not is_stable_release(release) or release["tag_name"] != requested_tag:
            raise SyncError(
                f"Requested ASF tag {requested_tag!r} is a draft or prerelease; refusing to sync it"
            )
        return release
    # GitHub orders by creation date, not numeric version. Older pages can win.
    releases = []
    page = 1
    while True:
        batch = api_get(f"{api_url}/repos/{asf_repo}/releases?per_page=100&page={page}", token)
        if not isinstance(batch, list) or not all(isinstance(item, dict) for item in batch):
            raise SyncError(f"Unexpected GitHub releases response on page {page}")
        releases.extend(item for item in batch if is_stable_release(item))
        if len(batch) < 100:
            break
        page += 1
    return select_stable_release(releases)


def resolve_tag_commit(api_url: str, asf_repo: str, tag: str, token: Optional[str]) -> str:
    ref = api_get(f"{api_url}/repos/{asf_repo}/git/ref/tags/{tag}", token)
    target = ref.get("object") or {}
    for _ in range(3):
        object_type = target.get("type")
        sha = target.get("sha")
        if object_type == "commit" and isinstance(sha, str) and COMMIT_RE.fullmatch(sha):
            return sha
        if object_type == "tag" and isinstance(sha, str):
            tag_object = api_get(f"{api_url}/repos/{asf_repo}/git/tags/{sha}", token)
            target = tag_object.get("object") or {}
            continue
        raise SyncError(f"Unable to resolve tag {tag!r} to a commit (object type: {object_type!r})")
    raise SyncError(f"Tag {tag!r} points through too many indirections")


# ---------------------------------------------------------------------------
# ASF metadata parsing
# ---------------------------------------------------------------------------

def _local_name(element: Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _parse_props(path: Path) -> Element:
    try:
        return ET.parse(path, forbid_dtd=True, forbid_entities=True, forbid_external=True).getroot()
    except (ET.ParseError, DefusedXmlException) as error:
        raise SyncError(f"Invalid or disallowed XML in {path}") from error


def parse_asf_build_props(props_path: Path) -> Dict[str, str]:
    if not props_path.is_file():
        raise SyncError(f"Missing ASF build properties: {props_path}")
    root = _parse_props(props_path)
    values: Dict[str, str] = {}
    for element in root.iter():
        name = _local_name(element)
        if name in {"Version", "TargetFramework", "LangVersion"} and element.text and element.text.strip():
            values[name] = element.text.strip()
    missing = [key for key in ("Version", "TargetFramework", "LangVersion") if key not in values]
    if missing:
        raise SyncError(f"ASF Directory.Build.props is missing {', '.join(missing)}")
    if not re.fullmatch(r"net[0-9]+\.[0-9]+", values["TargetFramework"]):
        raise SyncError(f"Unsupported ASF target framework: {values['TargetFramework']!r}")
    if not re.fullmatch(r"preview|latest(?:Major)?|default|[0-9]+(?:\.[0-9]+)?", values["LangVersion"]):
        raise SyncError("Unsupported ASF LangVersion")
    return values


def parse_asf_packages(packages_path: Path) -> Dict[str, str]:
    if not packages_path.is_file():
        raise SyncError(f"Missing ASF package versions: {packages_path}")
    root = _parse_props(packages_path)
    packages: Dict[str, str] = {}
    for element in root.iter():
        if _local_name(element) != "PackageVersion":
            continue
        include = element.attrib.get("Include")
        version = element.attrib.get("Version")
        if include and version:
            packages[include] = version.strip()
    return packages


def sdk_series_for_tfm(target_framework: str) -> str:
    match = re.fullmatch(r"net(\d+)\.\d+", target_framework)
    if not match:
        raise SyncError(f"Cannot derive .NET SDK series from {target_framework!r}")
    return f"{match.group(1)}.0.x"


def sdk_version_for_tfm(target_framework: str) -> str:
    match = re.fullmatch(r"net(\d+)\.\d+", target_framework)
    if not match:
        raise SyncError(f"Cannot derive .NET SDK version from {target_framework!r}")
    return f"{match.group(1)}.0.100"


def parse_plugin_packages(csproj_text: str) -> Dict[str, str]:
    packages: Dict[str, str] = {}
    for tag in re.findall(r"<PackageReference\b[^>]*/>", csproj_text):
        include = re.search(r'Include="([^"]+)"', tag)
        version = re.search(r'Version="([^"]+)"', tag)
        if not include or not version:
            raise SyncError(f"Malformed PackageReference in plugin csproj: {tag}")
        packages[include.group(1)] = version.group(1)
    return packages


# ---------------------------------------------------------------------------
# Text transformations (pure functions, easy to test)
# ---------------------------------------------------------------------------

def update_csproj_text(text: str, target_framework: str, lang_version: str, asf_packages: Dict[str, str]) -> str:
    updated = re.sub(r"<TargetFramework>[^<]+</TargetFramework>", f"<TargetFramework>{target_framework}</TargetFramework>", text, count=1)
    if updated == text and f"<TargetFramework>{target_framework}</TargetFramework>" not in text:
        raise SyncError("Plugin csproj has no TargetFramework element")
    if re.search(r"<LangVersion>[^<]+</LangVersion>", updated):
        updated = re.sub(r"<LangVersion>[^<]+</LangVersion>", f"<LangVersion>{lang_version}</LangVersion>", updated, count=1)
    else:
        updated = re.sub(
            r"(<TargetFramework>[^<]+</TargetFramework>)",
            rf"\1\n\t\t<LangVersion>{lang_version}</LangVersion>",
            updated,
            count=1,
        )

    packages = parse_plugin_packages(updated)
    for package, current_version in packages.items():
        if package not in MANAGED_PACKAGES:
            raise SyncError(f"Unmanaged PackageReference {package!r} in plugin csproj; update scripts/sync_asf.py explicitly")
        if package not in asf_packages:
            raise SyncError(f"ASF Directory.Packages.props no longer pins {package!r}")
        desired = asf_packages[package]
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?", desired):
            raise SyncError(f"Expected a pinned version for {package!r}")
        pattern = re.compile(r'(<PackageReference\b[^>]*Include="' + re.escape(package) + r'"[^>]*Version=")([^"]+)(")')
        updated, count = pattern.subn(rf"\g<1>{desired}\g<3>", updated, count=1)
        if count != 1:
            raise SyncError(f"Unable to update PackageReference {package!r} (was {current_version})")
    return updated


def sdk_settings(target_framework: str) -> dict:
    return {
        "version": sdk_version_for_tfm(target_framework),
        "rollForward": "latestFeature",
        "allowPrerelease": False,
    }


def update_global_json_text(target_framework: str) -> str:
    return json.dumps({"sdk": sdk_settings(target_framework)}, indent=2) + "\n"


def update_langs_text(text: str, asf_tag: str) -> str:
    updated, count = re.subn(r'(VersionASF\s*=>\s*")[^"]*(")', rf"\g<1>{asf_tag}\g<2>", text, count=1)
    if count != 1:
        raise SyncError("Unable to find Langs.VersionASF")
    updated, count = re.subn(r"(ASF 版本：)[0-9][0-9.]*", rf"\g<1>{asf_tag}", updated)
    if count < 1:
        raise SyncError("Unable to find ASF version text in Langs.AboutMessage")
    return updated


def update_plugin_build_workflow_text(text: str, sdk_series: str) -> str:
    updated, count = re.subn(r"(?m)^(\s*dotnet-version:\s*)[^\s#]+", rf"\g<1>{sdk_series}", text, count=1)
    if count != 1:
        raise SyncError("Unable to find dotnet-version in plugin-build.yml")
    return updated


def _replace_workflow_scalar(text: str, key: str, value: str, path_label: str) -> str:
    pattern = re.compile(rf"(?m)^(?P<indent>[ \t]*{re.escape(key)}:[ \t]*)(?P<rest>.*)$")
    match = pattern.search(text)
    if not match:
        raise SyncError(f"Unable to find {key} in {path_label}")
    rest = match.group("rest").strip()
    prefix = f"{match.group('indent')}{value}"
    if rest in {"|", ">", "|-", ">-", "|+", ">+"}:
        block = re.compile(
            rf"(?m)^{re.escape(match.group('indent'))}{re.escape(rest)}[ \t]*\n(?:[ \t]+[^\n]*(?:\n|$))+"
        )
        updated, count = block.subn(f"{prefix}\n", text, count=1)
        if count != 1:
            raise SyncError(f"Unable to replace {key} block in {path_label}")
        return updated
    return text[: match.start()] + prefix + text[match.end() :]


def update_asf_build_workflow_text(text: str, target_framework: str, sdk_series: str) -> str:
    updated, count = re.subn(r"(?m)^(\s*TARGET_FRAMEWORK:\s*)\S+", rf"\g<1>{target_framework}", text, count=1)
    if count != 1:
        raise SyncError("Unable to find TARGET_FRAMEWORK in asf-build.yml")
    return _replace_workflow_scalar(updated, "DOTNET_VERSION", sdk_series, "asf-build.yml")


def update_test_csproj_text(text: str, target_framework: str) -> str:
    updated, count = re.subn(r"<TargetFramework>[^<]+</TargetFramework>", f"<TargetFramework>{target_framework}</TargetFramework>", text, count=1)
    if count != 1:
        raise SyncError("Unable to find TargetFramework in smoke test csproj")
    return updated


# ---------------------------------------------------------------------------
# Repository operations
# ---------------------------------------------------------------------------

def read_text_preserving_bom(path: Path) -> Tuple[str, bool]:
    raw = path.read_bytes()
    has_bom = raw.startswith(b"\xef\xbb\xbf")
    return raw.decode("utf-8-sig"), has_bom


def write_text_preserving_bom(path: Path, text: str, has_bom: bool) -> None:
    path.write_bytes((b"\xef\xbb\xbf" if has_bom else b"") + text.encode("utf-8"))


def run_git(args: Sequence[str], cwd: Path) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if result.returncode != 0:
        raise SyncError(f"git {' '.join(args)} failed ({result.returncode}): {result.stderr.strip()}")
    return result.stdout.strip()


def submodule_head(asf_dir: Path) -> str:
    return run_git(["rev-parse", "HEAD"], asf_dir)


def update_submodule(asf_dir: Path, tag: str, commit: str) -> bool:
    """Fetch and check out the exact commit for ``tag``. Returns True if HEAD moved."""
    if not asf_dir.is_dir():
        raise SyncError(f"Submodule directory does not exist: {asf_dir}")
    if submodule_head(asf_dir) == commit:
        return False
    try:
        run_git(["fetch", "--depth", "1", "origin", f"refs/tags/{tag}:refs/tags/{tag}"], asf_dir)
        resolved = run_git(["rev-parse", f"{tag}^{{commit}}"], asf_dir)
    except SyncError:
        run_git(["fetch", "--depth", "1", "origin", commit], asf_dir)
        resolved = run_git(["rev-parse", f"{commit}^{{commit}}"], asf_dir)
    if resolved != commit:
        raise SyncError(f"Tag {tag!r} resolved to {resolved}, expected {commit}")
    run_git(["checkout", "--detach", commit], asf_dir)
    actual = submodule_head(asf_dir)
    if actual != commit:
        raise SyncError(f"Submodule HEAD is {actual}, expected {commit}")
    return True


def load_manifest(repo: Path) -> Optional[dict]:
    manifest_path = repo / MANIFEST_PATH
    if not manifest_path.is_file():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def manifest_matches(repo: Path, tag: str, commit: str) -> bool:
    data = load_manifest(repo)
    if not data:
        return False
    return data.get("asfVersion") == tag and data.get("asfCommit") == commit


def gitlink_commit(repo: Path, submodule_rel_path: str) -> Optional[str]:
    result = subprocess.run(
        ["git", "ls-tree", "HEAD", "--", submodule_rel_path],
        cwd=str(repo),
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if result.returncode != 0:
        return None
    parts = result.stdout.strip().split()
    if len(parts) >= 3 and parts[0] == "160000" and COMMIT_RE.fullmatch(parts[2]):
        return parts[2]
    return None


def manifest_consistent_with_repo(repo: Path, manifest: dict, tag: str, commit: str) -> bool:
    """Check repo files still match the verified manifest without reading ASF sources."""
    if manifest.get("asfVersion") != tag or manifest.get("asfCommit") != commit:
        return False
    target_framework = manifest.get("targetFramework")
    packages = manifest.get("packages")
    if not isinstance(target_framework, str) or not isinstance(packages, dict):
        return False
    match = re.fullmatch(r"net(\d+)\.\d+", target_framework)
    if not match:
        return False
    sdk_series = f"{match.group(1)}.0.x"

    try:
        csproj = (repo / "rin-asf-bot/ArchiSteamFarm.CustomPlugins.Rin.csproj").read_text(encoding="utf-8-sig")
        global_json = json.loads((repo / "rin-asf-bot/global.json").read_text(encoding="utf-8"))
        langs = (repo / "rin-asf-bot/Localization/Langs.cs").read_text(encoding="utf-8-sig")
        plugin_build = (repo / ".github/workflows/plugin-build.yml").read_text(encoding="utf-8")
        asf_build = (repo / ".github/workflows/asf-build.yml").read_text(encoding="utf-8")
        test_csproj = (repo / "tests/RinBot.SmokeTests/RinBot.SmokeTests.csproj").read_text(encoding="utf-8-sig")
    except (OSError, json.JSONDecodeError):
        return False

    lang_version = manifest.get("langVersion")
    if not isinstance(lang_version, str) or not lang_version.strip():
        return False
    try:
        project = ET.fromstring(csproj, forbid_dtd=True)
    except (ET.ParseError, DefusedXmlException):
        return False
    if [e.text for e in project.iter("TargetFramework")] != [target_framework]:
        return False
    if [e.text for e in project.iter("LangVersion")] != [lang_version]:
        return False
    if parse_plugin_packages(csproj) != packages:
        return False
    sdk = global_json.get("sdk") if isinstance(global_json, dict) else None
    if not isinstance(sdk, dict) or sdk.get("allowPrerelease") is not False:
        return False
    if any(sdk.get(key) != value for key, value in sdk_settings(target_framework).items()):
        return False
    if not re.search(r'VersionASF\s*=>\s*"' + re.escape(tag) + r'"', langs):
        return False
    if not re.search(r"(?m)^\s*dotnet-version:\s*" + re.escape(sdk_series) + r"\s*$", plugin_build):
        return False
    if not re.search(r"(?m)^\s*TARGET_FRAMEWORK:\s*" + re.escape(target_framework) + r"\s*$", asf_build):
        return False
    if not re.search(r"(?m)^\s*DOTNET_VERSION:\s*" + re.escape(sdk_series) + r"\s*$", asf_build):
        return False
    if f"<TargetFramework>{target_framework}</TargetFramework>" not in test_csproj:
        return False
    return True


def ensure_submodule(repo: Path, submodule_rel_path: str) -> None:
    asf_dir = (repo / submodule_rel_path).resolve()
    if (asf_dir / ".git").exists():
        return
    run_git(["submodule", "update", "--init", "--depth", "1", "--", submodule_rel_path], repo)
    if not (asf_dir / ".git").exists():
        raise SyncError(f"Submodule {submodule_rel_path!r} is still not initialized")


def apply_repo_updates(repo: Path, asf_dir: Path, tag: str) -> Dict[str, object]:
    """Rewrite managed files from the checked-out ASF tree. Returns summary."""
    props = parse_asf_build_props(asf_dir / "Directory.Build.props")
    packages = parse_asf_packages(asf_dir / "Directory.Packages.props")
    if props["Version"] != tag:
        raise SyncError(f"Checked out ASF Directory.Build.props Version {props['Version']!r} != release tag {tag!r}")

    target_framework = props["TargetFramework"]
    lang_version = props["LangVersion"]
    sdk_series = sdk_series_for_tfm(target_framework)

    def update_csproj(text: str) -> str:
        return update_csproj_text(text, target_framework, lang_version, packages)

    def update_global(_: str) -> str:
        return update_global_json_text(target_framework)

    def update_langs(text: str) -> str:
        return update_langs_text(text, tag)

    def update_plugin_build(text: str) -> str:
        return update_plugin_build_workflow_text(text, sdk_series)

    def update_asf_build(text: str) -> str:
        return update_asf_build_workflow_text(text, target_framework, sdk_series)

    def update_test_csproj(text: str) -> str:
        return update_test_csproj_text(text, target_framework)

    transforms: List[Tuple[Path, Callable[[str], str]]] = [
        (repo / "rin-asf-bot/ArchiSteamFarm.CustomPlugins.Rin.csproj", update_csproj),
        (repo / "rin-asf-bot/global.json", update_global),
        (repo / "rin-asf-bot/Localization/Langs.cs", update_langs),
        (repo / ".github/workflows/plugin-build.yml", update_plugin_build),
        (repo / ".github/workflows/asf-build.yml", update_asf_build),
        (repo / "tests/RinBot.SmokeTests/RinBot.SmokeTests.csproj", update_test_csproj),
    ]

    changed_paths: List[str] = []
    for path, transform in transforms:
        if not path.is_file():
            raise SyncError(f"Required managed file is missing: {path}")
        original, has_bom = read_text_preserving_bom(path)
        updated = transform(original)
        if updated != original:
            write_text_preserving_bom(path, updated, has_bom)
            changed_paths.append(path.relative_to(repo).as_posix())

    return {
        "target_framework": target_framework,
        "lang_version": lang_version,
        "sdk_series": sdk_series,
        "changed_paths": changed_paths,
    }


def write_github_output(path: str, values: Dict[str, str]) -> None:
    with open(path, "a", encoding="utf-8") as handle:
        for key, value in values.items():
            if "\n" in value or "\r" in value:
                raise SyncError(f"GitHub output value for {key} contains a newline")
            handle.write(f"{key}={value}\n")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=".", help="Repository root")
    parser.add_argument("--asf-dir", default="ArchiSteamFarm", help="ASF submodule path (relative to repo)")
    parser.add_argument("--requested-tag", default="", help="Exact stable ASF tag to sync (empty = latest stable)")
    parser.add_argument("--api-url", default=DEFAULT_API_URL)
    parser.add_argument("--asf-repo", default=DEFAULT_ASF_REPO)
    parser.add_argument("--github-output", default="", help="Append step outputs to this file")
    args = parser.parse_args(argv)

    repo = Path(args.repo).resolve()
    asf_dir = (repo / args.asf_dir).resolve()
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    requested_tag = args.requested_tag.strip() or None

    release = resolve_stable_release(args.api_url, args.asf_repo, token, requested_tag)
    tag = release["tag_name"]
    commit = resolve_tag_commit(args.api_url, args.asf_repo, tag, token)

    submodule_rel = os.path.relpath(asf_dir, repo)
    manifest = load_manifest(repo)
    current_gitlink = gitlink_commit(repo, submodule_rel)
    branch = f"{SYNC_BRANCH_PREFIX}{tag}"

    # Cheap path: the pinned submodule commit, manifest and managed files already
    # match this stable release. Avoid cloning/checking out the ASF submodule.
    if current_gitlink == commit and manifest is not None and manifest_consistent_with_repo(repo, manifest, tag, commit):
        print(f"ASF stable release: {tag} ({commit})")
        print("Repository already synced and manifest verified; nothing to do.")
        print("changed=false")
        if args.github_output:
            write_github_output(
                args.github_output,
                {
                    "asf_tag": tag,
                    "asf_commit": commit,
                    "target_framework": str(manifest["targetFramework"]),
                    "lang_version": str(manifest.get("langVersion", "")),
                    "sdk_version": sdk_series_for_tfm(str(manifest["targetFramework"])),
                    "changed": "false",
                    "branch": branch,
                },
            )
        return 0

    ensure_submodule(repo, submodule_rel)
    initial_head = submodule_head(asf_dir)
    submodule_changed = update_submodule(asf_dir, tag, commit)
    summary = apply_repo_updates(repo, asf_dir, tag)
    changed_paths = summary["changed_paths"]
    manifest_ok = manifest_matches(repo, tag, commit) and manifest is not None and manifest_consistent_with_repo(repo, manifest, tag, commit)
    changed = bool(current_gitlink != commit or submodule_changed or changed_paths or not manifest_ok)

    print(f"ASF stable release: {tag} ({commit})")
    print(f"Submodule: {initial_head} -> {commit} (changed={submodule_changed})")
    print(f"Target framework: {summary['target_framework']}; LangVersion: {summary['lang_version']}; SDK series: {summary['sdk_series']}")
    print(f"Updated files: {', '.join(changed_paths) if changed_paths else '(none)'}")
    print(f"Manifest verified for this release: {manifest_ok}")
    print(f"changed={'true' if changed else 'false'}")

    if args.github_output:
        metadata = {
            "schema": 1,
            "asfVersion": tag,
            "asfCommit": commit,
            "targetFramework": summary["target_framework"],
            "langVersion": summary["lang_version"],
            "packages": parse_plugin_packages(
                (repo / "rin-asf-bot/ArchiSteamFarm.CustomPlugins.Rin.csproj").read_text(encoding="utf-8-sig")
            ),
        }
        write_github_output(
            args.github_output,
            {
                "metadata": json.dumps(metadata, separators=(",", ":")),
                "asf_tag": tag,
                "asf_commit": commit,
                "target_framework": str(summary["target_framework"]),
                "lang_version": str(summary["lang_version"]),
                "sdk_version": str(summary["sdk_series"]),
                "changed": "true" if changed else "false",
                "branch": branch,
            },
        )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SyncError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        raise SystemExit(1)
