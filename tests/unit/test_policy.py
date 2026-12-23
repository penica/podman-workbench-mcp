import pytest

from podman_workbench_mcp.config import Config, load_config, parse_bytes, parse_duration
from podman_workbench_mcp.errors import PolicyError
from podman_workbench_mcp.policy import Policy


@pytest.fixture
def policy(config):
    return Policy(config)


def test_project_names(policy, root):
    assert policy.project_dir("demo") == str(root / "demo")
    for bad in ("..", ".", "a/b", "", "missing", "-x"):
        with pytest.raises(PolicyError):
            policy.project_dir(bad)


def test_paths_stay_inside_the_project(policy, root):
    assert policy.path("demo", "data") == str(root / "demo" / "data")
    (root / "demo" / "escape").symlink_to(root.parent / "outside")
    for bad in ("..", "../other", "/etc", "escape", "data:/x", "missing"):
        with pytest.raises(PolicyError):
            policy.path("demo", bad)


def test_roots_scope_allows_other_projects(config, root):
    config.mount_scope = "roots"
    assert Policy(config).path("demo", "../other") == str(root / "other")


def test_devices(policy):
    assert policy.device("/dev/null") == "/dev/null"
    for bad in ("/dev/zero", "/etc/passwd", "/dev/null:/dev/x", "/dev/../etc"):
        with pytest.raises(PolicyError):
            policy.device(bad)


def test_limits(policy):
    assert policy.cpus(None) == 2.0
    assert policy.memory("1g") == 1024**3
    for call, value in ((policy.cpus, 64), (policy.memory, "1t"), (policy.memory, "9g"), (policy.pids, -1)):
        with pytest.raises(PolicyError):
            call(value)


def test_reserved_labels(policy):
    assert policy.labels("demo", {"a": "1"}) == {"a": "1", "dev.project": "demo"}
    for key in ("dev.project", "io.podman.compose.project"):
        with pytest.raises(PolicyError):
            policy.labels("demo", {key: "other"})


@pytest.mark.parametrize(
    "line",
    [
        "FROM dir:/etc",
        "FROM oci-archive:./x.tar",
        "COPY --from=oci:/x / /",
        "RUN --network=host id",
        "RUN --security=insecure id",
        "RUN \\\n --device=/dev/sda id",
    ],
)
def test_unsafe_containerfile(policy, tmp_path, line):
    file = tmp_path / "Containerfile"
    file.write_text(line + "\n")
    with pytest.raises(PolicyError):
        policy.containerfile(str(file), None)


def test_normal_containerfile(policy, tmp_path):
    file = tmp_path / "Containerfile"
    file.write_text("FROM docker.io/library/alpine:3\n# dir:/x\nRUN mkdir /opt/dir && echo dir: ok\n")
    policy.containerfile(str(file), {"A": "b"})


def test_config_from_file_and_env(tmp_path):
    file = tmp_path / "c.toml"
    file.write_text(f'project_roots = ["{tmp_path}"]\nport = 1234\nmax_cpus = 8\n')
    config = load_config(str(file), env={"PWM_PORT": "9300", "PWM_ALLOWED_DEVICES": "/dev/dri, /dev/kvm"})
    assert (config.port, config.max_cpus, config.allowed_devices) == (9300, 8, ["/dev/dri", "/dev/kvm"])


def test_config_rejects_mistakes(tmp_path):
    for kwargs in ({}, {"project_roots": ["/"]}, {"project_roots": ["relative"]}):
        with pytest.raises(ValueError):
            Config(**kwargs)
    file = tmp_path / "c.toml"
    file.write_text("projectroots = []\n")
    with pytest.raises(ValueError, match="unknown"):
        load_config(str(file), env={})


def test_units():
    assert parse_bytes("512m") == 512 * 1024**2
    assert parse_bytes("2GB") == 2 * 1024**3
    assert parse_duration("7d") == 7 * 86400


def test_cdi_devices_match_exactly(config):
    config.allowed_devices = ["/dev/null", "nvidia.com/gpu=0", "nvidia.com/gpu=all"]
    policy = Policy(config)
    assert policy.device("nvidia.com/gpu=0") == "nvidia.com/gpu=0"
    assert policy.device("nvidia.com/gpu=all") == "nvidia.com/gpu=all"
    assert policy.device("/dev/null") == "/dev/null"
    for bad in ("nvidia.com/gpu=1", "nvidia.com/gpu", "nvidia.com/gpu=0,nvidia.com/gpu=1", "amd.com/gpu=0"):
        with pytest.raises(PolicyError):
            policy.device(bad)


def test_bad_allowed_device_is_refused(tmp_path):
    with pytest.raises(ValueError, match="CDI"):
        Config(project_roots=[str(tmp_path)], allowed_devices=["dri"])
