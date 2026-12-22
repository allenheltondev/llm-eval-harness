"""Grading fixtures kept in Nimbus: the hidden tests, reference and faults of one task (#150).

A **stored fixture** is the files of one case, laid out as a freeze commit's case directory
is (:data:`nimbus.agentjobs.fixtures.HIDDEN_DIR`): ``hidden/`` (files at repository-relative
paths), ``reference.patch`` and ``faults/*.patch``. Its id is the SHA-256 of its manifest,
every file's path, content hash and executable bit, so it never changes: other files are
another fixture, which no task names yet and nothing has validated. A task names it as
``stored_fixture``.

The files are one object in the stack's fixture bucket, under their user's prefix::

    fixtures/{tenant}/{id}.json

and what may be said of them (counts, sizes, when and by whom) is an item on the table::

    pk  FIXTURE#{id}   sk  META      listed under GSI1PK FIXTURE, each scoped to the tenant

Content leaves by two ways only: to the user whose it is, signed in themselves
(``GET /fixtures/{id}/content``), and to the machine that validates a task of theirs, by the
broker (:mod:`.validation_broker`). No list, log line or MCP answer holds a file's content,
and only an upload's own answer or refusal names its files.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

from nimbus.agentjobs import fixtures
from nimbus.errors import BadRequestError, NotFoundError
from nimbus.store import ddb_items
from nimbus.store.ddb_items import GSI1_PK, GSI1_SK
from nimbus.tenants import DEFAULT_TENANT, listing, scoped, tenant_ok

PARTITION = "FIXTURE"
META_SK = "META"
#: The files' bytes in all. The broker answers with them, base64, in one 6 MB response.
MAX_BYTES = 3_500_000
MAX_PATH = 400
MAX_LISTED = 100

#: One file: ``{"content": base64, "executable": bool}``, by its path in the case.
Files = Mapping[str, Mapping[str, Any]]


def _path_ok(path: Any) -> bool:
    """A path git can hold and no checkout is escaped by. Any other character may stand: a
    framework's own files are named ``[id]`` or ``(group)``."""
    if not isinstance(path, str) or not path.isprintable() or "\\" in path:
        return False
    try:
        size = len(path.encode())
    except UnicodeEncodeError:
        return False
    parts = path.split("/")
    return size <= MAX_PATH and all(
        part not in ("", ".", "..") and part.lower().rstrip(". ") != ".git" for part in parts
    )


def content_of(file: Mapping[str, Any]) -> bytes:
    return base64.b64decode(file["content"], validate=True)


def checked_files(raw: Any) -> dict[str, dict[str, Any]]:
    """An upload's files, checked and normalized; refused saying what is wrong, naming no
    file's content."""
    if not isinstance(raw, Mapping) or not raw:
        raise BadRequestError("files must map each file's path in the case to its content")
    if len(raw) > fixtures.MAX_CASE_FILES:
        raise BadRequestError(f"A fixture holds at most {fixtures.MAX_CASE_FILES} files")
    found: dict[str, dict[str, Any]] = {}
    size = 0
    for path, file in raw.items():
        if not _path_ok(path) or not fixtures.case_file(path):
            raise BadRequestError(
                f"{str(path)[:100]!r} is not a fixture's file: expected {fixtures.HIDDEN_DIR}/**, "
                f"{fixtures.REFERENCE_PATCH} or {fixtures.FAULTS_DIR}/*.patch"
            )
        given = file if isinstance(file, Mapping) else {}
        executable = given.get("executable", False)
        if set(given) - {"content", "executable"} or not isinstance(executable, bool):
            raise BadRequestError(f"{path}: expected content (base64) and executable")
        try:
            content = content_of(given)
        except (KeyError, TypeError, ValueError, binascii.Error):
            raise BadRequestError(f"{path}: its content is not base64") from None
        size += len(content)
        if size > MAX_BYTES:
            raise BadRequestError(f"A fixture's files are at most {MAX_BYTES:,} bytes in all")
        found[path] = {
            "content": base64.b64encode(content).decode(),
            "executable": executable,
        }
    # git holds a file or a directory at one path, never both.
    for path in found:
        parts = path.split("/")
        if any("/".join(parts[:end]) in found for end in range(1, len(parts))):
            raise BadRequestError(f"{path}: another file is at the path of its directory")
    if not any(path.startswith(f"{fixtures.HIDDEN_DIR}/") for path in found):
        raise BadRequestError(f"A fixture needs the hidden tests, under {fixtures.HIDDEN_DIR}/")
    if fixtures.REFERENCE_PATCH not in found:
        raise BadRequestError(
            f"A fixture needs {fixtures.REFERENCE_PATCH}, the known-good solution as a patch "
            "of the task's base"
        )
    if len(fixtures.fault_files(found)) > fixtures.MAX_FAULTS:
        raise BadRequestError(f"A fixture holds at most {fixtures.MAX_FAULTS} fault patches")
    return found


