"""Strategy containerisation tests (docker locally, podman on EC2).

The container toolchain is never executed — every subprocess call is
recorded by a fake, so these tests assert the COMMAND CONTRACTS: what gets
built, what the runner launches, and how a run is stopped. Dual-mode
semantics (process | container) are exercised at the service level, offline
(§7).
"""
import pytest

from app.services.container_service import ContainerService


class RecordingRunner:
    """Stands in for subprocess.run: records commands, succeeds."""

    def __init__(self, calls, fail=False):
        self.calls = calls
        self.fail = fail

    def __call__(self, cmd, *args, **kwargs):
        self.calls.append(list(cmd))
        if self.fail:
            import subprocess as sp
            raise sp.CalledProcessError(1, cmd, stderr="mock: build failed")

        class _R:
            returncode = 0
            stdout = ""
            stderr = ""

        return _R()


@pytest.fixture
def container_service(settings, monkeypatch):
    svc = ContainerService(settings.model_copy(
        update={"runtime_isolation": "container",
                "container_runtime": "docker"}))
    # Deterministic runtime: the CI runner has PODMAN preinstalled, this Mac
    # has docker — the tests assert command shapes, so they must not depend
    # on what the executing host happens to have. (The detection tests
    # override this themselves.)
    monkeypatch.setenv("CONTAINER_RUNTIME", "docker")
    calls: list = []
    runner = RecordingRunner(calls)
    monkeypatch.setattr("app.services.container_service.subprocess.run", runner)
    monkeypatch.setattr("app.services.container_service.subprocess.Popen", runner)
    # The fake runner answers EVERY command with returncode 0 — including
    # `inspect`, which would make every build see the base as present.
    # Default to "absent"; the skip test re-overrides.
    monkeypatch.setattr(svc, "image_exists", lambda tag: False)
    return svc, calls


# --- runtime detection --------------------------------------------------------
def test_runtime_detection_prefers_the_env_override(settings, monkeypatch):
    monkeypatch.setenv("CONTAINER_RUNTIME", "podman")
    svc = ContainerService(settings.model_copy(update={"container_runtime": None}))
    assert svc.runtime_binary() == "podman"


def test_runtime_detection_falls_through_podman_to_docker(settings, monkeypatch):
    monkeypatch.delenv("CONTAINER_RUNTIME", raising=False)
    svc = ContainerService(settings.model_copy(update={"container_runtime": None}))
    monkeypatch.setattr("app.services.container_service.shutil.which",
                        lambda name: f"/usr/bin/{name}" if name == "docker" else None)
    svc._runtime_checked = False
    assert svc.runtime_binary() == "/usr/bin/docker"


def test_no_runtime_is_reported_honestly(settings, monkeypatch):
    monkeypatch.delenv("CONTAINER_RUNTIME", raising=False)
    svc = ContainerService(settings.model_copy(update={"container_runtime": None}))
    monkeypatch.setattr("app.services.container_service.shutil.which",
                        lambda name: None)
    svc._runtime_checked = False
    assert svc.runtime_binary() is None
    assert svc.is_available() is False


# --- image build --------------------------------------------------------------
def test_ensure_base_image_builds_from_the_basefile(container_service,
                                                   tmp_path, monkeypatch):
    svc, calls = container_service
    basefile = tmp_path / "deploy" / "container" / "Basefile"
    basefile.parent.mkdir(parents=True)
    basefile.write_text("FROM python:3.12-slim\n")
    monkeypatch.setattr(svc, "basefile_path", lambda: basefile)
    tag = svc.ensure_base_image()
    assert tag == svc.base_image_tag()
    # The build ran with the Basefile and its directory as context.
    build = [c for c in calls if c[0].endswith("docker") and c[1] == "build"]
    assert build and "-f" in build[0] and str(basefile) in build[0]


def test_ensure_base_image_skips_when_already_present(container_service,
                                                      monkeypatch):
    svc, calls = container_service
    monkeypatch.setattr(svc, "image_exists", lambda tag: True)
    assert svc.ensure_base_image() == svc.base_image_tag()
    assert not [c for c in calls if c[0].endswith("docker") and c[1] == "build"], \
        "an existing base image must never rebuild"


