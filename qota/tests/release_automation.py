"""Standalone Release workflow tests. Run from a full Git checkout without Bench."""

import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / ".github/scripts"))
import candidate
import images
import release

INTRODUCTION = "982fe390837a9d2e05770265b42d6acf6dbbab1e"
PRIOR = "8d720f82ca7ca85577470f06482e3da5bdf5db3c"
git = candidate.git


class Validation(unittest.TestCase):
	def test_numeric_policy(self):
		self.assertLess(candidate.parts("16.9.15"), candidate.parts("16.20.0"))
		self.assertLess(candidate.parts("16.10.2"), candidate.parts("16.10.12"))
		for bad in (
			"16.0",
			"17.0.0",
			"16.00.0",
			"16.β.2",
			"16.0.1\n",
			"16.1.0rc1",
			"16.0.1-alpha",
			"16.0.1beta",
			"16.0.1.dev1",
			"16.1.2;echo invalid",
			"v16.0.1",
		):
			with self.subTest(bad=bad), self.assertRaises(ValueError):
				candidate.parts(bad)
		for bad in ("0" * 40, "982fe39", "HEAD", "a" * 40 + "\n"):
			with self.assertRaises(ValueError):
				candidate.sha(bad)

	def test_static_assignment(self):
		source = '__version__ = "16.0.1"'
		self.assertEqual(candidate.literal_version(source + "\nraise AssertionError"), "16.0.1")
		for bad in (
			"",
			"__version__ = str(16)",
			source + "\n" + source,
			source + "\ndel __version__",
			source + "\nimport sys as __version__",
			"if True:\n " + source,
			"__version__ = other = '16.0.1'",
		):
			with self.assertRaises(ValueError):
				candidate.literal_version(bad)

	def test_notes(self):
		heading = "## What's new in QOTA 16.11.0\n\n"
		for body in (
			"",
			"TBD",
			"<!-- A complete change that is still hidden -->",
			"TODO replace this with actual release content",
			"Coming soon with many new features",
		):
			with self.assertRaises(ValueError):
				candidate.notes_for("16.11.0", heading + body)
		with self.assertRaises(ValueError):
			candidate.notes_for("16.12.0", heading + "This is a complete release note.")

	def test_registry_errors_are_not_absence(self):
		registry = object.__new__(images.Registry)
		for code in (401, 403, 429, 500, 404):
			with patch.object(registry, "read", side_effect=HTTPError("", code, "", {}, io.BytesIO(b"{}"))):
				with self.assertRaises((HTTPError, KeyError)):
					registry.lookup("16")

	def test_workflow_boundaries(self):
		workflow = (ROOT / ".github/workflows/release.yml").read_text()
		self.assertIn("group: qota-stable-release", workflow)
		self.assertIn("queue: max", workflow)
		self.assertIn("cancel-in-progress: false", workflow)
		self.assertIn("inputs.dry_run == false", workflow)
		self.assertEqual(workflow.count("contents: write"), 2)
		self.assertNotIn("secrets.", workflow.split("  docker:")[0])
		self.assertNotIn("secrets.", workflow.split("  release:")[-1])
		self.assertNotIn("upload-artifact", workflow)
		self.assertNotIn("run: ${{", workflow)


