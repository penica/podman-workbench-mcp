# Deployment as a service

Run the server as the user that owns the rootless Podman, as a systemd user service (with linger).

## Install
```sh
python3 -m venv ~/pwm-venv
~/pwm-venv/bin/pip install /path/to/podman_workbench_mcp-0.2.3-py3-none-any.whl
~/pwm-venv/bin/podman-workbench-mcp --version
systemctl --user enable --now podman.socket
```
`podman-compose` from the distribution is enough (set `compose_command` if it is not on the service's PATH).

## Unit (`~/.config/systemd/user/podman-workbench-mcp.service`)
```ini
[Unit]
Description=podman-workbench-mcp
Requires=podman.socket
After=podman.socket

[Service]
ExecStart=%h/pwm-venv/bin/podman-workbench-mcp --config %h/.config/podman-workbench-mcp.toml
Restart=on-failure

[Install]
WantedBy=default.target
```

## Example: shared test host
Agents on another machine reach the server and the published ports over a private link. This is an
**example**: `192.0.2.10` is a placeholder address; replace it, the user id and the paths with yours. **Without `auth_token`, anyone who can reach the port can run containers as this user.**

```toml
transport = "http"
host = "0.0.0.0"
port = 9300
api_enabled = true
socket = "/run/user/1001/podman/podman.sock"
compose_command = "/usr/bin/podman-compose"
project_roots = ["/opt/projects"]
build_roots = ["/opt/builds"]
allowed_devices = ["/dev/dri"]
publish_address = "192.0.2.10"
project_mount_mode = "ro"
cleanup_max_age = "7d"
```
`project_mount_mode = "ro"` is for hosts where the service user cannot write the project folders; with
`rw`, writes then fail inside the container. Clients use `http://192.0.2.10:9300/mcp`, which is in the
default `allowed_hosts`. Binding to the private address instead of `0.0.0.0` keeps the port off other networks.

## Upgrade
```sh
~/pwm-venv/bin/pip install --upgrade /path/to/podman_workbench_mcp-0.2.3-py3-none-any.whl
systemctl --user restart podman-workbench-mcp
```
From 0.1.0 no setting has to change. To serve the portal API, add `api_enabled = true`.

## AppArmor on Ubuntu
On Ubuntu 26.04, the `pasta` profile can stop Podman from ending its network process, so that stopping or
removing containers on bridge networks reports `rootless netns: kill network process: permission denied`.
The server tolerates this when the container was stopped or removed. The fix belongs on the host: allow
profile `pasta` to receive TERM and KILL signals from profile `podman`.

## Check
```sh
journalctl --user -u podman-workbench-mcp -n 20
```
Then connect an MCP client and call `version`.
