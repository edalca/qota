# Publishing QOTA 16.11.0

The [Release workflow](../.github/workflows/release.yml) runs on a GitHub `push`
to a tag matching `v*`. Pushing the branch alone does not start it. The workflow
accepts stable `vX.Y.Z` tags matching `qota.__version__`.

1. Verify that the final commit on `version-16` contains the complete release,
   including the tested upgrade path, version `16.11.0`, and
   [release notes](../.github/release-notes/16.11.0.md). Check that the public
   repository is accessible to the Docker build and that the release job can
   write repository contents and push to `edalca/qota` with the Docker Hub
   secrets `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN` (fallbacks
   `DOCKER_USERNAME` and `DOCKER_PASSWORD`).
2. When ready to publish, push the reviewed branch, create the tag on the
   verified commit, and push only that tag. Replace `<release-commit>` with
   its full commit SHA.

   ```bash
   git push origin version-16
   git tag -a v16.11.0 -m "QOTA 16.11.0" '<release-commit>'
   git push origin refs/tags/v16.11.0
   ```

3. Follow **Actions → Release**. The job verifies the remote tag and skips
   publication if the stable release already exists. Otherwise it builds
   the root Dockerfile with Frappe `version-16` and the tagged QOTA source,
   then pushes `edalca/qota:16.11.0`, `edalca/qota:16`, and `edalca/qota:latest`
   to Docker Hub. It then creates **QOTA 16.11.0** on GitHub using the notes
   file from the tag. If the file is absent, GitHub generates the notes.
   Verify the three image tags and the published release text.

The job uses the GitHub repository token and public actions. The Docker
build reads the tagged source from the public QOTA repository and Frappe
from its public upstream. Check that both are accessible without private
checkout credentials. The workflow does not upload a wheel or an image
archive to GitHub. It publishes the images before creating the GitHub
Release. If the last step fails, check Docker Hub before retrying and
keep the verified tag on the same commit.
