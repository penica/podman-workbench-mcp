# Configuration

A TOML file (`--config` or `PWM_CONFIG`) and `PWM_<KEY>` environment variables; the environment wins.
`--transport`, `--host`, `--port` and `--project-root` win over both. See
[config.example.toml](../config.example.toml). Unknown keys in the file are an error.

| Key | Default | Meaning |
|---|---|---|
| `transport` | `stdio` | `stdio` or `http` (Streamable HTTP) |
| `host`, `port`, `path` | `127.0.0.1`, `9300`, `/mcp` | HTTP listener |
| `shutdown_grace` | `5s` | HTTP: how long a stop waits for tool calls in flight ([below](#stopping)) |
| `auth_token` | empty | bearer token; empty means no authentication |
| `api_enabled` | `false` | serve the [portal API](PORTAL-INTERFACE.md) under `/api/v1` |
| `api_token` | empty | bearer token for `/api/v1`; empty means `auth_token` applies there |
| `allowed_hosts` | localhost, `host`, `publish_address` (with port) | accepted `Host` headers |
| `allowed_origins` | none | accepted `Origin` headers (browser clients) |
| `socket` | the user's Podman socket | Podman API socket |
| `compose_command` | `podman-compose` | Compose provider |
| `project_roots` | required | folders that contain the projects |
| `build_roots` | none | `<build root>/<project>` may be built from and mounted read-only |
| `mount_scope` | `project` | `project`: own folder only; `roots`: anything under a project root |
| `mount_project` | `true` | mount the project folder into containers at the same path |
| `project_mount_mode` | `rw` | `rw` or `ro` |
| `allowed_devices` | none | host devices (or folders of devices) under `/dev`, and CDI names, a container may use |
| `publish_address` | `127.0.0.1` | every published port is bound to this address |
| `default_cpus`, `max_cpus` | `2`, `4` | CPU limit per container |
| `default_memory`, `max_memory` | `2g`, `8g` | memory limit per container (no extra swap) |
| `default_pids` | `2048` | process limit, also the maximum |
| `default_init` | `true` | an init as PID 1 unless the call or the image says otherwise ([below](#init)) |
| `log_driver`, `log_max_size` | `k8s-file`, `10m` | container logs; the size is also the maximum |
| `max_build_context`, `max_output` | `1g`, `200k` | size limits |
| `label_key` | `dev.project` | label that holds the project name |
| `keep_label` | `dev.keep=true` | objects with it are never removed by `prune` or clean-up |
| `idle_cleanup` | `false` | announce, stop and remove unused objects ([CLEANUP.md](CLEANUP.md)) |
| `idle_notify_running`, `idle_stop_running` | `4h`, `8h` | idle running containers |
| `idle_notify`, `idle_delete` | `12h`, `1d` | containers that are not running |
| `idle_notify_unused`, `idle_delete_unused` | `5d`, `14d` | unused volumes, networks, built images |
| `idle_keep_reminder`, `idle_extend_max` | `30d`, `24h` | reminder for kept objects; longest postponement |
| `idle_cpu_percent`, `idle_network_bytes` | `1`, `100k` | use that counts as activity |
| `cleanup_interval` | `15m` | time between passes |
| `notify_spool` | empty | folder for notices; empty: log only |
| `state_dir` | `~/.local/state/podman-workbench-mcp` | activity records and keep flags |

## Devices
Entries of `allowed_devices` are host paths under `/dev` (a folder allows what is in it) or
[CDI](https://github.com/cncf-tags/container-device-interface) names such as `nvidia.com/gpu=0`. A CDI name must
be listed exactly as it is asked for: `nvidia.com/gpu=all` does not allow `nvidia.com/gpu=0`, nor the other way
round. The host has to provide the CDI specification (for NVIDIA: `nvidia-ctk cdi generate`). Use them in
`devices` of `container_run`, `container_create` and a Compose service; `deploy.resources.reservations` is
ignored.

## Init
A program that is PID 1 reaps no orphans unless written for it, and ignores signals it has no handler for, so
containers collect zombies and are killed only after the stop timeout. With `default_init`, `container_run`,
`container_create` and Compose services therefore run Podman's `--init` (catatonit, package `catatonit`).
- `init=true` or `init=false` (Compose: `init:`) always wins.
- No init is added when the first word of what the container runs is an init: `init` (`/init` of s6-overlay,
  `/sbin/init`), `systemd`, `tini`, `tini-static`, `dumb-init`, `catatonit`, `my_init`, `s6-svscan`.
- An image that starts s6-overlay or systemd **from a wrapper script** is not recognised and exits at once
  (s6: "can only run as pid 1"): pass `init=false`.
- With init, a process killed by a signal gives exit code 128+signal, also one that signals itself (as PID 1
  it survives that). A command that does not exist no longer makes `container_run` fail: the container
  starts and exits with code 1.
- Without catatonit on the host, containers start without init and the result has a warning; `init=true`
  fails with Podman's "lookup init binary" error.

## Stopping
On SIGTERM or SIGINT the HTTP server takes no new connections, gives tool calls in flight `shutdown_grace` to
finish and answers the rest with an error ("the server is stopping and interrupted this call"). Containers that
such a call created are kept, also with `remove=true`; a running `podman-compose` is ended. Then the event streams of the clients
are closed, and requests still open after 3 seconds (for example of the portal API) are cancelled. A stop takes
under a second without calls in flight, and about `shutdown_grace` plus 1 to 5 seconds with them; keep that
below the service manager's stop timeout (systemd: 90 s). The server announces no changes to its clients, so
it does not offer `subscriptions/listen`.
