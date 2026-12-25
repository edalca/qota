"""Validate a single Actions run and bind each operation to its reviewed remote state."""

import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.error import URLError

import images
import release
from candidate import BRANCH, detect, git, publish_tag, remote_tags, sha

NEXT = {"tag": "image", "image": "release"}


def output(**values):
	with Path(os.environ["GITHUB_OUTPUT"]).open("a") as stream:
		for key, value in values.items():
			print(f"{key}={json.dumps(value, separators=(',', ':'))}", file=stream)


def summary(message):
	print(message)
	with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as stream:
		print(message + "\n", file=stream)


def inspect(stage, c, inputs):
	tags = remote_tags(c)
	if stage != "tag" and not tags[1]:
		raise ValueError("A verified annotated tag is required. Run Tag first.")
	if inputs.get("tag_object") and sha(inputs["tag_object"]) != tags[1]:
		raise ValueError("The dispatched tag object no longer matches Git.")
	exists = release.release_state(c, tags)
	digest, aliases = images.Registry().inspect(c, released=exists or stage == "release")
	if digest and not tags[1]:
		raise ValueError("A version image exists without its Git tag. Investigate before recovery.")
	if not tags[1] and not all(aliases.values()):
		raise ValueError("Predecessor Docker aliases are incomplete. Check the previous publication.")
	if inputs.get("digest") and images.digest(inputs["digest"]) != digest:
		raise ValueError("The dispatched digest differs from Docker Hub.")
	return dict(
		version=c.version,
		commit=c.commit,
		previous=tags[0],
		tag=tags[1],
		digest=digest,
		aliases=aliases,
		released=exists,
	)


def dispatch(stage, c, state):
	target = NEXT[stage]
	url = f"repos/{release.REPO}/actions/workflows/{target}.yml"
	inputs = dict(version=c.version, sha=c.commit, tag_object=state["tag"], dry_run=False)
	if target == "image":
		inputs["continue_release"] = True
	else:
		inputs["digest"] = state["digest"]

	# A second recovery may be queued ahead of the first downstream run.
	title = f"{target.title()} {c.version} {state['tag']}"
	runs = subprocess.check_output(
		[
			"gh",
			"api",
			"--paginate",
			"--slurp",
			url + "/runs?branch=version-16&event=workflow_dispatch&per_page=100",
		]
	)
	for page in json.loads(runs):
		for run in page["workflow_runs"]:
			if (
				run["status"] != "completed"
				and run["display_title"] == title
				and run["actor"]["login"] == "github-actions[bot]"
			):
				summary(f"Skipped duplicate dispatch. {target.title()} run {run['id']} is still active.")
				return
	data = json.dumps(dict(ref="version-16", inputs=inputs)).encode()
	response = subprocess.check_output(
		[
			"gh",
			"api",
			url + "/dispatches",
			"--method",
			"POST",
			"-H",
			"X-GitHub-Api-Version: 2026-03-10",
			"--input",
			"-",
		],
		input=data,
	)
	run_id = int(json.loads(response)["workflow_run_id"])
	summary(
		f"Dispatched [{target.title()} #{run_id}](https://github.com/{release.REPO}/actions/runs/{run_id}) "
		f"for {c.tag} at `{c.commit}`. Check that run for completion."
	)


def main(stage, operation):
	env = os.environ
	if env["GITHUB_REPOSITORY"] != release.REPO or env["GITHUB_REF"] != BRANCH:
		raise ValueError("Expected edalca/qota on version-16.")
	event = env["GITHUB_EVENT_NAME"]
	if stage not in ("tag", "image", "release") or (stage != "tag" and event != "workflow_dispatch"):
		raise ValueError("Unsupported workflow or event.")
	head = sha(git("rev-parse", "HEAD").strip())
	if head != sha(env["GITHUB_SHA"]):
		raise ValueError("Unexpected orchestration checkout.")
	payload = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_bytes())
	c = detect(event, BRANCH, head, payload)
	if not c:
		summary("Tag skipped. No version change or downstream publication.")
		return
	inputs = payload.get("inputs", {})
	execute = event == "push" or inputs.get("dry_run") == "false"
	chain = stage in NEXT and (event == "push" or inputs.get("continue_" + NEXT[stage]) == "true")
	if operation != "check" and not execute:
		raise ValueError("Manual publication requires validation-only mode to be explicitly disabled.")
	state = inspect(stage, c, inputs)
	tags = (state["previous"], state["tag"])
	oid, aliases = state["digest"], state["aliases"]
	required = {
		"tag": not tags[1],
		"image": not oid or any(d != oid for d in aliases.values()),
		"release": not state["released"],
	}[stage]
	if operation == "check":
		write = execute and required
		send = execute and chain and not state["released"]
		summary(
			f"**{stage.title()} validated QOTA {c.version}** at `{c.commit}` after v{c.previous}. "
			f"Notes from `{c.notes_file or 'accumulated commits'}`. "
			f"{c.tag} object `{tags[1] or 'pending'}`, image `{oid or 'pending'}`, aliases `{aliases}`. "
			f"Release {'published' if state['released'] else 'pending'}. "
			f"{'Write requested' if write else 'Writes skipped'}. "
			f"{'Dispatch requested' if send else 'No dispatch'}."
		)
		output(state=state, write=write, chain=send)
		return
	if state != json.loads(env["STATE"]):
		raise ValueError("Remote state changed since validation. Start a fresh run.")
	if operation == "dispatch" and chain and not required and not state["released"]:
		dispatch(stage, c, state)
		return
	if operation != "publish" or not required:
		raise ValueError("No pending operation authorized.")

	if stage == "tag":
		state["tag"] = publish_tag(c, tags)
		summary(f"Created and verified annotated {c.tag} `{state['tag']}` at `{c.commit}`.")
	elif stage == "image":

		def guard():
			if remote_tags(c) != tags:
				raise ValueError("Remote tags changed during Image.")
			return release.release_state(c, tags)

		digest = images.publish(c, guard, (oid, aliases))
		state.update(digest=digest, aliases=dict.fromkeys(aliases, digest))
		changed = [key for key, value in {c.version: oid, **aliases}.items() if value != digest]
		summary(
			f"{'Reused' if oid else 'Built'} `{images.IMAGE}@{digest}` for {c.tag}. "
			f"Promoted {', '.join(changed)}."
		)
	else:
		release.publish(c, tags)
		state["released"] = True
		if inspect(stage, c, inputs) != state:
			raise ValueError("Final verification failed. Inspect the Release and Docker tags.")
		summary(
			f"Published and verified [QOTA {c.version}](https://github.com/{release.REPO}/releases/tag/{c.tag}) "
			f"at `{c.commit}` with digest `{oid}`."
		)
	output(state=state)


if __name__ == "__main__":
	try:
		main(*sys.argv[1:])
	except (URLError, KeyError, TypeError, ValueError, subprocess.CalledProcessError) as error:
		reason = (
			f"Docker Hub lookup failed ({getattr(error, 'code', 'network')})"
			if isinstance(error, URLError)
			else str(error)
		)
		summary(f"**{sys.argv[1].title()} stopped** during {sys.argv[2]}. Check the log before retrying.")
		sys.exit(f"Publication stopped: {reason}")
