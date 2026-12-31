"""Throwaway database containers.

A container has no network at all. The sandbox reaches it through a Unix socket on a shared
volume. It runs as a normal user on a read-only filesystem, keeps its data in memory, and has
limits for memory, processes and time. Nothing about it can be changed by a request.
"""

import logging
import shutil
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

import docker
from docker.errors import DockerException, ImageNotFound, NotFound
from docker.models.containers import Container

logger = logging.getLogger(__name__)

LABEL = "legacylens.sandbox"
SOCKET_ROOT = Path("/sockets")


@dataclass(frozen=True)
class Engine:
    name: str
    image: str
    user: str
    data_dir: str
    command: str
    memory: str
    storage: str
    # Directories in the container that the server insists on writing to.
    scratch: list[str] = field(default_factory=lambda: ["/tmp"])  # noqa: S108  # nosec B108


POSTGRES = Engine(
    name="postgres",
    image="postgres:16-alpine",
    user="70:70",
    data_dir="/data",
    command=(
        "initdb -D /data/db -U admin --auth=trust -E UTF8 --locale=C "
        "--locale-provider=icu --icu-locale=und >/dev/null && "
        "exec postgres -D /data/db -c listen_addresses='' -c unix_socket_directories={socket} "
        "-c timezone=UTC -c fsync=off -c full_page_writes=off -c max_connections=10 "
        "-c shared_buffers=32MB"
    ),
    memory="384m",
    storage="256m",
)
MYSQL = Engine(
    name="mysql",
    image="mysql:8.4",
    user="999:999",
    data_dir="/data",
    command=(
        "mysqld --no-defaults --initialize-insecure --datadir=/data/db --lower-case-table-names=1 "
        "--innodb-redo-log-capacity=8M 2>/dev/null && "
        "exec mysqld --no-defaults --datadir=/data/db --lower-case-table-names=1 --skip-networking "
        "--socket={socket}/mysql.sock --pid-file=/tmp/mysql.pid --mysqlx=0 --skip-log-bin "
        "--performance-schema=0 --innodb-buffer-pool-size=32M --innodb-redo-log-capacity=8M "
        "--innodb-flush-log-at-trx-commit=0 --innodb-doublewrite=0 --secure-file-priv=NULL "
        "--local-infile=0 --default-time-zone=+00:00 --character-set-server=utf8mb4"
    ),
    memory="768m",
    storage="512m",
)


class SandboxError(Exception):
    """The sandbox itself does not work. It says nothing about the SQL."""


@dataclass(frozen=True)
class Running:
    container: Container
    socket_dir: Path

    def kill(self) -> None:
        try:
            self.container.kill()
        except DockerException:
            logger.info("container_already_stopped")


class ContainerRuntime:
    def __init__(self, client: docker.DockerClient, socket_volume: str) -> None:
        self._client = client
        self._volume = socket_volume

    def is_available(self, engine: Engine) -> bool:
        try:
            self._client.images.get(engine.image)
        except ImageNotFound:
            return False
        return True

    def remove_leftovers(self) -> int:
        """Remove what a crash of the sandbox may have left behind."""
        containers = self._client.containers.list(all=True, filters={"label": LABEL})
        for container in containers:
            _remove(container)
        for folder in SOCKET_ROOT.glob("run-*"):
            shutil.rmtree(folder, ignore_errors=True)
        return len(containers)

    @contextmanager
    def start(
        self, engine: Engine, is_ready: Callable[[Path], bool], timeout: float
    ) -> Iterator[Running]:
        folder = SOCKET_ROOT / f"run-{uuid4().hex[:12]}"
        folder.mkdir()
        # The database runs as another user, which has to create its socket here.
        folder.chmod(0o777)
        container = None
        try:
            container = self._run(engine, folder)
            deadline = time.monotonic() + timeout
            while not is_ready(folder):
                container.reload()
                if container.status == "exited" or time.monotonic() > deadline:
                    logger.error("database_not_started", extra={"engine": engine.name})
                    raise SandboxError(f"{engine.name} did not start")
                time.sleep(0.1)
            yield Running(container, folder)
        except DockerException as error:
            raise SandboxError(f"{engine.name}: {type(error).__name__}") from error
        finally:
            if container is not None:
                _remove(container)
            shutil.rmtree(folder, ignore_errors=True)

    def _run(self, engine: Engine, folder: Path) -> Container:
        uid, gid = engine.user.split(":")
        owner = f"uid={uid},gid={gid},mode=700,noexec,nosuid,nodev"
        return self._client.containers.run(
            engine.image,
            entrypoint=["sh", "-c"],
            command=[engine.command.format(socket=folder.as_posix())],
            detach=True,
            network_mode="none",
            user=engine.user,
            read_only=True,
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
            mem_limit=engine.memory,
            memswap_limit=engine.memory,
            pids_limit=100,
            nano_cpus=1_000_000_000,
            tmpfs={
                engine.data_dir: f"size={engine.storage},{owner}",
                **{path: f"size=32m,{owner}" for path in engine.scratch},
            },
            volumes={self._volume: {"bind": SOCKET_ROOT.as_posix(), "mode": "rw"}},
            labels={LABEL: engine.name},
            log_config=docker.types.LogConfig(type="none"),
        )


def _remove(container: Container) -> None:
    try:
        container.remove(force=True, v=True)
    except NotFound:
        return
    except DockerException:
        logger.exception("container_not_removed", extra={"container": container.short_id})
