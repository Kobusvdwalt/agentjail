import os
from pathlib import Path

import httpx
import pytest

from agentjail.sandbox.filesystem import (
    PathTraversalError,
    SymlinkInPathError,
    fs_read,
    fs_write_file,
)
from helpers import fs


def home(sandbox: dict) -> Path:
    return Path(sandbox["root_dir"]) / "home"


def code(response: httpx.Response) -> str:
    return response.json()["detail"]["code"]


class TestReadWrite:
    async def test_binary_roundtrip_creates_parents(
        self, client: httpx.AsyncClient, sandbox: dict
    ):
        data = bytes(range(256)) * 4096
        written = await fs(
            client, "PUT", sandbox["id"], "file", "/home/a/b/c.bin", data
        )
        assert written.status_code == 200
        assert written.json()["size"] == len(data)
        read = await fs(client, "GET", sandbox["id"], "file", "/home/a/b/c.bin")
        assert read.status_code == 200
        assert read.content == data
        assert (home(sandbox) / "a/b/c.bin").read_bytes() == data

    async def test_overwrite_replaces_and_keeps_mode(
        self, client: httpx.AsyncClient, sandbox: dict
    ):
        script = home(sandbox) / "run.sh"
        script.write_text("old")
        script.chmod(0o755)
        await fs(client, "PUT", sandbox["id"], "file", "/home/run.sh", b"new")
        assert script.read_text() == "new"
        assert script.stat().st_mode & 0o777 == 0o755
        assert [entry.name for entry in home(sandbox).iterdir()] == ["run.sh"]

    async def test_no_overwrite_refuses_an_existing_file(
        self, client: httpx.AsyncClient, sandbox: dict
    ):
        await fs(client, "PUT", sandbox["id"], "file", "/home/x", b"first")
        second = await fs(
            client, "PUT", sandbox["id"], "file", "/home/x", b"second", overwrite=False
        )
        assert (second.status_code, code(second)) == (409, "exists")
        assert (home(sandbox) / "x").read_text() == "first"

    async def test_missing_parent_without_parents(
        self, client: httpx.AsyncClient, sandbox: dict
    ):
        resp = await fs(
            client, "PUT", sandbox["id"], "file", "/home/no/x", b"x", parents=False
        )
        assert (resp.status_code, code(resp)) == (404, "not_found")

    async def test_read_errors(self, client: httpx.AsyncClient, sandbox: dict):
        (home(sandbox) / "dir").mkdir()
        missing = await fs(client, "GET", sandbox["id"], "file", "/home/missing")
        assert (missing.status_code, code(missing)) == (404, "not_found")
        directory = await fs(client, "GET", sandbox["id"], "file", "/home/dir")
        assert (directory.status_code, code(directory)) == (409, "is_directory")
        through_file = await fs(client, "GET", sandbox["id"], "file", "/home/dir/../x")
        assert (through_file.status_code, code(through_file)) == (400, "invalid_path")

    async def test_part_of_a_file(self, client: httpx.AsyncClient, sandbox: dict):
        (home(sandbox) / "log").write_bytes(b"0123456789")
        head = await fs(client, "GET", sandbox["id"], "file", "/home/log", length=4)
        assert head.content == b"0123"
        middle = await fs(
            client, "GET", sandbox["id"], "file", "/home/log", offset=4, length=3
        )
        assert middle.content == b"456"
        tail = await fs(client, "GET", sandbox["id"], "file", "/home/log", offset=8)
        assert tail.content == b"89"
        past = await fs(client, "GET", sandbox["id"], "file", "/home/log", offset=99)
        assert (past.status_code, past.content) == (200, b"")

    async def test_size_limit(self, client: httpx.AsyncClient, sandbox: dict, manager):
        manager.settings.max_file_bytes = 8
        (home(sandbox) / "big").write_bytes(b"123456789")
        read = await fs(client, "GET", sandbox["id"], "file", "/home/big")
        assert (read.status_code, code(read)) == (413, "too_large")
        part = await fs(client, "GET", sandbox["id"], "file", "/home/big", length=8)
        assert part.content == b"12345678"
        write = await fs(
            client, "PUT", sandbox["id"], "file", "/home/new", b"123456789"
        )
        assert (write.status_code, code(write)) == (413, "too_large")
        assert not (home(sandbox) / "new").exists()


