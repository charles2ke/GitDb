from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

import pytest
import responses

from gitdb import GitDb, ValidationError
from gitdb.client import SCAN_CHUNK
from gitdb.derived import (
    RangeLookup,
    apply_index,
    apply_manifest,
    build_index,
    empty_index,
    index_key,
    index_values,
    lookup_index,
    manifest_documents,
    manifest_ids,
)
from tests.conftest import (
    API,
    REPO,
    blob_url,
    contents_payload,
    contents_url,
    decode,
    register_commit_endpoints,
    register_documents,
    tree_url,
)

INDEX_PATH = "data/_index/users/email.json"
MANIFEST_PATH = "data/_manifest/users.json"


def indexed_db(**kwargs: Any) -> GitDb:
    return GitDb(REPO, token="t", indexes={"users": ["email"]}, **kwargs)


def blob_bodies() -> list[dict[str, Any]]:
    return [
        decode(json.loads(call.request.body)["content"])
        for call in responses.calls
        if call.request.url.endswith("/git/blobs") and call.request.method == "POST"
    ]


# ------------------------------------------------------------------ pure logic
def test_index_key_normalises_values() -> None:
    assert index_key("ada@example.com") == "ada@example.com"
    assert index_key(7) == "7"
    assert index_key(None) == "null"
    assert index_key(True) == "true"


def test_index_values_handles_lists_and_missing_fields() -> None:
    assert index_values({"tags": ["a", "b", "a"]}, "tags") == ["a", "b"]
    assert index_values({"email": "a@b.c"}, "email") == ["a@b.c"]
    assert index_values({}, "email") == []


def test_apply_index_adds_moves_and_deletes() -> None:
    index = apply_index(empty_index("users", "email"), "users", "email", {"ada": {"email": "a@x"}})
    assert lookup_index(index, "a@x") == ["ada"]

    index = apply_index(index, "users", "email", {"ada": {"email": "b@x"}})
    assert lookup_index(index, "a@x") == []
    assert lookup_index(index, "b@x") == ["ada"]

    index = apply_index(index, "users", "email", {"ada": None})
    assert lookup_index(index, "b@x") == []
    assert index["values"] == {}


def test_apply_index_removes_duplicate_stale_ids() -> None:
    index = {
        "_index": "email",
        "collection": "users",
        "values": {"a@x": ["ada", "ada", "bob"]},
        "ids": {"ada": ["a@x"], "bob": ["a@x"]},
    }

    index = apply_index(index, "users", "email", {"ada": {"email": "b@x"}})

    assert lookup_index(index, "a@x") == ["bob"]
    assert lookup_index(index, "b@x") == ["ada"]


def test_build_index_groups_documents_by_value() -> None:
    index = build_index(
        "users",
        "team",
        {"ada": {"team": "core"}, "bob": {"team": "core"}, "cy": {"team": "ops"}},
    )
    assert lookup_index(index, "core") == ["ada", "bob"]
    assert lookup_index(index, "ops") == ["cy"]


PEOPLE = {
    "ada": {"_id": "ada", "age": 36, "tags": ["math", "poetry"]},
    "bob": {"_id": "bob", "age": 25, "tags": ["ops"]},
    "cy": {"_id": "cy", "age": 25.0},
    "dan": {"_id": "dan", "age": 40},
    "eve": {"_id": "eve", "age": "30", "tags": "music"},
    "fay": {"_id": "fay", "age": True, "tags": [7]},
}


def run_lookup(
    lookup: RangeLookup, documents: Mapping[str, dict[str, Any]], *, indexed: bool = True
) -> tuple[list[list[str]], list[str]]:
    """Drive a lookup the way the clients do: return the reads it asked for and the ids found."""
    if indexed:
        lookup.use_index(build_index("users", lookup.field, documents))
    else:
        lookup.use_ids(sorted(documents))
    reads = []
    while ids := lookup.next_ids():
        reads.append(ids)
        lookup.add({doc_id: documents[doc_id] for doc_id in ids})
    return reads, [document["_id"] for document in lookup.results()]