class Publication(unittest.TestCase):
	"""Use only temporary Git remotes. Intercept every external service call."""

	def setUp(self):
		self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
		self.enterContext(
			patch.dict(
				os.environ,
				{
					"PATH": os.environ["PATH"],
					"HOME": str(self.temp),
					"GIT_CONFIG_NOSYSTEM": "1",
					"GIT_ALLOW_PROTOCOL": "file",
					"GITHUB_REPOSITORY": "edalca/qota",
					"GITHUB_REF": candidate.BRANCH,
					"GITHUB_ACTOR": "edalca",
					"GITHUB_EVENT_NAME": "workflow_dispatch",
					"GH_TOKEN": "fake-private-value",
					**{
						k: str(self.temp / k)
						for k in ("GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY", "GITHUB_EVENT_PATH")
					},
				},
				clear=True,
			)
		)
		self.enterContext(contextlib.chdir(self.temp))
		git("init", "--bare", "-q", "remote.git")
		objects = git("-C", str(ROOT), "rev-parse", "--path-format=absolute", "--git-path", "objects")
		Path("remote.git/objects/info/alternates").write_text(objects)
		git("clone", "-q", "--no-checkout", "--shared", "--no-tags", str(ROOT), "work")
		self.enterContext(contextlib.chdir("work"))
		git("remote", "remove", "origin")
		git("remote", "add", "origin", str(self.temp / "remote.git"))
		git("config", "user.name", "Fixture")
		git("config", "user.email", "fixture@example.org")
		git("checkout", "-q", "--detach", INTRODUCTION)
		git("tag", "-a", "v16.10.3", PRIOR, "-m", "QOTA 16.10.3")
		git("push", "-q", "origin", "refs/tags/v16.10.3")
		for file in [ROOT / ".github/workflows/release.yml", *(ROOT / ".github/scripts").glob("*.py")]:
			target = file.relative_to(ROOT)
			target.parent.mkdir(exist_ok=True, parents=True)
			target.write_bytes(file.read_bytes())
		self.head = self.commit("Install publication workflow")
		self.event(inputs={"version": "16.11.0", "sha": INTRODUCTION})
		self.releases = [dict(tag_name="v16.10.3", draft=False, prerelease=False, target_commitish=PRIOR)]
		self.documents = {}
		self.previous = self.fixture_image("16.10.3", PRIOR)
		self.tags = dict.fromkeys(["16.10.3", "latest", "16"], self.previous)
		self.builds = []
		self.promotions = []
		self.fail = None
		self.command = subprocess.run
		self.enterContext(patch("subprocess.run", side_effect=self.run_command))
		self.enterContext(
			patch.object(images.Registry, "__init__", lambda instance: setattr(instance, "documents", {}))
		)
		self.enterContext(patch.object(images.Registry, "read", side_effect=self.read))
		self.enterContext(patch.object(images, "urlopen", side_effect=AssertionError("Network forbidden")))

	def commit(self, message):
		git("add", ".")
		git("commit", "-qm", message)
		git("push", "-q", "origin", "HEAD:refs/heads/version-16")
		os.environ["GITHUB_SHA"] = git("rev-parse", "HEAD").strip()
		return os.environ["GITHUB_SHA"]

	def event(self, **values):
		if "inputs" in values:
			values["inputs"].setdefault("dry_run", "false")
		os.environ["GITHUB_EVENT_NAME"] = "workflow_dispatch" if "inputs" in values else "push"
		Path(os.environ["GITHUB_EVENT_PATH"]).write_text(json.dumps(values))

	def fixture_image(self, version, commit):
		def store(value):
			data = json.dumps(value).encode()
			oid = "sha256:" + hashlib.sha256(data).hexdigest()
			self.documents[oid] = data
			return oid

		config = store(
			{
				"os": "linux",
				"architecture": "amd64",
				"config": {
					"Labels": {
						"org.opencontainers.image.source": "https://github.com/edalca/qota",
						"org.opencontainers.image.version": version,
						"org.opencontainers.image.revision": commit,
					}
				},
			}
		)
		manifest = store({"config": {"digest": config}})
		return store(
			{
				"manifests": [
					{"digest": manifest},
					{"annotations": {"vnd.docker.reference.type": "attestation-manifest"}},
				]
			}
		)

	def read(self, path, method="GET"):
		key = path.split("/")[1]
		if key in self.documents:
			return self.documents[key]
		if key in self.tags:
			self.assertEqual(method, "HEAD")
			return self.tags[key]
		raise HTTPError("", 404, "", {}, io.BytesIO(b'{"errors":[{"code":"MANIFEST_UNKNOWN"}]}'))

	def run_command(self, args, **kwargs):
		if args[0] == "git":
			return self.command(args, **kwargs)
		self.assertNotIn(os.environ["GH_TOKEN"], str(args))
		if args[:2] == ["gh", "api"]:
			if "POST" in args:
				if self.fail == "release":
					raise subprocess.CalledProcessError(1, args)
				item = json.loads(kwargs["input"])
				self.assertEqual(len({self.tags[key] for key in ("16", "latest", item["tag_name"][1:])}), 1)
				self.releases.append(item)
			return subprocess.CompletedProcess(args, 0, stdout=json.dumps([self.releases]).encode())
		self.assertEqual(args[:2], ["docker", "buildx"])
		if args[2] == "build":
			self.assertNotIn("GH_TOKEN", kwargs["env"])
			commit = git("-C", str(kwargs["cwd"]), "rev-parse", "HEAD").strip()
			self.assertIn(f"QOTA_REVISION={commit}", args)
			self.assertIn("FRAPPE_REF=version-16", args)
			self.assertIn("type=image,name=edalca/qota,push-by-digest=true,push=true", args)
			self.assertEqual((kwargs["cwd"] / "Dockerfile").read_text(), git("show", f"{commit}:Dockerfile"))
			version = candidate.version_at(commit)
			self.assertIn(f"QOTA_VERSION={version}", args)
			if self.fail == "build":
				raise subprocess.CalledProcessError(1, args)
			self.builds.append(commit)
			oid = self.fixture_image(version, commit)
			Path(args[args.index("--metadata-file") + 1]).write_text(
				json.dumps({"containerimage.digest": oid})
			)
			if self.fail == "race":
				self.tags[version] = self.previous
		else:
			self.assertEqual(args[2:4], ["imagetools", "create"])
			tag = args[-2].split(":")[1]
			if self.fail == tag:
				raise subprocess.CalledProcessError(1, args)
			self.promotions.append(tag)
			self.tags[tag] = args[-1].split("@")[1]

	def stage(self, name):
		out = Path(os.environ["GITHUB_OUTPUT"])
		out.write_text("")
		with contextlib.redirect_stdout(io.StringIO()) as stdout:
			release.main(name)
		self.assertNotIn("fake-private-value", stdout.getvalue() + out.read_text())
		values = dict(line.split("=", 1) for line in out.read_text().splitlines())
		for key, value in values.items():
			env = {"head": "ORCHESTRATOR", "previous": "PREVIOUS_OBJECT", "tag": "TAG_OBJECT"}.get(
				key, key.upper()
			)
			os.environ[env] = value
		return values

	def publish(self):
		for stage in ("detect", "tag", "docker", "release"):
			self.stage(stage)

	def test_original_history_dispatch_and_repeat(self):
		self.event(before=INTRODUCTION)
		self.assertFalse(self.stage("detect"))
		self.event(inputs={"version": "16.11.0", "sha": INTRODUCTION})
		self.assertEqual(self.stage("detect")["commit"], INTRODUCTION)
		self.assertFalse(git("ls-remote", "origin", "refs/tags/v16.11.0"))
		self.publish()
		tag = git("ls-remote", "origin", "refs/tags/v16.11.0*")
		self.assertIn(INTRODUCTION + "\trefs/tags/v16.11.0^{}", tag)
		self.assertIn("github-actions[bot]", git("cat-file", "tag", "v16.11.0"))
		self.publish()
		self.assertEqual(tag, git("ls-remote", "origin", "refs/tags/v16.11.0*"))
		self.assertEqual(self.builds, [INTRODUCTION])
		self.assertEqual(self.promotions, ["16.11.0", "16", "latest"])
		self.assertEqual(len(self.releases), 2)
		self.assertEqual(self.releases[-1]["target_commitish"], INTRODUCTION)
		self.assertEqual(
			self.releases[-1]["body"], git("show", INTRODUCTION + ":.github/release-notes/16.11.0.md")
		)

	def test_manual_validation_cannot_write(self):
		self.event(inputs={"version": "16.11.0", "dry_run": "true"})
		self.assertEqual(self.stage("detect")["commit"], INTRODUCTION)
		for stage in ("tag", "docker", "release"):
			with self.assertRaisesRegex(ValueError, "validation-only"):
				self.stage(stage)
		self.assertFalse(git("ls-remote", "origin", "refs/tags/v16.11.0"))
		self.assertFalse(self.builds)
		self.assertEqual(len(self.releases), 1)

	def test_real_multi_commit_push(self):
		self.event(before=PRIOR)
		self.publish()
		self.assertEqual(self.builds, [INTRODUCTION])

	def test_unchanged_value_and_rewrite(self):
		Path(candidate.VERSION_FILE).write_text("__version__ = '16.11.0'\n")
		self.commit("Change formatting")
		self.event(before=INTRODUCTION)
		self.assertFalse(self.stage("detect"))
		self.event(before=self.head, forced=True)
		with self.assertRaises(ValueError):
			self.stage("detect")
		with self.assertRaises(ValueError):
			candidate.changes(self.head, PRIOR)

	def test_skipped_patch_with_missing_notes(self):
		self.publish()
		Path("change").write_text("ready")
		self.commit("Update reports\n\nKeep historical values.")
		Path(candidate.VERSION_FILE).write_text('__version__ = "16.11.7"\n')
		commit = self.commit("Prepare stable release")
		self.event(before=self.head)
		self.publish()
		body = self.releases[-1]["body"]
		self.assertIn("Update reports", body)
		self.assertIn("Keep historical values.", body)
		self.assertIn(commit[:12], body)
		self.assertNotIn(INTRODUCTION[:12], body)
		self.assertIn(body, git("cat-file", "tag", "v16.11.7"))
		self.event(inputs={"version": "16.11.0"})
		with self.assertRaises(ValueError):
			self.stage("detect")

	def test_ambiguous_merge_and_off_branch(self):
		tree = git("rev-parse", "HEAD^{tree}").strip()
		other = git("commit-tree", tree, "-p", PRIOR, "-m", "Independent update").strip()
		merge = git("commit-tree", tree, "-p", self.head, "-p", other, "-m", "Merge").strip()
		with self.assertRaises(ValueError):
			candidate.origin(merge)
		with self.assertRaises(ValueError):
			candidate.changes(PRIOR, merge)
		with self.assertRaises(ValueError):
			candidate.detect("workflow_dispatch", "refs/heads/other", self.head, {})
		os.environ["GITHUB_REPOSITORY"] = "fork/qota"
		with self.assertRaises(ValueError):
			self.stage("detect")

	def test_concurrent_tag_and_later_version_block_writes(self):
		self.stage("detect")
		git("tag", "-a", "v16.11.0", INTRODUCTION, "-m", "QOTA")
		git("push", "-q", "origin", "refs/tags/v16.11.0")
		with self.assertRaises(ValueError):
			self.stage("tag")
		self.stage("detect")
		self.stage("tag")
		git("tag", "-a", "v16.12.0", self.head, "-m", "Later")
		git("push", "-q", "origin", "refs/tags/v16.12.0")
		with self.assertRaises(ValueError):
			self.stage("docker")
		self.assertFalse(self.builds)

	def test_predecessor_and_invalid_file(self):
		with patch.object(self, "releases", []), self.assertRaises(ValueError):
			self.stage("detect")
		Path(candidate.VERSION_FILE).write_text('__version__ = "16.20.0"\n')
		Path(".github/release-notes/16.20.0.md").write_text("")
		self.commit("Add unfinished notes")
		self.event(before=self.head)
		with self.assertRaisesRegex(ValueError, "heading"):
			self.stage("detect")

	def test_wrong_sha_multiple_changes_and_downgrade(self):
		self.event(inputs={"version": "16.11.0", "sha": self.head})
		with self.assertRaises(ValueError):
			self.stage("detect")
		Path(candidate.VERSION_FILE).write_text('__version__ = "16.10.5"\n')
		self.commit("Lower version")
		for before in (PRIOR, self.head):
			self.event(before=before)
			with self.assertRaises(ValueError):
				self.stage("detect")

	def test_tag_event_and_wrong_tag(self):
		git("tag", "-a", "v16.11.0", INTRODUCTION, "-m", "QOTA")
		git("push", "-q", "origin", "refs/tags/v16.11.0")
		self.event(created=True)
		os.environ.update(GITHUB_REF="refs/tags/v16.11.0", GITHUB_SHA=INTRODUCTION)
		self.publish()
		os.environ["GITHUB_SHA"] = self.head
		with self.assertRaises(ValueError):
			self.stage("detect")

	def test_lightweight_tag(self):
		git("push", "-q", "origin", INTRODUCTION + ":refs/tags/v16.11.0")
		with self.assertRaises(ValueError):
			self.stage("detect")

	def test_concurrent_wrong_target(self):
		self.stage("detect")
		git("tag", "-a", "v16.11.0", self.head, "-m", "Conflict")
		git("push", "-q", "origin", "refs/tags/v16.11.0")
		with self.assertRaises(ValueError):
			self.stage("tag")
		self.assertFalse(self.builds)

	def test_retry_after_build_alias_and_release_failures(self):
		for failure in ("build", "latest", "release"):
			self.fail = failure
			with self.assertRaises(subprocess.CalledProcessError):
				self.publish()
			self.assertEqual(len(self.releases), 1)
		self.fail = None
		self.publish()
		self.assertEqual(self.builds, [INTRODUCTION])
		self.assertEqual(self.promotions, ["16.11.0", "16", "latest"])
		self.assertEqual(len(self.releases), 2)

	def test_concurrent_image_change(self):
		self.fail = "race"
		with self.assertRaises(ValueError):
			self.publish()
		self.assertFalse(self.promotions)
		with self.assertRaises(ValueError):
			self.stage("detect")

	def test_incompatible_release_and_alias(self):
		self.publish()
		for field, value in (
			("draft", True),
			("prerelease", True),
			("name", "Wrong"),
			("body", "Edited"),
			("target_commitish", self.head),
		):
			with patch.dict(self.releases[-1], {field: value}), self.assertRaises(ValueError):
				self.stage("detect")
		self.tags["latest"] = self.fixture_image("16.12.0", self.head)
		with self.assertRaises(ValueError):
			self.stage("detect")
		self.assertEqual(len(self.promotions), 3)


if __name__ == "__main__":
	unittest.main()
