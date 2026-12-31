#!/usr/bin/env python3
"""Unit tests for scripts/sync_asf.py (no network, no .NET SDK required)."""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = SCRIPTS_DIR.parent
sys.path.insert(0, str(SCRIPTS_DIR))

import sync_asf  # noqa: E402
import verified_manifest  # noqa: E402


class ReleaseSelectionTests(unittest.TestCase):
	def test_paginated_stables_are_compared_by_version_across_pages(self) -> None:
		preview = {"tag_name": "7.0.1.1", "draft": False, "prerelease": True}
		stable = {"tag_name": "7.0.0.12", "draft": False, "prerelease": False}
		pages = [[preview] * 100, [preview] * 99 + [dict(stable, tag_name="7.0.0.9")], [stable]]
		with mock.patch.object(sync_asf, "api_get", side_effect=pages) as get:
			self.assertEqual(sync_asf.resolve_stable_release("https://api", "o/r", None, None), stable)
			self.assertEqual(get.call_args_list, [
				mock.call(f"https://api/repos/o/r/releases?per_page=100&page={n}", None) for n in (1, 2, 3)
			])

	def test_full_page_requires_a_valid_following_page(self) -> None:
		stable = {"tag_name": "7.0.0.12", "draft": False, "prerelease": False}
		with mock.patch.object(sync_asf, "api_get", side_effect=[[stable] * 100, []]):
			self.assertEqual(sync_asf.resolve_stable_release("https://api", "o/r", None, None), stable)
		with mock.patch.object(sync_asf, "api_get", side_effect=[[stable] * 100, {}]):
			with self.assertRaises(sync_asf.SyncError):
				sync_asf.resolve_stable_release("https://api", "o/r", None, None)

	def test_requested_tag_never_scans_pages(self) -> None:
		release = {"tag_name": "7.0.0.12", "draft": False, "prerelease": False}
		with mock.patch.object(sync_asf, "api_get", return_value=release) as get:
			self.assertEqual(sync_asf.resolve_stable_release("https://api", "o/r", None, "7.0.0.12"), release)
			get.assert_called_once_with("https://api/repos/o/r/releases/tags/7.0.0.12", None)

	def test_stable_release_filter(self) -> None:
		self.assertTrue(sync_asf.is_stable_release({"tag_name": "7.0.0.12", "draft": False, "prerelease": False}))
		self.assertFalse(sync_asf.is_stable_release({"tag_name": "7.0.1.6", "draft": False, "prerelease": True}))
		self.assertFalse(sync_asf.is_stable_release({"tag_name": "7.0.0.13", "draft": True, "prerelease": False}))
		self.assertFalse(sync_asf.is_stable_release({"tag_name": "7.0.0.12-rc1", "draft": False, "prerelease": False}))
		self.assertFalse(sync_asf.is_stable_release({"tag_name": "7.0.0.12"}))

	def test_selects_latest_numeric_stable_and_ignores_prerelease(self) -> None:
		releases = [
			{"tag_name": "7.0.1.6", "draft": False, "prerelease": True},
			{"tag_name": "7.0.0.9", "draft": False, "prerelease": False},
			{"tag_name": "7.0.0.12", "draft": False, "prerelease": False},
			{"tag_name": "7.0.0.13", "draft": True, "prerelease": False},
			{"tag_name": "7.0.0.11", "draft": False, "prerelease": False},
		]
		selected = sync_asf.select_stable_release(releases)
		self.assertEqual(selected["tag_name"], "7.0.0.12")

	def test_requested_tag_must_be_published_stable(self) -> None:
		releases = [
			{"tag_name": "7.0.0.12", "draft": False, "prerelease": False},
			{"tag_name": "7.0.1.6", "draft": False, "prerelease": True},
			{"tag_name": "7.0.0.13", "draft": True, "prerelease": False},
		]
		self.assertEqual(sync_asf.select_stable_release(releases, "7.0.0.12")["tag_name"], "7.0.0.12")
		with self.assertRaises(sync_asf.SyncError):
			sync_asf.select_stable_release(releases, "7.0.1.6")
		with self.assertRaises(sync_asf.SyncError):
			sync_asf.select_stable_release(releases, "7.0.0.13")
		with self.assertRaises(sync_asf.SyncError):
			sync_asf.select_stable_release(releases, "6.0.0.0")

	def test_resolve_stable_release_rejects_non_numeric_requested_tag(self) -> None:
		with mock.patch.object(sync_asf, "api_get", side_effect=AssertionError("must not call API")):
			with self.assertRaises(sync_asf.SyncError):
				sync_asf.resolve_stable_release("https://api", "o/r", None, "../main")

	def test_resolve_tag_commit_dereferences_annotated_tag(self) -> None:
		def fake_api(url: str, token: str | None) -> dict:
			if url.endswith("/git/ref/tags/7.0.0.12"):
				return {"object": {"type": "tag", "sha": "a" * 40}}
			if url.endswith("/git/tags/" + "a" * 40):
				return {"object": {"type": "commit", "sha": "b" * 40}}
			raise AssertionError(url)

		with mock.patch.object(sync_asf, "api_get", side_effect=fake_api):
			self.assertEqual(sync_asf.resolve_tag_commit("https://api", "o/r", "7.0.0.12", None), "b" * 40)

	def test_resolve_tag_commit_accepts_lightweight_tag(self) -> None:
		with mock.patch.object(
			sync_asf,
			"api_get",
			return_value={"object": {"type": "commit", "sha": "c" * 40}},
		):
			self.assertEqual(sync_asf.resolve_tag_commit("https://api", "o/r", "7.0.0.12", None), "c" * 40)


