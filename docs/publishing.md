# Publishing QOTA

Three independent GitHub Actions workflows publish stable QOTA versions from
`edalca/qota`. They run the automation checked out at the event SHA on
`version-16`. The commit that first introduced the version supplies the
product, Dockerfile and release text, even during a later recovery.

| Workflow | Trigger | Writes | Next run |
| --- | --- | --- | --- |
| [Tag](../.github/workflows/tag.yml) | Push to `version-16` or manual dispatch | An annotated Git tag | Image |
| [Image](../.github/workflows/image.yml) | Dispatch from Tag or manual dispatch | Docker Hub image and tags | Release |
| [Release](../.github/workflows/release.yml) | Dispatch from Image or manual dispatch | A stable GitHub Release | None |

## Prepare and publish a version

1. Finish testing the product and its [upgrade path](upgrading.md). Check that
   the preceding version has an annotated Git tag, a stable GitHub Release and
   matching Docker images. Complete any pending publication first.
2. Set the single literal `__version__` in `qota/__init__.py` to a higher stable
   `16.Y.Z`. Flit derives package metadata from this value. Components are
   decimal integers without leading zeros. Minor and patch numbers may skip
   values. Prereleases, development suffixes, downgrades and major changes
   are rejected. The workflow never edits or commits a version.
3. Prepare `.github/release-notes/<version>.md` in English. Use the exact
   heading below with the new version. Describe the changes, operational impact
   and upgrade requirements. Use at least five words of substantive text.
   Remove provisional markers such as TODO and TBD.

   ```markdown
   ## What's new in QOTA 16.12.0

   Operators can filter the collection report by payment method.
   ```

   The Release uses the complete file verbatim. Empty, provisional, mismatched
   and non-regular files block publication. **Only an absent file** selects
   the fallback. In that case the annotated tag and Release include the same
   chronological list of commit IDs, subjects and bodies since the preceding
   tag through the introduction commit. Review that range for public use.
4. Commit the version, notes and remaining product changes **together**, then
   push the reviewed branch.

   ```bash
   git push origin version-16
   ```

5. Follow **Actions → Tag**, then **Image** and **Release**. Each dispatch
   links to a separate run. Check its outcome before assuming completion.
   A push that keeps the version unchanged ends after detection. A multi-commit
   push may contain one transition. Later changes in that push are excluded
   from the product. Forced pushes, ambiguous history and multiple transitions
   block publication.

## Chaining and access

