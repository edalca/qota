"""Run one guarded stage of the official Release workflow."""

import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.error import URLError

import images
from candidate import BRANCH, STABLE, candidate, detect, git, parts, publish_tag, remote_tags, sha

REPO = "edalca/qota"
API = f"repos/{REPO}/releases"


def releases():
	data = subprocess.check_output(["gh", "api", "--paginate", "--slurp", API + "?per_page=100"])
	return [item for page in json.loads(data) for item in page]


def release_state(c, tags):
	items = releases()
	stable = [
		item["tag_name"][1:]
		for item in items
		if item["tag_name"].startswith("v")
		and STABLE.fullmatch(item["tag_name"][1:])
		and not item["draft"]
		and not item["prerelease"]
	]
	if max((v for v in stable if v != c.version), key=parts, default=None) != c.previous:
		raise ValueError(f"Complete the stable v{c.previous} Release first. Check for later releases.")
	found = [item for item in items if item["tag_name"] == c.tag]
	if not found:
		return False
	if (
		len(found) != 1
		or not tags[1]
		or c.version not in stable
		or found[0]["target_commitish"] != c.commit
		or found[0]["name"] != f"QOTA {c.version}"
		or found[0]["body"] != c.notes
	):
		raise ValueError("Existing Release conflicts with the annotated tag, stable status, title or notes.")
	return True


def create_release(c):
	data = dict(
		tag_name=c.tag,
		target_commitish=c.commit,
		name=f"QOTA {c.version}",
		body=c.notes,
		draft=False,
		prerelease=False,
		generate_release_notes=False,
	)
	subprocess.run(
		["gh", "api", API, "--method", "POST", "--input", "-", "--silent"],
		input=json.dumps(data).encode(),
		check=True,
	)


def output(**values):
	with Path(os.environ["GITHUB_OUTPUT"]).open("a") as stream:
		for key, value in values.items():
			print(f"{key}={value}", file=stream)


def summary(message):
	print(message)
	with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as stream:
		print(message, file=stream)


def main(stage):
	env = os.environ
	if env["GITHUB_REPOSITORY"] != REPO:
		raise ValueError("Release only runs in edalca/qota.")
	head = sha(git("rev-parse", "HEAD").strip())
	ref = env["GITHUB_REF"]
	if ref == BRANCH and head != sha(env["GITHUB_SHA"]):
		raise ValueError("Unexpected orchestration checkout.")
	if stage == "detect":
		c = detect(
			env["GITHUB_EVENT_NAME"], ref, head, json.loads(Path(env["GITHUB_EVENT_PATH"]).read_bytes())
		)
		if not c:
			return
		tags = remote_tags(c)
		if ref != BRANCH and not tags[1]:
			raise ValueError("The pushed tag no longer exists.")
		exists = release_state(c, tags)
		current, moving = images.Registry().inspect(c, exists)
		if current and not tags[1]:
			raise ValueError("A version image exists without its Git tag. Investigate before recovery.")
		summary(
			f"Validated **{c.tag}** at `{c.commit}` after v{c.previous}. "
			f"Notes from `{c.notes_file or 'accumulated commits'}`. "
			f"Tag `{tags[1] or 'pending'}`, Release {'published' if exists else 'pending'}, "
			f"image `{current or 'pending'}`, aliases `{moving}`."
		)
		output(version=c.version, commit=c.commit, head=head, previous=tags[0], tag=tags[1])
		return

	if env["GITHUB_EVENT_NAME"] == "workflow_dispatch":
		inputs = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_bytes())["inputs"]
		if ref != BRANCH or inputs.get("dry_run") != "false":
			raise ValueError("Manual publication requires validation-only mode to be explicitly disabled.")
	if head != sha(env["ORCHESTRATOR"]):
		raise ValueError("Orchestration revision changed.")
	c = candidate(head, env["VERSION"], sha(env["COMMIT"]))
	tags = (sha(env["PREVIOUS_OBJECT"]), env["TAG_OBJECT"])

	def guard():
		if remote_tags(c) != tags:
			raise ValueError("Remote tags changed. Start a new validation run.")
		return release_state(c, tags)

	exists = guard()
	if stage == "tag":
		oid = tags[1] or publish_tag(c, tags)
		summary(f"Verified annotated {c.tag} `{oid}` at `{c.commit}`.")
		output(tag=oid)
	elif not tags[1]:
		raise ValueError("A verified annotated tag is required.")
	elif stage == "docker":
		oid = images.publish(c, guard)
		output(digest=oid)
		summary(f"Verified `{images.IMAGE}@{oid}` for {c.version}, 16 and latest.")
	elif stage == "release":
		registry = images.Registry()
		if registry.inspect(c, released=True)[0] != images.digest(env["DIGEST"]):
			raise ValueError("Docker digest changed before the Release.")
		if not exists and not guard():
			create_release(c)
		if not guard() or registry.inspect(c, released=True)[0] != env["DIGEST"]:
			raise ValueError(
				"Final verification failed. Inspect the Release and Docker tags before retrying."
			)
		summary(
			f"Verified [QOTA {c.version}](https://github.com/{REPO}/releases/tag/{c.tag}) "
			f"at `{c.commit}` with digest `{env['DIGEST']}`."
		)
	else:
		raise ValueError("Unknown release stage.")


if __name__ == "__main__":
	try:
		main(sys.argv[1])
	except URLError as error:
		sys.exit(f"Docker Hub lookup failed ({getattr(error, 'code', 'network')}). Check access and retry.")
	except (KeyError, TypeError, ValueError, subprocess.CalledProcessError) as error:
		sys.exit(f"Release stopped: {error}")