class TransformTests(unittest.TestCase):
	def test_both_props_readers_require_protected_xml(self) -> None:
		with tempfile.TemporaryDirectory() as tmp, mock.patch.object(sync_asf.ET, "parse", wraps=sync_asf.ET.parse) as parse:
			path = Path(tmp) / "Directory.props"
			path.write_text("<Project><PropertyGroup><Version>1.0</Version><TargetFramework>net11.0</TargetFramework>"
			                "<LangVersion>preview</LangVersion></PropertyGroup></Project>", encoding="utf-8")
			self.assertEqual(sync_asf.parse_asf_build_props(path)["Version"], "1.0")
			self.assertEqual(sync_asf.parse_asf_packages(path), {})
			self.assertEqual(parse.call_args_list, [mock.call(path, forbid_dtd=True, forbid_entities=True, forbid_external=True)] * 2)
			path.write_text("<Project>", encoding="utf-8")
			for reader in (sync_asf.parse_asf_build_props, sync_asf.parse_asf_packages):
				with self.assertRaises(sync_asf.SyncError):
					reader(path)

	def test_multiline_dotnet_version_block_is_replaced(self) -> None:
		text = "env:\n  TARGET_FRAMEWORK: net10.0\n  DOTNET_VERSION: |\n    10.0.x\n    9.0.x\n    8.0.x\n\non:\n"
		updated = sync_asf.update_asf_build_workflow_text(text, "net11.0", "11.0.x")
		self.assertIn("TARGET_FRAMEWORK: net11.0", updated)
		self.assertIn("DOTNET_VERSION: 11.0.x\n\non:", updated)
		self.assertNotIn("10.0.x", updated)

	def test_sdk_derivation(self) -> None:
		self.assertEqual(sync_asf.sdk_series_for_tfm("net11.0"), "11.0.x")
		self.assertEqual(sync_asf.sdk_version_for_tfm("net11.0"), "11.0.100")
		with self.assertRaises(sync_asf.SyncError):
			sync_asf.sdk_series_for_tfm("netstandard2.0")

	def test_apply_repo_updates_is_idempotent(self) -> None:
		managed = [
			"rin-asf-bot/ArchiSteamFarm.CustomPlugins.Rin.csproj",
			"rin-asf-bot/global.json",
			"rin-asf-bot/Localization/Langs.cs",
			".github/workflows/plugin-build.yml",
			".github/workflows/asf-build.yml",
			"tests/RinBot.SmokeTests/RinBot.SmokeTests.csproj",
		]
		with tempfile.TemporaryDirectory() as tmp:
			repo = Path(tmp)
			for rel in managed:
				destination = repo / rel
				destination.parent.mkdir(parents=True, exist_ok=True)
				shutil.copy2(REPO_ROOT / rel, destination)

			asf_dir = repo / "ArchiSteamFarm"
			asf_dir.mkdir()
			(asf_dir / "Directory.Build.props").write_text(
				"<Project><PropertyGroup><Version>9.9.9.9</Version>"
				"<TargetFramework>net12.0</TargetFramework><LangVersion>preview</LangVersion>"
				"</PropertyGroup></Project>\n",
				encoding="utf-8",
			)
			(asf_dir / "Directory.Packages.props").write_text(
				"<Project><ItemGroup>"
				'<PackageVersion Include="JetBrains.Annotations.Sources" Version="2030.1.0" />'
				'<PackageVersion Include="SteamKit2" Version="9.0.0" />'
				'<PackageVersion Include="System.Composition.AttributedModel" Version="12.0.0" />'
				'<PackageVersion Include="Microsoft.AspNetCore.OpenApi" Version="12.0.0" />'
				"</ItemGroup></Project>\n",
				encoding="utf-8",
			)

			first = sync_asf.apply_repo_updates(repo, asf_dir, "9.9.9.9")
			self.assertEqual(sorted(first["changed_paths"]), sorted(managed))
			self.assertEqual(first["target_framework"], "net12.0")
			self.assertEqual(first["sdk_series"], "12.0.x")

			csproj = (repo / managed[0]).read_text(encoding="utf-8-sig")
			self.assertIn("<TargetFramework>net12.0</TargetFramework>", csproj)
			self.assertIn('<PackageReference Include="SteamKit2" Version="9.0.0"', csproj)
			global_json = json.loads((repo / managed[1]).read_text(encoding="utf-8"))
			self.assertEqual(global_json["sdk"], {"version": "12.0.100", "rollForward": "latestFeature", "allowPrerelease": False})
			self.assertIn('VersionASF => "9.9.9.9"', (repo / managed[2]).read_text(encoding="utf-8"))
			self.assertIn("dotnet-version: 12.0.x", (repo / managed[3]).read_text(encoding="utf-8"))
			asf_build = (repo / managed[4]).read_text(encoding="utf-8")
			self.assertIn("TARGET_FRAMEWORK: net12.0", asf_build)
			self.assertIn("DOTNET_VERSION: 12.0.x", asf_build)
			self.assertIn("<TargetFramework>net12.0</TargetFramework>", (repo / managed[5]).read_text(encoding="utf-8"))

			second = sync_asf.apply_repo_updates(repo, asf_dir, "9.9.9.9")
			self.assertEqual(second["changed_paths"], [])

	def test_manifest_matches(self) -> None:
		with tempfile.TemporaryDirectory() as tmp:
			repo = Path(tmp)
			self.assertFalse(sync_asf.manifest_matches(repo, "7.0.0.12", "a" * 40))
			(repo / "asf-sync.json").write_text(json.dumps({"asfVersion": "7.0.0.12", "asfCommit": "a" * 40}), encoding="utf-8")
			self.assertTrue(sync_asf.manifest_matches(repo, "7.0.0.12", "a" * 40))
			self.assertFalse(sync_asf.manifest_matches(repo, "7.0.0.12", "b" * 40))


