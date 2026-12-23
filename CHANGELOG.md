# Changelog

This project follows [Semantic Versioning](https://semver.org/).

## [0.5.0] - 2026-12-23
- **Changed:** containers and Compose services get an init as PID 1 (Podman's `--init`, catatonit) unless
  `init` says otherwise or the image's command is an init itself (`/init`, systemd, tini, dumb-init, ...).
  Zombies are reaped and a stop takes effect at once. A process killed by a signal now gives 128+signal (also
  one that signals itself), and a missing command no longer fails at start: the container exits with code 1. An image that starts its own
  init from a wrapper script needs `init=false`. New setting `default_init`; `false` gives the old behaviour.
  On a host without catatonit the container starts without init, with a warning.
- `container_run` and `container_create` report `init`; `compose_up` reports `warnings`.
- A Compose stack made by an older version is recreated by its next `compose_up` if its services gain an init.
- A stop of the HTTP server ends within seconds. Before, an open `subscriptions/listen` stream or a call in
  flight held it until the service manager killed it. Calls get `shutdown_grace` (new, `5s`) and are then
  answered with an error; the idle clean-up is ended in order.
- **Changed:** `subscriptions/listen` is no longer offered; the server never had anything to announce.
- Needs `mcp>=2.3`. New direct dependencies `uvicorn` and `sse-starlette>=3.2` (both came with `mcp` before).
- A Compose call that is cancelled ends its `podman-compose` process.

## [0.4.0] - 2026-12-23
- CDI devices (e.g. `nvidia.com/gpu=all`) can be listed in `allowed_devices` and used by containers and Compose
  services; such containers show `gpu: true`.
- Restart works on hosts where Podman cannot stop its network process (AppArmor).
- `allowed_devices` entries that are neither an absolute path nor a CDI name are refused at start.
- Documentation: measured network isolation (containers on different normal networks reach each other by IP
  address, and can reach the server when it does not listen on `127.0.0.1`); installation guide and README
  cover GPUs, idle clean-up, the portal API and the current limits.
- Documentation: a host firewall rule that keeps the server's containers away from its port.

## [0.3.1] - 2026-12-22
- Idle clean-up: traffic through the published ports of containers on a bridge network (Compose stacks,
  `network`) is counted as activity; it passes over loopback and was missed.

## [0.3.0] - 2026-12-22
- Idle clean-up (`idle_cleanup`): counted from the last activity, with a notice before anything is stopped or
  removed. New tools `set_keep` and `container_extend`, and the same in the portal API.
- Activity record per container in `container_list` and the portal API; one log line per action.
- **Changed:** `cleanup_max_age` is ignored. `keep` protects from removal only, not from the idle stop.
  `cleanup_interval` defaults to `15m`.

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
