# Idle clean-up

Off by default; `idle_cleanup = true` turns it on. It acts only on objects with the project label and ages
them from their **last activity**, not from their creation. A Compose stack ages as one.

## Steps (defaults)
| What | Notice after | Then |
|---|---|---|
| running container | 4 h idle | stopped at 8 h idle |
| container that is not running | 12 h idle | removed at 1 day idle |
| volume, network or built image that no container uses | 5 days | removed at 14 days |

A container that the clean-up stopped keeps its clock, so it is announced again at 12 h and removed at 1 day.
Pulled images have no label and stay.

**Nothing happens without a delivered notice.** The time between notice and step (4 h, 12 h, 9 days) counts
from delivery: if delivery is late, or the server was off, the step moves back.

## What counts as activity
- A call about that container: create, run, start, stop, restart, remove, exec (also while it runs), logs,
  inspect, top, stats of that one container, `container_extend`, `set_keep`, `compose_up`, `compose_ps`.
  The same calls through the portal API count.
- CPU time above `idle_cpu_percent` of one CPU (default 1), averaged since the last pass.
- More than `idle_network_bytes` (default 100k) received and sent since the last pass, published ports included.
  Each container's own counters are read. For a container that publishes ports its loopback interface counts
  too, because rootless Podman passes some published connections over it (all of them on a bridge network); so
  there, heavy traffic of the application with itself over `localhost` also counts. The server has to run on
  the Podman host for this.
- The container starting or exiting by itself.

Listing (`container_list`, the portal's overview), stats of all containers and new log output do not count.
`container_list` and the portal API show `last_activity`, `last_action` and `idle_seconds`; the API also
shows `stop_at` and `delete_at`, the earliest times of the next steps. Each action and each clean-up step is
one line in the server log.

## Stopping it from happening
- Use it.
- `container_extend(container, hours, reason)`: no stop before then, at most `idle_extend_max` (24 h) per
  call, call again to renew. Shown in the list as `extended_until` and `extend_reason`.
- `set_keep(name, keep, kind)`, or `keep=true` at creation: **never removed**, by the clean-up or by `prune`.
  It does not prevent the stop of an idle running container. The project gets a reminder every 30 days.

## Notices
With `notify_spool` set to an existing folder, each pass writes one JSON file per project:
`{"project", "subject", "body", "source"}`, mode 0640, written under a name that starts with `.` and then
renamed. A program of yours delivers it (mail, chat, an agent message) and **deletes the file**; that is the
receipt. While the file exists, nothing in it is stopped or removed. If the folder is missing or not
writable, nothing is stopped or removed either. Without `notify_spool`, notices go to the server log only and
count as delivered.

## State
Times, keep flags set with `set_keep` and postponements are in `state_dir`
(`~/.local/state/podman-workbench-mcp`). An object without a record counts as active now. If the file cannot
be read, the clean-up stays off until it is repaired or removed. Run the clean-up in one server process only.
