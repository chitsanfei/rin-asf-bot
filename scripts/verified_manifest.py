"""Reconstruct the manifest using trusted inputs and only typed build measurements."""

import json
import os
import re
from pathlib import Path


def artifact_paths(framework: str) -> dict[str, str]:
    return {
        "plugin": f"rin-asf-bot/bin/Release/{framework}/ArchiSteamFarm.CustomPlugins.Rin.dll",
        "asf": f"ArchiSteamFarm/ArchiSteamFarm/bin/Release/{framework}/ArchiSteamFarm.dll",
    }


def validate_manifest(expected: dict, reported: dict) -> dict:
    framework = expected["targetFramework"]
    sdk = reported["dotnetSdk"]
    if not re.fullmatch(re.escape(framework.removeprefix("net")) + r"\.[1-9][0-9]{2}", sdk):
        raise ValueError("Unexpected .NET SDK version")
    artifacts = {}
    for key, path in artifact_paths(framework).items():
        item = reported["verifiedArtifacts"][key]
        size, digest = item["size"], item["sha256"]
        if type(size) is not int or not 4096 <= size <= 2**31:
            raise ValueError(f"Invalid {key} artifact size")
        if not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ValueError(f"Invalid {key} artifact digest")
        artifacts[key] = {"file": Path(path).name, "path": path, "size": size, "sha256": digest}
    manifest = {**expected, "dotnetSdk": sdk, "verifiedArtifacts": artifacts}
    if reported != manifest:
        raise ValueError("Build manifest does not match the prepared update")
    return manifest


if __name__ == "__main__":
    manifest = validate_manifest(json.loads(os.environ["EXPECTED"]), json.loads(os.environ["REPORTED"]))
    Path("asf-sync.json").write_bytes((json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"))