def test_build_strategy_image_layers_requirements_before_the_project(
        container_service, tmp_path):
    svc, calls = container_service
    context = tmp_path / "staging"
    context.mkdir()
    (context / "main.py").write_text("print(1)\n")
    (context / "requirements.txt").write_text("pandas\n")
    tag = svc.build_strategy_image(context, "STR-003", "abc123def4567890",
                                   has_requirements=True)
    assert tag == svc.strategy_image("STR-003", "abc123def4567890")
    # The generated Containerfile: base FROM, the requirements layer BEFORE
    # the project copy (build caching), and the project last.
    cf = context / "Containerfile"
    content = cf.read_text()
    assert content.startswith("FROM ")
    assert content.index("COPY project/requirements.txt") < content.index("COPY project/ ./")
    build = [c for c in calls if c[0].endswith("docker") and c[1] == "build"]
    strategy_build = [c for c in build if len(c) >= 3 and c[-3] == "-f"
                                  and "Containerfile" in c[-2]]
    assert strategy_build, build
    rec = " ".join(strategy_build[0])
    assert str(context) in rec or str(context.resolve()) in rec


def test_build_bundles_the_tick_client_into_the_image(container_service,
                                                      tmp_path, monkeypatch):
    """quant_client must be importable IN-CONTAINER: the venv install does
    not reach into images (regression: the in-image smoke test failed with
    'No module named quant_client' for every quant_client strategy). When
    the platform client dir is given, the build assembles a combined
    context (project + client) and layers the client install — and the
    STAGED project is never polluted (golden rule 5)."""
    svc, calls = container_service
    context = tmp_path / "staging"
    context.mkdir()
    (context / "main.py").write_text("from quant_client import TickFeed\n")
    client_dir = tmp_path / "platform-client"
    (client_dir / "src" / "quant_client").mkdir(parents=True)
    (client_dir / "pyproject.toml").write_text("[project]\nname='quant-client'\n")

    captured_containerfile: dict = {}

    import shutil as _sh
    real_rmtree = _sh.rmtree

    def rmtree_spy(path, *a, **kw):
        # capture the generated Containerfile before the temp context dies
        cf = __import__("pathlib").Path(path) / "Containerfile"
        if cf.exists():
            captured_containerfile["content"] = cf.read_text()
        return real_rmtree(path, *a, **kw)

    monkeypatch.setattr("app.services.container_service.shutil.rmtree",
                        rmtree_spy)
    tag = svc.build_strategy_image(context, "STR-003", "hash",
                                   has_requirements=False,
                                   client_dir=client_dir)
    assert tag is not None
    # The client was copied into the BUILD context, not the staged project.
    assert not (context / "_quant_client").exists()
    assert not (context / "project").exists()
    gen = captured_containerfile["content"]
    assert "COPY _quant_client/ /opt/quant-client" in gen
    assert "pip install --no-cache-dir /opt/quant-client" in gen
    assert "COPY project/ ./" in gen


def test_build_without_requirements_skips_the_pip_layer(container_service,
                                                        tmp_path):
    svc, _ = container_service
    context = tmp_path / "staging"
    context.mkdir()
    tag = svc.build_strategy_image(context, "STR-001", "hash", has_requirements=False)
    assert tag is not None
    assert (context / "Containerfile").read_text().count("pip install") == 0


def test_failed_build_returns_none(container_service, tmp_path, monkeypatch):
    svc, calls = container_service
    # Force the base build to fail → the strategy build cannot proceed.
    monkeypatch.setattr("app.services.container_service.subprocess.run",
                        RecordingRunner(calls, fail=True))
    context = tmp_path / "staging"
    context.mkdir()
    assert svc.build_strategy_image(context, "STR-001", "hash",
                                    has_requirements=False) is None


# --- the launch command the runner executes -----------------------------------
def test_prune_removes_every_image_except_the_deployed_one(container_service,
                                                           tmp_path, monkeypatch):
    """The image GC: hash-tagged per deploy (immutable, launch-safe), but the
    disk is bounded — after a successful deploy, every OTHER image of the
    strategy is removed and only the deployed tag survives."""
    svc, calls = container_service

    def fake_list(strategy_id):
        return ["quant-strategy:STR-003-ccc", "quant-strategy:STR-003-bbb",
                "quant-strategy:STR-003-aaa"]

    monkeypatch.setattr(svc, "list_strategy_images", fake_list)
    removed = svc.prune_strategy_images("STR-003", "quant-strategy:STR-003-ccc")
    assert sorted(removed) == ["quant-strategy:STR-003-aaa",
                               "quant-strategy:STR-003-bbb"]
    rmis = [c for c in calls if c[1] == "rmi"]
    assert sorted(c[-1] for c in rmis) == \
        ["quant-strategy:STR-003-aaa", "quant-strategy:STR-003-bbb"]


