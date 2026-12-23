# Configuration

A TOML file (`--config` or `PWM_CONFIG`) and `PWM_<KEY>` environment variables; the environment wins.
`--transport`, `--host`, `--port` and `--project-root` win over both. See
[config.example.toml](../config.example.toml). Unknown keys in the file are an error.

| Key | Default | Meaning |
|---|---|---|
| `transport` | `stdio` | `stdio` or `http` (Streamable HTTP) |
| `host`, `port`, `path` | `127.0.0.1`, `9300`, `/mcp` | HTTP listener |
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
