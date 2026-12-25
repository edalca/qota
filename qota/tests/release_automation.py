"""Standalone publishing workflow tests. Run from a full Git checkout without Bench."""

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
import publishing
import release

FRAPPE = "f" * 40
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
		for stage in ("tag", "image", "release"):
			workflow = (ROOT / f".github/workflows/{stage}.yml").read_text()
			self.assertTrue(workflow.startswith(f"name: {stage.title()}\n"))
			self.assertIn("group: qota-stable-release", workflow)
			self.assertIn("queue: max", workflow)
			self.assertIn("cancel-in-progress: false", workflow)
			self.assertIn("default: true", workflow)
			self.assertIn("permissions: {}", workflow)
			self.assertIn("github.ref == 'refs/heads/version-16'", workflow)
			self.assertEqual("  push:" in workflow, stage == "tag")
			self.assertNotIn("tags:", workflow)
			self.assertEqual(workflow.count("contents: write"), int(stage != "image"))
			self.assertEqual(workflow.count("actions: write"), int(stage != "release"))
			self.assertEqual("secrets." in workflow, stage == "image")
			self.assertEqual("docker/login" in workflow, stage == "image")
			self.assertIn(f"publishing.py {stage} check", workflow)
			self.assertIn(f"publishing.py {stage} publish", workflow)
			self.assertEqual(f"publishing.py {stage} dispatch" in workflow, stage != "release")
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
		for file in [*(ROOT / ".github/workflows").glob("*.yml"), *(ROOT / ".github/scripts").glob("*.py")]:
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
		self.dispatches = []
		self.active = []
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

	def fixture_image(self, version, commit, frappe=""):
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
						"com.edalca.frappe.ref": "version-16",
						"com.edalca.frappe.ref-kind": "branch",
						"com.edalca.frappe.path": images.FRAPPE,
						"com.edalca.frappe.revision": frappe,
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
			if images.FRAPPE in args:
				self.assertEqual(args[1], "ls-remote")
				return subprocess.CompletedProcess(
					args, 0, stdout=f"{FRAPPE}\trefs/heads/version-16\n".encode()
				)
			if "push" in args and self.fail == "tag":
				raise subprocess.CalledProcessError(1, args)
			return self.command(args, **kwargs)
		self.assertNotIn(os.environ["GH_TOKEN"], str(args))
		if args[:2] == ["gh", "api"]:
			if "/runs?" in args[-1]:
				return subprocess.CompletedProcess(
					args, 0, stdout=json.dumps([dict(workflow_runs=self.active)]).encode()
				)
			if args[2].endswith("/dispatches"):
				self.assertIn("POST", args)
				data = json.loads(kwargs["input"])
				self.assertEqual(data["ref"], "version-16")
				self.dispatches.append((args[2].split("/")[-2], data["inputs"]))
				return subprocess.CompletedProcess(args, 0, stdout=b'{"workflow_run_id": 123}')
			if "POST" in args:
				if self.fail == "release":
					raise subprocess.CalledProcessError(1, args)
				item = json.loads(kwargs["input"])
				self.assertNotIn("target_commitish", item)
				self.assertIn(item["tag_name"], git("ls-remote", "origin", "refs/tags/v*"))
				if self.fail == "403":
					raise subprocess.CalledProcessError(
						1, args, stderr=b"HTTP 403: Resource not accessible by integration"
					)
				item["target_commitish"] = "version-16"
				self.assertEqual(len({self.tags[key] for key in ("16", "latest", item["tag_name"][1:])}), 1)
				self.releases.append(item)
			return subprocess.CompletedProcess(args, 0, stdout=json.dumps([self.releases]).encode())
		self.assertEqual(args[:2], ["docker", "buildx"])
		if args[2] == "build":
			self.assertNotIn("GH_TOKEN", kwargs["env"])
			commit = git("-C", str(kwargs["cwd"]), "rev-parse", "HEAD").strip()
			self.assertIn(f"QOTA_REVISION={commit}", args)
			self.assertIn("FRAPPE_REF=version-16", args)
			self.assertIn(f"FRAPPE_REVISION={FRAPPE}", args)
			self.assertIn("type=image,name=edalca/qota,push-by-digest=true,push=true", args)
			self.assertEqual((kwargs["cwd"] / "Dockerfile").read_text(), git("show", f"{commit}:Dockerfile"))
			version = candidate.version_at(commit)
			self.assertIn(f"QOTA_VERSION={version}", args)
			if self.fail == "build":
				raise subprocess.CalledProcessError(1, args)
			self.builds.append(commit)
			oid = self.fixture_image(version, commit, FRAPPE)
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

	def stage(self, stage, operation="check"):
		out = Path(os.environ["GITHUB_OUTPUT"])
		out.write_text("")
		with contextlib.redirect_stdout(io.StringIO()) as stdout:
			publishing.main(stage, operation)
		self.assertNotIn(
			"fake-private-value",
			stdout.getvalue() + out.read_text() + Path(os.environ["GITHUB_STEP_SUMMARY"]).read_text(),
		)
		values = dict(line.split("=", 1) for line in out.read_text().splitlines())
		if "state" in values:
			os.environ["STATE"] = values["state"]
		return {key: json.loads(value) for key, value in values.items()}

	def workflow(self, stage):
		result = self.stage(stage)
		if result.get("write"):
			self.stage(stage, "publish")
		if result.get("chain"):
			self.stage(stage, "dispatch")
		return result

	def publish(self):
		self.workflow("tag")
		self.event(inputs={"version": json.loads(os.environ["STATE"])["version"]})
		self.workflow("image")
		self.workflow("release")

	def test_original_history_dispatch_and_repeat(self):
		self.event(before=INTRODUCTION)
		self.assertFalse(self.stage("tag"))
		self.event(inputs={"version": "16.11.0", "sha": INTRODUCTION})
		self.assertEqual(self.stage("tag")["state"]["commit"], INTRODUCTION)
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
		self.assertEqual(self.releases[-1]["target_commitish"], "version-16")
		self.assertEqual(
			self.releases[-1]["body"], git("show", INTRODUCTION + ":.github/release-notes/16.11.0.md")
		)

	def test_manual_validation_cannot_write(self):
		self.event(inputs={"version": "16.11.0", "dry_run": "true"})
		self.assertEqual(self.stage("tag")["state"]["commit"], INTRODUCTION)
		for stage in ("tag", "image", "release"):
			with self.assertRaisesRegex(ValueError, "validation-only"):
				self.stage(stage, "publish")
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
		self.assertFalse(self.stage("tag"))
		self.event(before=self.head, forced=True)
		with self.assertRaises(ValueError):
			self.stage("tag")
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
			self.stage("tag")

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
			self.stage("tag")

	def test_concurrent_tag_and_later_version_block_writes(self):
		self.stage("tag")
		git("tag", "-a", "v16.11.0", INTRODUCTION, "-m", "QOTA")
		git("push", "-q", "origin", "refs/tags/v16.11.0")
		with self.assertRaises(ValueError):
			self.stage("tag", "publish")
		self.workflow("tag")
		git("tag", "-a", "v16.12.0", self.head, "-m", "Later")
		git("push", "-q", "origin", "refs/tags/v16.12.0")
		with self.assertRaises(ValueError):
			self.stage("image")
		self.assertFalse(self.builds)

	def test_predecessor_and_invalid_file(self):
		with patch.object(self, "releases", []), self.assertRaises(ValueError):
			self.stage("tag")
		Path(candidate.VERSION_FILE).write_text('__version__ = "16.20.0"\n')
		Path(".github/release-notes/16.20.0.md").write_text("")
		self.commit("Add unfinished notes")
		self.event(before=self.head)
		with self.assertRaisesRegex(ValueError, "heading"):
			self.stage("tag")

	def test_wrong_sha_multiple_changes_and_downgrade(self):
		self.event(inputs={"version": "16.11.0", "sha": self.head})
		with self.assertRaises(ValueError):
			self.stage("tag")
		Path(candidate.VERSION_FILE).write_text('__version__ = "16.10.5"\n')
		self.commit("Lower version")
		for before in (PRIOR, self.head):
			self.event(before=before)
			with self.assertRaises(ValueError):
				self.stage("tag")

	def test_tag_event_and_wrong_tag(self):
		git("tag", "-a", "v16.11.0", INTRODUCTION, "-m", "QOTA")
		git("push", "-q", "origin", "refs/tags/v16.11.0")
		self.event(created=True)
		os.environ.update(GITHUB_REF="refs/tags/v16.11.0", GITHUB_SHA=INTRODUCTION)
		with self.assertRaises(ValueError):
			self.stage("tag")
		os.environ["GITHUB_SHA"] = self.head
		with self.assertRaises(ValueError):
			self.stage("tag")

	def test_lightweight_tag(self):
		git("push", "-q", "origin", INTRODUCTION + ":refs/tags/v16.11.0")
		with self.assertRaises(ValueError):
			self.stage("tag")

	def test_competing_annotated_tag_pushes(self):
		# Both local writers observe absence before starting competing, non-forced updates.
		ref = "refs/tags/v16.11.0"
		self.assertFalse(git("ls-remote", "origin", ref))
		header = f"object {INTRODUCTION}\ntype commit\ntag v16.11.0\ntagger Fixture <test@example.org> 1700000000 +0000\n\n"
		objects = [
			git("mktag", data=(header + message).encode()).strip() for message in ("First\n", "Second\n")
		]
		writers = [
			subprocess.Popen(
				["git", "push", "origin", f"{oid}:{ref}"], stdout=subprocess.PIPE, stderr=subprocess.PIPE
			)
			for oid in objects
		]
		for writer in writers:
			writer.communicate(timeout=15)
		winners = [oid for oid, writer in zip(objects, writers, strict=True) if writer.returncode == 0]
		self.assertEqual(len(winners), 1)
		self.assertEqual(self.workflow("tag")["state"]["tag"], winners[0])

	def test_incomplete_predecessor_aliases(self):
		del self.tags["latest"]
		with self.assertRaisesRegex(ValueError, "aliases are incomplete"):
			self.workflow("tag")
		self.assertFalse(git("ls-remote", "origin", "refs/tags/v16.11.0"))

	def test_concurrent_wrong_target(self):
		self.stage("tag")
		git("tag", "-a", "v16.11.0", self.head, "-m", "Conflict")
		git("push", "-q", "origin", "refs/tags/v16.11.0")
		with self.assertRaises(ValueError):
			self.stage("tag", "publish")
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
			self.stage("tag")

	def test_incompatible_release_and_alias(self):
		self.publish()
		for field, value in (
			("draft", True),
			("prerelease", True),
			("name", "Wrong"),
			("body", "Edited"),
		):
			with patch.dict(self.releases[-1], {field: value}), self.assertRaises(ValueError):
				self.stage("tag")
		self.tags["latest"] = self.fixture_image("16.12.0", self.head)
		with self.assertRaises(ValueError):
			self.stage("tag")
		self.assertEqual(len(self.promotions), 3)

	def test_automatic_chain_and_duplicate_dispatch(self):
		self.event(before=PRIOR)
		self.workflow("tag")
		tag = git("rev-parse", "v16.11.0").strip()
		self.assertEqual(
			self.dispatches,
			[
				(
					"image.yml",
					dict(
						version="16.11.0",
						sha=INTRODUCTION,
						tag_object=tag,
						dry_run=False,
						continue_release=True,
					),
				)
			],
		)
		self.assertFalse(self.builds)
		self.active = [
			dict(
				display_title=f"Image 16.11.0 {tag}",
				actor=dict(login="github-actions[bot]"),
				status="pending",
				id=123,
			)
		]
		self.workflow("tag")
		self.assertEqual(len(self.dispatches), 1)
		self.active.clear()
		self.event(inputs={k: str(v).lower() for k, v in self.dispatches[0][1].items()})
		self.workflow("image")
		self.assertEqual(len(self.releases), 1)
		self.assertEqual(
			self.dispatches[1],
			(
				"release.yml",
				dict(
					version="16.11.0", sha=INTRODUCTION, tag_object=tag, dry_run=False, digest=self.tags["16"]
				),
			),
		)
		self.event(inputs={k: str(v).lower() for k, v in self.dispatches[1][1].items()})
		self.workflow("release")
		self.assertEqual(len(self.releases), 2)
		self.event(before=PRIOR)
		self.workflow("tag")
		self.assertEqual(len(self.dispatches), 2)

	def test_failed_tag_and_standalone_recovery(self):
		self.event(inputs=dict(version="16.11.0", continue_image="true"))
		self.fail = "tag"
		with self.assertRaises(subprocess.CalledProcessError):
			self.workflow("tag")
		self.assertFalse(self.dispatches)
		self.assertFalse(self.builds)
		self.assertFalse(git("ls-remote", "origin", "refs/tags/v16.11.0"))
		for stage in ("image", "release"):
			with self.assertRaisesRegex(ValueError, "annotated tag"):
				self.workflow(stage)

	def test_independent_manual_stages(self):
		self.workflow("tag")
		self.assertFalse(self.builds)
		self.event(inputs=dict(version="16.11.0", dry_run="true", continue_release="true"))
		self.assertFalse(self.workflow("image")["write"])
		self.assertFalse(self.builds)
		self.event(inputs=dict(version="16.11.0"))
		self.workflow("image")
		self.assertEqual(self.builds, [INTRODUCTION])
		self.assertFalse(self.workflow("image")["write"])
		self.assertFalse(self.dispatches)
		self.assertEqual(len(self.releases), 1)
		self.event(inputs=dict(version="16.11.0", continue_release="true"))
		self.workflow("image")
		self.assertEqual(self.dispatches[0][0], "release.yml")
		self.assertEqual(len(self.releases), 1)

	def test_existing_historical_image_and_release_only_after_403(self):
		git("tag", "-a", "v16.11.0", INTRODUCTION, "-m", "Existing annotation")
		git("push", "-q", "origin", "refs/tags/v16.11.0")
		tag = git("ls-remote", "origin", "refs/tags/v16.11.0*")
		self.assertTrue(git("diff", "--name-only", INTRODUCTION, self.head, "--", ".github/workflows"))
		oid = self.fixture_image("16.11.0", INTRODUCTION)
		self.tags.update(dict.fromkeys(("16.11.0", "16", "latest"), oid))
		self.event(inputs=dict(version="16.11.0", dry_run="true"))
		self.assertFalse(self.workflow("release")["write"])
		self.event(inputs=dict(version="16.11.0"))
		self.fail = "403"
		with self.assertRaises(subprocess.CalledProcessError) as error:
			self.workflow("release")
		self.assertIn(b"403", error.exception.stderr)
		self.assertEqual(len(self.releases), 1)
		self.fail = None
		self.workflow("release")
		self.assertEqual(self.releases[-1]["name"], "QOTA 16.11.0")
		for target in ("version-16", self.head, INTRODUCTION):
			self.releases[-1]["target_commitish"] = target
			self.assertFalse(self.workflow("release")["write"])
		self.assertEqual(len(self.releases), 2)
		self.assertEqual(git("ls-remote", "origin", "refs/tags/v16.11.0*"), tag)
		self.assertFalse(self.builds or self.promotions or self.dispatches)

	def test_pending_predecessor_and_wrong_dispatch_identity(self):
		with patch.dict(self.tags):
			del self.tags["16.10.3"]
			with self.assertRaisesRegex(ValueError, "predecessor image"):
				self.workflow("tag")
		self.workflow("tag")
		self.event(inputs=dict(version="16.11.0", tag_object=PRIOR))
		with self.assertRaisesRegex(ValueError, "tag object"):
			self.workflow("image")
		self.event(inputs=dict(version="16.11.0"))
		self.workflow("image")
		self.event(inputs=dict(version="16.11.0", digest=self.previous))
		with self.assertRaisesRegex(ValueError, "digest"):
			self.workflow("release")
		Path(candidate.VERSION_FILE).write_text('__version__ = "16.12.0"\n')
		self.commit("Advance without completing the previous Release")
		self.event(before=self.head)
		with self.assertRaisesRegex(ValueError, "Complete the stable"):
			self.workflow("tag")

	def test_release_tag_races_and_duplicate_submissions(self):
		self.workflow("tag")
		self.workflow("image")
		state = self.stage("release")["state"]
		tags = (state["previous"], state["tag"])
		for reads in ([(tags[0], "")], [tags, (tags[0], PRIOR)]):
			with (
				patch.object(release, "remote_tags", side_effect=reads),
				self.assertRaisesRegex(ValueError, "tag|Tag"),
			):
				self.stage("release", "publish")
		self.assertEqual(len(self.releases), 2)
		with self.assertRaisesRegex(ValueError, "Remote state"):
			self.stage("release", "publish")
		self.assertFalse(self.workflow("release")["write"])

	def test_new_build_needs_frappe_revision_and_verified_content(self):
		registry = images.Registry()
		oid = self.fixture_image("16.12.0", self.head)
		with self.assertRaisesRegex(ValueError, "Missing Frappe"):
			registry.verify(oid, "16.12.0", self.head)
		oid = self.fixture_image("16.12.0", self.head, FRAPPE)
		with self.assertRaisesRegex(ValueError, "Frappe revision"):
			registry.verify(oid, "16.12.0", self.head, PRIOR)
		self.documents[oid] += b" "
		with self.assertRaisesRegex(ValueError, "digest"):
			images.Registry().verify(oid, "16.12.0", self.head)

	def test_alias_race_blocks_all_promotions(self):
		self.workflow("tag")
		self.stage("image")
		self.tags["16"] = self.fixture_image("16.12.0", self.head, FRAPPE)
		with self.assertRaisesRegex(ValueError, "Unexpected Docker tag"):
			self.stage("image", "publish")
		self.assertFalse(self.promotions)

	def test_symlink_notes_do_not_select_fallback(self):
		Path(candidate.VERSION_FILE).write_text('__version__ = "16.12.0"\n')
		Path(".github/release-notes/16.12.0.md").symlink_to("16.11.0.md")
		self.commit("Broken notes")
		self.event(before=self.head)
		with self.assertRaisesRegex(ValueError, "regular release notes"):
			self.workflow("tag")


if __name__ == "__main__":
	unittest.main()
