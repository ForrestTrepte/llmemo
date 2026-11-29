"""Converting caches written by llmemo 0.2 or earlier (`entryFormat` 1) to format 2.

This module exists for one release. Delete it in 0.4.0, along with `legacy` in
`parse_entry` and the `LEGACY_ENTRY_FORMAT` constant.
"""

from __future__ import annotations

import os
import warnings

from ._cache import _ENTRY_NAME, Cache
from ._entry import (
    ENTRY_FORMAT,
    LEGACY_ENTRY_FORMAT,
    key_hash_of,
    logical_key,
    new_entry_id,
    parse_entry,
)
from ._errors import FormatError
from ._json import json_file_bytes, parse_json


def assign_ids(cache: Cache | str | os.PathLike[str]) -> dict[str, str]:
    """Give every `entryFormat` 1 entry and failure record a random entry ID (K11, spec
    §5.5), rewriting it as format 2. Deprecated: it will be removed in llmemo 0.4.0.

    Each entry keeps its old ID (its key hash) in `previousEntryIds`, so ledger rows and
    other records that hold it still resolve with `Cache.find`. Old IDs that were already
    published stay published; this only keeps new ones private. Entries already in
    format 2 are left alone, so running it twice is harmless. Run it while nothing is
    recording to the cache, then commit the changed files.

    Returns `{old ID: new ID}` for the entries it converted (not failure records).
    """
    warnings.warn(
        "llmemo.assign_ids converts caches written by llmemo 0.2 or earlier, and will be"
        " removed in 0.4.0",
        DeprecationWarning,
        stacklevel=2,
    )
    if not isinstance(cache, Cache):
        cache = Cache(cache, mode="replay")
    cache._open()
    store = cache.store
    converted: dict[str, str] = {}
    for name in list(store.names()):
        match = _ENTRY_NAME.fullmatch(name)
        if match is None:
            continue
        data = store.read(name, cache.max_entry_bytes)
        if data is None:
            continue
        peek = parse_json(data)
        if isinstance(peek, dict) and peek.get("entryFormat") == ENTRY_FORMAT:
            continue
        try:
            stored = parse_entry(data, legacy=True)
            if key_hash_of(logical_key(stored, cache._load_blob)) != match[1]:
                raise FormatError("key-mismatch", "the stored key doesn't hash to its file name")
        except FormatError as e:
            e.file = e.file or name
            e.add_note(f"llmemo: a damaged file in folder {name[:3]} of {store!r}")
            raise
        assert stored.raw["entryFormat"] == LEGACY_ENTRY_FORMAT
        new_id = new_entry_id()
        entry = {**stored.raw, "entryFormat": ENTRY_FORMAT, "entryId": new_id}
        entry["previousEntryIds"] = [match[1]]  # format 1 used the key hash as the ID
        new = json_file_bytes(entry)
        parse_entry(new)  # the result must be a valid format 2 entry
        store.replace(name, new)
        if match[2] is None:
            converted[match[1]] = new_id
    return converted
