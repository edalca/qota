"""Inspect public Docker Hub manifests and promote only verified image digests."""

import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from candidate import git, sha

FRAPPE = "https://github.com/frappe/frappe"
IMAGE = "edalca/qota"
ALIASES = ("16", "latest")
ACCEPT = ", ".join(
	(
		"application/vnd.oci.image.index.v1+json",
		"application/vnd.oci.image.manifest.v1+json",
		"application/vnd.docker.distribution.manifest.list.v2+json",
		"application/vnd.docker.distribution.manifest.v2+json",
	)
)


def digest(value):
	if not re.fullmatch("sha256:[0-9a-f]{64}", value):
		raise ValueError("Invalid registry digest.")
	return value


class Registry:
	def __init__(self):
		self.documents = {}
		url = f"https://auth.docker.io/token?service=registry.docker.io&scope=repository:{IMAGE}:pull"
		with urlopen(url, timeout=30) as response:
			self.token = json.load(response)["token"]

	def read(self, path, method="GET"):
		request = Request(f"https://registry-1.docker.io/v2/{IMAGE}/{path}", method=method)
		request.add_unredirected_header("Authorization", "Bearer " + self.token)
		request.add_header("Accept", ACCEPT if path.startswith("manifests/") else "*/*")
		with urlopen(request, timeout=30) as response:
			if method == "HEAD":
				return digest(response.headers["Docker-Content-Digest"])
			return response.read()

	def lookup(self, tag):
		try:
			return self.read(f"manifests/{tag}", "HEAD")
		except HTTPError as error:
			if error.code != 404:
				raise
		# Only a registry MANIFEST_UNKNOWN response proves the tag is absent.
		try:
			self.read(f"manifests/{tag}")
		except HTTPError as error:
			if error.code == 404 and [e["code"] for e in json.load(error)["errors"]] == ["MANIFEST_UNKNOWN"]:
				return None
			raise
		raise ValueError(f"Docker tag {tag} appeared during lookup. Retry.")

	def document(self, kind, oid):
		if oid in self.documents:
			return self.documents[oid]
		data = self.read(f"{kind}/{digest(oid)}")
		if "sha256:" + hashlib.sha256(data).hexdigest() != oid:
			raise ValueError("Registry content does not match its digest.")
		self.documents[oid] = json.loads(data)
		return self.documents[oid]

	def verify(self, oid, version, commit, expected_frappe=""):
		manifest = self.document("manifests", oid)
		if "manifests" in manifest:
			images = [
				item
				for item in manifest["manifests"]
				if item.get("annotations", {}).get("vnd.docker.reference.type") != "attestation-manifest"
			]
			if len(images) != 1:
				raise ValueError("Expected a single runtime image in the Buildx index.")
			manifest = self.document("manifests", images[0]["digest"])
		config = self.document("blobs", manifest["config"]["digest"])
		labels = config["config"]["Labels"]
		if (
			config["os"] != "linux"
			or config["architecture"] != "amd64"
			or labels.get("org.opencontainers.image.source") != "https://github.com/edalca/qota"
			or labels.get("org.opencontainers.image.version") != version
			or labels.get("org.opencontainers.image.revision") != commit
			or labels.get("com.edalca.frappe.path") != FRAPPE
			or labels.get("com.edalca.frappe.ref") != "version-16"
			or labels.get("com.edalca.frappe.ref-kind") != "branch"
		):
			raise ValueError(f"Incompatible image {oid}. Check OCI labels for {version} at {commit}.")

		revision = labels.get("com.edalca.frappe.revision")
		if revision:
			sha(revision)
			if expected_frappe and revision != expected_frappe:
				raise ValueError("Frappe revision differs from the build input.")
		elif expected_frappe or git("ls-tree", commit, "--", ".github/workflows/image.yml"):
			raise ValueError("Missing Frappe revision on a pinned build.")
		else:
			# Historical Buildx jobs passed only a branch. Confirm that contract in Git.
			workflow = git("show", f"{commit}:.github/workflows/release.yml")
			if "docker/build-push-action@" not in workflow or "FRAPPE_REVISION=" in workflow:
				raise ValueError("Cannot confirm the historical Frappe build arguments.")
		print(f"Verified {version} at {commit}, Frappe {revision or 'version-16 (historical branch build)'}")

	def inspect(self, c, released=False):
		previous = self.lookup(c.previous)
		if not previous:
			raise ValueError(f"Missing predecessor image {c.previous}.")
		self.verify(previous, c.previous, c.base)
		current = self.lookup(c.version)
		if current:
			self.verify(current, c.version, c.commit)
		moving = {tag: self.lookup(tag) for tag in ALIASES}
		if released and (not current or any(oid != current for oid in moving.values())):
			raise ValueError("Release requires matching version, 16 and latest Docker tags. Check Image.")
		for tag, oid in moving.items():
			if oid and oid not in (current, previous):
				raise ValueError(f"Unexpected Docker tag {tag}. Check for a newer or conflicting image.")
		return current, moving


