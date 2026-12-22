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
| `allowed_devices` | none | host devices (or folders of devices) a container may use |
| `publish_address` | `127.0.0.1` | every published port is bound to this address |
| `default_cpus`, `max_cpus` | `2`, `4` | CPU limit per container |
| `default_memory`, `max_memory` | `2g`, `8g` | memory limit per container (no extra swap) |
| `default_pids` | `2048` | process limit, also the maximum |
| `log_driver`, `log_max_size` | `k8s-file`, `10m` | container logs; the size is also the maximum |
| `max_build_context`, `max_output` | `1g`, `200k` | size limits |
| `label_key` | `dev.project` | label that holds the project name |
| `keep_label` | `dev.keep=true` | objects with it are skipped by `prune` and clean-up |
| `cleanup_max_age` | empty | remove managed objects older than this |
| `cleanup_interval` | `1h` | how often to do that |

## Clean-up
With `cleanup_max_age` set, the server removes stopped containers, and unused networks, volumes and built
images, that carry the project label and were **created** longer ago than that. A volume's data is lost even
if it was used recently. Create what must stay with `keep=true` (or the keep label in a Compose file).
Pulled images have no label and are never removed automatically.
