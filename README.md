# podman-workbench-mcp

> **Security:** without authentication, anyone who can reach the port has full control: they can run
> containers as the server's user. Keep it on `127.0.0.1`, or set `auth_token` before opening it to a network.
> Containers that the server runs can reach it too when it listens on another address.

An MCP server that lets coding agents run **test containers** with rootless Podman, inside a policy you
configure. Agents can run, build, exec, start Compose stacks and clean up; they cannot ask for privileged
containers, host namespaces or paths outside their project.

For testing and test builds, not for production.

## Requirements
- Python 3.11 or newer.
- Podman 5 with its API socket (`systemctl --user enable --now podman.socket`).
- `podman-compose` 1.5 or newer for the Compose tools.
- `catatonit` on the Podman host, the init of containers ([Init](docs/CONFIGURATION.md#init)).
- The server runs on the Podman host: it checks paths and devices there, and reads memory peaks from cgroups.
- For NVIDIA GPUs: the NVIDIA driver and Container Toolkit on the host, with a CDI specification.

## Features
- **Policy:** project labels and mounts, CPU, memory and process limits, ports on one address, a device list.
- **GPUs:** host devices such as `/dev/dri`, and [CDI](docs/CONFIGURATION.md#devices) names such as
  `nvidia.com/gpu=0` or `nvidia.com/gpu=all` (checked on a host with two NVIDIA cards).
- **Idle clean-up** (off by default): notice, then stop, then removal of unused test objects;
  `container_extend` postpones a stop, `set_keep` prevents removal ([docs](docs/CLEANUP.md)).
- **Portal API** (off by default, `api_enabled`): JSON under `/api/v1` to list, watch logs of, stop, start,
  remove and prune containers, for a dashboard ([docs](docs/PORTAL-INTERFACE.md)).

## Current limits
- Projects are not isolated from each other: there are no identities.
- Containers on different normal networks reach each other by IP address; only internal networks are
  separated. The server installs no firewall rules.
- GPUs are not divided and total resource use is not limited.
- On Ubuntu 26.04 an AppArmor profile can make Podman report
  `rootless netns: kill network process: permission denied` ([details](docs/DEPLOYMENT.md#apparmor-on-ubuntu)).

All of them: [docs/SECURITY.md](docs/SECURITY.md).

## Install and run
```sh
uv tool install .            # or: python3 -m venv venv && venv/bin/pip install .
podman-workbench-mcp --project-root /path/to/projects                      # stdio
podman-workbench-mcp --config config.toml --transport http --port 9300     # Streamable HTTP, path /mcp
```

A **project** is a folder directly under a project root. Every tool that creates something takes its name,
labels the object with it (`dev.project=<name>`) and, by default, mounts the folder at the same path.

## Connect a client
For a server on this host started with `auth_token`, with the token in `PWM_TOKEN`
(leave the token options out for a server without authentication, and for stdio see your client's documentation).

**Claude Code**
```sh
claude mcp add --transport http podman-workbench http://127.0.0.1:9300/mcp \
  --header "Authorization: Bearer $PWM_TOKEN"
```
**Codex** (`~/.codex/config.toml`)
```toml
[mcp_servers.podman-workbench]
url = "http://127.0.0.1:9300/mcp"
bearer_token_env_var = "PWM_TOKEN"
```
**Pi**
```sh
pi mcp add podman-workbench --url http://127.0.0.1:9300/mcp --bearer-token-env-var PWM_TOKEN
```
**Other clients**
```json
{"mcpServers": {"podman-workbench": {"type": "http", "url": "http://127.0.0.1:9300/mcp",
  "headers": {"Authorization": "Bearer <token>"}}}}
```

## Install with an AI agent
Paste this into your coding agent:
```text
Install podman-workbench-mcp on this host by following docs/INSTALL-FOR-AI.md from
https://github.com/penica/podman-workbench-mcp (use the latest release). Stop and ask me before any step
marked ASK HUMAN.
```

## Tools
- Containers: `container_run`, `container_create`, `container_exec`, `container_top`, `container_list`,
  `container_inspect`, `container_logs`, `container_stats`, `container_start`, `container_stop`,
  `container_restart`, `container_remove`, `container_extend`
- Images: `image_build`, `image_pull`, `image_list`, `image_remove`
- Volumes and networks: `volume_create`, `volume_list`, `volume_remove`, `network_create`, `network_list`,
  `network_remove`
- Compose: `compose_up`, `compose_ps`, `compose_down`
- Other: `prune`, `set_keep`, `version`

## Documentation
- [Configuration](docs/CONFIGURATION.md), [sample file](config.example.toml)
- [Installation by a coding agent](docs/INSTALL-FOR-AI.md)
- [Deployment as a service](docs/DEPLOYMENT.md)
- [Security model and limits](docs/SECURITY.md)
- [Idle clean-up](docs/CLEANUP.md): notice, then stop, then remove unused test objects (off by default)
- [Publishing a port without giving the application network access](docs/EGRESS.md)
- [Portal interface](docs/PORTAL-INTERFACE.md): JSON API under `/api/v1`

## Development
```sh
uv run pytest                 # unit tests, fake Podman API
PWM_SSH_HOST=host PWM_SSH_USER=user scripts/integration.sh   # against a real Podman
```
The integration script creates test containers labelled `dev.project=podman-workbench-mcp-test` and removes
them. Version: `src/podman_workbench_mcp/__init__.py` (SemVer), see [CHANGELOG.md](CHANGELOG.md).

License: Apache-2.0.