Keep all three workflows on the default branch `version-16`. Tag and Image
[dispatch the next workflow](https://docs.github.com/en/rest/actions/workflows#create-a-workflow-dispatch-event)
on that branch with `GITHUB_TOKEN`. GitHub
[allows this event](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow)
even when an automated tag push would produce no run. None of the three
workflows subscribes to tag pushes. Pushing a historical tag manually can
still execute the workflow stored in that historical commit.

Each dispatch supplies the version, introduction SHA and annotated tag
object. The version determines the single allowed tag name. Image also
passes the verified Docker digest to Release. Each recipient resolves
the identities again and checks them against the supplied values.

- All checks use `contents: read`. Only Tag and Release publication jobs
  request `contents: write`. Only dispatch jobs add `actions: write` to
  read access. No personal GitHub credentials are required.
- Image uses public reads and `contents: read`. Only its pending publication
  job sets up Buildx and signs in with `DOCKERHUB_USERNAME` and
  `DOCKERHUB_TOKEN` (fallbacks `DOCKER_USERNAME` and `DOCKER_PASSWORD`).
  Keep QOTA, Frappe and the Docker repository publicly readable.
- All runs share the [same concurrency group](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency).
  Up to 100 runs can wait without replacing a pending run. Each sender
  returns after dispatch so its successor can start. Queue order can differ
  from push order. Complete earlier versions first. Check Actions before
  repeating a dispatch if the response was lost. The sender checks for an
  active bot run with the same version and tag object.
- Protect the official branch and release tags against changes and deletion.
  Restrict external Docker writers. GitHub provides no atomic requirement
  that a tag still exist when creating a Release. An external deletion in
  that interval could cause implicit tag creation. Docker promotions also
  span separate reads and writes. External writers are outside the queue.

## What gets verified

**Tag** reads the literal assignment statically, follows all parents with
the same version and checks the introduction against official history.
The predecessor must be the highest other stable tag and Release, with a
verified version image. The bot creates an annotated tag without force and
checks both the remote object and its peeled commit. A reusable tag must
name the correct tag and point directly to the introduction commit.

**Image** builds `linux/amd64` in a detached worktree at that commit. The
Dockerfile verifies the QOTA tag, `QOTA_VERSION`, `QOTA_REVISION` and the
Frappe `version-16` branch against its resolved `FRAPPE_REVISION`. Buildx
pushes by digest first. Public registry reads check the index, manifest and
configuration hashes, platform, OCI source, version, revision and Frappe
metadata. Older branch-only builds can lack a Frappe SHA when the tagged
workflow confirms that build method.

An existing version image is reused. Missing promotions assign
`edalca/qota:<version>`, `:16` and `:latest` in order. Moving tags must be
absent or match the candidate or verified predecessor. The publisher checks
all three references before and after each change. A conflicting digest or
a newer stable publication stops the run.

**Release** requires the original annotated tag and all three verified
Docker digests to agree. It checks for conflicting Releases and posts
**QOTA <version>** with the full notes, draft and prerelease disabled.
It verifies the Git tag immediately before and after the request and
checks the returned publication through a fresh read of its tag name,
title, status and body. It verifies Docker again without logging in.

GitHub's [Create a release](https://docs.github.com/en/rest/releases/releases#create-a-release)
can require workflow write access when the requested target changes
workflow files relative to the default branch. The built-in token cannot
obtain that permission. For a pre-existing tag the publisher omits
`target_commitish`. The response may name the default branch. The Git tag
object and peeled SHA establish product identity.

## Validate or recover

Open **Actions → the required workflow → Run workflow**. Select
**version-16**, enter the version without `v` and keep **Validate only**
checked. The expected lowercase 40-character commit SHA is optional.
Image and Release also accept the annotated tag object SHA, and Release
accepts a Docker digest. Leave these optional checks blank to resolve
them automatically. Validation cannot prove write access or build success.

Review the summary. Repeat with **Validate only** unchecked to execute
the pending operation. Manual runs stop at their own stage by default.
Select **Continue with Image** to run Image and then Release, or
**Continue with Release** to finish after Image. Each run checks remote
state again. A completed publication needs no further dispatch.

| Observation | Response |
| --- | --- |
| No version change | Use manual dispatch for outstanding work. |
| Missing or conflicting predecessor | Check first-parent history, Git tags, Docker images and Releases. Finish the predecessor first. |
| Missing tag | Run Tag. If GitHub rejects a historical target, review repository rules and the workflow diff with the owner. An authorized maintainer may need to create the annotation at the exact commit. Never retarget to the branch tip. |
| Tag exists, build or login failed | Check Docker credentials and logs. Run Image. An unnamed upload may require another build. |
| Version image exists, promotion pending | Run Image to resume from the verified digest. |
| Docker complete, Release pending | Run Release alone. For HTTP 403 or 404 check repository access, contents permissions and tag rules. Verify the existing tag before any owner-assisted publication. |
| Existing correct Release | Validation succeeds. Execution skips completed writes. |
| Unexpected tag object, image, moving tag or Release | Stop and inspect remote history. Never force, replace or delete a conflicting artifact. |
| Registry lookup failed | Check availability, public read access and pull limits. A failed request cannot authorize replacement. |

## Verify a completed publication

Set `version` to the published value. Compare the peeled Git SHA with the
summary and check the top-level digest for every image.

```bash
version=16.12.0
git ls-remote origin "refs/tags/v$version" "refs/tags/v$version^{}"
for tag in "$version" 16 latest; do
  docker buildx imagetools inspect "edalca/qota:$tag"
done
```

Check the stable Release title and body on GitHub. For a fresh automated
check of the latest publication, dispatch validation-only with its exact SHA.

To test the publisher in isolation, run
`python3 qota/tests/release_automation.py -v` from a full Git clone with
Python 3.11 or later. The tests use temporary local Git remotes and simulated
GitHub and Docker services. They require no site or publishing credentials.
