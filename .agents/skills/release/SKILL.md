---
name: release
description: Cut a new linkedin-mcp-server release.
---

# Release

```bash
git checkout main && git pull
uv version --bump minor          # or: major, patch — updates pyproject.toml AND uv.lock
uv run scripts/prepare_release.py  # writes the version into the six derived files below
uv run towncrier build --version "$(uv version --short)" --yes
# optional: under the new version heading in docs/CHANGELOG.md, above the categories, add a `### Highlights` list of up to three `**Lead-in.** sentence ([#N](link))` bullets
git add pyproject.toml uv.lock manifest.json docker-compose.yml .github/mcp/server.json plugins/linkedin-mcp-server/.codex-plugin/plugin.json plugins/linkedin-mcp-server/.claude-plugin/plugin.json plugins/linkedin-mcp-server/.cursor-plugin/plugin.json docs/CHANGELOG.md  # docs/CHANGELOG.md again, for the Highlights edit
gt create -m "chore(release): Bump version to X.Y.Z"
gt submit                        # merge PR to trigger release workflow
```

`scripts/prepare_release.py` writes the version from `pyproject.toml` into `manifest.json`, `docker-compose.yml`, `.github/mcp/server.json` and the Codex, Claude Code, and Cursor plugin manifests under `plugins/linkedin-mcp-server/`. The bump pull request carries those files, and the release publishes and tags the merged commit without committing anything. `prepare_release.py --check` runs in `lint-and-check` and again in the release workflow before anything is published, and fails on any of those files or `uv.lock` that disagrees with `pyproject.toml`.

After the bump PR merges, approve the release run's pending `pypi` and `docker` deployments with `gh api -X POST repos/stickerdaniel/linkedin-mcp-server/actions/runs/<run>/pending_deployments -F 'environment_ids[]=19544545047' -F 'environment_ids[]=26928712832' -f state=approved -f comment=Release`, then confirm the tag, PyPI, Docker Hub and the GitHub Release.

After the workflow completes, file a PR against
[`docker/mcp-registry`](https://github.com/docker/mcp-registry) updating
`servers/linkedin-mcp-server/server.yaml`. Docker's own sweep refreshes
`source.commit` only, and only for images in its `mcp/` namespace
(`cmd/ci/update_pins.go`); this entry names `stickerdaniel/linkedin-mcp-server`,
so neither its tag nor its pin ever moves on its own. Skipping it is why that
entry sat on 1.4.0 for a year.

The first such PR is more than a tag: that entry still advertises a
`LINKEDIN_COOKIE` secret and a `USER_AGENT` field for an authentication path
this server no longer has, and `USER_AGENT` now refuses to start
(`config/loaders.py`). It needs the session directory as a mount instead. Docker
validates a changed entry by pulling the image and listing its tools over stdio,
so the tag it moves to has to be a release where that works.

**Cursor Marketplace:** after the plugin is on `main`, submit this public repository at [cursor.com/marketplace/publish](https://cursor.com/marketplace/publish). Review is manual; the checklist is in [Cursor's plugin reference](https://cursor.com/docs/reference/plugins) (kebab-case name, relative paths, committed logo, README, local install verified).

`.github/mcp/server.json` is a different registry: the official one at
`registry.modelcontextprotocol.io`, which is a service reached through
`mcp-publisher` and has no PR flow. Use the explicit path for
`mcp-publisher validate .github/mcp/server.json` or
`mcp-publisher publish .github/mcp/server.json`. This server has never been listed there.
Publishing is a maintainer decision rather than a release step, and it cannot
succeed before a release that carries the `mcp-name` token in `README.md` and
the `io.modelcontextprotocol.server.name` label in the `Dockerfile`: ownership
is proved against the *published* PyPI description and image config, so the
markers have to ship first and no local edit can repair an artifact already on
PyPI.

Two things about that entry are outside its own control, both measured against
Docker MCP Gateway, which converts official-registry entries into its catalog.
Neither is a reason to write the entry differently, and both are reasons not to
promise that listing alone makes the server work everywhere.

An `isSecret` variable loses its optionality on the way in, because the catalog
secret keeps only a name and an environment variable, and the add flow then
treats every converted secret as required. The three optional proxy credentials
therefore read as missing for anyone who does not use a proxy, which is nearly
everyone.

A writable host bind needs the operator to name its exact path in
`MCP_GATEWAY_DOCKER_BIND_ALLOW_WRITABLE_PATHS`. By default the gateway allows
binds only under the temporary directories and mounts those read-only, and a
separate variable widens the read-only set without making anything writable. The
session directory has to be written to, and no field in `.github/mcp/server.json`
can ask for that.
