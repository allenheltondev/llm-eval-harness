"""Pull a digest-pinned container image and unpack it as a root filesystem.

What runs is what the digest names: the manifest is checked against the pinned digest, and
the config and every layer against the digests the manifest gives. Runs as root (ownership
in the layers is kept), before any test code does.

A layer is untrusted: it may hold links that point out of the root filesystem. Each is
therefore unpacked by a child that has chrooted into it, where every path and link resolves
as it would in the container.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import platform
import re
import shutil
import tarfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

STORE = Path("/var/lib/nimbus-images")
MANIFESTS = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)
ARCHITECTURES = {"x86_64": "amd64", "aarch64": "arm64"}
#: Directories docker gives every container, and where the checkout is mounted.
MOUNT_POINTS = ("proc", "dev", "sys", "tmp", "run", "var/tmp", "etc", "work")


class ImageError(Exception):
    """The image cannot be had; the message is a name, never a fallback."""


def parse(image: str) -> tuple[str, str, str]:
    """``(registry, repository, digest)`` of ``name[:tag]@sha256:...``."""
    name, at, digest = image.partition("@")
    if not at or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ImageError("image_not_pinned")
    first, slash, rest = name.partition("/")
    if slash and ("." in first or ":" in first or first == "localhost"):
        registry, repository = first, rest
    else:
        registry, repository = "docker.io", name
    repository = re.sub(r":[^:/]+$", "", repository)
    if registry in ("docker.io", "index.docker.io"):
        registry = "registry-1.docker.io"
        repository = repository if "/" in repository else f"library/{repository}"
    return registry, repository, digest


class _NoAuthOnRedirect(urllib.request.HTTPRedirectHandler):
    """A blob is redirected to storage, which must not be sent the registry's token."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            new.remove_header("Authorization")
        return new


class Registry:
    def __init__(self, host: str, repository: str) -> None:
        self.base = f"https://{host}/v2/{repository}"
        self.repository = repository
        self.token: str | None = None
        self.opener = urllib.request.build_opener(_NoAuthOnRedirect)

    def get(self, path: str, accept: str = "*/*") -> Any:
        for attempt in (1, 2):
            request = urllib.request.Request(f"{self.base}/{path}", headers={"Accept": accept})
            if self.token:
                request.add_header("Authorization", f"Bearer {self.token}")
            try:
                return self.opener.open(request, timeout=60)
            except urllib.error.HTTPError as exc:
                if exc.code == 401 and attempt == 1:
                    self._authenticate(exc.headers.get("WWW-Authenticate") or "")
                    continue
                if exc.code == 429:
                    raise ImageError("image_rate_limited") from None
                raise ImageError(f"image_http_{exc.code}") from None
            except (urllib.error.URLError, TimeoutError) as exc:
                raise ImageError(f"image_unreachable:{type(exc).__name__}") from None
        raise ImageError("image_unauthorized")

    def _authenticate(self, challenge: str) -> None:
        fields = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
        realm = fields.get("realm", "")
        if not realm.startswith("https://"):
            raise ImageError("image_unauthorized")
        query = {"scope": f"repository:{self.repository}:pull"}
        if fields.get("service"):
            query["service"] = fields["service"]
        try:
            with self.opener.open(f"{realm}?{urllib.parse.urlencode(query)}", timeout=60) as answer:
                found = json.load(answer)
        except (urllib.error.URLError, ValueError):
            raise ImageError("image_unauthorized") from None
        self.token = found.get("token") or found.get("access_token")


def _verified(data: bytes, digest: str) -> bytes:
    if "sha256:" + hashlib.sha256(data).hexdigest() != digest:
        raise ImageError("image_digest_mismatch")
    return data


def _manifest(registry: Registry, digest: str) -> dict[str, Any]:
    with registry.get(f"manifests/{digest}", ", ".join(MANIFESTS)) as answer:
        found = json.loads(_verified(answer.read(), digest))
    if "manifests" not in found:
        return found
    wanted = ARCHITECTURES.get(platform.machine())
    for entry in found["manifests"]:
        on = entry.get("platform") or {}
        if on.get("os") == "linux" and on.get("architecture") == wanted:
            return _manifest(registry, entry["digest"])
    raise ImageError("image_wrong_architecture")


def _download(registry: Registry, digest: str, to: Path) -> None:
    seen = hashlib.sha256()
    with registry.get(f"blobs/{digest}") as answer, to.open("wb") as out:
        while chunk := answer.read(1 << 20):
            seen.update(chunk)
            out.write(chunk)
    if "sha256:" + seen.hexdigest() != digest:
        raise ImageError("image_digest_mismatch")


# Coverage cannot follow the forked child these run in.
def _remove(path: str) -> None:  # pragma: no cover
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    elif os.path.lexists(path):
        os.unlink(path)


