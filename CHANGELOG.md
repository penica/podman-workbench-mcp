# Changelog

This project follows [Semantic Versioning](https://semver.org/).

## [0.2.3] - 2026-12-22
Documentation and sample file only; first public release.
- Example paths are under `/opt`.

## [0.2.2] - 2026-12-22
Documentation only.
- Deployment example uses placeholder addresses and paths.
- Installation instructions download the wheel from the GitHub release.

## [0.2.1] - 2026-12-22
Documentation only; no setting or behaviour changes.
- Installation instructions for coding agents (`docs/INSTALL-FOR-AI.md`).
- README: security warning, client setup, prompt for installing with an agent.

## [0.2.0] - 2026-12-22
- Portal API under `/api/v1` (off by default, `api_enabled`), optional own token (`api_token`): containers of
  all projects including unassigned ones (read-only), logs, start, stop, restart, remove, prune per project.

## [0.1.0] - 2026-12-22
First release.
- MCP server over stdio and Streamable HTTP, 27 tools.
- Containers: run (also one-off with stdin), create, exec, process list, logs, stats with memory peak,
  start, stop, restart, remove; hardening options, tmpfs, log size, pull policy, no network.
- Images (build, pull, list, remove), volumes, networks with fixed subnets and addresses.
- Compose up/ps/down with a checked subset of the Compose format.
- Policy: project label, project mounts, build roots, device allowlist, limits, publish address.
- Prune and optional automatic clean-up with a keep label.
