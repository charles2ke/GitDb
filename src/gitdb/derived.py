"""Secondary indexes and collection manifests.

Both are ordinary JSON files kept next to the data (``{root}/_index/...`` and
``{root}/_manifest/...``) and rewritten in the *same commit* as the documents
they describe, so they can never disagree with the data by more than one commit.
Everything in this module is pure, which lets the sync and async clients share it.
"""

from __future__ import annotations

import json
import re
from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Mapping, Sequence
from operator import itemgetter
from typing import Any

from .documents import Document, utcnow
from .errors import ValidationError

__all__ = [
    "CollectionConfig",
    "index_key",
    "index_values",
    "empty_index",
    "apply_index",
    "build_index",
    "lookup_index",
    "RangeLookup",
    "empty_manifest",
    "apply_manifest",
    "build_manifest",
    "manifest_ids",
    "manifest_documents",
]


class CollectionConfig:
    """Which derived files (if any) a collection maintains.

    Derived files are opt-in per collection because they cost write
    amplification: every document write also rewrites the index and manifest
    blobs (in the same commit, so they stay consistent).
    """

    __slots__ = ("name", "indexes", "manifest", "manifest_fields")

    def __init__(
        self,
        name: str,
        *,
        indexes: Sequence[str] = (),
        manifest: bool = False,
        manifest_fields: Sequence[str] = (),
    ) -> None:
        self.name = name
        self.indexes: tuple[str, ...] = tuple(dict.fromkeys(indexes))
        self.manifest = manifest or bool(manifest_fields)
        self.manifest_fields: tuple[str, ...] = tuple(dict.fromkeys(manifest_fields))

    @property
    def derived(self) -> bool:
        """True when writes must also rewrite index/manifest files."""
        return bool(self.indexes) or self.manifest

    def __repr__(self) -> str:  # pragma: no cover - debugging helper
        return (
            f"CollectionConfig(name={self.name!r}, indexes={self.indexes!r}, "
            f"manifest={self.manifest!r})"
        )


def index_key(value: Any) -> str:
    """Return the index key for ``value``.

    Strings are used verbatim; every other scalar is JSON encoded. Values are
    therefore matched by their string form, so ``1`` and ``"1"`` share a key.
    """
    if isinstance(value, str):
        return value
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def index_values(document: Mapping[str, Any], field: str) -> list[str]:
    """Return every index key a document contributes for ``field``.

    Missing fields contribute nothing; list/tuple values are indexed per element
    so tag-style fields work as expected.
    """
    if field not in document:
        return []
    value = document[field]
    if isinstance(value, (list, tuple)):
        return list(dict.fromkeys(index_key(item) for item in value))
    return [index_key(value)]


def empty_index(collection: str, field: str) -> Document:
    return {
        "_index": field,
        "collection": collection,
        "updated_at": utcnow(),
        "values": {},
        "ids": {},
    }


def _index_parts(index: Mapping[str, Any]) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    values = index.get("values")
    ids = index.get("ids")
    # Buckets are kept sorted so ids can be inserted and removed with a binary search.
    values = (
        {str(key): sorted(item) for key, item in values.items()} if isinstance(values, dict) else {}
    )
    ids = {str(key): list(item) for key, item in ids.items()} if isinstance(ids, dict) else {}
    return values, ids


def apply_index(
    index: Mapping[str, Any],
    collection: str,
    field: str,
    changes: Mapping[str, Mapping[str, Any] | None],
) -> Document:
    """Return ``index`` with ``changes`` applied (``None`` document means delete)."""
    values, ids = _index_parts(index)
    for doc_id, document in changes.items():
        for stale in ids.pop(doc_id, []):
            bucket = values.get(stale)
            if bucket is None:
                continue
            start = bisect_left(bucket, doc_id)
            end = bisect_right(bucket, doc_id)
            if start != end:
                del bucket[start:end]
            if not bucket:
                values.pop(stale, None)
        if document is None:
            continue
        keys = index_values(document, field)
        if not keys:
            continue
        ids[doc_id] = keys
        for key in keys:
            bucket = values.setdefault(key, [])
            # Buckets stay sorted, so a binary search finds the insertion point.
            position = bisect_left(bucket, doc_id)
            if position == len(bucket) or bucket[position] != doc_id:
                bucket.insert(position, doc_id)
    return {
        "_index": field,
        "collection": collection,
        "updated_at": utcnow(),
        "values": {key: values[key] for key in sorted(values)},
        "ids": {key: ids[key] for key in sorted(ids)},
    }


