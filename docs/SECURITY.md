# Security model and limits

The policy keeps cooperating agents inside their limits. It is not a sandbox against a hostile user: the
boundary for that is the rootless Podman user, so give that user access only to what may be exposed.

## Enforced
- No privileged containers, added capabilities, host namespaces or custom security profiles.
- Bind mounts only inside the caller's project (symlinks resolved); build roots read-only.
- Devices only from `allowed_devices`; ports only on `publish_address`; CPU, memory and process limits.
- Every object is labelled with its project; unlabelled containers, volumes and networks are left alone.
- Images are pulled from registries only. Volumes with driver options are refused.
- Compose files: only listed keys; variables are resolved by the server from `env` and the project's `.env`,
  never from the server's environment.
- HTTP: `Host` and `Origin` checks against DNS rebinding; optional bearer token.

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
- Total use is not limited, only each container. Image and build cache disk use needs watching.