@pytest.mark.parametrize("indexed", [True, False])
def test_range_lookup_compares_typed_values_and_orders_by_value(indexed: bool) -> None:
    # "30" and True are filed under keys that look like numbers but are not numbers.
    _, found = run_lookup(RangeLookup("age", gte=25, lt=40), PEOPLE, indexed=indexed)
    assert found == ["bob", "cy", "ada"]

    # A list matches through any element and sorts by its smallest matching one.
    _, found = run_lookup(RangeLookup("tags", gte="n"), PEOPLE, indexed=indexed)
    assert found == ["bob", "ada"]

    _, found = run_lookup(RangeLookup("tags", prefix="m"), PEOPLE, indexed=indexed)
    assert found == ["ada", "eve"]
    _, found = run_lookup(RangeLookup("tags", prefix="7"), PEOPLE, indexed=indexed)
    assert found == []


def test_range_lookup_reads_only_the_candidates_a_limit_needs() -> None:
    documents = {doc_id: {"_id": doc_id, "n": n} for n, doc_id in enumerate("abcd")}

    assert run_lookup(RangeLookup("n", gte=0, limit=2), documents) == ([["a", "b"]], ["a", "b"])
    assert run_lookup(RangeLookup("n", gte=0, limit=0), documents) == ([], [])


def test_range_lookup_with_a_limit_keeps_reading_while_a_candidate_could_sort_first() -> None:
    documents = {
        "s": {"_id": "s", "n": "1"},
        # Filed under "2" and "9", but only 9 is a number.
        "x": {"_id": "x", "n": ["2", 9]},
        "y": {"_id": "y", "n": 5},
        "z": {"_id": "z", "n": 7},
    }
    _, found = run_lookup(RangeLookup("n", gte=0, limit=1), documents)
    assert found == ["y"]


def test_range_lookup_bounds_candidate_batches_before_rechecking_the_cutoff() -> None:
    documents = {
        "wide": {"_id": "wide", "n": ["0", 1_000_000]},
        **{f"n{value}": {"_id": f"n{value}", "n": value} for value in range(1, 21)},
    }
    lookup = RangeLookup("n", gte=0, limit=1)
    lookup.use_index(build_index("users", "n", documents))

    first = lookup.next_ids(max_ids=10)
    lookup.add({doc_id: documents[doc_id] for doc_id in first})
    second = lookup.next_ids(max_ids=10)
    lookup.add({doc_id: documents[doc_id] for doc_id in second})

    assert first == ["wide"]
    assert len(second) == 10
    assert lookup.next_ids(max_ids=10) == []
    assert [document["_id"] for document in lookup.results()] == ["n1"]


