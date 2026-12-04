import asyncio
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
import secrets
from uuid import UUID

import yaml

from agentjail.sandbox.filesystem import _resolve_safe
from agentjail.sandbox.lease import ExecutionLease, LeaseConflict, LeaseGrant

from agentjail.config import AgentjailSettings
from agentjail.sandbox.filesystem import (
    fs_delete,
    fs_list,
    fs_mkdir,
    fs_read,
    fs_stat,
    fs_write,
    fs_write_file,
    missing_file_hint,
)
from agentjail.sandbox.models import (
    ExecResult,
    SandboxConfig,
    SandboxState,
)
from agentjail.sandbox.resources import ALL_RESOURCES, selected_paths
from agentjail.sandbox.bare import BareRunner
from agentjail.sandbox.chroot import ChrootRunner
from agentjail.sandbox.nsjail import NsjailRunner
from agentjail.state import StateManager


class SandboxNotFound(Exception):
    pass


class SandboxNotRunning(Exception):
    pass


class SandboxAlreadyExists(Exception):
    pass


class SandboxStillRunning(Exception):
    pass


class SandboxCapacityExceeded(Exception):
    pass


class SandboxManager:
    def __init__(self, settings: AgentjailSettings) -> None:
        self.settings = settings
        self._active: dict[str, set[asyncio.Task[ExecResult]]] = {}
        self._leases: dict[str, ExecutionLease] = {}
        self._workspace_locks: dict[str, asyncio.Lock] = {}
        self._closing = False
        self.state = StateManager(settings.state_file)
        self.runner: NsjailRunner | ChrootRunner | BareRunner
        if settings.network_allow and settings.runner != "nsjail":
            raise ValueError("AGENTJAIL_NETWORK_ALLOW requires the nsjail runner")
        if settings.runner == "bare":
            self.runner = BareRunner(settings)
        elif settings.runner == "chroot":
            self.runner = ChrootRunner(settings)
        else:
            self.runner = NsjailRunner(settings)
        settings.sandbox_base_dir.mkdir(parents=True, exist_ok=True)

    def _validate_limits(
        self,
        time_limit: int | None,
        memory_limit: int | None,
        pids_limit: int | None,
    ) -> tuple[int, int, int]:
        if any(
            value is not None and value <= 0
            for value in (time_limit, memory_limit, pids_limit)
        ):
            raise ValueError("Resource limits must be positive")
        tl = min(
            time_limit or self.settings.default_time_limit, self.settings.max_time_limit
        )
        ml = min(
            memory_limit or self.settings.default_memory_limit,
            self.settings.max_memory_limit,
        )
        pl = min(
            pids_limit or self.settings.default_pids_limit, self.settings.max_pids_limit
        )
        return tl, ml, pl

    async def sandbox_run(
        self,
        command: str,
        time_limit: int | None = None,
        memory_limit: int | None = None,
        env: dict[str, str] | None = None,
    ) -> tuple[ExecResult, str]:
        sandbox_id = secrets.token_urlsafe(32)
        root_dir = self.settings.sandbox_base_dir / sandbox_id
        root_dir.mkdir()
        self.runner.setup_sandbox(root_dir)

        tl, ml, pl = self._validate_limits(time_limit, memory_limit, None)
        config = SandboxConfig(
            time_limit=tl,
            memory_limit=ml,
            pids_limit=pl,
            env=env or {},
        )
        sandbox = SandboxState(
            id=sandbox_id,
            status="running",
            config=config,
            root_dir=str(root_dir),
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )

        try:
            result = await self.runner.run_command(
                sandbox, ["/bin/sh", "-c", command], timeout=config.time_limit
            )
            return result, sandbox_id
        finally:
            shutil.rmtree(root_dir, ignore_errors=True)

    async def sandbox_create(
        self,
        name: str | None = None,
        time_limit: int | None = None,
        memory_limit: int | None = None,
        pids_limit: int | None = None,
        env: dict[str, str] | None = None,
        cwd: str = "/home",
        network: bool = False,
        resources: list[str] | None = None,
        workspace_id: UUID | None = None,
    ) -> SandboxState:
        sandbox_id = str(workspace_id) if workspace_id else secrets.token_urlsafe(32)
        root_dir = self.settings.sandbox_base_dir / sandbox_id

        now = datetime.now(timezone.utc)
        tl, ml, pl = self._validate_limits(time_limit, memory_limit, pids_limit)
        config = SandboxConfig(
            name=name,
            time_limit=tl,
            memory_limit=ml,
            pids_limit=pl,
            env=env or {},
            cwd=cwd,
            network=network,
            # `None` means the caller expressed no opinion and gets everything;
            # an explicit `[]` means they asked for nothing and get nothing.
            resources=list(ALL_RESOURCES) if resources is None else list(resources),
        )
        sandbox = SandboxState(
            id=sandbox_id,
            name=name,
            status="running",
            config=config,
            root_dir=str(root_dir),
            created_at=now,
            updated_at=now,
        )

        async with self._workspace_locks.setdefault(sandbox_id, asyncio.Lock()):
            with self.state.transaction() as state:
                existing = state.sandboxes.get(sandbox_id)
                if existing:
                    if existing.config != config:
                        raise SandboxAlreadyExists(
                            "Workspace configuration cannot be changed"
                        )
                    return existing
                root_dir.mkdir(exist_ok=workspace_id is not None)
                self.runner.setup_sandbox(root_dir)
                state.sandboxes[sandbox_id] = sandbox
        return sandbox

    async def sandbox_list(self) -> list[SandboxState]:
        return list(self.state.read().sandboxes.values())

    async def sandbox_inspect(self, sandbox_id: str) -> SandboxState:
        return self._get_sandbox(sandbox_id)

    async def sandbox_stop(self, sandbox_id: str) -> SandboxState:
        async with self._workspace_locks.setdefault(sandbox_id, asyncio.Lock()):
            with self.state.transaction() as state:
                sandbox = state.sandboxes.get(sandbox_id)
                if not sandbox:
                    raise SandboxNotFound(sandbox_id)
                sandbox.status = "stopped"
                sandbox.updated_at = datetime.now(timezone.utc)
            await self._revoke_lease(sandbox_id)
            return sandbox

    async def sandbox_remove(self, sandbox_id: str, force: bool = False) -> None:
        async with self._workspace_locks.setdefault(sandbox_id, asyncio.Lock()):
            with self.state.transaction() as state:
                sandbox = state.sandboxes.get(sandbox_id)
                if not sandbox:
                    raise SandboxNotFound(sandbox_id)
                if sandbox.status == "running" and not force:
                    raise SandboxStillRunning(sandbox_id)
                state.sandboxes.pop(sandbox_id)
            await self._revoke_lease(sandbox_id)
            shutil.rmtree(sandbox.root_dir, ignore_errors=True)

    def _lease_duration(self, seconds: int, not_after: datetime | None) -> float:
        if not 1 <= seconds <= 300:
            raise ValueError("Lease duration must be between 1 and 300 seconds")
        duration = float(seconds)
        if not_after is not None:
            duration = min(
                duration, (not_after - datetime.now(timezone.utc)).total_seconds()
            )
        if duration <= 0:
            raise LeaseConflict("Execution authorization has expired")
        return duration

    def _lease_grant(self, lease: ExecutionLease, seconds: int) -> LeaseGrant:
        remaining = max(0, lease.deadline - asyncio.get_running_loop().time())
        return LeaseGrant(
            lease_token=lease.token,
            lease_seconds=seconds,
            expires_at=min(
                datetime.now(timezone.utc) + timedelta(seconds=remaining),
                lease.not_after or datetime.max.replace(tzinfo=timezone.utc),
            ),
        )

    async def acquire_lease(
        self, sandbox_id: str, seconds: int, not_after: datetime | None = None
    ) -> LeaseGrant:
        self._lease_duration(seconds, not_after)
        async with self._workspace_locks.setdefault(sandbox_id, asyncio.Lock()):
            self._get_sandbox(sandbox_id)
            if self._closing:
                raise SandboxNotRunning(sandbox_id)
            current = self._leases.get(sandbox_id)
            if current and current.deadline > asyncio.get_running_loop().time():
                raise LeaseConflict("Workspace already has an active lease")
            await self._revoke_lease(sandbox_id)
            with self.state.transaction() as state:
                sandbox = state.sandboxes[sandbox_id]
                sandbox.status = "running"
                sandbox.updated_at = datetime.now(timezone.utc)
            lease = ExecutionLease(
                secrets.token_urlsafe(32),
                asyncio.get_running_loop().time()
                + self._lease_duration(seconds, not_after),
                not_after,
            )
            self._leases[sandbox_id] = lease
            lease.timer = asyncio.create_task(self._expire_lease(sandbox_id, lease))
            return self._lease_grant(lease, seconds)

    async def renew_lease(
        self,
        sandbox_id: str,
        token: str,
        seconds: int,
        not_after: datetime | None = None,
    ) -> LeaseGrant:
        if not 1 <= seconds <= 300:
            raise ValueError("Lease duration must be between 1 and 300 seconds")
        async with self._workspace_locks.setdefault(sandbox_id, asyncio.Lock()):
            self._get_sandbox(sandbox_id, require_running=True)
            lease = self._require_lease(sandbox_id, token)
            bound = not_after if not_after is not None else lease.not_after
            duration = self._lease_duration(seconds, bound)
            lease.timer.cancel()
            lease.not_after = bound
            lease.deadline = asyncio.get_running_loop().time() + duration
            lease.timer = asyncio.create_task(self._expire_lease(sandbox_id, lease))
            return self._lease_grant(lease, seconds)

    async def release_lease(self, sandbox_id: str, token: str) -> SandboxState:
        async with self._workspace_locks.setdefault(sandbox_id, asyncio.Lock()):
            sandbox = self._get_sandbox(sandbox_id)
            self._require_lease(sandbox_id, token)
            with self.state.transaction() as state:
                sandbox = state.sandboxes[sandbox_id]
                sandbox.status = "stopped"
                sandbox.updated_at = datetime.now(timezone.utc)
            await self._revoke_lease(sandbox_id)
            return sandbox

    def _require_lease(self, sandbox_id: str, token: str) -> ExecutionLease:
        lease = self._leases.get(sandbox_id)
        if (
            not lease
            or not secrets.compare_digest(token.encode(), lease.token.encode())
            or lease.deadline <= asyncio.get_running_loop().time()
        ):
            raise LeaseConflict("Execution lease is missing, expired or revoked")
        return lease

    async def _expire_lease(self, sandbox_id: str, lease: ExecutionLease) -> None:
        await asyncio.sleep(max(0, lease.deadline - asyncio.get_running_loop().time()))
        async with self._workspace_locks.setdefault(sandbox_id, asyncio.Lock()):
            if self._leases.get(sandbox_id) is not lease:
                return
            with self.state.transaction() as state:
                sandbox = state.sandboxes.get(sandbox_id)
                if sandbox:
                    sandbox.status = "stopped"
                    sandbox.updated_at = datetime.now(timezone.utc)
            await self._revoke_lease(sandbox_id)

    async def _revoke_lease(self, sandbox_id: str) -> None:
        lease = self._leases.pop(sandbox_id, None)
        if lease and lease.timer is not asyncio.current_task():
            lease.timer.cancel()
        await self._cancel_commands(sandbox_id)

    async def sandbox_shell(
        self,
        sandbox_id: str,
        command: str,
        timeout: int | None = None,
        lease_token: str = "",
    ) -> ExecResult:
        sandbox = self._get_sandbox(sandbox_id, require_running=True)
        if self._closing:
            raise SandboxNotRunning(sandbox_id)
        lease = self._require_lease(sandbox_id, lease_token)
        if sum(map(len, self._active.values())) >= self.settings.max_active_commands:
            raise SandboxCapacityExceeded()
        if timeout is not None and timeout <= 0:
            raise ValueError("Command timeout must be positive")
        effective_timeout = min(
            timeout or sandbox.config.time_limit,
            self.settings.max_time_limit,
            lease.deadline - asyncio.get_running_loop().time(),
        )
        task = asyncio.create_task(
            self.runner.run_command(
                sandbox, ["/bin/sh", "-c", command], timeout=effective_timeout
            )
        )
        active = self._active.setdefault(sandbox_id, set())
        active.add(task)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                if not task.cancelling():
                    task.cancel()
                await asyncio.shield(asyncio.gather(task, return_exceptions=True))
                raise
            return ExecResult(exit_code=-1, stdout="", stderr="", killed=True)
        finally:
            active.discard(task)
            if not active:
                self._active.pop(sandbox_id, None)

    async def _cancel_commands(self, sandbox_id: str) -> None:
        tasks = list(self._active.get(sandbox_id, ()))
        for task in tasks:
            if not task.cancelling():
                task.cancel()
        await asyncio.shield(asyncio.gather(*tasks, return_exceptions=True))

    async def shutdown(self) -> None:
        self._closing = True
        timers = [lease.timer for lease in self._leases.values()]
        self._leases.clear()
        for timer in timers:
            timer.cancel()
        await asyncio.gather(*timers, return_exceptions=True)
        await asyncio.gather(*(self._cancel_commands(id) for id in list(self._active)))

    def _read(self, sandbox: SandboxState, path: str) -> bytes:
        root_dir = Path(sandbox.root_dir)
        try:
            return fs_read(root_dir, path, self.settings.max_file_bytes)
        except (FileNotFoundError, IsADirectoryError) as error:
            raise FileNotFoundError(
                f"Not a file: {path}{missing_file_hint(root_dir, path)}"
            ) from error

    async def sandbox_host_file(self, sandbox_id: str, path: str) -> dict:
        sandbox = self._get_sandbox(sandbox_id)
        root_dir = Path(sandbox.root_dir)
        content = self._read(sandbox, path)
        hosted_dir = root_dir / "hosted"
        hosted_dir.mkdir(exist_ok=True)
        source = Path(path)
        dest_name = f"{secrets.token_urlsafe(16)}{source.suffix}"
        (hosted_dir / dest_name).write_bytes(content)
        from urllib.parse import quote

        return {
            "download_url": f"/api/v1/sandbox/{sandbox_id}/hosted/{dest_name}?filename={quote(source.name)}",
            "filename": source.name,
            "size": len(content),
        }

    async def sandbox_hosted_resolve(self, sandbox_id: str, filename: str) -> Path:
        sandbox = self._get_sandbox(sandbox_id)
        root_dir = Path(sandbox.root_dir)
        hosted_dir = root_dir / "hosted"
        resolved = _resolve_safe(hosted_dir, filename)
        if not resolved.is_file():
            raise FileNotFoundError(f"Not a file: {filename}")
        return resolved

    async def sandbox_fs_download(self, sandbox_id: str, path: str) -> bytes:
        return self._read(self._get_sandbox(sandbox_id), path)

    async def sandbox_fs_write(
        self, sandbox_id: str, path: str, content: str | bytes
    ) -> None:
        sandbox = self._get_sandbox(sandbox_id)
        fs_write(Path(sandbox.root_dir), path, content)

    def _leased_root(self, sandbox_id: str, lease_token: str) -> Path:
        sandbox = self._get_sandbox(sandbox_id)
        self._require_lease(sandbox_id, lease_token)
        return Path(sandbox.root_dir)

    async def fs_read_file(
        self,
        sandbox_id: str,
        lease_token: str,
        path: str,
        offset: int = 0,
        length: int | None = None,
    ) -> bytes:
        root_dir = self._leased_root(sandbox_id, lease_token)
        return fs_read(root_dir, path, self.settings.max_file_bytes, offset, length)

    async def fs_write_file(
        self,
        sandbox_id: str,
        lease_token: str,
        path: str,
        content: bytes,
        parents: bool,
        overwrite: bool,
    ) -> None:
        root_dir = self._leased_root(sandbox_id, lease_token)
        fs_write_file(root_dir, path, content, parents, overwrite)

    async def fs_stat(self, sandbox_id: str, lease_token: str, path: str) -> dict:
        return fs_stat(self._leased_root(sandbox_id, lease_token), path)

    async def fs_list(self, sandbox_id: str, lease_token: str, path: str) -> list[dict]:
        return fs_list(self._leased_root(sandbox_id, lease_token), path)

    async def fs_mkdir(
        self, sandbox_id: str, lease_token: str, path: str, parents: bool
    ) -> None:
        fs_mkdir(self._leased_root(sandbox_id, lease_token), path, parents)

    async def fs_delete(
        self, sandbox_id: str, lease_token: str, path: str, recursive: bool
    ) -> None:
        fs_delete(self._leased_root(sandbox_id, lease_token), path, recursive)

    async def sandbox_read_media(self, sandbox_id: str, path: str) -> tuple[bytes, str]:
        """Read a media file from the sandbox and return its raw bytes and MIME type."""
        import mimetypes

        sandbox = self._get_sandbox(sandbox_id)
        mime_type, _ = mimetypes.guess_type(Path(path).name)
        if mime_type is None:
            raise ValueError(f"Cannot determine MIME type for: {path}")
        if not (mime_type.startswith("image/") or mime_type.startswith("audio/")):
            raise ValueError(
                f"Unsupported media type '{mime_type}' for: {path}. "
                "Only image/* and audio/* are supported."
            )
        return self._read(sandbox, path), mime_type

    def _get_sandbox(
        self, sandbox_id: str, require_running: bool = False
    ) -> SandboxState:
        state = self.state.read()
        sandbox = state.sandboxes.get(sandbox_id)
        if not sandbox:
            raise SandboxNotFound(sandbox_id)
        if require_running and sandbox.status != "running":
            raise SandboxNotRunning(sandbox_id)
        return sandbox

    def list_resources(self, max_depth: int = 2, sandbox_id: str | None = None) -> dict:
        """List files in the resources directory and parse any SKILL.md files.

        Scoped to what the sandbox can actually reach. `sandbox_id` is optional
        only so callers with no sandbox in hand still work; passing one is what
        makes the listing agree with the mount, and a listing that promises
        files the sandbox cannot open is worse than no listing at all.
        """
        resources_dir = self.settings.resources_dir
        if not resources_dir or not resources_dir.is_dir():
            return {"available": False, "files": [], "skills": []}

        patterns = list(ALL_RESOURCES)
        if sandbox_id is not None:
            patterns = self._get_sandbox(sandbox_id).config.resources

        files: list[str] = []
        skills: list[dict[str, str]] = []

        base = resources_dir

        for rel in selected_paths(base, patterns):
            item = base / rel

            # Enforce max depth
            if len(rel.parts) > max_depth:
                continue

            entry = rel.as_posix()
            if item.is_dir():
                entry += "/"
            files.append(entry)

            if item.is_file() and item.name == "SKILL.md":
                skill = _parse_skill_frontmatter(item)
                if skill:
                    skill["location"] = f"/resources/{rel.as_posix()}"
                    skills.append(skill)

        return {"available": True, "files": files, "skills": skills}


def _parse_skill_frontmatter(path: Path) -> dict[str, str] | None:
    """Parse YAML frontmatter from a SKILL.md file, returning name and description."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None

    if not text.startswith("---"):
        return None

    end = text.find("---", 3)
    if end == -1:
        return None

    try:
        front = yaml.safe_load(text[3:end])
    except yaml.YAMLError:
        return None

    if not isinstance(front, dict):
        return None

    name = front.get("name")
    description = front.get("description")
    if not name or not description:
        return None

    return {"name": str(name), "description": str(description)}