class VerificationTests(unittest.TestCase):
	def setUp(self) -> None:
		self.manifest = json.loads((REPO_ROOT / "asf-sync.json").read_text(encoding="utf-8"))

	def consistent(self, repo: Path) -> bool:
		return sync_asf.manifest_consistent_with_repo(repo, self.manifest, self.manifest["asfVersion"], self.manifest["asfCommit"])

	def test_toolchain_drift_disables_fast_path(self) -> None:
		with tempfile.TemporaryDirectory() as tmp:
			repo = Path(tmp)
			for directory in ("rin-asf-bot", ".github/workflows", "tests"):
				shutil.copytree(REPO_ROOT / directory, repo / directory, ignore=shutil.ignore_patterns("bin", "obj"))
			self.assertTrue(self.consistent(repo))
			path = repo / "rin-asf-bot/global.json"
			original = path.read_bytes()
			major = json.loads(original)["sdk"]["version"].split(".")[0]
			for key, value in (("version", f"{major}.9.999"), ("rollForward", "disable"), ("allowPrerelease", True)):
				with self.subTest(key=key):
					config = json.loads(original)
					config["sdk"][key] = value
					path.write_text(json.dumps(config), encoding="utf-8")
					self.assertFalse(self.consistent(repo))
			path.write_bytes(original)
			project = repo / "rin-asf-bot/ArchiSteamFarm.CustomPlugins.Rin.csproj"
			original = project.read_text(encoding="utf-8")
			lang = f"<LangVersion>{self.manifest['langVersion']}</LangVersion>"
			for replacement in ("", "<LangVersion>1.0</LangVersion>", lang + lang):
				project.write_text(original.replace(lang, replacement), encoding="utf-8")
				self.assertFalse(self.consistent(repo))
			project.write_text(original, encoding="utf-8")
			del self.manifest["langVersion"]
			self.assertFalse(self.consistent(repo))

	def test_writer_accepts_only_matching_metadata_and_typed_measurements(self) -> None:
		expected = {k: v for k, v in self.manifest.items() if k not in ("verifiedArtifacts", "dotnetSdk")}
		self.assertEqual(verified_manifest.validate_manifest(expected, self.manifest), self.manifest)
		for change in ({"asfVersion": "0.0"}, {"dotnetSdk": "9.0.100"}, {"extra": "field"}):
			with self.assertRaises(ValueError):
				verified_manifest.validate_manifest(expected, {**self.manifest, **change})
		for field, value in (("sha256", "incomplete"), ("size", 12), ("path", "other.dll")):
			with self.subTest(field=field):
				reported = json.loads(json.dumps(self.manifest))
				reported["verifiedArtifacts"]["plugin"][field] = value
				with self.assertRaises(ValueError):
					verified_manifest.validate_manifest(expected, reported)


if __name__ == "__main__":
	unittest.main()
