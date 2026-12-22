# One published port, no network access for the application

A container that publishes a port needs a normal network, and can then reach the LAN and the internet.
Keep the application on internal networks and publish through a small forwarder.

1. `network_create` `back` with `internal=true`, `subnet="10.89.210.0/24"`.
2. `network_create` `front` (normal).
3. `container_run` the application with `networks={"back": "10.89.210.10"}` and no `ports`.
4. `container_run` the forwarder with `networks={"front": "", "back": "10.89.210.11"}`,
   `ports=[{"container": 80, "host": 8443}]`, `init=true` and
   `command=["nc", "-lk", "-p", "80", "-e", "nc", "10.89.210.10", "80"]` (image `docker.io/library/alpine:3`).

The application has no route out. **The forwarder does**: it runs only the forwarding command, but blocking
it completely needs a firewall rule on the host. BusyBox `nc` is enough for a test; use a real TCP proxy
when connections must be closed cleanly. The integration tests check this pattern.