def docker_environment():
	return {k: v for k, v in os.environ.items() if k != "GH_TOKEN"}


def build(c, frappe):
	with tempfile.TemporaryDirectory() as directory:
		context = Path(directory) / "candidate"
		metadata = Path(directory) / "metadata.json"
		subprocess.run(["git", "worktree", "add", "--detach", str(context), c.commit], check=True)
		try:
			if (
				subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=context).decode().strip()
				!= c.commit
			):
				raise ValueError("Wrong build context revision.")
			# Upload by digest first. A long build must never overwrite a version tag.
			subprocess.run(
				[
					"docker",
					"buildx",
					"build",
					"--file",
					"Dockerfile",
					"--platform",
					"linux/amd64",
					"--build-arg",
					f"FRAPPE_PATH={FRAPPE}",
					"--build-arg",
					f"FRAPPE_REVISION={sha(frappe)}",
					"--build-arg",
					"FRAPPE_REF=version-16",
					"--build-arg",
					"FRAPPE_REF_KIND=branch",
					"--build-arg",
					f"QOTA_VERSION={c.version}",
					"--build-arg",
					f"QOTA_REVISION={c.commit}",
					"--metadata-file",
					str(metadata),
					"--output",
					f"type=image,name={IMAGE},push-by-digest=true,push=true",
					".",
				],
				cwd=context,
				check=True,
				env=docker_environment(),
			)
			return digest(json.loads(metadata.read_bytes())["containerimage.digest"])
		finally:
			subprocess.run(["git", "worktree", "remove", str(context)], check=True)


def promote(tag, oid):
	subprocess.run(
		[
			"docker",
			"buildx",
			"imagetools",
			"create",
			"--prefer-index=false",
			"--tag",
			f"{IMAGE}:{tag}",
			f"{IMAGE}@{digest(oid)}",
		],
		check=True,
		env=docker_environment(),
	)


def publish(c, guard, expected):
	registry = Registry()
	if guard():
		raise ValueError("Release already published. Revalidate before continuing.")
	current, moving = registry.inspect(c)
	if (current, moving) != expected:
		raise ValueError("Registry state changed after validation.")
	oid = current
	if not current:
		frappe = sha(git("ls-remote", "--exit-code", FRAPPE, "refs/heads/version-16").split()[0])
		oid = build(c, frappe)
	print(f"Build target {IMAGE}@{oid} for {c.commit}")
	if not current:
		registry = Registry()  # A build can outlive the registry pull token.
		registry.verify(oid, c.version, c.commit, frappe)
	state = {c.version: current, **moving}
	for tag, previous in state.items():
		if previous == oid:
			continue
		if guard():
			raise ValueError("A Release appeared during Docker publication. Revalidate.")
		if any(registry.lookup(key) != value for key, value in state.items()):
			raise ValueError(f"Docker tags changed before promotion of {tag}. Retry validation.")
		promote(tag, oid)
		state[tag] = oid
		if any(registry.lookup(key) != value for key, value in state.items()):
			raise ValueError(f"Digest mismatch after publishing {tag}.")
		print(f"Promoted {IMAGE}:{tag} to {oid}.")
	if registry.inspect(c, released=True)[0] != oid:
		raise ValueError("Version digest changed after promotion.")
	return oid
