"""Check GitHub Releases and publish stable notes for an existing annotated tag."""

import json
import subprocess

from candidate import STABLE, parts, remote_tags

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
		or found[0]["name"] != f"QOTA {c.version}"
		or found[0]["body"] != c.notes
	):
		raise ValueError("Existing Release conflicts with the annotated tag, stable status, title or notes.")
	return True


def publish(c, tags):
	# An explicit historical target can require Workflows write even for an existing tag.
	# GitHub has no atomic create-only-if-tag-exists option. Protect tags against deletion.
	if not tags[1] or release_state(c, tags):
		raise ValueError("Expected an existing tag and a pending Release.")
	if remote_tags(c) != tags:
		raise ValueError("Tag identity changed before Release creation.")
	data = dict(
		tag_name=c.tag,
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
	if remote_tags(c) != tags or not release_state(c, tags):
		raise ValueError("Release or tag verification failed after publication. Inspect GitHub.")
