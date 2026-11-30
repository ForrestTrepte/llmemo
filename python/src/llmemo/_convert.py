"""Converting caches written by llmemo 0.2 or earlier (`entryFormat` 1) to format 2.

This module exists for one release. Delete it in 0.4.0, along with `legacy` in
`parse_entry` and the `LEGACY_ENTRY_FORMAT` constant.
"""

from __future__ import annotations

import functools
import os
import sys
import warnings
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, TypeVar

from ._cache import Cache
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

if TYPE_CHECKING:
    # Type checkers see the real decorator (PEP 702) on every Python version, from
    # typeshed's stubs, so they flag calls. typing_extensions isn't a runtime dependency.
    from typing_extensions import deprecated
elif sys.version_info >= (3, 13):
    from warnings import deprecated
else:
    _F = TypeVar("_F", bound=Callable[..., Any])

    def deprecated(message: str, /) -> Callable[[_F], _F]:
        """Python 3.12: warns on each call, as `warnings.deprecated` does."""

        def wrap(f: _F) -> _F:
            @functools.wraps(f)
            def inner(*args: Any, **kwargs: Any) -> Any:
                warnings.warn(message, DeprecationWarning, stacklevel=2)
                return f(*args, **kwargs)

            inner.__deprecated__ = message  # type: ignore[attr-defined]  # as PEP 702 sets it
            return inner  # type: ignore[return-value]

        return wrap


@deprecated(
    "llmemo.convert_format_1 converts caches written by llmemo 0.2 or earlier, and will be"
    " removed in 0.4.0"
)
def convert_format_1(cache: Cache | str | os.PathLike[str]) -> int:
    """Rewrite every `entryFormat` 1 entry and failure record in a cache as format 2
    (spec §5.5). Deprecated: it will be removed in llmemo 0.4.0.

    An entry keeps its old ID, its key hash, as its `entryId`, so ledger rows, run files,
    and anything else that holds the ID still find it with `Cache.find`. Those IDs are
    fingerprints of their requests, as they always were. Entries recorded from now on,
    and converted entries once they're refreshed, get random IDs (K11). A failure record
    shares its key hash with its entry and no ledger row names it, so it gets a random ID.

    Entries already in format 2 are left alone, so running it twice is harmless. Run it
    while nothing is recording to the cache, then commit the changed files. Returns the
    number of files it converted.
    """
    if not isinstance(cache, Cache):
        cache = Cache(cache, mode="replay")
    cache._open()
    store = cache._store
    converted = 0
    for ref in list(store.entry_refs(failures=True)):
        data = store.read_entry(ref, cache._max_entry_bytes)
        if data is None:
            continue
        peek = parse_json(data)
        if isinstance(peek, dict) and peek.get("entryFormat") == ENTRY_FORMAT:
            continue
        try:
            stored = parse_entry(data, legacy=True)
            if key_hash_of(logical_key(stored, cache._load_blob)) != ref.key_hash:
                raise FormatError("key-mismatch", "the stored key doesn't hash to its file name")
        except FormatError as e:
            e.add_note(
                f"llmemo: a damaged entry file in {store!r}; Cache.verify() finds it once the"
                " rest of the cache is converted"
            )
            raise
        assert stored.raw["entryFormat"] == LEGACY_ENTRY_FORMAT
        # Format 1's entry ID was the key hash. A failure record shares it with its entry,
        # and no ledger row names one, so a failure record gets a random ID instead.
        entry_id = new_entry_id()
        if ref.failure_id is None:
            # Kept for backward compatibility: old ledger rows and run files hold this ID.
            entry_id = ref.key_hash.reveal_key_hash()  # key-hash-ok: format 1's entry ID
        entry = {**stored.raw, "entryFormat": ENTRY_FORMAT, "entryId": entry_id}
        new = json_file_bytes(entry)
        parse_entry(new)  # the result must be a valid format 2 entry
        store.replace_entry(ref, new)
        converted += 1
    return converted
