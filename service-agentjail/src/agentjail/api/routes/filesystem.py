import errno
from pathlib import PurePosixPath
from typing import Literal

from fastapi import (
    APIRouter,
    Depends,
    File,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import FileResponse
from pydantic import BaseModel

from agentjail.sandbox.filesystem import (
    FileTooLargeError,
    PathTraversalError,
    SymlinkInPathError,
)
from agentjail.sandbox.manager import SandboxManager

router = APIRouter()


def get_manager(request: Request) -> SandboxManager:
    return request.app.state.manager


_ERRORS: list[tuple[type[Exception], int, str]] = [
    (PathTraversalError, 400, "invalid_path"),
    (SymlinkInPathError, 400, "symlink"),
    (FileTooLargeError, 413, "too_large"),
    (FileNotFoundError, 404, "not_found"),
    (FileExistsError, 409, "exists"),
    (IsADirectoryError, 409, "is_directory"),
    (NotADirectoryError, 409, "not_directory"),
    (PermissionError, 403, "permission"),
]


def _failure(status: int, code: str, error: Exception) -> HTTPException:
    message = getattr(error, "strerror", None) or str(error)
    return HTTPException(status_code=status, detail={"code": code, "message": message})


async def _try(coro):
    try:
        return await coro
    except (
        OSError,
        PathTraversalError,
        SymlinkInPathError,
        FileTooLargeError,
    ) as error:
        for kind, status, code in _ERRORS:
            if isinstance(error, kind):
                raise _failure(status, code, error)
        if isinstance(error, OSError) and error.errno == errno.ENOTEMPTY:
            raise _failure(409, "not_empty", error)
        raise


class FileEntry(BaseModel):
    name: str
    type: Literal["file", "directory"]
    size: int
    is_symlink: bool
    modified_ms: int


class FileList(BaseModel):
    entries: list[FileEntry]


@router.post("/sandbox/{sandbox_id}/fs/upload")
async def fs_upload(
    sandbox_id: str,
    file: UploadFile = File(...),
    manager: SandboxManager = Depends(get_manager),
) -> dict:
    content = await file.read()
    path = f"/uploads/{file.filename}"
    await _try(manager.sandbox_fs_write(sandbox_id, path, content))
    return {"status": "written", "path": path}


@router.get("/sandbox/{sandbox_id}/fs/download")
async def fs_download(
    sandbox_id: str,
    path: str,
    manager: SandboxManager = Depends(get_manager),
) -> Response:
    content = await _try(manager.sandbox_fs_download(sandbox_id, path))
    return _file_response(path, content)


def _file_response(path: str, content: bytes) -> Response:
    response = FileResponse(path, filename=PurePosixPath(path).name)
    return Response(
        content,
        media_type=response.media_type,
        headers={"content-disposition": response.headers["content-disposition"]},
    )


@router.get("/sandbox/{sandbox_id}/fs/file")
async def fs_read_file(
    sandbox_id: str,
    path: str,
    offset: int = Query(default=0, ge=0),
    length: int | None = Query(default=None, ge=0),
    lease_token: str = Header(alias="X-Lease-Token"),
    manager: SandboxManager = Depends(get_manager),
) -> Response:
    content = await _try(
        manager.fs_read_file(sandbox_id, lease_token, path, offset, length)
    )
    return Response(content, media_type="application/octet-stream")


@router.put("/sandbox/{sandbox_id}/fs/file")
async def fs_write_file(
    sandbox_id: str,
    path: str,
    request: Request,
    parents: bool = True,
    overwrite: bool = True,
    lease_token: str = Header(alias="X-Lease-Token"),
    manager: SandboxManager = Depends(get_manager),
) -> dict:
    limit = manager.settings.max_file_bytes
    content = bytearray()
    async for chunk in request.stream():
        content += chunk
        if len(content) > limit:
            raise _failure(
                413, "too_large", FileTooLargeError(f"Larger than {limit} bytes")
            )
    await _try(
        manager.fs_write_file(
            sandbox_id, lease_token, path, bytes(content), parents, overwrite
        )
    )
    return {"status": "written", "path": path, "size": len(content)}


@router.delete("/sandbox/{sandbox_id}/fs/file")
async def fs_delete(
    sandbox_id: str,
    path: str,
    recursive: bool = False,
    lease_token: str = Header(alias="X-Lease-Token"),
    manager: SandboxManager = Depends(get_manager),
) -> dict:
    await _try(manager.fs_delete(sandbox_id, lease_token, path, recursive))
    return {"status": "deleted", "path": path}


@router.get("/sandbox/{sandbox_id}/fs/stat")
async def fs_stat(
    sandbox_id: str,
    path: str,
    lease_token: str = Header(alias="X-Lease-Token"),
    manager: SandboxManager = Depends(get_manager),
) -> FileEntry:
    return await _try(manager.fs_stat(sandbox_id, lease_token, path))


@router.get("/sandbox/{sandbox_id}/fs/list")
async def fs_list(
    sandbox_id: str,
    path: str,
    lease_token: str = Header(alias="X-Lease-Token"),
    manager: SandboxManager = Depends(get_manager),
) -> FileList:
    return {"entries": await _try(manager.fs_list(sandbox_id, lease_token, path))}


@router.post("/sandbox/{sandbox_id}/fs/mkdir")
async def fs_mkdir(
    sandbox_id: str,
    path: str,
    parents: bool = True,
    lease_token: str = Header(alias="X-Lease-Token"),
    manager: SandboxManager = Depends(get_manager),
) -> dict:
    await _try(manager.fs_mkdir(sandbox_id, lease_token, path, parents))
    return {"status": "created", "path": path}


@router.post("/sandbox/{sandbox_id}/host")
async def sandbox_host_file(
    sandbox_id: str,
    path: str,
    manager: SandboxManager = Depends(get_manager),
) -> dict:
    return await _try(manager.sandbox_host_file(sandbox_id, path))


@router.get("/sandbox/{sandbox_id}/hosted/{filename}")
async def sandbox_hosted_file(
    sandbox_id: str,
    filename: str,
    manager: SandboxManager = Depends(get_manager),
) -> FileResponse:
    resolved = await _try(manager.sandbox_hosted_resolve(sandbox_id, filename))
    return FileResponse(resolved, filename=resolved.name)