def build_index(
    collection: str,
    field: str,
    documents: Mapping[str, Mapping[str, Any]],
) -> Document:
    """Rebuild an index from scratch out of every document in a collection."""
    return apply_index(empty_index(collection, field), collection, field, dict(documents))


def lookup_index(index: Mapping[str, Any], value: Any) -> list[str]:
    """Return the document ids stored for ``value``."""
    values = index.get("values")
    if not isinstance(values, Mapping):
        return []
    bucket = values.get(index_key(value))
    if not isinstance(bucket, Iterable) or isinstance(bucket, (str, bytes)):
        return []
    return [str(doc_id) for doc_id in bucket]


# The index keys ``json.dumps`` produces for ints and floats.
_NUMBER_KEY = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][-+]?[0-9]+)?|-?Infinity")
_BY_VALUE_THEN_ID = itemgetter(0, 1)


def _kind(value: Any) -> str | None:
    if isinstance(value, str):
        return "string"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return "number"
    return None


class RangeLookup:
    """Plan a range or prefix lookup on one field and order its results.

    Both clients drive it the same way: seed it with the field's index
    (:meth:`use_index`) or, for an unindexed field, with every id
    (:meth:`use_ids`); read the documents :meth:`next_ids` asks for and hand
    them to :meth:`add` until it asks for nothing; then take :meth:`results`.

    Comparisons are typed: number bounds only match numbers (booleans are not
    numbers), string bounds and prefixes only match strings, and list fields
    match when any element does. Index keys cannot tell ``7`` from ``"7"``, so
    they only nominate candidates and every document read is checked again.
    Results are ordered by their smallest matching value, then by id.
    """

    __slots__ = (
        "field",
        "_kind",
        "_gt",
        "_gte",
        "_lt",
        "_lte",
        "_prefix",
        "_limit",
        "_candidates",
        "_bounded",
        "_position",
        "_found",
    )

    def __init__(
        self,
        field: str,
        *,
        gt: Any = None,
        gte: Any = None,
        lt: Any = None,
        lte: Any = None,
        prefix: str | None = None,
        limit: int | None = None,
    ) -> None:
        if prefix is not None and not isinstance(prefix, str):
            raise ValidationError(f"prefix must be a string, got {type(prefix).__name__}")
        bounds = [bound for bound in (gt, gte, lt, lte) if bound is not None]
        if not bounds and prefix is None:
            raise ValidationError("a range needs at least one of gt, gte, lt or lte")
        kinds = {_kind(bound) for bound in bounds}
        if prefix is not None:
            kinds.add("string")
        if None in kinds or len(kinds) != 1:
            raise ValidationError("range bounds must be all numbers or all strings")
        if limit is not None and limit < 0:
            raise ValidationError("limit must be >= 0")
        self.field = field
        self._kind = "string" if "string" in kinds else "number"
        self._gt = gt
        self._gte = gte
        self._lt = lt
        self._lte = lte
        self._prefix = prefix
        self._limit = limit
        # (smallest possible value, id) pairs, sorted; the value is None without an index.
        self._candidates: list[tuple[Any, str]] = []
        self._bounded = False
        self._position = 0
        self._found: list[tuple[Any, str, Document]] = []

    def matches(self, value: Any) -> bool:
        """True when a single value (not a list of values) is in range."""
        if _kind(value) != self._kind:
            return False
        if self._prefix is not None and not value.startswith(self._prefix):
            return False
        if self._gt is not None and not value > self._gt:
            return False
        if self._gte is not None and not value >= self._gte:
            return False
        if self._lt is not None and not value < self._lt:
            return False
        return self._lte is None or bool(value <= self._lte)

    def use_index(self, index: Mapping[str, Any]) -> None:
        """Nominate the ids filed under every index key that is in range."""
        values = index.get("values")
        smallest: dict[str, Any] = {}
        if isinstance(values, Mapping):
            for key, bucket in values.items():
                value = self._key_value(str(key))
                if not self.matches(value):
                    continue
                if not isinstance(bucket, Iterable) or isinstance(bucket, (str, bytes)):
                    continue
                for doc_id in map(str, bucket):
                    if doc_id not in smallest or value < smallest[doc_id]:
                        smallest[doc_id] = value
        self._candidates = sorted((value, doc_id) for doc_id, value in smallest.items())
        self._bounded = True
        self._position = 0

    def use_ids(self, ids: Iterable[str]) -> None:
        """Consider every id: without an index each document has to be read."""
        self._candidates = [(None, doc_id) for doc_id in ids]
        self._bounded = False
        self._position = 0

    def next_ids(self, max_ids: int = 100) -> list[str]:
        """Return up to ``max_ids`` ids to read next, or empty once results are final."""
        if max_ids < 1:
            raise ValidationError("max_ids must be >= 1")
        start = self._position
        if self._limit == 0:
            return []
        if self._limit is None or not self._bounded:
            end = len(self._candidates)
        elif len(self._found) < self._limit:
            end = min(start + self._limit - len(self._found), len(self._candidates))
        else:
            # No document sorts before its smallest index key, so only candidates
            # whose key sorts before the current last result can still displace it.
            self._found.sort(key=_BY_VALUE_THEN_ID)
            value, doc_id, _ = self._found[self._limit - 1]
            end = bisect_left(self._candidates, (value, doc_id), lo=start)
        end = min(end, start + max_ids)
        self._position = end
        return [doc_id for _, doc_id in self._candidates[start:end]]

    def add(self, documents: Mapping[str, Document]) -> None:
        """Keep the documents just read (keyed by id) that really match."""
        for doc_id, document in documents.items():
            value = self._smallest_match(document)
            if value is not None:
                self._found.append((value, doc_id, document))

    def results(self) -> list[Document]:
        """Return the matches ordered by value, then id, cut to ``limit``."""
        self._found.sort(key=_BY_VALUE_THEN_ID)
        return [document for _, _, document in self._found[: self._limit]]

    def _key_value(self, key: str) -> Any:
        """Return the value an index key may stand for, or None if it cannot match."""
        if self._kind == "string":
            return key
        if _NUMBER_KEY.fullmatch(key) is None:
            return None
        try:
            return json.loads(key)
        except ValueError:  # an integer too long for int()
            return None

    def _smallest_match(self, document: Mapping[str, Any]) -> Any:
        if self.field not in document:
            return None
        value = document[self.field]
        items = value if isinstance(value, (list, tuple)) else (value,)
        matching = [item for item in items if self.matches(item)]
        return min(matching) if matching else None


