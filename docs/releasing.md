# Releasing sdk-kit

sdk-kit uses [release-please](https://github.com/googleapis/release-please) with Conventional
Commits on `main` (`feat:`, `fix:`, `feat!:`):

1. Every push to `main` updates the release PR (version bump in `sdk_kit/__init__.py`,
   `CHANGELOG.md`).
2. Merging it tags `vX.Y.Z` and creates the GitHub release. The first release is `v0.1.0`
   (config: `.github/release-please-config.json`, manifest `.github/.release-please-manifest.json`).
3. The `major-tag` job moves `v0` (the major) to the new release.

Generated repositories call the reusable workflows and check out sdk-kit (`sdk-kit check`) at
`@v0` (since 0.6.0; earlier renders used `@main`): minor and patch releases arrive automatically
when `v0` moves, a new major is an explicit change, and an unreleased push to `main` never runs in
a generated repository.

To let the release PR trigger CI, add a `RELEASE_PLEASE_TOKEN` secret (a fine-grained token or
GitHub App token with contents and pull-requests write); without it the default `GITHUB_TOKEN` is
used and CI on the release PR must be started by hand.

## Verify before a release

Before a release of the service SDKs (and again after it, with the released version), check the
published packages end to end:

- [Matrix check](matrix-check.md): every package x language against CI on `main`, coverage,
  GitHub releases, the public registries, a fresh-container install, docs and package metadata
  (`make matrix-check ARGS="--version auto"`).
- [Cross-service scenario](cross-service.md): the six observability and secrets packages working
  together against one Docker stack in every language (`make scenario`).
- [Published conformance](conformance-published.md): each service's Docker test suite against the
  packages installed from the registries at the release tag (`make conformance-published`).

All three write their results to `build/<tool>/<UTC stamp>/` (or `--out DIR`) and exit 0 only
when everything passes.
