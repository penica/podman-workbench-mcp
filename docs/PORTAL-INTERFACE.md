# Portal interface

Built in 0.2.0. Turn it on with `api_enabled = true`. The shape (`/api/v1`, error format, optional token)
is meant to be shared with libvirt-workbench-mcp.

## Shape
- Small JSON HTTP API under `/api/v1`, same process and port as `/mcp` (our deployment: 9300).
- Same code and policy as the MCP tools. Only served with the HTTP transport.
- Off by default; enabled in the configuration. JSON requests and answers, UTF-8, times in RFC 3339.
- Errors: HTTP status and `{"error": {"code": "...", "message": "..."}}`. Codes: `bad_request` (400),
  `unauthorized` (401), `not_allowed` (403, refused by policy), `forbidden` (403 or 421, Host or Origin),
  `not_found` (404), `method_not_allowed` (405), `conflict` (409), `internal` (500), `podman_error` (502).

## Read
- `GET /api/v1/info`: `name`, `version`, `podman_version`, `label_key`, `keep_label`.
- `GET /api/v1/containers[?project=<p>]`: `{"containers": [...]}`. Each entry:
  `id`, `name`, `project` (null if unassigned), `compose_project`, `image`, `state`, `exit_code`,
  `created`, `started`, `ports` (`host_ip`, `host_port`, `container_port`, `protocol`),
  `gpu` (true if a GPU device is attached), `devices`, `disk_bytes` (writable layer only), `keep`,
  and since 0.3.0 `last_activity`, `last_action`, `idle_seconds`, `extended_until`, `extend_reason`,
  `stop_at`, `delete_at` (all may be null; see [CLEANUP.md](CLEANUP.md)). Reading is not activity; logs are.
- `GET /api/v1/containers/{id}/logs?tail=200&since=10m`: `{"logs": "..."}`.
  `started` is null if it never ran, `exit_code` is null unless it has ended, `disk_bytes` may be null.
  `id` in the calls below may also be the container name.
  Rootless Podman does not report devices, so the server records them in the label
  `podman-workbench.devices` when it creates a container. For containers made otherwise, or before 0.2.0,
  `devices` is empty and `gpu` false even if a device is attached.
- Age is computed by the portal from `created`. Test-domain links are built by the portal from `ports`.

## Control
- `POST /api/v1/containers/{id}/start`
- `POST /api/v1/containers/{id}/stop?timeout=10`
- `POST /api/v1/containers/{id}/restart?timeout=10`
- `DELETE /api/v1/containers/{id}?force=false`
- `POST /api/v1/containers/{id}/keep`, body `{"keep": true}`: never removed (still stopped when idle).
- `POST /api/v1/containers/{id}/extend`, body `{"hours": 8, "reason": "..."}`: postpone the idle stop.
- `POST /api/v1/projects/{project}/prune`, body `{"older_than": "0s", "include_running": false,
  "volumes": false, "images": false, "dry_run": true}`; answers what was (or would be) removed.
  Objects with the keep label are skipped. `dry_run` defaults to true here.

`start`, `stop` and `restart` answer `{"id", "state", "exit_code"}`, `DELETE` answers `{"removed": id}`.
Prune answers `{"dry_run", "containers", "networks", "volumes", "images", "skipped"}` (names; `skipped` says
why something stayed). Unused networks of the project are always included. Unknown fields and wrong types
are refused.

Confirmation before stop, remove and clean-up is the portal's job.

## Security
- Optional bearer token for `/api/v1`, off by default, like the one for `/mcp`. If set, it is stored outside
  Git and NFS and used by the portal's server side, never sent to the browser. Without `api_token`,
  `auth_token` applies to this API as well.
- Without a token, anything that reaches the port can control containers, as through `/mcp`.
- The Host header check applies; no CORS, so browsers cannot call it from other pages.

## Unassigned containers
Containers without the project label are listed (name, state, image, ports, age) but read-only: no logs,
no control. The server never changes what it did not label.
