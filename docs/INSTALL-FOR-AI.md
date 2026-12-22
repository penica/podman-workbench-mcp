# Installing podman-workbench-mcp: instructions for a coding agent

Follow the steps in order. Every step can be run again safely. Target: a fresh Ubuntu 26.04 host; the result
listens on `127.0.0.1` only and requires a token.

**ASK HUMAN** marks a step where you stop, show the exact command and what it does, and wait for a yes.
Always stop before anything that:
- needs `sudo` or root (packages, users, linger),
- changes setuid bits, `/etc/subuid` or `/etc/subgid`, AppArmor or other security settings,
- changes a firewall, or opens a port (any `host` or `publish_address` other than `127.0.0.1`),
- runs the server without authentication,
- allows devices, or gives the server access to more folders than the project folder below.

Never print the token, and never put it into a repository.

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
sudo apt update && sudo apt install -y podman podman-compose python3-venv uidmap passt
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
Take the wheel (`podman_workbench_mcp-<version>-py3-none-any.whl`) of the latest release at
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
A project is a folder directly in `~/pwm-projects`. All other keys: [CONFIGURATION.md](CONFIGURATION.md).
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
Remove the client entry (`claude mcp remove podman-workbench`, `codex mcp remove podman-workbench`,
`pi mcp remove podman-workbench`).

**ASK HUMAN** before removing anything that holds data or that others may use: the configuration file,
`~/pwm-projects`, containers, volumes and images made through the server (`podman ps -a`,
`podman volume ls`), `podman.socket`, linger, the dedicated user and installed packages.