class TestStatListMkdirDelete:
    async def test_stat_and_list(self, client: httpx.AsyncClient, sandbox: dict):
        (home(sandbox) / "work").mkdir()
        (home(sandbox) / "work/b.txt").write_text("hello")
        (home(sandbox) / "work/a").mkdir()
        (home(sandbox) / "work/link").symlink_to("b.txt")
        stat = (
            await fs(client, "GET", sandbox["id"], "stat", "/home/work/b.txt")
        ).json()
        assert stat["name"] == "b.txt"
        assert (stat["type"], stat["size"], stat["is_symlink"]) == ("file", 5, False)
        assert (
            stat["modified_ms"]
            == (home(sandbox) / "work/b.txt").stat().st_mtime_ns // 10**6
        )
        root = (await fs(client, "GET", sandbox["id"], "stat", "/home")).json()
        assert (root["name"], root["type"]) == ("home", "directory")
        listing = (await fs(client, "GET", sandbox["id"], "list", "/home/work")).json()
        assert [
            (entry["name"], entry["type"], entry["is_symlink"])
            for entry in listing["entries"]
        ] == [
            ("a", "directory", False),
            ("b.txt", "file", False),
            ("link", "file", True),
        ]
        not_directory = await fs(
            client, "GET", sandbox["id"], "list", "/home/work/b.txt"
        )
        assert (not_directory.status_code, code(not_directory)) == (
            409,
            "not_directory",
        )

    async def test_mkdir(self, client: httpx.AsyncClient, sandbox: dict):
        made = await fs(client, "POST", sandbox["id"], "mkdir", "/home/a/b")
        assert made.status_code == 200
        assert (home(sandbox) / "a/b").is_dir()
        again = await fs(client, "POST", sandbox["id"], "mkdir", "/home/a/b")
        assert again.status_code == 200
        strict = await fs(
            client, "POST", sandbox["id"], "mkdir", "/home/a/b", parents=False
        )
        assert (strict.status_code, code(strict)) == (409, "exists")
        (home(sandbox) / "file").write_text("x")
        over_file = await fs(client, "POST", sandbox["id"], "mkdir", "/home/file")
        assert (over_file.status_code, code(over_file)) == (409, "exists")

    async def test_delete(self, client: httpx.AsyncClient, sandbox: dict):
        (home(sandbox) / "d/e").mkdir(parents=True)
        (home(sandbox) / "d/e/f").write_text("x")
        not_empty = await fs(client, "DELETE", sandbox["id"], "file", "/home/d")
        assert (not_empty.status_code, code(not_empty)) == (409, "not_empty")
        file = await fs(client, "DELETE", sandbox["id"], "file", "/home/d/e/f")
        assert file.status_code == 200
        tree = await fs(
            client, "DELETE", sandbox["id"], "file", "/home/d", recursive=True
        )
        assert tree.status_code == 200
        assert not (home(sandbox) / "d").exists()
        root = await fs(
            client, "DELETE", sandbox["id"], "file", "/home", recursive=True
        )
        assert (root.status_code, code(root)) == (400, "invalid_path")
        assert home(sandbox).is_dir()


class TestBoundaries:
    async def test_lease_is_required(self, client: httpx.AsyncClient, sandbox: dict):
        url = f"/sandbox/{sandbox['id']}/fs/file"
        missing = await client.get(url, params={"path": "/home/x"})
        assert missing.status_code == 422
        wrong = await client.put(
            url,
            params={"path": "/home/x"},
            content=b"x",
            headers={"X-Lease-Token": "not-the-lease"},
        )
        assert wrong.status_code == 409
        assert not (home(sandbox) / "x").exists()

    async def test_only_home_and_uploads(
        self, client: httpx.AsyncClient, sandbox: dict
    ):
        for path in ["/nsjail.log", "/hosted/x", "/", "/etc/passwd", "/home/../x"]:
            resp = await fs(client, "PUT", sandbox["id"], "file", path, b"x")
            assert (resp.status_code, code(resp)) == (400, "invalid_path"), path
        assert sorted(os.listdir(sandbox["root_dir"])) == ["home", "uploads"]

    async def test_symlinks_are_never_followed(
        self, client: httpx.AsyncClient, sandbox: dict, tmp_path: Path
    ):
        secret = tmp_path / "secret"
        secret.write_text("host")
        outside = tmp_path / "outside"
        outside.mkdir()
        (home(sandbox) / "file-link").symlink_to(secret)
        (home(sandbox) / "dir-link").symlink_to(outside)
        (home(sandbox) / "inside").write_text("inside")
        (home(sandbox) / "inside-link").symlink_to("inside")

        for path in ["/home/file-link", "/home/inside-link", "/home/dir-link/x"]:
            read = await fs(client, "GET", sandbox["id"], "file", path)
            assert (read.status_code, code(read)) == (400, "symlink"), path
        listed = await fs(client, "GET", sandbox["id"], "list", "/home/dir-link")
        assert (listed.status_code, code(listed)) == (400, "symlink")
        nested = await fs(
            client, "PUT", sandbox["id"], "file", "/home/dir-link/planted", b"x"
        )
        assert (nested.status_code, code(nested)) == (400, "symlink")
        assert list(outside.iterdir()) == []

        replaced = await fs(
            client, "PUT", sandbox["id"], "file", "/home/file-link", b"new"
        )
        assert replaced.status_code == 200
        assert secret.read_text() == "host"
        assert not (home(sandbox) / "file-link").is_symlink()

        (home(sandbox) / "tree").mkdir()
        (home(sandbox) / "tree/out").symlink_to(outside)
        (outside / "keep").write_text("keep")
        removed = await fs(
            client, "DELETE", sandbox["id"], "file", "/home/tree", recursive=True
        )
        assert removed.status_code == 200
        assert (outside / "keep").read_text() == "keep"

    async def test_existing_reads_refuse_symlinks(
        self, client: httpx.AsyncClient, sandbox: dict, tmp_path: Path
    ):
        secret = tmp_path / "secret.png"
        secret.write_bytes(b"host")
        (home(sandbox) / "photo.png").symlink_to(secret)
        params = {"path": "/home/photo.png"}
        download = await client.get(
            f"/sandbox/{sandbox['id']}/fs/download", params=params
        )
        assert (download.status_code, code(download)) == (400, "symlink")
        hosted = await client.post(f"/sandbox/{sandbox['id']}/host", params=params)
        assert (hosted.status_code, code(hosted)) == (400, "symlink")


def test_a_directory_replaced_by_a_link_is_not_followed(tmp_path: Path):
    root = tmp_path / "root"
    (root / "home/work").mkdir(parents=True)
    (root / "home/work/note").write_text("mine")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "note").write_text("theirs")

    with pytest.raises(SymlinkInPathError):
        (root / "home/work").rename(root / "home/real")
        (root / "home/work").symlink_to(outside)
        fs_read(root, "/home/work/note", 1024)
    with pytest.raises(SymlinkInPathError):
        fs_write_file(root, "/home/work/note", b"x", parents=True, overwrite=True)
    assert (outside / "note").read_text() == "theirs"
    with pytest.raises(PathTraversalError):
        fs_read(root, "/home/work/../../outside/note", 1024)
