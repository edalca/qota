# Publishing QOTA

The [Release workflow](../.github/workflows/release.yml) publishes stable
versions from `edalca/qota` on `version-16`. The commit that introduces the
version determines the product, Dockerfile and release text. A later revision
can run the workflow without becoming the product revision.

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

5. Watch **Actions → Release** and verify the summary. An ordinary push without
   a version change ends after detection. A multi-commit push may contain one
   version transition. Later changes in the same push are excluded from the
   image and notes. A forced push, ambiguous merge, missing base or multiple
   changes stops publication. Resolve the history question before recovery.

## Publisher configuration and safeguards

Keep QOTA, the upstream Frappe repository and the Docker Hub image publicly
readable. The runner checks public registry manifests, config digests and OCI
labels. Docker Hub publishing uses `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN`
with the existing `DOCKER_USERNAME` and `DOCKER_PASSWORD` fallbacks. The
account must have push access to `edalca/qota`. Keep these secrets in Actions.

The workflow uses the repository's `GITHUB_TOKEN`. Detection and Docker have
read access to contents. Only tagging and Release creation request write
access. Repository rules must allow these operations. Keep the workflow on
the default branch for manual dispatch. Protect the official branch and
release tags, restrict Docker writers and reserve the moving tags for this
workflow. External writers cannot participate in the Actions concurrency lock.

All stages share one [concurrency group](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency).
Runs wait without interrupting an active publication. Queue order can differ
from push order. If a later run starts first, finish its predecessor before
retrying. Each run rechecks remote state at sensitive steps.

- **Git.** Detection reads the assignment statically, follows parents with
  the same value and checks the predecessor against the highest other stable
  tag and Release. The bot creates an annotated `v16.Y.Z` and checks the
  remote tag object and peeled commit. An identical target with a valid
  annotation can be reused. Never move, replace or delete a published tag.
  The remaining jobs run directly because [token-created pushes normally do
  not trigger another workflow](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow).
- **Docker.** Buildx uses a separate detached worktree at the verified SHA,
  Frappe `version-16`, `QOTA_VERSION` and `QOTA_REVISION`. The Dockerfile
  clones the public tag and checks the checkout and installed package.
  Buildx pushes by digest, then assigns `edalca/qota:<version>`, `:16` and
  `:latest` to that digest in order. A verified version image is reused.
  Existing moving tags must match the candidate or its verified predecessor.
- **GitHub.** After all three Docker tags agree, the workflow publishes
  **QOTA <version>** as a stable Release and reads back its tag, target,
  title, status and body. The final check compares the Docker digest again.
  No build archive or credentials are uploaded as workflow artifacts.

## Validate or recover

Open **Actions → Release → Run workflow**, select **version-16**, enter
`version` without the `v` prefix and preferably supply `sha` as the full
40-character lowercase introduction commit. Leave **Validate only, without
publishing** selected for the first run. Review the commit, notes source,
predecessor, tag and image state. This mode performs read-only checks.
It cannot prove write permissions, credentials or build success.

To publish, repeat the same inputs with validation-only unchecked. Use a
fresh dispatch after a partial failure so detection reads the current state.
A missing tag is created on the original commit even if later commits have
kept the version unchanged. Do not bump the version to retry.

| Observation | Response |
| --- | --- |
| Version unchanged | No publication is due from that push. Use dispatch for an outstanding version. |
| Missing predecessor or multiple transitions | Check the first-parent log and remote versions. Recover pending versions in ascending order. |
| Tag push denied | Inspect tag rules and Actions permissions. GitHub can restrict historical targets with different workflow files. Stop and have the owner review the exact target. Never retarget to the branch tip. |
| Tag exists, build or login failed | Check Docker credentials, network access and build logs. Retry with the same SHA. Unnamed uploads can be rebuilt. |
| Version image exists, moving tag pending | Retry to reuse its verified digest and complete the missing promotion. |
| Docker complete, Release missing | Retry to verify all three digests and publish the original text without rebuilding. |
| Release already complete | Validation confirms the published state. Repeated publication skips completed writes. |
| Unexpected tag object, digest, label, newer version or conflicting Release | Stop. Compare remote evidence with the run summary. Never force a tag or overwrite an uncertain image or Release. |
| Registry lookup failed | Check public pull access, rate limits and availability. Failed requests do not authorize a replacement. |

The owner can also push a new annotated stable tag for an introduction
commit containing this workflow. The tag event must pass the same checks
and use the official branch's orchestration code. Prefer dispatch for recovery.
A manual tag push to historical code can execute that revision's older workflow.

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
