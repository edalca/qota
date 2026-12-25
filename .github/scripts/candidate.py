"""Find a stable QOTA version in Git without importing the application."""

import ast
import os
import re
import subprocess
import tomllib
from dataclasses import dataclass
from functools import cache

BRANCH = "refs/heads/version-16"
STABLE = re.compile(r"16\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
VERSION_FILE = "qota/__init__.py"


def git(*args, data=None):
	return subprocess.check_output(["git", *args], input=data).decode("utf-8")


def sha(value):
	if not re.fullmatch("[0-9a-f]{40}", value) or value == "0" * 40:
		raise ValueError("Expected a full, nonzero lowercase Git SHA.")
	return value


def parts(version):
	if not STABLE.fullmatch(version) or len(version) > 128:
		raise ValueError("Expected a stable 16.Y.Z version without leading zeros.")
	return tuple(map(int, version.split(".")))


def literal_version(source):
	module = ast.parse(source)
	assignments = [
		node
		for node in module.body
		if isinstance(node, ast.Assign)
		and len(node.targets) == 1
		and isinstance(node.targets[0], ast.Name)
		and node.targets[0].id == "__version__"
	]
	stores = [
		node
		for node in ast.walk(module)
		if isinstance(node, ast.Name)
		and node.id == "__version__"
		and isinstance(node.ctx, (ast.Store, ast.Del))
	]
	rebound = any(
		getattr(node, "name", None) == "__version__"
		or (isinstance(node, ast.alias) and node.asname == "__version__")
		for node in ast.walk(module)
	)
	if len(assignments) == len(stores) == 1 and not rebound:
		value = assignments[0].value
		if isinstance(value, ast.Constant) and isinstance(value.value, str):
			parts(value.value)
			return value.value
	raise ValueError("Expected one literal __version__ assignment.")


@cache
def version_at(commit):
	try:
		return literal_version(git("show", f"{commit}:{VERSION_FILE}"))
	except (SyntaxError, ValueError, subprocess.CalledProcessError) as error:
		raise ValueError(f"Invalid {VERSION_FILE} at {commit}: {error}") from None


def origin(head):
	"""Trace all parents carrying the same version, including merged work."""
	found = set()
	seen = set()
	pending = [head]
	while pending:
		commit = pending.pop()
		if commit in seen:
			continue
		seen.add(commit)
		parents = git("show", "-s", "--format=%P", commit).split()
		matching = [p for p in parents if version_at(p) == version_at(head)]
		if not matching:
			found.add(commit)
		pending.extend(matching)
	if len(found) != 1:
		raise ValueError("Multiple introduction commits in merged history.")
	return found.pop()


def changes(base, head):
	"""Count introductions even if a merge or revert hides a change at the tip."""
	history = git("rev-list", "--first-parent", head).splitlines()
	if base not in history:
		raise ValueError("Push base outside first-parent history. Check for a rewrite.")
	pushed = history[: history.index(base)]
	transitions = sum(
		version_at(new) != version_at(old) for new, old in zip(pushed, history[1:], strict=False)
	)
	found = []
	for line in git("rev-list", "--parents", f"{base}..{head}").splitlines():
		commit, *parents = line.split()
		if all(version_at(p) != version_at(commit) for p in parents):
			found.append(commit)
	if len(found) > 1 or len(found) != transitions:
		raise ValueError("Multiple or ambiguous version changes. Review the pushed history.")
	return found


def notes_for(version, text):
	header, _, body = text.partition("\n")
	if header.strip() != f"## What's new in QOTA {version}":
		raise ValueError(f"Expected the release notes heading for QOTA {version}.")
	body = re.sub(r"<!--.*?-->", "", body, flags=re.S)
	if len(re.findall(r"[A-Za-z]{2,}", body)) < 5 or re.search(
		r"(?i)\b(TODO|TBD|FIXME|placeholder|lorem ipsum|work in progress|coming soon|to be determined)\b"
		r"|(?im:^[\s#*_-]*(?:draft|wip|pending|to be written)\s*$)",
		body,
	):
		raise ValueError("Release notes need substantive, final content.")
	return text


@dataclass(frozen=True)
class Candidate:
	version: str
	commit: str
	previous: str
	base: str
	notes: str
	notes_file: str

	@property
	def tag(self):
		return f"v{self.version}"


def candidate(head, version, expected=""):
	parts(version)
	history = iter(git("rev-list", "--first-parent", head).splitlines())
	start = next((c for c in history if version_at(c) == version), None)
	if not start:
		raise ValueError("Requested version absent from official first-parent history.")
	base = next((c for c in history if version_at(c) != version), None)
	if not base or parts(version_at(base)) >= parts(version):
		raise ValueError("The candidate must advance past its source predecessor.")
	commit = origin(start)
	if changes(base, start) != [commit] or (expected and sha(expected) != commit):
		raise ValueError(f"Expected a unique introduction at {commit}. Check the supplied SHA.")
	previous = origin(base)
	if subprocess.run(["git", "merge-base", "--is-ancestor", previous, commit]).returncode:
		raise ValueError("The predecessor is outside the candidate history.")
	path = f".github/release-notes/{version}.md"
	for file in ("Dockerfile", VERSION_FILE, "pyproject.toml", "qota/patches.txt"):
		if not git("ls-tree", commit, "--", file).startswith("100644 blob "):
			raise ValueError(f"Missing or invalid {file} at {commit}.")
	project = tomllib.loads(git("show", f"{commit}:pyproject.toml"))["project"]
	if project["name"] != "qota" or "version" not in project["dynamic"] or "version" in project:
		raise ValueError("Package must use the dynamic QOTA version.")
	dockerfile = git("show", f"{commit}:Dockerfile")
	if not all(f"ARG {key}=" in dockerfile for key in ("QOTA_VERSION", "QOTA_REVISION", "FRAPPE_REF")):
		raise ValueError("Dockerfile lacks required release arguments.")
	entry = git("ls-tree", commit, "--", path)
	if entry:
		if not entry.startswith("100644 blob "):
			raise ValueError("Expected a regular release notes file.")
		notes = notes_for(version, git("show", f"{commit}:{path}"))
	else:
		path = ""
		log = git(
			"log", "--reverse", "--topo-order", "--format=%H%x00%s%x00%b", "-z", f"{previous}..{commit}"
		)
		fields = log.removesuffix("\0").split("\0")
		notes = f"## What's new in QOTA {version}\n\nChanges since v{version_at(base)}\n"
		for oid, subject, body in zip(fields[::3], fields[1::3], fields[2::3], strict=True):
			notes += f"\n- `{sha(oid)[:12]}` {subject}\n"
			notes += "".join(f"  {line}\n" for line in body.splitlines())
	return Candidate(version, commit, version_at(base), previous, notes, path)


def detect(event, ref, head, payload):
	sha(head)
	if event == "workflow_dispatch" and ref == BRANCH:
		inputs = payload["inputs"]
		return candidate(head, inputs["version"], inputs.get("sha", ""))
	if event != "push" or payload.get("forced") or payload.get("deleted"):
		raise ValueError("Unsupported event, forced push or deletion.")
	if ref == BRANCH:
		updates = changes(sha(payload["before"]), head)
		if not updates:
			print("No __version__ change in this push.")
			return None
		return candidate(head, version_at(head), updates[0])
	if ref.startswith("refs/tags/v") and payload.get("created") and os.environ["GITHUB_ACTOR"] == "edalca":
		return candidate(head, ref.removeprefix("refs/tags/v"), sha(os.environ["GITHUB_SHA"]))
	raise ValueError("Expected version-16 or a new owner-pushed stable tag.")


def check_annotation(tag, oid, commit):
	# ls-remote peels nested tags too. Require a direct, correctly named commit tag.
	if subprocess.run(["git", "cat-file", "-e", oid]).returncode:
		git("fetch", "--no-tags", "origin", f"refs/tags/{tag}")
	if not git("cat-file", "tag", oid).startswith(f"object {commit}\ntype commit\ntag {tag}\n"):
		raise ValueError(f"Unexpected tag identity for {tag}.")


def remote_tags(c):
	"""Read object and peeled IDs together. Never infer absence from a failed fetch."""
	refs = {}
	for line in git("ls-remote", "origin", BRANCH, "refs/tags/v*").splitlines():
		oid, name = line.split("\t")
		refs[name.removeprefix("refs/tags/")] = sha(oid)
	tip = refs[BRANCH]
	if git("rev-parse", "refs/remotes/origin/version-16").strip() != tip:
		git("fetch", "--no-tags", "origin", BRANCH)
		if git("rev-parse", "FETCH_HEAD").strip() != tip:
			raise ValueError("Official branch changed during verification.")
	if git("rev-parse", "HEAD").strip() not in git("rev-list", "--first-parent", tip).splitlines():
		raise ValueError("Orchestration commit is no longer on version-16. Check for a rewrite.")
	git("merge-base", "--is-ancestor", c.commit, tip)
	versions = [t[1:] for t in refs if t.startswith("v") and STABLE.fullmatch(t[1:]) and t != c.tag]
	if max(versions, key=parts, default=None) != c.previous or refs.get(f"v{c.previous}^{{}}") != c.base:
		raise ValueError(f"Expected v{c.previous} at {c.base} as latest predecessor. Check newer tags.")
	if c.tag in refs and refs.get(c.tag + "^{}") != c.commit:
		raise ValueError(f"Expected an annotated {c.tag} pointing to {c.commit}.")
	check_annotation(f"v{c.previous}", refs[f"v{c.previous}"], c.base)
	if c.tag in refs:
		check_annotation(c.tag, refs[c.tag], c.commit)
	return refs[f"v{c.previous}"], refs.get(c.tag, "")


def publish_tag(c, before):
	ref = f"refs/tags/{c.tag}"
	message = (
		f"QOTA {c.version}\n\nStable release for Frappe 16.\n\nCommit: {c.commit}\nPrevious: v{c.previous}"
	)
	message += f"\n\nRelease notes: {c.notes_file}\n" if c.notes_file else f"\n\n{c.notes}"
	git(
		"-c",
		"user.name=github-actions[bot]",
		"-c",
		"user.email=41898282+github-actions[bot]@users.noreply.github.com",
		"tag",
		"--annotate",
		"--no-sign",
		"--cleanup=verbatim",
		"-F",
		"-",
		c.tag,
		c.commit,
		data=message.encode(),
	)
	oid = git("rev-parse", ref).strip()
	if git("cat-file", "tag", ref).partition("\n\n")[2] != message:
		raise ValueError("Unexpected local tag annotation.")
	if remote_tags(c) != before:
		raise ValueError("Remote tags changed before push. Revalidate the candidate.")
	git("-c", "push.followTags=false", "push", "origin", f"{oid}:{ref}")
	if remote_tags(c) != (before[0], oid):
		raise ValueError("Remote tag object changed after push.")
	return oid