def test_prune_survives_an_in_use_image(container_service, monkeypatch):
    """An image still backing a live run (launched pre-deploy) cannot be
    removed — the failure is logged and skipped, never fatal; the next
    deploy cleans it up."""
    import subprocess as sp

    svc, calls = container_service

    monkeypatch.setattr(svc, "list_strategy_images",
                        lambda strategy_id: ["quant-strategy:STR-003-old",
                                             "quant-strategy:STR-003-new"])

    recorded: list = []

    def run_stub(cmd, *a, **kw):
        recorded.append(list(cmd))
        if "rmi" in cmd:
            raise sp.CalledProcessError(1, cmd, stderr="image is in use")

        class _R:
            returncode = 0
            stdout = ""
            stderr = ""

        return _R()

    monkeypatch.setattr("app.services.container_service.subprocess.run", run_stub)
    removed = svc.prune_strategy_images("STR-003", "quant-strategy:STR-003-new")
    # "removed" means ACTUALLY deleted: the in-use image failed, was logged,
    # and is left for the next deploy's sweep.
    assert removed == []
    rmis = [c for c in recorded if c[1] == "rmi"]
    assert len(rmis) == 1 and rmis[0][0].endswith("docker")
    assert rmis[0][2] == "-f" and rmis[0][3] == "quant-strategy:STR-003-old"


def test_run_command_joins_the_container_network_when_configured(
        settings, monkeypatch):
    """Redis containerized (local dev): the strategy container joins Redis's
    network so the gateway URL addresses Redis by CONTAINER NAME."""
    settings = settings.model_copy(update={
        "runtime_isolation": "container",
        "container_network": "quant-net",
        "container_host_alias": "redis",
    })
    svc = ContainerService(settings)
    assert svc.host_alias() == "redis"
    cmd = svc.run_command(
        image="quant-strategy:x",
        workspace=__import__("pathlib").Path("/w"),
        runtime_config_host_path=__import__("pathlib").Path("/w/rc"),
        runtime_config_container_path="/workspace/.venv/share/rc",
        container_name="n", args=[])
    assert "--network" in cmd and cmd[cmd.index("--network") + 1] == "quant-net"


def test_run_command_carries_mounts_env_and_limits(container_service):
    svc, _ = container_service
    cmd = svc.run_command(
        image="quant-strategy:STR-003-abc123def456",
        workspace=__import__("pathlib").Path("/var/lib/strategies/STR-003"),
        runtime_config_host_path=__import__("pathlib").Path(
            "/var/lib/strategies/STR-003/.venv/share/runtime_config.json"),
        runtime_config_container_path="/workspace/.venv/share/runtime_config.json",
        container_name="quant-str-STR-003-1", args=["--slot", "0310"])
    joined = " ".join(cmd)
    # Isolation essentials: curated env, its own strategy dir, the runtime
    # config read-only INSIDE the container, cgroup limits, signal-forwarding
    # init, unique name for the stop path.
    assert "--name" in cmd and "quant-str-STR-003-1" in cmd
    assert "--init" in cmd
    assert "/var/lib/strategies/STR-003:/workspace" in joined
    assert "runtime_config.json:ro" in joined
    assert "QUANT_RUNTIME_CONFIG=/workspace/.venv/share/runtime_config.json" in cmd
    assert "PYTHONUNBUFFERED=1" in cmd
    assert "--memory" in cmd and "--cpus" in cmd and "--pids-limit" in cmd
    assert cmd[-5:] == ["quant-strategy:STR-003-abc123def456",
                        "python", "main.py", "--slot", "0310"], cmd


def test_run_command_pins_the_user_for_docker(container_service):
    """docker (rootful, local) writes mounted files as container root — pin
    the invoking user so strategy.log and runtime files stay service-owned."""
    svc, _ = container_service
    import os
    cmd = svc.run_command(
        image="x", workspace=__import__("pathlib").Path("/w"),
        runtime_config_host_path=__import__("pathlib").Path("/w/rc"),
        runtime_config_container_path="/workspace/.venv/share/rc",
        container_name="n", args=[])
    idx = cmd.index("--user")
    assert cmd[idx + 1] == f"{os.getuid()}:{os.getgid()}"


# --- the stop path ------------------------------------------------------------
def test_stop_command_targets_the_container_by_name(container_service):
    svc, calls = container_service
    cmd = svc.stop_command("quant-str-STR-003-1", grace_seconds=7)
    # The binary is whatever the (pinned) runtime is — docker in this fixture.
    assert cmd[0].endswith("docker") and cmd[1] == "stop"


# --- dual-mode semantics at the service level ---------------------------------
def test_launch_falls_back_to_process_mode_without_an_image(
        strategy_service, settings, monkeypatch):
    """RUNTIME_ISOLATION=container with NO image for this deploy → the run
    still launches in process mode (never block a run on the toolchain)."""
    from app.services.process_service import ProcessService
    from tests.test_process import _deployed, _capture_launch

    settings = settings.model_copy(update={"runtime_isolation": "container"})
    sid = _deployed(strategy_service, settings)
    calls = _capture_launch(monkeypatch)
    svc = ProcessService(settings, strategy_service)  # no container service
    # The venv interpreter exists (the fake Popen doesn't need a real one).
    info = svc.start(sid)
    assert info.pid
    cmd = calls[-1]
    assert cmd[0].endswith(".venv/bin/python"), cmd[:2]
    assert not any("run" in c for c in cmd if isinstance(c, str) and c == "run")
    svc.read_state(sid).get("pid")