@pytest.mark.parametrize(
    "kwargs",
    [{}, {"gte": 1, "lt": "z"}, {"gte": True}, {"prefix": 7}, {"gte": 1, "limit": -1}],
)
def test_range_lookup_rejects_invalid_bounds(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        RangeLookup("n", **kwargs)


def test_manifest_tracks_ids_and_projections() -> None:
    manifest = apply_manifest({}, "users", {"ada": {"name": "Ada", "team": "core"}}, ["name"])
    assert manifest_ids(manifest) == ["ada"]
    assert manifest_documents(manifest) == {"ada": {"name": "Ada"}}
    manifest = apply_manifest(manifest, "users", {"ada": None}, ["name"])
    assert manifest_ids(manifest) == []
    assert manifest["count"] == 0


# ------------------------------------------------------------------- behaviour
@responses.activate
def test_indexed_insert_writes_the_index_in_the_same_commit() -> None:
    db = indexed_db()
    responses.add(
        responses.GET, contents_url(INDEX_PATH), json={"message": "Not Found"}, status=404
    )
    responses.add(
        responses.GET,
        contents_url("data/users/ada.json"),
        json={"message": "Not Found"},
        status=404,
    )
    register_commit_endpoints(["blobIndex", "blobDoc"])

    db.collection("users").insert({"email": "ada@example.com"}, id="ada")

    written = blob_bodies()
    assert len(written) == 2
    index = next(body for body in written if body.get("_index") == "email")
    assert lookup_index(index, "ada@example.com") == ["ada"]
    tree = next(
        json.loads(call.request.body)
        for call in responses.calls
        if call.request.url.endswith("/git/trees")
    )
    assert sorted(entry["path"] for entry in tree["tree"]) == [
        "data/_index/users/email.json",
        "data/users/ada.json",
    ]


@responses.activate
def test_indexed_insert_refuses_to_overwrite() -> None:
    db = indexed_db()
    responses.add(
        responses.GET, contents_url(INDEX_PATH), json={"message": "Not Found"}, status=404
    )
    responses.add(
        responses.GET,
        contents_url("data/users/ada.json"),
        json=contents_payload("data/users/ada.json", {"_id": "ada"}),
        status=200,
    )
    try:
        db.collection("users").insert({"email": "a@x"}, id="ada")
    except Exception as exc:  # noqa: BLE001 - asserting the type below
        assert type(exc).__name__ == "ConflictError"
    else:  # pragma: no cover - the insert must fail
        raise AssertionError("insert should have raised")
    assert not [call for call in responses.calls if call.request.url.endswith("/git/blobs")]


@responses.activate
def test_find_by_uses_the_index() -> None:
    db = indexed_db()
    index = build_index("users", "email", {"ada": {"email": "ada@example.com"}})
    responses.add(
        responses.GET,
        contents_url(INDEX_PATH),
        json=contents_payload(INDEX_PATH, index),
        status=200,
    )
    responses.add(
        responses.GET,
        contents_url("data/users/ada.json"),
        json=contents_payload("data/users/ada.json", {"_id": "ada", "email": "ada@example.com"}),
        status=200,
    )
    matches = db.collection("users").find_by("email", "ada@example.com")
    assert [doc["_id"] for doc in matches] == ["ada"]
    # One request for the index and one for the document: no collection listing.
    assert len(responses.calls) == 2
    assert not [call for call in responses.calls if "/git/trees/" in call.request.url]


@responses.activate
def test_find_by_revalidates_cached_index_candidates() -> None:
    db = GitDb(REPO, token="t", indexes={"users": ["age"]})
    path = "data/users/ada.json"
    index_path = "data/_index/users/age.json"
    for age in (20, 30):
        index = build_index("users", "age", {"ada": {"age": age}})
        responses.add(
            responses.GET, contents_url(index_path), json=contents_payload(index_path, index)
        )
    responses.add(
        responses.GET,
        contents_url(path),
        json=contents_payload(path, {"_id": "ada", "age": 20}, sha="old"),
        headers={"ETag": '"old"'},
    )
    responses.add(
        responses.GET,
        contents_url(path),
        json=contents_payload(path, {"_id": "ada", "age": 30}, sha="new"),
        headers={"ETag": '"new"'},
    )
    responses.add(responses.GET, contents_url(path), status=304)
    responses.add(responses.GET, contents_url(path), status=404)

    users = db.collection("users")
    assert users.find_by("age", 20) == [{"_id": "ada", "age": 20}]
    assert users.find_by("age", 30) == [{"_id": "ada", "age": 30}]
    assert users.find_by("age", 30) == [{"_id": "ada", "age": 30}]
    assert users.find_by("age", 30) == []
    document_reads = [
        call for call in responses.calls if call.request.url.startswith(contents_url(path))
    ]
    assert [call.request.headers.get("If-None-Match") for call in document_reads] == [
        None,
        '"old"',
        '"new"',
        '"new"',
    ]


@responses.activate
def test_find_by_on_a_missing_index_returns_nothing() -> None:
    db = indexed_db()
    responses.add(
        responses.GET, contents_url(INDEX_PATH), json={"message": "Not Found"}, status=404
    )
    assert db.collection("users").find_by("email", "ada@example.com") == []


@responses.activate
def test_find_by_falls_back_to_a_scan_for_unindexed_fields(db: GitDb) -> None:
    register_documents({"ada": {"_id": "ada", "name": "Ada"}, "bob": {"_id": "bob", "name": "Bob"}})
    assert [doc["_id"] for doc in db.collection("users").find_by("name", "Bob")] == ["bob"]


@responses.activate
def test_find_range_reads_only_the_documents_the_index_nominates() -> None:
    db = GitDb(REPO, token="t", indexes={"users": ["age"]})
    path = "data/_index/users/age.json"
    index = build_index("users", "age", PEOPLE)
    responses.add(responses.GET, contents_url(path), json=contents_payload(path, index), status=200)
    for doc_id in ("ada", "bob", "cy", "eve"):
        document_path = f"data/users/{doc_id}.json"
        responses.add(
            responses.GET,
            contents_url(document_path),
            json=contents_payload(document_path, PEOPLE[doc_id]),
            status=200,
        )

    matches = db.collection("users").find_range("age", gte=25, lt=40)

    assert [doc["_id"] for doc in matches] == ["bob", "cy", "ada"]
    # The index plus the four documents filed under keys in range: no listing.
    assert len(responses.calls) == 5


@responses.activate
def test_find_range_bounds_reads_before_rechecking_the_cutoff() -> None:
    documents = {
        "wide": {"_id": "wide", "n": ["0", 1_000_000]},
        **{f"n{value}": {"_id": f"n{value}", "n": value} for value in range(1, 2 * SCAN_CHUNK + 1)},
    }
    index_path = "data/_index/users/n.json"
    responses.add(
        responses.GET,
        contents_url(index_path),
        json=contents_payload(index_path, build_index("users", "n", documents)),
    )
    for doc_id in ["wide", *(f"n{value}" for value in range(1, SCAN_CHUNK + 1))]:
        path = f"data/users/{doc_id}.json"
        responses.add(
            responses.GET,
            contents_url(path),
            json=contents_payload(path, documents[doc_id]),
        )

    with GitDb(REPO, token="t", indexes={"users": ["n"]}) as db:
        matches = db.collection("users").find_range("n", gte=0, limit=1)

    assert [document["_id"] for document in matches] == ["n1"]
    assert len(responses.calls) == SCAN_CHUNK + 2


@responses.activate
def test_find_range_revalidates_cached_candidate_documents() -> None:
    db = GitDb(REPO, token="t", indexes={"users": ["age"]})
    path = "data/users/ada.json"
    db._store(path, sha="old", document={"_id": "ada", "age": 20})
    index_path = "data/_index/users/age.json"
    index = build_index("users", "age", {"ada": {"_id": "ada", "age": 30}})
    responses.add(
        responses.GET,
        contents_url(index_path),
        json=contents_payload(index_path, index),
        status=200,
    )
    responses.add(
        responses.GET,
        contents_url(path),
        json=contents_payload(path, {"_id": "ada", "age": 30}, sha="new"),
        status=200,
    )

    matches = db.collection("users").find_range("age", gte=25)

    assert [doc["age"] for doc in matches] == [30]
    assert len(responses.calls) == 2


@responses.activate
def test_find_prefix_scans_unindexed_fields_and_orders_by_value(db: GitDb) -> None:
    register_documents(
        {
            "u1": {"_id": "u1", "name": "Adam"},
            "u2": {"_id": "u2", "name": "Ada"},
            "u3": {"_id": "u3", "name": "Bob"},
        }
    )
    matches = db.collection("users").find_prefix("name", "Ad")
    assert [doc["_id"] for doc in matches] == ["u2", "u1"]


@responses.activate
def test_reindex_rebuilds_from_the_documents() -> None:
    db = indexed_db()
    register_documents(
        {
            "ada": {"_id": "ada", "email": "ada@example.com"},
            "bob": {"_id": "bob", "email": "bob@example.com"},
        }
    )
    register_commit_endpoints(["blobIndex"])
    assert db.collection("users").reindex() == "commit1"
    index = blob_bodies()[0]
    assert lookup_index(index, "ada@example.com") == ["ada"]
    assert lookup_index(index, "bob@example.com") == ["bob"]


@responses.activate
def test_reindex_without_derived_files_is_a_no_op(db: GitDb) -> None:
    assert db.collection("users").reindex() is None
    assert len(responses.calls) == 0


@responses.activate
def test_manifest_backs_list_and_count() -> None:
    db = GitDb(REPO, token="t", manifests={"users": ["name"]})
    manifest = apply_manifest(
        {}, "users", {"ada": {"name": "Ada"}, "bob": {"name": "Bob"}}, ["name"]
    )
    responses.add(
        responses.GET,
        contents_url(MANIFEST_PATH),
        json=contents_payload(MANIFEST_PATH, manifest),
        status=200,
    )
    users = db.collection("users")
    assert users.list() == ["ada", "bob"]
    assert users.count() == 2
    assert not [call for call in responses.calls if "/git/trees/" in call.request.url]


@responses.activate
def test_manifest_is_updated_on_delete() -> None:
    db = GitDb(REPO, token="t", manifests={"users": ["name"]})
    manifest = apply_manifest({}, "users", {"ada": {"name": "Ada"}}, ["name"])
    responses.add(
        responses.GET,
        contents_url(MANIFEST_PATH),
        json=contents_payload(MANIFEST_PATH, manifest),
        status=200,
    )
    responses.add(
        responses.GET,
        contents_url("data/users/ada.json"),
        json=contents_payload("data/users/ada.json", {"_id": "ada", "name": "Ada"}),
        status=200,
    )
    register_commit_endpoints(["blobManifest"])
    db.collection("users").delete("ada")

    written = blob_bodies()[0]
    assert manifest_ids(written) == []
    tree = next(
        json.loads(call.request.body)
        for call in responses.calls
        if call.request.url.endswith("/git/trees")
    )
    entries = {entry["path"]: entry["sha"] for entry in tree["tree"]}
    assert entries["data/users/ada.json"] is None
    assert entries[MANIFEST_PATH] == "blobManifest"


@responses.activate
def test_index_files_are_not_listed_as_documents() -> None:
    db = indexed_db()
    responses.add(
        responses.GET,
        tree_url("main:data/users"),
        json={
            "sha": "t",
            "truncated": False,
            "tree": [{"path": "ada.json", "type": "blob", "sha": "b1"}],
        },
        status=200,
    )
    responses.add(responses.GET, blob_url("b1"), json={"_id": "ada"})
    assert db.collection("users").list() == ["ada"]
    assert db.index_path("users", "email") == INDEX_PATH
    assert db.manifest_path("users") == MANIFEST_PATH
    assert not db.index_path("users", "email").startswith(db.collection_path("users"))


@responses.activate
def test_batched_writes_update_derived_files_once() -> None:
    db = indexed_db()
    responses.add(
        responses.GET, contents_url(INDEX_PATH), json={"message": "Not Found"}, status=404
    )
    register_commit_endpoints(["blobA", "blobB", "blobIndex"])
    with db.batch("seed") as batch:
        batch.put("users", "ada", {"email": "ada@example.com"})
        batch.put("users", "bob", {"email": "bob@example.com"})

    index = next(body for body in blob_bodies() if body.get("_index") == "email")
    assert lookup_index(index, "ada@example.com") == ["ada"]
    assert lookup_index(index, "bob@example.com") == ["bob"]
    assert len([call for call in responses.calls if call.request.url.endswith("/git/commits")]) == 1
    assert responses.calls[-1].request.url == f"{API}/repos/{REPO}/git/refs/heads/main"
