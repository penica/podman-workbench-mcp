# Security model and limits

The policy keeps cooperating agents inside their limits. It is not a sandbox against a hostile user: the
boundary for that is the rootless Podman user, so give that user access only to what may be exposed.

## Enforced
- No privileged containers, added capabilities, host namespaces or custom security profiles.
- Bind mounts only inside the caller's project (symlinks resolved); build roots read-only.
- Devices only from `allowed_devices` (CDI names by exact match); ports only on `publish_address`; CPU, memory and process limits.
- Every object is labelled with its project; unlabelled containers, volumes and networks are left alone.
- Images are pulled from registries only. Volumes with driver options are refused.
- Compose files: only listed keys; variables are resolved by the server from `env` and the project's `.env`,
  never from the server's environment.
- HTTP: `Host` and `Origin` checks against DNS rebinding; optional bearer token.

## Network isolation
The server installs no firewall rules; what separates containers is what rootless Podman does by itself.
Measured over TCP with Podman 5.7.0 (netavark); what reaches the host was measured on Ubuntu 26.04.

| A container on | reaches other containers | reaches the host's services and the internet |
|---|---|---|
| the default network (no `network` or `networks`) | only through their published ports, when `publish_address` is not `127.0.0.1` | yes, except host services on `127.0.0.1` |
| a normal network (`network_create`, or a Compose network) | on the same network by address and name, **on other normal networks by address**, and published ports (same condition) | yes, except host services on `127.0.0.1` |
| an internal network (`internal=true`) only | on the same network only | no |

- **A separate network is not a boundary** between normal networks, whichever project or Compose stack made
  them. Names do not resolve across networks, addresses work.
- An internal network was not reached from the default network, from a normal network or from another
  internal network, and reached none of them. A container that is also on a normal network has that network's
  access.
- **Containers can reach this server** if `host` is anything but `127.0.0.1`: through the address itself, or
  through `host.containers.internal` (measured with this server). Without `auth_token`, such a container can
  then control every managed container and mount any project. Set `auth_token`, and keep it out of the project
  folders.
- Other services of the host that listen on a non-loopback address are reachable in the same way.
- A published port is as open as `publish_address`. On `127.0.0.1` containers did not reach it.
- The LAN was not probed separately: expect it to be reachable wherever the internet is.
- Not tested: UDP, IPv6, other Podman network backends or versions, and host firewall rules other than the
  one below.

### Keeping containers away from the server
Either leave `host` on `127.0.0.1`, or add a host firewall rule (needs root) that refuses the server's user
outgoing connections to the server's port and to other control ports. Rootless containers' connections leave
as that user, so `meta skuid` catches them. With a dedicated user `pwm` and port 9300:
```
table inet podman_workbench_guard
delete table inet podman_workbench_guard
table inet podman_workbench_guard {
    chain output {
        type filter hook output priority filter; policy accept;
        meta skuid "pwm" tcp dport { 9300 } reject with tcp reset
    }
}
```
The rule blocks **everything that user sends** to those TCP ports, on this and on every other host: its own
health checks and clients, and servers elsewhere that its containers should reach. So it suits a dedicated
user only. Clients on other hosts and other local users are not affected (they still need the token).
[INSTALL-FOR-AI.md](INSTALL-FOR-AI.md#listening-on-another-address) shows how to install it and make it
persist.

Tested on Ubuntu 26.04 with the server on `0.0.0.0`: containers on the default and on a normal network were
refused on the host's addresses and `host.containers.internal`, also after a reboot; another user on loopback
and another machine still reached the server.

To keep a container away from the others and from the outside, put it on an internal network of its own
([EGRESS.md](EGRESS.md) shows how to still publish a port). Projects that must not control each other's
containers need separate servers run as separate users; the network separation between two users' containers
was not measured.

## Limits
- **Projects are not isolated from each other.** A caller names its project; there are no identities. Any
  client can inspect, exec into, stop or remove any managed container.
- `inspect` shows environment variables, and `logs`/`exec` show whatever the container prints. Keep secrets
  in volumes, not in environment variables.
- The Containerfile check is a text check. It stops the plain forms of host file transports, `--network=host`,
  `--security` and `--device`, not deliberately disguised ones.
- Mount paths are checked when a container is created. Something that can write the project folder could
  replace a checked folder with a symlink before a later restart.
- Compose containers get their swap limit just after they start.
- Build containers have network access. Images can be removed by anyone unless a container uses them.
- GPUs and other devices are not divided: every container that is given one can use all of it, and there is
  no limit on GPU memory.
- Total use is not limited, only each container. Image and build cache disk use needs watching.