def _whiteouts(layer: tarfile.TarFile) -> None:  # pragma: no cover
    """Remove what a layer hides of the ones below it. A pass of its own, before any entry of
    the layer is there: a whiteout never hides those, wherever in the tar it comes."""
    for member in layer:
        parent, name = os.path.split(os.path.normpath("/" + member.name))
        if name == ".wh..wh..opq":
            for entry in os.listdir(parent) if os.path.isdir(parent) else ():
                _remove(os.path.join(parent, entry))
        elif name.startswith(".wh.") and name[4:] not in ("", ".", ".."):
            _remove(os.path.join(parent, name[4:]))


def _apply(layer: tarfile.TarFile) -> None:  # pragma: no cover
    """A layer's own entries, over the current root ("/", after the chroot)."""
    directories: list[tuple[str, tarfile.TarInfo]] = []
    for member in layer:
        path = os.path.normpath("/" + member.name)
        parent, name = os.path.split(path)
        if name.startswith(".wh."):
            continue  # _whiteouts
        if not (member.isreg() or member.isdir() or member.issym() or member.islnk()):
            continue  # devices and pipes: the sandbox brings its own /dev
        if path == "/":
            continue
        os.makedirs(parent, exist_ok=True)
        if not (member.isdir() and os.path.isdir(path) and not os.path.islink(path)):
            _remove(path)
        if member.isdir():
            os.makedirs(path, exist_ok=True)
            directories.append((path, member))
            continue
        if member.issym():
            os.symlink(member.linkname, path)
            os.lchown(path, member.uid, member.gid)
            continue
        if member.islnk():
            os.link(os.path.normpath("/" + member.linkname), path, follow_symlinks=False)
            continue
        source = layer.extractfile(member)
        assert source is not None
        with open(path, "xb") as out:
            shutil.copyfileobj(source, out, 1 << 20)
        os.chown(path, member.uid, member.gid)
        os.chmod(path, member.mode)
        os.utime(path, (member.mtime, member.mtime))
    for path, member in directories:
        if os.path.isdir(path):
            os.chown(path, member.uid, member.gid)
            os.chmod(path, member.mode)


def _unpack(blob: Path, media_type: str, root: Path) -> None:
    if "zstd" in media_type:
        raise ImageError("image_layer_zstd")
    # Opened here, read in the child: the file is outside the root it is unpacked into.
    with blob.open("rb") as raw:
        pid = os.fork()
        if pid == 0:  # pragma: no cover
            code = 1
            try:
                os.chroot(root)
                os.chdir("/")
                os.umask(0)
                for step in (_whiteouts, _apply):
                    raw.seek(0)
                    stream = gzip.GzipFile(fileobj=raw) if _is_gzip(raw) else raw
                    with tarfile.open(fileobj=stream, mode="r|") as layer:
                        step(layer)
                code = 0
            except BaseException as exc:  # noqa: BLE001 - the child must not return
                os.write(2, f"layer: {type(exc).__name__}: {exc}\n".encode())
            finally:
                os._exit(code)
        _, status = os.waitpid(pid, 0)
    if status != 0:
        raise ImageError("image_layer_unreadable")


def _is_gzip(raw: Any) -> bool:
    magic = raw.read(2)
    raw.seek(0)
    return magic == b"\x1f\x8b"


def _finish(root: Path) -> None:
    """What docker adds to a container's root: mount points and the files it generates."""
    pid = os.fork()
    if pid == 0:  # pragma: no cover
        code = 1
        try:
            os.chroot(root)
            os.chdir("/")
            for name in MOUNT_POINTS:
                os.makedirs("/" + name, exist_ok=True)
            for name, text in (
                ("hosts", "127.0.0.1\tlocalhost\n::1\tlocalhost\n"),
                ("hostname", "sandbox\n"),
                ("resolv.conf", ""),
            ):
                _remove(f"/etc/{name}")
                with open(f"/etc/{name}", "w") as out:
                    out.write(text)
                os.chmod(f"/etc/{name}", 0o644)
            code = 0
        finally:
            os._exit(code)
    _, status = os.waitpid(pid, 0)
    if status != 0:
        raise ImageError("image_layer_unreadable")


def location(image: str) -> Path:
    return STORE / parse(image)[2].removeprefix("sha256:")


def pull(image: str) -> None:
    """Have ``image`` unpacked in the store."""
    host, repository, digest = parse(image)
    final = location(image)
    if (final / "config.json").is_file():
        return
    registry = Registry(host, repository)
    manifest = _manifest(registry, digest)
    with registry.get(f"blobs/{manifest['config']['digest']}") as answer:
        config = json.loads(_verified(answer.read(), manifest["config"]["digest"]))
    if config.get("architecture") != ARCHITECTURES.get(platform.machine()):
        raise ImageError("image_wrong_architecture")
    partial = final.with_suffix(".partial")
    shutil.rmtree(partial, ignore_errors=True)
    root = partial / "root"
    root.mkdir(parents=True, mode=0o755)
    for layer in manifest["layers"]:
        blob = partial / "layer"
        _download(registry, layer["digest"], blob)
        _unpack(blob, layer.get("mediaType", ""), root)
        blob.unlink()
    _finish(root)
    (partial / "config.json").write_text(json.dumps(config.get("config") or {}))
    shutil.rmtree(final, ignore_errors=True)
    partial.rename(final)
