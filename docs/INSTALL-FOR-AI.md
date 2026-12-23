# Installing podman-workbench-mcp: instructions for a coding agent

This guide is for version 0.5.0. Follow the steps in order. Every step can be run again safely. Target: a
fresh Ubuntu 26.04 host; the result listens on `127.0.0.1` only and requires a token.

**ASK HUMAN** marks a step where you stop, show the exact command and what it does, and wait for a yes.
Always stop before anything that:
- needs `sudo` or root (packages, users, linger),
- changes setuid bits, `/etc/subuid` or `/etc/subgid`, AppArmor or other security settings,
- changes a firewall, or opens a port (any `host` or `publish_address` other than `127.0.0.1`),
- runs the server without authentication,
- allows devices, or gives the server access to more folders than the project folder below,
- turns on anything that stops or removes containers or data by itself.

Never print the token, and never put it into a repository.

Tell the human before you start, in these words or your own: containers of all projects can be controlled by
any client of this server; containers on different normal Podman networks can reach each other by IP address;
and containers can reach the internet, the LAN and host services that do not listen on `127.0.0.1`, unless
they are only on internal networks. The server installs no firewall rules
([SECURITY.md](SECURITY.md#network-isolation)).

## 1. Check the prerequisites
| Command | Expected |
|---|---|
| `python3 --version` | `Python 3.11` or newer |
| `python3 -c 'import ensurepip'` | no output |
| `podman --version` | `podman version 5.` or newer |
| `podman-compose --version` | a line with `1.5` or newer (needed for the Compose tools only) |
| `podman info --format '{{.Host.Security.Rootless}}'` | `true` |
| `grep -c "^$(id -un):" /etc/subuid /etc/subgid` | `1` or more for both |

If packages are missing, **ASK HUMAN**:
```sh
sudo apt update && sudo apt install -y podman podman-compose catatonit python3-venv uidmap passt
```

## 2. Choose the user
The server can do whatever this user can do with Podman, and containers can use what the user can read in the
project folders. A dedicated user with nothing else in its home is the safe choice.

**ASK HUMAN**: "Run it as a new dedicated user, or as my current user?" For a new user:
```sh
sudo useradd --create-home --shell /bin/bash pwm
sudo loginctl enable-linger pwm
sudo machinectl shell pwm@            # needs the package systemd-container
```
Run steps 3 to 6 as that user (all paths below are in its home). Without `machinectl`, log in as that user
in another way that starts a systemd user session; `sudo -u` alone does not. When staying with the current
user, only linger is needed, so that the service runs without a login (**ASK HUMAN**):
```sh
sudo loginctl enable-linger "$(id -un)"
```

## 3. Install
Take the wheel (for this version `podman_workbench_mcp-0.5.0-py3-none-any.whl`) of the latest release at
<https://github.com/penica/podman-workbench-mcp/releases>. The package is not on PyPI.

```sh
url=$(curl -fsS https://api.github.com/repos/penica/podman-workbench-mcp/releases/latest |
  python3 -c 'import json,sys; print(next(a["browser_download_url"] for a in json.load(sys.stdin)["assets"] if a["name"].endswith(".whl")))')
mkdir -p ~/Downloads && curl -fsSL -o ~/Downloads/"${url##*/}" "$url"
test -x ~/pwm-venv/bin/python || python3 -m venv ~/pwm-venv
~/pwm-venv/bin/pip install --upgrade ~/Downloads/"${url##*/}"
~/pwm-venv/bin/podman-workbench-mcp --version     # prints the version
systemctl --user enable --now podman.socket
systemctl --user is-active podman.socket          # active
```

## 4. Configure
This writes a new file only; an existing configuration is left as it is (read it and tell the human if it
differs from this).

```sh
mkdir -p ~/pwm-projects ~/.config
f=~/.config/podman-workbench-mcp.toml
test -e "$f" || (umask 077; cat > "$f" <<EOF
transport = "http"
host = "127.0.0.1"
port = 9300
publish_address = "127.0.0.1"
project_roots = ["$HOME/pwm-projects"]
auth_token = "$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
EOF
)
stat -c '%a' "$f"                                  # 600
```
A project is a folder directly in `~/pwm-projects`. Optional features are under step 8, all other keys in
[CONFIGURATION.md](CONFIGURATION.md). Keep `host` on `127.0.0.1`: on any other address the server's own
containers can reach it too: see
[Listening on another address](#listening-on-another-address).
Running without `auth_token` lets every local user and process control the containers: **ASK HUMAN**.

## 5. Service
```sh
mkdir -p ~/.config/systemd/user
cat > ~/.config/systemd/user/podman-workbench-mcp.service <<'EOF'
[Unit]
Description=podman-workbench-mcp
Requires=podman.socket
After=podman.socket

[Service]
ExecStart=%h/pwm-venv/bin/podman-workbench-mcp --config %h/.config/podman-workbench-mcp.toml
Restart=on-failure

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable podman-workbench-mcp
systemctl --user restart podman-workbench-mcp
systemctl --user is-active podman-workbench-mcp    # active
```
If it is not active: `journalctl --user -u podman-workbench-mcp -n 30`.

## 6. Verify
Without the token the server must refuse:
```sh
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:9300/mcp     # 401
```
With the token, call the `version` tool:
```sh
~/pwm-venv/bin/python - <<'EOF'
import asyncio, pathlib, tomllib
import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

config = tomllib.loads((pathlib.Path.home() / ".config/podman-workbench-mcp.toml").read_text())

async def main():
    headers = {"Authorization": f"Bearer {config['auth_token']}"}
    async with httpx2.AsyncClient(headers=headers) as http:
        async with streamable_http_client("http://127.0.0.1:9300/mcp", http_client=http) as streams:
            async with ClientSession(*streams[:2]) as session:
                await session.initialize()
                print((await session.call_tool("version", {})).content[0].text)

asyncio.run(main())
EOF
```
Expected: JSON with `podman_workbench_mcp` (the installed version) and `podman` (the Podman version).

## 7. Connect the client
The client needs the token. If it runs as another user than the server, **ASK HUMAN** how to hand it over.
If both are the same user:
```sh
export PWM_TOKEN=$(python3 -c 'import pathlib, tomllib; print(tomllib.loads((pathlib.Path.home() / ".config/podman-workbench-mcp.toml").read_text())["auth_token"])')
```
Then use the line for the client. Check first that no entry of that name exists with another address.

- **Claude Code** (stores the header in its own configuration file):
  ```sh
  claude mcp add --scope user --transport http podman-workbench http://127.0.0.1:9300/mcp \
    --header "Authorization: Bearer $PWM_TOKEN"
  claude mcp list
  ```
- **Codex** (`PWM_TOKEN` must be set wherever Codex runs):
  ```sh
  codex mcp add podman-workbench --url http://127.0.0.1:9300/mcp --bearer-token-env-var PWM_TOKEN
  ```
- **Pi** (`PWM_TOKEN` must be set wherever Pi runs):
  ```sh
  pi mcp add podman-workbench --url http://127.0.0.1:9300/mcp --bearer-token-env-var PWM_TOKEN
  pi mcp list
  ```
- **Other clients** (`mcpServers` JSON):
  ```json
  {"mcpServers": {"podman-workbench": {"type": "http", "url": "http://127.0.0.1:9300/mcp",
    "headers": {"Authorization": "Bearer <token>"}}}}
  ```

Tell the human where the token is stored, how to make `PWM_TOKEN` permanent if the client needs it, and that
the client has to be restarted to see the tools.

## 8. Optional features
Only what the human asks for. Each line goes into `~/.config/podman-workbench-mcp.toml` (change an existing
line instead of adding the key twice); then `systemctl --user restart podman-workbench-mcp` and step 6.

**GPUs and other devices** (**ASK HUMAN**). Intel or AMD: `allowed_devices = ["/dev/dri"]`; the service user
needs access to the device, often through the `render` group. NVIDIA: the host needs the driver and the NVIDIA
Container Toolkit (install them as NVIDIA documents; this guide does not cover that). Then, as root and again
after every driver update:
```sh
sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml
nvidia-ctk cdi list                                # the names on this host
```
Use the names that `nvidia-ctk cdi list` shows. For a host with one card, for example:
```toml
allowed_devices = ["nvidia.com/gpu=0", "nvidia.com/gpu=all"]
```
A name is allowed only as written: list every one that containers may ask for. Check with `container_run`,
`devices=["nvidia.com/gpu=all"]`, image `docker.io/library/ubuntu:24.04`, `command=["nvidia-smi", "-L"]`,
`wait=true`: it should list the cards. Containers share a card; nothing limits its memory.

**Idle clean-up** (**ASK HUMAN**: it stops running containers after 8 h without activity and removes stopped
ones after a day, and unused volumes with their data after 14 days):
```toml
idle_cleanup = true
```
Without `notify_spool`, notices only go to the server log. Read [CLEANUP.md](CLEANUP.md) first.

**Portal API** (**ASK HUMAN**: it can stop and remove containers of all projects), for a dashboard:
```toml
api_enabled = true
```
It is served on the same address and port under `/api/v1` with the same token, or with `api_token` if set:
[PORTAL-INTERFACE.md](PORTAL-INTERFACE.md).

## Listening on another address
Only if clients on other machines must connect. The server's own containers can then reach it as well, so add
a firewall rule (**ASK HUMAN**: changes `host`, opens a port and needs root). It is meant for the dedicated
user of step 2: it blocks **all** connections of that user to the port, on any host, including health checks
and clients run as that user. So finish steps 6 and 7 first, and afterwards run such checks as another user
(with `host` set to one address, use that address instead of `127.0.0.1`).

As a user with `sudo` (`pwm` and `9300` are the user and port; add other control ports inside the braces,
separated by commas):
```sh
sudo tee /etc/podman-workbench-guard.nft >/dev/null <<'EOF'
table inet podman_workbench_guard
delete table inet podman_workbench_guard
table inet podman_workbench_guard {
    chain output {
        type filter hook output priority filter; policy accept;
        meta skuid "pwm" tcp dport { 9300 } reject with tcp reset
    }
}
EOF
sudo tee /etc/systemd/system/podman-workbench-guard.service >/dev/null <<'EOF'
[Unit]
Description=Keep the server user's containers away from control ports
After=nftables.service
Before=systemd-user-sessions.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/nft -f /etc/podman-workbench-guard.nft

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable podman-workbench-guard
sudo systemctl restart podman-workbench-guard
sudo nft list table inet podman_workbench_guard     # the rule, with the user's number
```
If `nft` is missing: `sudo apt install -y nftables`. Anything that flushes the whole ruleset later (for
example restarting `nftables.service`) removes the rule: restart `podman-workbench-guard` afterwards.

Only now set `host` in the configuration to the address clients use, keep `auth_token`, and restart the server
as its user. Check that a client on the other machine gets `401` without the token, and that a container is
refused (run as the server's user, with that address):
```sh
podman run --rm docker.io/library/alpine:3 wget -T4 -qO- http://ADDRESS:9300/mcp    # Connection refused
```
To remove the rule:
```sh
sudo systemctl disable --now podman-workbench-guard
sudo nft delete table inet podman_workbench_guard
sudo rm /etc/podman-workbench-guard.nft /etc/systemd/system/podman-workbench-guard.service
sudo systemctl daemon-reload
```

## Known problem on Ubuntu 26.04
Stopping or removing a container on a normal network can report
`rootless netns: kill network process: permission denied` (an AppArmor profile). The server copes when the
container was stopped or removed. Report it to the human; changing AppArmor is **ASK HUMAN**
([DEPLOYMENT.md](DEPLOYMENT.md#apparmor-on-ubuntu)).

## Upgrade
Run step 3 with the new wheel, then `systemctl --user restart podman-workbench-mcp` and step 6. Read
[CHANGELOG.md](../CHANGELOG.md) for settings that changed.

## Uninstall (rollback)
```sh
systemctl --user disable --now podman-workbench-mcp
rm ~/.config/systemd/user/podman-workbench-mcp.service
systemctl --user daemon-reload
rm -r ~/pwm-venv
```
If the firewall rule was added, remove it too (**ASK HUMAN**, see
[Listening on another address](#listening-on-another-address)).
Remove the client entry (`claude mcp remove podman-workbench`, `codex mcp remove podman-workbench`,
`pi mcp remove podman-workbench`).

**ASK HUMAN** before removing anything that holds data or that others may use: the configuration file,
`~/pwm-projects`, the state folder `~/.local/state/podman-workbench-mcp` (activity records and keep flags), a
`notify_spool` folder if one was set, containers, volumes and images made through the server (`podman ps -a`,
`podman volume ls`), `podman.socket`, linger, the dedicated user and installed packages.