def hashes(files: Files) -> dict[str, str]:
    """The SHA-256 of each file's content, by path: a validation identity's ``files``."""
    return {path: hashlib.sha256(content_of(file)).hexdigest() for path, file in files.items()}


def fixture_id(files: Files) -> str:
    """The digest of the manifest: what a task names."""
    manifest = {
        path: {"sha256": digest, "executable": bool(files[path]["executable"])}
        for path, digest in hashes(files).items()
    }
    return hashlib.sha256(
        json.dumps({"version": 1, "files": manifest}, sort_keys=True).encode()
    ).hexdigest()


class FixtureFiles:
    """One tenant's fixture files in the bucket. The broker has this and no table of them."""

    def __init__(
        self, bucket: str, region: str, *, tenant: str = DEFAULT_TENANT, client: Any | None = None
    ) -> None:
        self._bucket = bucket
        self._region = region
        self._client = client
        self.tenant = tenant_ok(tenant)

    @property
    def client(self) -> Any:
        if self._client is None:
            import boto3

            self._client = boto3.client("s3", region_name=self._region)
        return self._client

    def _key(self, found: str) -> str:
        if not fixtures.VALIDATION_KEY.fullmatch(found):
            raise NotFoundError("No fixture with that id")
        return f"fixtures/{self.tenant}/{found}.json"

    def read(self, found: str) -> dict[str, dict[str, Any]] | None:
        """The fixture's files; ``None`` when this tenant has none of that id."""
        try:
            answer = self.client.get_object(Bucket=self._bucket, Key=self._key(found))
        except ClientError as exc:
            # Without permission to list, a missing object is said to be forbidden.
            if exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "AccessDenied"):
                return None
            raise
        return json.loads(answer["Body"].read())["files"]

    def write(self, found: str, files: Files) -> None:
        self.client.put_object(
            Bucket=self._bucket,
            Key=self._key(found),
            Body=json.dumps({"files": files}, sort_keys=True).encode(),
            ContentType="application/json",
        )


class FixtureStore:
    """One tenant's stored fixtures."""

    def __init__(self, table: Any, files: FixtureFiles) -> None:
        self._table = table
        self._files = files
        self.tenant = files.tenant

    def _pk(self, found: str) -> str:
        return scoped(PARTITION, self.tenant, found)

    def get(self, found: str) -> dict[str, Any] | None:
        """What may be said of a fixture; ``None`` when this tenant has none of that id."""
        item = self._table.get_item(
            Key={"pk": self._pk(found), "sk": META_SK}, ConsistentRead=True
        ).get("Item")
        return ddb_items.parse_json(item.get("fixture"), default=None) if item else None

    def require(self, found: str) -> dict[str, Any]:
        fixture = self.get(found)
        if fixture is None:
            raise NotFoundError("No fixture with that id", detail={"fixture": found})
        return fixture

    def list(self) -> list[dict[str, Any]]:
        """The tenant's latest fixtures, newest first."""
        response = self._table.query(
            IndexName=ddb_items.GSI1_INDEX_NAME,
            KeyConditionExpression=Key(GSI1_PK).eq(listing(PARTITION, self.tenant)),
            ScanIndexForward=False,
            Limit=MAX_LISTED,
        )
        return [
            fixture
            for item in response.get("Items") or []
            if (fixture := ddb_items.parse_json(item.get("fixture"), default=None))
        ]

    def add(self, raw: Any, *, label: str | None, added_by: str) -> tuple[dict[str, Any], bool]:
        """Keep an upload. The fixture, and whether it is new: the same files are the same
        fixture, whoever's label came first."""
        files = checked_files(raw)
        found = fixture_id(files)
        existing = self.get(found)
        if existing is not None:
            return existing, False
        # The files first: an item is never of a fixture that is not there.
        self._files.write(found, files)
        fixture = {
            "id": found,
            "label": label,
            "hidden_files": sum(path.startswith(f"{fixtures.HIDDEN_DIR}/") for path in files),
            "faults": len(fixtures.fault_files(files)),
            "bytes": sum(len(content_of(file)) for file in files.values()),
            "added_at": datetime.now(UTC).isoformat(),
            "added_by": added_by,
        }
        try:
            self._table.put_item(
                Item={
                    "pk": self._pk(found),
                    "sk": META_SK,
                    GSI1_PK: listing(PARTITION, self.tenant),
                    GSI1_SK: fixture["added_at"],
                    "fixture": ddb_items.dump_json(fixture),
                },
                ConditionExpression=Attr("pk").not_exists(),
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            return self.require(found), False
        return fixture, True

    def content(self, found: str) -> dict[str, dict[str, Any]]:
        self.require(found)
        files = self._files.read(found)
        if files is None:
            raise NotFoundError("That fixture's files are gone", detail={"fixture": found})
        return files
