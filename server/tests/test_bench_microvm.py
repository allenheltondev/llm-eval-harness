"""The bench validator's MicroVM (nimbus.worker.microvm): what must fail closed.

Unpacking a layer needs root, for its chroot and its owners, so those tests are skipped
where the suite has none.
"""

from __future__ import annotations

import contextlib
import gzip
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from nimbus.worker.microvm import hooks, images, sandbox, validator

IMAGE = "registry.example/name@sha256:" + "a" * 64


def layer(directory: Path, *entries: tuple[str, str, str]) -> Path:
    """A layer of ``(kind, name, content or link target)``."""
    path = Path(tempfile.mkstemp(dir=directory)[1])
    with tarfile.open(path, "w:gz") as tar:
        for kind, name, value in entries:
            info = tarfile.TarInfo(name)
            info.uid = info.gid = 7
            info.mode = 0o755 if kind == "dir" else 0o4750
            info.type = {
                "file": tarfile.REGTYPE,
                "dir": tarfile.DIRTYPE,
                "sym": tarfile.SYMTYPE,
                "hard": tarfile.LNKTYPE,
                "dev": tarfile.CHRTYPE,
            }[kind]
            if kind == "file":
                info.size = len(value)
                tar.addfile(info, io.BytesIO(value.encode()))
            else:
                info.linkname = value
                tar.addfile(info)
    return path


