"""Per-strategy OCI images: build on deploy, run at launch (docker/podman).

Dual-mode isolation (``RUNTIME_ISOLATION=process|container``): the runner
stays the only trusted orchestrator either way — it simply launches the
strategy inside a container instead of a host venv process when container
isolation is enabled. The container runtime differs by environment (docker
locally, podman on EC2) and is auto-detected with an env override.

The trust boundary this enforces (the whole point):
- the strategy's filesystem is the container layer + its own mounted
  directory — it cannot read other strategies' runtime configs (which hold
  broker tokens), the backend env file, or anything else on the host;
- the process environment is CURATED (only QUANT_RUNTIME_CONFIG + unbuffered
  output) — the backend's systemd secrets no longer inherit into strategy
  processes;
- the default bridge network keeps the container off the host's loopback —
  the backend API and Redis on 127.0.0.1 are unreachable;
- cgroups (memory/cpus/pids) stop one strategy from starving the instance.

The stream of builds is kept cheap by layering: the requirements install
only reruns when requirements.txt changes (copied before the project).
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import List, Optional

from app.core.config import Settings, get_settings
from app.core.logging import get_logger

log = get_logger("services.container")

#: Written per build into the image context. The requirements layer is
#: deliberately ordered BEFORE the project copy so builds cache.
CONTAINERFILE_TEMPLATE = """FROM {base}
WORKDIR /workspace
{requirements_step}{client_step}COPY project/ ./
"""


class ContainerService:
    """Builds and runs per-strategy images. Never executes a strategy itself
    (that stays the runner's job) — it only builds images and produces the
    command lines the runner launches."""

    def __init__(self, settings: Optional[Settings] = None):
        self.settings = settings or get_settings()
        self._runtime: Optional[str] = None
        self._runtime_checked = False

    # --- runtime detection ---------------------------------------------------
    def runtime_binary(self) -> Optional[str]:
        """The container binary: CONTAINER_RUNTIME override (env OR settings),
        else podman (the EC2 runtime), else docker (local). Cached per
        process; the env override is read at poll time so tests (and ops)
        can flip it without a restart."""
        if self._runtime_checked:
            return self._runtime
        override = self.settings.container_runtime or os.environ.get(
            "CONTAINER_RUNTIME")
        self._runtime = (override
                         or shutil.which("podman")
                         or shutil.which("docker"))
        self._runtime_checked = True
        if self._runtime is None:
            log.warning("no container runtime found (docker/podman) — "
                        "container isolation unavailable")
        return self._runtime

    def is_available(self) -> bool:
        return self.runtime_binary() is not None

    # --- images --------------------------------------------------------------
    def base_image_tag(self) -> str:
        return f"{self.settings.container_base_image}:" \
               f"py{self.settings.default_python_version}"

    def basefile_path(self) -> Path:
        # container_service.py = .../backend/app/services/… → backend root
        return Path(__file__).resolve().parents[2] / "deploy" / "container" / "Basefile"

    def image_ref(self, tag: str) -> str:
        """Fully-qualify a LOCAL image reference for the detected runtime.

        Podman resolves short names (``quant-strategy:abc``) against remote
        registries — and fails outright when no unqualified-search registries
        are configured — while docker treats them as local images. Images
        this service builds are tagged with the short name, which podman
        stores as ``localhost/<tag>``: qualify it so inspect/run always hit
        the local store. References that already carry a registry host
        (contain a slash before the first colon) pass through unchanged.
        """
        binary = self.runtime_binary()
        if binary and "podman" in binary and "/" not in tag.split(":", 1)[0]:
            return f"localhost/{tag}"
        return tag

    def image_exists(self, tag: str) -> bool:
        binary = self.runtime_binary()
        if binary is None:
            return False
        try:
            # `inspect` is the one existence check both runtimes support
            # (docker has no `image exists`; podman does).
            proc = subprocess.run([binary, "inspect", self.image_ref(tag)],
                                  capture_output=True, timeout=30)
            return proc.returncode == 0
        except Exception as exc:  # noqa: BLE001
            log.warning("container image check failed for %s: %s", tag, exc)
            return False

    def ensure_base_image(self) -> Optional[str]:
        """Build the platform base image (once per interpreter version) from
        the checked-in Basefile. Returns the tag, or None when unavailable."""
        binary = self.runtime_binary()
        if binary is None:
            return None
        tag = self.base_image_tag()
        if self.image_exists(tag):
            return tag
        basefile = self.basefile_path()
        if not basefile.exists():
            log.warning("base image Basefile missing at %s", basefile)
            return None
        try:
            subprocess.run([binary, "build", "-t", tag,
                            "-f", str(basefile), str(basefile.parent)],
                           check=True, capture_output=True, text=True,
                           timeout=1800)
        except subprocess.CalledProcessError as exc:
            output = ((exc.stdout or "") + "\n" + (exc.stderr or "")).strip()
            log.error("base image build failed (rc=%s): %s",
                      exc.returncode, output[-800:])
            return None
        except Exception as exc:  # noqa: BLE001
            log.error("base image build failed: %s", exc)
            return None
        log.info("container base image built: %s", tag)
        return tag

    def strategy_image(self, strategy_id: str, source_hash: str) -> str:
        """The per-deploy immutable tag: code + deps at this exact version."""
        return f"quant-strategy:{strategy_id}-{(source_hash or 'none')[:12]}"

    def build_strategy_image(self, context_dir: Path, strategy_id: str,
                             source_hash: str, has_requirements: bool,
                             client_dir: Optional[Path] = None) -> Optional[str]:
        """Build one strategy's image from the staged project. Returns the
        tag, or None on failure (the caller falls back to process mode).

        When ``client_dir`` is given (the bundled quant-client source — the
        same directory the venv install uses), the build assembles a COMBINED
        context in a temp dir (project + client), so the image installs the
        client too: ``import quant_client`` must work IN-CONTAINER, and the
        venv install does not reach into images. The temp context is removed
        after the build; the staged project is never polluted (golden rule 5)."""
        binary = self.runtime_binary()
        if binary is None:
            return None
        base = self.ensure_base_image()
        if base is None:
            return None
        tag = self.strategy_image(strategy_id, source_hash)
        requirements_step = (
            "COPY project/requirements.txt ./requirements.txt\n"
            "RUN pip install --no-cache-dir -r requirements.txt\n"
            if has_requirements else "")
        client_step = ""
        build_context = context_dir
        tmp_ctx: Optional[Path] = None
        try:
            if client_dir is not None and Path(client_dir).exists():
                tmp_ctx = Path(tempfile.mkdtemp(prefix=f"img-{strategy_id}-"))
                shutil.copytree(context_dir, tmp_ctx / "project",
                                ignore=shutil.ignore_patterns(
                                    "__pycache__", "*.pyc", ".venv",
                                    "*.egg-info", "build", "dist", "tests"))
                shutil.copytree(client_dir, tmp_ctx / "_quant_client",
                                ignore=shutil.ignore_patterns(
                                    "__pycache__", "*.pyc", ".venv",
                                    "*.egg-info", "build", "dist", "tests"))
                client_step = ("COPY _quant_client/ /opt/quant-client\n"
                               "RUN pip install --no-cache-dir /opt/quant-client\n")
                build_context = tmp_ctx
            containerfile = build_context / "Containerfile"
            containerfile.write_text(
                CONTAINERFILE_TEMPLATE.format(
                    base=base, requirements_step=requirements_step,
                    client_step=client_step),
                encoding="utf-8")
            try:
                proc = subprocess.run(
                    [binary, "build", "-t", tag, "-f", str(containerfile),
                     str(build_context)],
                    check=True, capture_output=True, text=True, timeout=1800)
            except subprocess.CalledProcessError as exc:
                output = ((exc.stdout or "") + "\n" + (exc.stderr or "")).strip()
                log.error("strategy image build failed for %s: %s",
                          strategy_id, output[-800:])
                return None
            except Exception as exc:  # noqa: BLE001
                log.error("strategy image build failed for %s: %s",
                          strategy_id, exc)
                return None
            log.info("strategy image built: %s (%s)", tag,
                     (proc.stdout or "").strip()[-200:])
            return tag
        finally:
            if tmp_ctx is not None:
                shutil.rmtree(tmp_ctx, ignore_errors=True)

    # --- command lines (the runner executes these) ---------------------------
    def host_alias(self) -> str:
        """The hostname a container uses to reach the tick gateway's Redis.

        Two supported shapes:
        - Redis as a CONTAINER (local dev): ``CONTAINER_NETWORK`` puts the
          strategy container on Redis's network and ``CONTAINER_HOST_ALIAS``
          names it (e.g. ``redis``) — container-to-container, no magic.
        - Redis on the HOST (EC2, podman): the runtime's magic name —
          ``host.docker.internal`` (docker) / ``host.containers.internal``
          (podman, auto-added)."""
        if self.settings.container_host_alias:
            return self.settings.container_host_alias
        binary = self.runtime_binary() or ""
        return "host.containers.internal" if "podman" in binary \
            else "host.docker.internal"

    # --- image lifecycle ------------------------------------------------------
    def list_strategy_images(self, strategy_id: str) -> List[str]:
        """All images for one strategy, newest first (hash-tagged per deploy).
        Both runtimes support ``--filter reference=`` and ``--format``."""
        binary = self.runtime_binary()
        if binary is None:
            return []
        try:
            proc = subprocess.run(
                [binary, "images",
                 "--filter", f"reference=quant-strategy:{strategy_id}-*",
                 "--format", "{{.Repository}}:{{.Tag}}"],
                capture_output=True, text=True, timeout=30)
        except Exception as exc:  # noqa: BLE001
            log.warning("could not list strategy images for %s: %s",
                        strategy_id, exc)
            return []
        tags = [line.strip() for line in (proc.stdout or "").splitlines()
                if line.strip() and "<none>" not in line]
        return sorted(set(tags), reverse=True)

    def prune_strategy_images(self, strategy_id: str, keep_tag: str) -> List[str]:
        """Delete every image of this strategy EXCEPT the one the current
        deployment points at — the disk is bounded at one image per strategy
        no matter how many times the code changes. The hash tag stays the
        launch address (a failed build can never silently launch old code);
        pruning is what makes that safe for disk. Returns the images
        ACTUALLY deleted; a failure (an image still running from a
        pre-deploy launch) is logged and skipped — the next deploy cleans
        it up."""
        binary = self.runtime_binary()
        if binary is None:
            return []
        removed: List[str] = []
        for tag in self.list_strategy_images(strategy_id):
            if tag == keep_tag:
                continue
            try:
                subprocess.run([binary, "rmi", "-f", tag],
                               capture_output=True, timeout=60)
                removed.append(tag)
                log.info("pruned old strategy image: %s", tag)
            except Exception as exc:  # noqa: BLE001 — in-use or gone; next deploy
                log.warning("could not prune strategy image %s: %s", tag, exc)
        return removed

    def run_command(self, *, image: str, workspace: Path,
                    runtime_config_host_path: Path,
                    runtime_config_container_path: str,
                    container_name: str,
                    args: List[str]) -> List[str]:
        """The command the runner launches INSTEAD of the venv python.

        Mounts: the strategy's own directory (RW — runtime files, the log
        the runner redirects into) and the runtime config (RO). The env is
        CURATED — QUANT_RUNTIME_CONFIG only, so the backend's systemd
        secrets can no longer inherit into strategy processes.
        """
        binary = self.runtime_binary()
        if binary is None:
            raise RuntimeError("no container runtime available")
        cmd = [binary, "run", "--rm", "--init",
               "--name", container_name]
        if self.settings.container_network:
            # Redis containerized: join ITS network — the strategy reaches
            # the gateway by container name (the rewritten URL), and the
            # outbound NAT to brokers still applies on user-defined bridges.
            cmd += ["--network", self.settings.container_network]
        elif "podman" not in binary:
            # docker does not resolve host.docker.internal by default (podman
            # auto-adds host.containers.internal) — map it to the default
            # bridge gateway so the strategy can reach the host tick bus.
            # The bus binds 127.0.0.1 AND the gateway address (172.17.0.1).
            cmd += ["--add-host", "host.docker.internal:host-gateway"]
        cmd += ["-v", f"{workspace}:/workspace",
               "-v", f"{runtime_config_host_path}:"
                     f"{runtime_config_container_path}:ro",
               "-e", f"QUANT_RUNTIME_CONFIG={runtime_config_container_path}",
               "-e", "PYTHONUNBUFFERED=1",
               "--memory", self.settings.container_memory,
               "--cpus", self.settings.container_cpus,
               "--pids-limit", str(self.settings.container_pids_limit),
               "-w", "/workspace"]
        # docker (rootful, local) writes mounted files as container root —
        # pin the invoking user so strategy.log and runtime files stay
        # writable by the service account. Rootless podman maps automatically.
        if binary.endswith("docker"):
            cmd += ["--user", f"{os.getuid()}:{os.getgid()}"]
        cmd += [self.image_ref(image), "python", "main.py", *args]
        return cmd

    def smoke_command(self, image: str, entry_module: str) -> List[str]:
        """The deploy smoke test, inside the image (the code is baked)."""
        binary = self.runtime_binary()
        return [binary, "run", "--rm", self.image_ref(image), "python", "-c",
                f"import importlib; importlib.import_module('{entry_module}')"]

    def stop_command(self, container_name: str,
                     grace_seconds: int = 10) -> List[str]:
        """Graceful stop of one running strategy container (the runner's
        timeout kill path). --rm removes it on exit."""
        return [self.runtime_binary() or "docker", "stop",
                "-t", str(grace_seconds), container_name]


def get_container_service() -> ContainerService:
    """Process-single convenience for the runner and deps wiring."""
    return ContainerService()