def test_launch_records_the_container_name_in_state(strategy_service, settings,
                                                    monkeypatch):
    """Container mode + an existing image → the run launches via the runtime
    binary, and the state file records the container name so HALT/timeout can
    stop it by name."""
    from app.services.process_service import ProcessService
    from tests.test_process import _deployed, _capture_launch

    settings = settings.model_copy(update={"runtime_isolation": "container"})
    sid = _deployed(strategy_service, settings)
    calls = _capture_launch(monkeypatch)
    svc = ProcessService(settings, strategy_service,
                         container_service=ContainerService(settings))
    monkeypatch.setattr(
        "app.services.container_service.ContainerService.image_exists",
        lambda self, tag: True)
    info = svc.start(sid)
    st = svc.read_state(sid)
    assert st.get("container", {}).get("name", "").startswith("quant-str-")
    # The launched command is the CONTAINER RUN command, not the venv python.
    assert calls[-1][1] == "run"


def test_container_runtime_config_rewrites_gateway_urls_only(
        strategy_service, settings):
    """Inside the container, localhost is the CONTAINER — the tick gateway
    must be rewritten to the runtime's magic host. ONLY gateway URLs are
    touched: a blind text replace could corrupt a token containing the
    substring. The original (process-mode) file is untouched."""
    import json

    from app.services.process_service import ProcessService
    from tests.test_process import _deployed

    sid = _deployed(strategy_service, settings)
    svc = ProcessService(settings, strategy_service,
                         container_service=ContainerService(settings))
    rc = svc.runtime_config_path(sid)
    rc.parent.mkdir(parents=True, exist_ok=True)
    rc.write_text(json.dumps({
        "strategy_id": sid,
        "brokers": {"dhan": {"access_token": "eyJhbGci.localhost.signature"}},
        "data": {"gateway": {"fyers": {
            "transport": "redis-pubsub",
            "url": "redis://localhost:6379/0",
            "channel": f"ticks:USR:{sid}"}}},
        "kill_switch": False,
    }, indent=2))

    dst = svc._write_container_runtime_config(sid, "host.docker.internal")

    payload = json.loads(dst.read_text())
    gw = payload["data"]["gateway"]["fyers"]
    assert gw["url"] == "redis://host.docker.internal:6379/0"
    # The broker token was NOT rewritten (only gateway urls are).
    assert payload["brokers"]["dhan"]["access_token"] == \
        "eyJhbGci.localhost.signature"
    # The original (process-mode) file is untouched.
    original = json.loads(rc.read_text())
    assert original["data"]["gateway"]["fyers"]["url"] == \
        "redis://localhost:6379/0"


def test_stop_targets_the_container_by_name(strategy_service, settings,
                                            monkeypatch):
    import subprocess as sp

    from app.services.process_service import ProcessService
    from tests.test_process import _deployed, _spawn_and_reap

    settings = settings.model_copy(update={"runtime_isolation": "container"})
    sid = _deployed(strategy_service, settings)
    stops: list = []

    class FakeCS:
        def stop_command(self, name, grace_seconds=10):
            stops.append((name, grace_seconds))
            return ["podman", "stop", "-t", str(grace_seconds), name]

    svc = ProcessService(settings, strategy_service,
                         container_service=FakeCS())
    dead_pid = _spawn_and_reap()
    svc._write_state(sid, {"pid": dead_pid, "state": "running",
                           "container": {"name": "quant-str-x-1"}})
    # Not running (dead pid) → heals, no container stop issued for a dead run.
    out = svc.stop(sid)
    assert out["stopped"] is False
    assert stops == [], "a dead run's container must already be gone"

    # A LIVE pid + a container name → the stop path targets the container.
    import subprocess as _sp
    live = _sp.Popen(["python3", "-c", "import time; time.sleep(60)"],
                     start_new_session=True)
    svc._write_state(sid, {"pid": live.pid, "state": "running",
                           "container": {"name": "quant-str-x-2"}})
    monkeypatch.setattr("app.services.process_service._pid_alive",
                        lambda p: True)  # simulate a live container process
    out = svc.stop(sid, graceful=True)
    assert stops and stops[-1] == ("quant-str-x-2",
                                   settings.process_grace_period_seconds)
    live.kill(); live.wait()