@pytest.mark.skipif(os.getuid() != 0, reason="needs root")
class Layers(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = Path(tempfile.mkdtemp())
        self.root = self.directory / "root"
        self.root.mkdir()
        self.outside = self.directory / "outside"
        self.outside.mkdir()

    def unpack(self, *entries: tuple[str, str, str]) -> None:
        images._unpack(layer(self.directory, *entries), "", self.root)

    def test_owner_mode_and_links_are_kept(self) -> None:
        self.unpack(("file", "a/b", "text"), ("hard", "a/c", "a/b"), ("sym", "d", "/a"))
        found = (self.root / "a/b").stat()
        self.assertEqual((found.st_uid, found.st_mode & 0o7777), (7, 0o4750))
        self.assertEqual((self.root / "a/c").stat().st_ino, found.st_ino)
        self.assertEqual(os.readlink(self.root / "d"), "/a")

    def test_whiteouts_remove_what_earlier_layers_put_there(self) -> None:
        self.unpack(("file", "a/old", ""), ("file", "b/old", ""), ("file", "b/kept", ""))
        self.unpack(
            ("file", "a/new", ""), ("file", "a/.wh..wh..opq", ""), ("file", "b/.wh.old", "")
        )
        self.assertEqual(os.listdir(self.root / "a"), ["new"])
        self.assertEqual(os.listdir(self.root / "b"), ["kept"])

    def test_a_whiteout_hides_the_layers_below_wherever_it_comes(self) -> None:
        self.unpack(("file", "a/b/old", ""), ("file", "c/name", "old"), ("file", "c/d/old", ""))
        self.unpack(
            *(("file", "a/b/new", ""), ("file", "a/.wh..wh..opq", "")),
            *(("file", "c/name", "new"), ("file", "c/.wh.name", "")),
            *(("file", "c/d/new", ""), ("file", "c/.wh.d", "")),
        )
        self.assertEqual(os.listdir(self.root / "a/b"), ["new"])
        self.assertEqual((self.root / "c/name").read_text(), "new")
        self.assertEqual(os.listdir(self.root / "c/d"), ["new"])

    def test_a_directory_replaces_a_link_to_one(self) -> None:
        self.unpack(("file", "real/kept", ""), ("sym", "way", "real"))
        self.unpack(("dir", "way", ""), ("file", "way/new", ""))
        self.assertFalse((self.root / "way").is_symlink())
        self.assertEqual(os.listdir(self.root / "real"), ["kept"])

    def test_no_link_leads_out_of_the_root(self) -> None:
        for target in (str(self.outside), "../outside", "../../../../../../" + str(self.outside)):
            self.unpack(("sym", "way", target))
            self.unpack(("dir", "way/", ""), ("file", "way/planted", "x"))
            self.unpack(("sym", "way", target))
            with contextlib.suppress(images.ImageError):
                self.unpack(("file", "way/planted", "x"))
        self.unpack(("file", "../../outside/planted", "x"))
        (self.outside / "victim").write_text("mine")
        with self.assertRaises(images.ImageError):
            self.unpack(("hard", "stolen", f"../../{self.outside}/victim"))
        self.assertEqual(os.listdir(self.outside), ["victim"])

    def test_no_device_is_made(self) -> None:
        self.unpack(("dev", "dev/mem", ""))
        self.assertFalse((self.root / "dev/mem").exists())


class Digests(unittest.TestCase):
    def test_only_a_pinned_name_is_an_image(self) -> None:
        for name in ("python", "python:3.12", "python@sha256:abc", "python@md5:" + "a" * 32):
            with self.assertRaisesRegex(images.ImageError, "image_not_pinned"):
                images.parse(name)
        digest = "sha256:" + "a" * 64
        self.assertEqual(
            images.parse(f"node:22@{digest}"), ("registry-1.docker.io", "library/node", digest)
        )
        self.assertEqual(
            images.parse(f"localhost:5000/a/b:1@{digest}"), ("localhost:5000", "a/b", digest)
        )

    def test_other_content_than_the_digest_names_is_refused(self) -> None:
        registry = mock.Mock()
        registry.get.side_effect = lambda *_: io.BytesIO(b"{}")
        with self.assertRaisesRegex(images.ImageError, "image_digest_mismatch"):
            images._manifest(registry, "sha256:" + "a" * 64)
        with self.assertRaisesRegex(images.ImageError, "image_digest_mismatch"):
            images._download(registry, "sha256:" + "a" * 64, Path(tempfile.mkstemp()[1]))


class Sandbox(unittest.TestCase):
    def refused(self, *args: str) -> None:
        with self.assertRaises(sandbox.RefusedError), mock.patch.object(os, "getuid", lambda: 1000):
            sandbox.bwrap(list(args), 3)

    def test_what_it_does_not_know_is_refused(self) -> None:
        user = ("--user", f"1000:{os.getgid()}")
        ok = ("--name", "n", *user)
        self.refused(*ok, IMAGE, "true")  # no --network
        self.refused(*ok, "--network", "bridge", IMAGE, "true")
        self.refused(*ok, "--network", "none", "--privileged", IMAGE, "true")
        self.refused(*ok, "--network", "none", "--volume", "/:/host", IMAGE, "true")
        self.refused("--name", "n", "--user", "0:0", "--network", "none", IMAGE, "true")
        self.refused(*ok, "--network", "none", IMAGE, "true")  # not unpacked

    def test_a_refusal_is_dockers_never_ran(self) -> None:
        with mock.patch.object(sandbox.subprocess, "Popen", side_effect=AssertionError("ran")):
            for args in (["run", "--network", "host", IMAGE, "true"], ["build", "."], []):
                self.assertEqual(sandbox.main(args), sandbox.NOT_RUN)

    def test_info_fails_unless_the_sandbox_has_only_its_loopback(self) -> None:
        head = "Inter-|   Receive\n face |bytes\n"
        for code, out, expected in ((0, "lo: 0\n", 0), (0, "lo: 0\neth0: 1\n", 1), (1, "", 1)):
            done = mock.Mock(returncode=code, stdout=head + out, stderr="")
            with mock.patch.object(sandbox.subprocess, "run", return_value=done):
                self.assertEqual(sandbox.main(["info"]), expected)


class Hooks(unittest.TestCase):
    def test_only_a_run_request_names_a_run(self) -> None:
        def body(payload: object) -> bytes:
            return json.dumps({"microvmId": "m", "runHookPayload": json.dumps(payload)}).encode()

        ref = {"tenant": "t", "key": "k", "run_id": "r", "token": "s"}
        self.assertEqual(hooks.asked(body({**ref, "more": 1})), ref)
        for bad in (
            b"",
            b"{}",
            body({}),
            body([]),
            body({**ref, "run_id": 1}),
            body({**ref, "token": ""}),
        ):
            self.assertIsNone(hooks.asked(bad))


# --------------------------------------------------------------------------- #
# Pulling, against a registry that is all here
# --------------------------------------------------------------------------- #


def digest_of(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


class FakeRegistry:
    """What the opener answers: a token endpoint, manifests and blobs by digest."""

    def __init__(self, architecture: str = "amd64", media_type: str = "tar+gzip") -> None:
        tarred = io.BytesIO()
        with tarfile.open(fileobj=tarred, mode="w") as tar:
            info = tarfile.TarInfo("etc/motd")
            info.size = 2
            tar.addfile(info, io.BytesIO(b"hi"))
        self.content: dict[str, bytes] = {}
        layer = self.add(gzip.compress(tarred.getvalue()))
        config = {"architecture": architecture, "config": {"Env": ["A=1"]}}
        manifest = {
            "config": {"digest": self.add(json.dumps(config).encode())},
            "layers": [{"digest": layer, "mediaType": media_type, "size": 1}],
        }
        entry = {"digest": self.add(json.dumps(manifest).encode())}
        entry["platform"] = {"os": "linux", "architecture": architecture}
        self.index = self.add(json.dumps({"manifests": [entry]}).encode())
        self.image = f"registry.example/team/name:1@{self.index}"
        self.status: int | None = None
        self.challenge = 'Bearer realm="https://auth.example/token",service="registry"'
        self.asked: list[str] = []

    def add(self, data: bytes) -> str:
        self.content[digest_of(data)] = data
        return digest_of(data)

    def open(self, request: Any, timeout: float) -> io.BytesIO:
        url = request if isinstance(request, str) else request.full_url
        self.asked.append(url)
        if url.startswith("https://auth.example/"):
            return io.BytesIO(b'{"token": "t"}')
        code = self.status
        if code is None and request.get_header("Authorization") != "Bearer t":
            code = 401
        if code is not None:
            raise urllib.error.HTTPError(url, code, "", {"WWW-Authenticate": self.challenge}, None)
        return io.BytesIO(self.content[url.rsplit("/", 1)[1]])


@pytest.fixture
def registry(tmp_path, monkeypatch):
    def given(**how: Any) -> FakeRegistry:
        found = FakeRegistry(**how)
        monkeypatch.setattr(images.urllib.request, "build_opener", lambda *_: found)
        return found

    monkeypatch.setattr(images, "STORE", tmp_path / "store")
    monkeypatch.setattr(images.platform, "machine", lambda: "x86_64")
    return given


@pytest.fixture
def unpacked(monkeypatch) -> list[bytes]:
    """The layers handed to be unpacked, instead of root's unpacking."""
    found: list[bytes] = []
    monkeypatch.setattr(images, "_unpack", lambda blob, *_: found.append(blob.read_bytes()))
    monkeypatch.setattr(images, "_finish", lambda root: None)
    return found


def test_a_pull_authenticates_checks_and_keeps_the_images_config(registry, unpacked):
    remote = registry()
    images.pull(remote.image)
    assert unpacked == [remote.content[digest_of(unpacked[0])]]
    found = images.location(remote.image)
    assert json.loads((found / "config.json").read_text()) == {"Env": ["A=1"]}
    assert (found / "root").is_dir() and not list(found.parent.glob("*.partial"))
    (token,) = [url for url in remote.asked if "auth.example" in url]
    assert "scope=repository%3Ateam%2Fname%3Apull" in token and "service=registry" in token
    # What is there is not fetched again.
    remote.asked.clear()
    images.pull(remote.image)
    assert remote.asked == []


@pytest.mark.parametrize(
    ("status", "error"),
    [(429, "image_rate_limited"), (404, "image_http_404"), (401, "image_http_401")],
)
def test_a_registry_that_refuses_is_named(registry, unpacked, status, error):
    remote = registry()
    remote.status = status
    with pytest.raises(images.ImageError, match=error):
        images.pull(remote.image)
    assert unpacked == [] and not images.location(remote.image).exists()


def test_an_image_that_cannot_run_here_is_not_unpacked(registry, unpacked):
    with pytest.raises(images.ImageError, match="image_wrong_architecture"):
        images.pull(registry(architecture="arm64").image)
    # Nor one pinned to its platform's own manifest, which has no index to say so.
    remote = registry(architecture="arm64")
    (entry,) = json.loads(remote.content[remote.index])["manifests"]
    with pytest.raises(images.ImageError, match="image_wrong_architecture"):
        images.pull(f"registry.example/team/name@{entry['digest']}")
    assert unpacked == []


def test_a_challenge_without_https_is_not_answered(registry, unpacked):
    remote = registry()
    remote.challenge = 'Bearer realm="http://auth.example/token"'
    with pytest.raises(images.ImageError, match="image_unauthorized"):
        images.pull(remote.image)
    assert not [url for url in remote.asked if "auth.example" in url]


def test_a_registry_or_its_token_service_that_is_down_is_named(registry, monkeypatch):
    remote = registry()
    answer = remote.open

    def down(at: str) -> Any:
        def open_(request: Any, timeout: float) -> Any:
            url = request if isinstance(request, str) else request.full_url
            if at in url:
                raise urllib.error.URLError("down")
            return answer(request, timeout)

        return open_

    monkeypatch.setattr(remote, "open", down("auth.example"))
    with pytest.raises(images.ImageError, match="image_unauthorized"):
        images.pull(remote.image)
    monkeypatch.setattr(remote, "open", down("registry.example"))
    with pytest.raises(images.ImageError, match="image_unreachable:URLError"):
        images.pull(remote.image)


def test_a_zstd_layer_is_refused_by_name(registry):
    with pytest.raises(images.ImageError, match="image_layer_zstd"):
        images.pull(registry(media_type="tar+zstd").image)


@pytest.mark.parametrize("step", ["_unpack", "_finish"])
def test_a_child_that_fails_fails_the_pull(tmp_path, monkeypatch, step):
    monkeypatch.setattr(images.os, "fork", lambda: 1)
    monkeypatch.setattr(images.os, "waitpid", lambda pid, _: (pid, 256))
    blob = tmp_path / "blob"
    blob.write_bytes(b"")
    given = (blob, "", tmp_path) if step == "_unpack" else (tmp_path,)
    with pytest.raises(images.ImageError, match="image_layer_unreadable"):
        getattr(images, step)(*given)


def test_storage_is_not_sent_the_registrys_token():
    request = urllib.request.Request("https://r.example/b", headers={"Authorization": "Bearer t"})
    handler = images._NoAuthOnRedirect()
    new = handler.redirect_request(request, None, 307, "", {}, "https://storage.example/b")
    assert new.full_url == "https://storage.example/b" and not new.has_header("Authorization")


@pytest.mark.skipif(os.getuid() != 0, reason="needs root")
def test_a_pulled_image_is_a_root_filesystem(registry):
    remote = registry()
    images.pull(remote.image)
    root = images.location(remote.image) / "root"
    assert (root / "etc/motd").read_text() == "hi"
    assert "localhost" in (root / "etc/hosts").read_text()
    assert (root / "work").is_dir() and (root / "proc").is_dir()


# --------------------------------------------------------------------------- #
# Running, with a bubblewrap that only runs the command
# --------------------------------------------------------------------------- #

BWRAP = f"""#!{sys.executable}
import json, os, subprocess, sys
args = sys.argv[1:]
beside = os.path.dirname(os.path.dirname(os.path.abspath(sys.argv[0])))
with open(os.path.join(beside, "log"), "w") as log:
    json.dump(args, log)
with open(os.path.join(beside, "env"), "w") as log:
    json.dump(dict(os.environ), log)
if os.path.exists(os.path.join(beside, "refuses")):
    sys.exit(1)
status = int(args[args.index("--json-status-fd") + 1])
code = subprocess.run(args[args.index("--") + 1 :]).returncode
os.write(status, json.dumps({{"child-pid": 1}}).encode() + b"\\n")
os.write(status, json.dumps({{"exit-code": code}}).encode() + b"\\n")
sys.exit(code)
"""


@pytest.fixture
def bwrap(tmp_path, monkeypatch) -> Path:
    """An unpacked image, a caller that is not root, and the log of the fake's arguments."""
    binary = tmp_path / "bin" / "bwrap"
    binary.parent.mkdir()
    binary.write_text(BWRAP)
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", str(binary.parent), prepend=":")
    monkeypatch.setenv("CALLERS", "own")
    monkeypatch.setattr(images, "STORE", tmp_path / "store")
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr(sandbox, "_state", lambda: state)
    monkeypatch.setattr(sandbox.os, "getuid", lambda: 1000)
    image = images.location(IMAGE)
    image.mkdir(parents=True)
    config = {"Env": ["A=image", "B=image"], "Entrypoint": ["/usr/bin/env"], "WorkingDir": "/src"}
    (image / "config.json").write_text(json.dumps(config))
    return tmp_path / "log"


def docker_run(*command: str, volume: str = "/tmp/checkout:/work") -> list[str]:
    options = ["--rm", "--name", "nimbus-1", "--network", "none"]
    options += ["--user", f"1000:{os.getgid()}", "--env", "A=given"]
    return ["run", *options, "--volume", volume, "--workdir", "/work", IMAGE, *command]


def test_a_run_is_isolated_and_answers_the_commands_own_exit(bwrap):
    assert sandbox.main(docker_run("sh", "-c", "exit 7")) == 7
    args = json.loads(bwrap.read_text())
    assert args[: len(sandbox.ISOLATION)] == sandbox.ISOLATION and "--unshare-net" in args
    root = str(images.location(IMAGE) / "root")
    assert args[args.index("--ro-bind") + 1 :][:2] == [root, "/"]
    assert args[args.index("--bind") + 1 :][:2] == ["/tmp/checkout", "/work"]
    assert args[args.index("--chdir") + 1] == "/work"
    # The caller's environment stays out; the image's is overridden by what was given.
    # Nor does bwrap hold it: it is the sandbox's first process, and /proc shows its own.
    assert "CALLERS" not in json.loads((bwrap.parent / "env").read_text())
    given = args[args.index("--clearenv") :]
    pairs = {given[i + 1]: given[i + 2] for i, a in enumerate(given) if a == "--setenv"}
    assert (pairs["A"], pairs["B"]) == ("given", "image") and "CALLERS" not in pairs
    assert args[args.index("--") + 1 :] == ["/usr/bin/env", "sh", "-c", "exit 7"]


def test_a_sandbox_that_was_never_made_is_not_a_test_that_failed(bwrap, monkeypatch):
    (bwrap.parent / "refuses").touch()
    assert sandbox.main(docker_run("true")) == sandbox.NOT_RUN


def test_only_the_checkout_is_mounted(bwrap):
    for volume in ("/etc:/etc", "relative:/work"):
        assert sandbox.main(docker_run("true", volume=volume)) == sandbox.NOT_RUN
    assert not bwrap.exists()


def test_a_kill_ends_the_named_run_alone(bwrap):
    codes: list[int] = []
    run = threading.Thread(target=lambda: codes.append(sandbox.main(docker_run("sleep", "30"))))
    run.start()
    assert sandbox.main(["kill", "nimbus-2"]) == 1
    while not bwrap.exists():
        run.join(0.05)
    while sandbox.main(["kill", "nimbus-1"]) != 0:
        run.join(0.05)
    run.join(35)
    assert codes == [128 + 9]


def test_the_state_directory_must_be_the_callers_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "Path", lambda _: tmp_path / "state")
    assert sandbox._state().stat().st_mode & 0o777 == 0o700
    (tmp_path / "state").chmod(0o755)
    with pytest.raises(sandbox.RefusedError):
        sandbox._state()


def test_a_pull_is_done_by_root_and_its_answer_is_dockers(tmp_path, monkeypatch, bwrap, capsys):
    # Short: a socket's path has a limit.
    path = Path(tempfile.mkdtemp()) / "nimbus" / "pull.sock"
    monkeypatch.setattr(sandbox, "PULLS", str(path))
    monkeypatch.setattr(hooks.os, "chown", lambda *_: None)
    asked: list[str] = []

    def pull(image: str) -> None:
        asked.append(image)
        if image == "limited":
            raise images.ImageError("image_rate_limited")
        if image == "broken":
            raise RuntimeError("detail")

    monkeypatch.setattr(hooks.images, "pull", pull)
    hooks.serve_pulls(path)
    assert path.stat().st_mode & 0o777 == 0o660
    assert sandbox.main(["pull", "--quiet", IMAGE]) == 0
    assert sandbox.main(["pull", "--quiet", "limited"]) == 1
    assert "image_rate_limited" in capsys.readouterr().err
    assert sandbox.main(["pull", "--quiet", "broken"]) == 1
    assert "image_pull_failed" in capsys.readouterr().err
    assert asked == [IMAGE, "limited", "broken"]
    assert sandbox.main(["image", "inspect", IMAGE]) == 0
    assert sandbox.main(["image", "inspect", IMAGE.replace("a" * 64, "b" * 64)]) == 1


# --------------------------------------------------------------------------- #
# The hooks
# --------------------------------------------------------------------------- #


def test_the_hooks_start_one_run_and_no_more(monkeypatch):
    runs: list[tuple[str, ...]] = []
    monkeypatch.setattr(hooks, "run", lambda *given: runs.append(given))
    monkeypatch.setattr(hooks, "_started", False)
    server = ThreadingHTTPServer(("127.0.0.1", 0), hooks.Hooks)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def post(path: str, body: bytes = b"") -> int:
        url = f"http://127.0.0.1:{server.server_port}{path}"
        try:
            return opener.open(urllib.request.Request(url, data=body, method="POST")).status
        except urllib.error.HTTPError as exc:
            return exc.code

    ref = {"tenant": "t", "key": "k", "run_id": "r", "token": "s"}
    payload = json.dumps(ref)
    body = json.dumps({"microvmId": "m", "runHookPayload": payload}).encode()
    try:
        assert post(hooks.PREFIX + "ready") == 200
        assert post("/elsewhere") == 404
        assert post(hooks.PREFIX + "run", b"{}") == 400 and runs == []
        assert post(hooks.PREFIX + "run", body) == 200
        assert post(hooks.PREFIX + "run", body) == 200
    finally:
        server.shutdown()
        server.server_close()
    assert runs == [(ref,)]


REF = {"tenant": "t", "key": "k", "run_id": "r", "token": "one-time"}


class Lambda:
    """The broker function, answering each action with what is left of its answers."""

    def __init__(self, **answers: list[object]) -> None:
        self.answers = answers
        self.asked: list[dict] = []

    def invoke(self, FunctionName: str, Payload: bytes) -> dict:  # noqa: N803
        assert FunctionName == "broker"
        request = json.loads(Payload)
        self.asked.append(request)
        answer = self.answers.get(request["action"], [{"ok": True}])
        given = answer.pop(0) if len(answer) > 1 else answer[0]
        if isinstance(given, Exception):
            raise given
        failed = {"FunctionError": "Unhandled"} if given == "failed" else {}
        return {"Payload": io.BytesIO(json.dumps(given).encode()), **failed}

    def said(self) -> list[tuple[str, object]]:
        return [(r["action"], r.get("report")) for r in self.asked]


@pytest.fixture
def root(monkeypatch):
    monkeypatch.setenv("NIMBUS_VALIDATION_BROKER", "broker")
    monkeypatch.setattr(hooks, "WAITS", (0.0, 0.0))
    monkeypatch.setattr(hooks, "serve_pulls", lambda: None)
    monkeypatch.setattr(hooks, "serve_credential", lambda token: None)


STARTED = {"ok": True, "run": {"key": "k"}, "credential": "github"}


def test_root_takes_the_run_reports_it_and_has_the_microvm_ended(root, monkeypatch):
    given: list[object] = []
    monkeypatch.setattr(hooks, "serve_credential", given.append)
    monkeypatch.setattr(hooks, "validate", lambda run: given.append(run) or {"result": 1})
    client = Lambda(start=[dict(STARTED)])
    hooks.run(REF, client)
    assert given == ["github", {"key": "k"}]
    assert client.said() == [("start", None), ("finish", {"result": 1}), ("terminate", None)]
    assert all({k: r[k] for k in REF} == REF for r in client.asked)


def test_a_run_that_is_refused_runs_nothing(root, monkeypatch):
    monkeypatch.setattr(hooks, "validate", lambda _: pytest.fail("ran"))
    client = Lambda(start=[{"ok": False, "error": "refused"}])
    hooks.run(REF, client)
    assert client.said() == [("start", None), ("terminate", None)]


@pytest.mark.parametrize("lost", [OSError("timed out"), "failed", None])
def test_a_start_whose_answer_was_lost_is_not_asked_for_again(root, monkeypatch, lost):
    monkeypatch.setattr(hooks, "validate", lambda _: pytest.fail("ran"))
    client = Lambda(start=[lost])
    hooks.run(REF, client)
    unreachable = {"error": "broker_unreachable"}
    assert client.said() == [("start", None), ("finish", unreachable), ("terminate", None)]


def test_a_validator_that_cannot_be_run_is_still_answered_for(root, monkeypatch):
    def broken(_: object) -> None:
        raise OSError("no such file")

    monkeypatch.setattr(hooks, "validate", broken)
    client = Lambda(start=[dict(STARTED)])
    hooks.run(REF, client)
    assert client.said()[1:] == [("finish", {"error": "runner_failed"}), ("terminate", None)]


def test_an_end_is_asked_for_until_it_is_had_or_refused(root, monkeypatch, capsys):
    monkeypatch.setattr(hooks, "validate", lambda _: {})
    early = {"ok": False, "error": "unavailable"}
    client = Lambda(start=[dict(STARTED)], terminate=[early, OSError("reset"), {"ok": True}])
    hooks.run(REF, client)
    assert [action for action, _ in client.said()].count("terminate") == 3
    assert "terminate" not in capsys.readouterr().out
    client = Lambda(start=[dict(STARTED)], terminate=[early])
    hooks.run(REF, client)
    assert [action for action, _ in client.said()].count("terminate") == 3
    said = capsys.readouterr().out
    assert "broker: terminate: BrokerError: unavailable" in said
    assert "one-time" not in said and "github" not in said


def test_the_brokers_client_never_repeats_a_request_by_itself(monkeypatch):
    monkeypatch.setenv("NIMBUS_AWS_REGION", "us-east-1")
    monkeypatch.setenv("NIMBUS_VALIDATION_BROKER", "broker")
    made: list[dict] = []
    monkeypatch.setattr("boto3.client", lambda name, **given: made.append(given) or Lambda())
    assert hooks.BrokerClient(REF).ask("finish", report={}) == {"ok": True}
    assert made[0]["config"].retries == {"total_max_attempts": 1}


@pytest.mark.parametrize(
    ("script", "report"),
    [
        ("import os,sys; os.write(int(sys.argv[1]), sys.stdin.buffer.read())", {"key": "k"}),
        ("raise SystemExit(3)", {"error": "runner_failed"}),
        ("import os,sys; os.write(int(sys.argv[1]), b'[1]')", {"error": "runner_failed"}),
        (
            "import os,sys\nwhile True: os.write(int(sys.argv[1]), b' ' * 60000)",
            {"error": "runner_failed"},
        ),
    ],
)
def test_the_validator_is_an_ordinary_user_with_no_token_and_no_aws(monkeypatch, script, report):
    seen: dict[str, object] = {}
    popen = subprocess.Popen

    def started(argv: list[str], **given: object) -> object:
        seen.update(given, argv=argv)
        for name in ("user", "group", "extra_groups"):
            given.pop(name)
        return popen([argv[0], "-c", script, argv[-1]], **given)

    monkeypatch.setattr(hooks.subprocess, "Popen", started)
    monkeypatch.setattr(hooks, "MAX_REPORT_BYTES", 200_000)
    monkeypatch.setenv("AWS_CONTAINER_CREDENTIALS_FULL_URI", "http://169.254.170.23/x")
    assert hooks.validate({"key": "k"}) == report
    assert (seen["user"], seen["group"], seen["extra_groups"]) == (1000, 1000, [])
    assert seen["argv"][3] == "nimbus.worker.microvm.validator"
    assert not [name for name in seen["env"] if name.startswith(("AWS", "NIMBUS"))]


def test_git_has_the_credential_until_the_first_test_and_never_again(tmp_path, monkeypatch, capsys):
    path = Path(tempfile.mkdtemp()) / "nimbus" / "credential.sock"
    monkeypatch.setattr(sandbox, "CREDENTIAL", str(path))
    monkeypatch.setattr(hooks.os, "chown", lambda *_: None)
    hooks.serve_credential("github", path)
    assert path.stat().st_mode & 0o777 == 0o660
    assert sandbox._ask(str(path), "other") == ""
    assert sandbox.main(["credential"]) == 0
    assert capsys.readouterr().out == "username=x-access-token\npassword=github\n"
    sandbox.close_credential()
    assert sandbox.main(["credential"]) == 1 and capsys.readouterr().out == ""
    monkeypatch.setattr(sandbox, "_ask", lambda *_: "")
    with pytest.raises(sandbox.RefusedError):
        sandbox.close_credential()


def test_the_validators_process_reports_on_its_descriptor_alone(monkeypatch):
    reader, writer = os.pipe()
    os.set_inheritable(writer, True)
    monkeypatch.setattr(validator.sys, "stdin", io.StringIO('{"key": "k"}'))
    inheritable: list[bool] = []

    def given(run: dict) -> dict:
        inheritable.append(os.get_inheritable(writer))
        return {"result": run}

    monkeypatch.setattr(validator.bench_validator, "given", given)
    assert validator.main(writer) == 0
    with os.fdopen(reader) as reports:
        assert json.load(reports) == {"result": {"key": "k"}}
    assert inheritable == [False]
