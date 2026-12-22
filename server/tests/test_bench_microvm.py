"""The bench validator's MicroVM (nimbus.worker.microvm): what must fail closed.

Unpacking a layer needs root, for its chroot and its owners, so those tests are skipped
where the suite has none.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pytest

from nimbus.worker.microvm import hooks, images, sandbox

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

        self.assertEqual(hooks.asked(body({"key": "k", "run_id": "r"})), ("k", "r", "m"))
        for bad in (b"", b"{}", body({}), body([]), body({"key": "k", "run_id": 1})):
            self.assertIsNone(hooks.asked(bad))

    def test_the_microvm_ends_whatever_becomes_of_the_validator(self) -> None:
        ended = mock.Mock()
        with (
            mock.patch.object(hooks, "serve_pulls", side_effect=OSError("no")),
            mock.patch.object(hooks, "terminate", ended),
        ):
            hooks.run("k", "r", "m")
        ended.assert_called_once_with("m")

    def test_the_validator_is_given_its_run_and_nothing_else_of_the_machine(self) -> None:
        given = {name: "x" for name in hooks.PASSED_ON} | {"AWS_SECRET_ACCESS_KEY": "s"}
        env = hooks.validator_env("k", "r", "m", given)
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", env)
        self.assertEqual(env["NIMBUS_VALIDATION_KEY"], "k")
        self.assertEqual(env["PATH"].split(":")[0], "/opt/nimbus/bin")