def empty_manifest(collection: str) -> Document:
    return {
        "collection": collection,
        "updated_at": utcnow(),
        "count": 0,
        "ids": [],
        "documents": {},
    }


def _projection(document: Mapping[str, Any], fields: Sequence[str]) -> dict[str, Any]:
    return {field: document[field] for field in fields if field in document}


def apply_manifest(
    manifest: Mapping[str, Any],
    collection: str,
    changes: Mapping[str, Mapping[str, Any] | None],
    fields: Sequence[str] = (),
) -> Document:
    """Return ``manifest`` with ``changes`` applied (``None`` document means delete)."""
    ids = set(manifest_ids(manifest))
    projected = dict(manifest_documents(manifest))
    for doc_id, document in changes.items():
        if document is None:
            ids.discard(doc_id)
            projected.pop(doc_id, None)
            continue
        ids.add(doc_id)
        if fields:
            projected[doc_id] = _projection(document, fields)
    ordered = sorted(ids)
    return {
        "collection": collection,
        "updated_at": utcnow(),
        "count": len(ordered),
        "ids": ordered,
        "documents": {doc_id: projected[doc_id] for doc_id in ordered if doc_id in projected},
    }


def build_manifest(
    collection: str,
    documents: Mapping[str, Mapping[str, Any]],
    fields: Sequence[str] = (),
) -> Document:
    """Rebuild a manifest from scratch out of every document in a collection."""
    return apply_manifest(empty_manifest(collection), collection, dict(documents), fields)


def manifest_ids(manifest: Mapping[str, Any]) -> list[str]:
    ids = manifest.get("ids")
    if not isinstance(ids, Iterable) or isinstance(ids, (str, bytes)):
        return []
    return [str(doc_id) for doc_id in ids]


def manifest_documents(manifest: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    documents = manifest.get("documents")
    if not isinstance(documents, Mapping):
        return {}
    return {str(key): dict(value) for key, value in documents.items() if isinstance(value, Mapping)}
