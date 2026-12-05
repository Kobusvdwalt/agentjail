from weakref import WeakKeyDictionary

import httpx

_lease_tokens = WeakKeyDictionary()


async def create_sandbox(client: httpx.AsyncClient, **overrides) -> dict:
    resp = await client.post("/sandbox", json=overrides)
    assert resp.status_code == 200
    return resp.json()


async def remove_sandbox(
    client: httpx.AsyncClient, sandbox_id: str, force: bool = True
):
    await client.delete(f"/sandbox/{sandbox_id}", params={"force": True})


async def lease(client: httpx.AsyncClient, sandbox_id: str) -> str:
    tokens = _lease_tokens.setdefault(client, {})
    if sandbox_id not in tokens:
        grant = await client.post(
            f"/sandbox/{sandbox_id}/lease", json={"lease_seconds": 120}
        )
        assert grant.status_code == 200
        tokens[sandbox_id] = grant.json()["lease_token"]
    return tokens[sandbox_id]


async def fs(
    client: httpx.AsyncClient,
    method: str,
    sandbox_id: str,
    operation: str,
    path: str,
    content: bytes | None = None,
    **params,
) -> httpx.Response:
    return await client.request(
        method,
        f"/sandbox/{sandbox_id}/fs/{operation}",
        params={"path": path, **params},
        content=content,
        headers={"X-Lease-Token": await lease(client, sandbox_id)},
    )


async def shell(
    client: httpx.AsyncClient, sandbox_id: str, command: str, timeout: int | None = None
) -> dict:
    body: dict = {"command": command, "lease_token": await lease(client, sandbox_id)}
    if timeout is not None:
        body["timeout"] = timeout
    resp = await client.post(f"/sandbox/{sandbox_id}/shell", json=body)
    assert resp.status_code == 200
    return resp.json()


async def upload(
    client: httpx.AsyncClient,
    sandbox_id: str,
    filename: str,
    content: bytes,
    content_type: str = "application/octet-stream",
) -> httpx.Response:
    return await client.post(
        f"/sandbox/{sandbox_id}/fs/upload",
        files={"file": (filename, content, content_type)},
    )


async def download(
    client: httpx.AsyncClient, sandbox_id: str, path: str
) -> httpx.Response:
    return await client.get(f"/sandbox/{sandbox_id}/fs/download", params={"path": path})


async def sandbox_host_file(
    client: httpx.AsyncClient, sandbox_id: str, path: str
) -> httpx.Response:
    return await client.post(f"/sandbox/{sandbox_id}/host", params={"path": path})


async def fetch_hosted(
    client: httpx.AsyncClient, sandbox_id: str, filename: str
) -> httpx.Response:
    return await client.get(f"/sandbox/{sandbox_id}/hosted/{filename}")
