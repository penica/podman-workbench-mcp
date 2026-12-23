#!/bin/sh
# Run the integration tests on a Podman host over SSH, as the user that owns the rootless Podman.
# The host needs the same Python version as this machine and must see this folder under the same path.
set -eu
host=${PWM_SSH_HOST:?set PWM_SSH_HOST}
user=${PWM_SSH_USER:?set PWM_SSH_USER, the Podman user}
address=${PWM_TEST_ADDRESS:-127.0.0.1}
repo=$(cd "$(dirname "$0")/.." && pwd)
deps=$(mktemp -d)
trap 'rm -rf "$deps"' EXIT

uv pip install -q --target "$deps" 'mcp>=2.3,<3' httpx pyyaml pytest

# Everything on the host goes into one temporary folder in the user's home, removed afterwards.
remote="h=\$(getent passwd $user | cut -d: -f6); u=\$(id -u $user)
sudo -n -u $user env -C \$h HOME=\$h XDG_RUNTIME_DIR=/run/user/\$u sh -c '
  set -eu
  t=\$(mktemp -d \$HOME/pwm-test.XXXXXX)
  trap \"rm -rf \$t\" EXIT
  mkdir \$t/deps \$t/root
  tar -xzf - -C \$t/deps
  PYTHONPATH=\$t/deps:$repo/src PYTHONDONTWRITEBYTECODE=1 PWM_TEST_ROOT=\$t/root \
    PWM_TEST_ADDRESS=$address python3 -m pytest -p no:cacheprovider -rs -s -v \
    -c /dev/null --rootdir $repo $repo/tests/integration
'"
tar -czf - -C "$deps" . | ssh "$host" "$remote"
