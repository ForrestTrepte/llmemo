"""The stored form of keys, replies, and errors: text and vector files (spec §4)."""

from __future__ import annotations

import hashlib
import math
import re
import struct
from collections.abc import Callable, Iterable, Iterator
from typing import Any, Literal

from ._errors import FormatError
from ._json import canonical_bytes, check_number, check_string, check_value

TEXT_INLINE_MAX_BYTES = 512  # §4.4, fixed for entryFormat 1

HEX64 = re.compile(r"[0-9a-f]{64}")
_NEEDS_ESCAPE = re.compile(r"\$+llmemo")  # §4.3, matched at the start of a name
_ESCAPED = re.compile(r"\$\$+llmemo")
_RESERVED = re.compile(r"\$llmemo")
_REF_EXT = {"$llmemo.text": "txt", "$llmemo.f64": "f64", "$llmemo.f32": "f32"}
HASH_ONLY_REF = "$llmemo.sha256"  # §4.2: a hash-only value, which has no file

Where = Literal["key", "reply", "error"]


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Vector:
    """Marks an array of numbers in a reply to be stored as a binary file (S12, spec §4.5).

    `dtype` is `"f64"` (exact, the default) or `"f32"` (half the size; each value is rounded
    to float32). It reads back as a plain list of floats.
    """

    __slots__ = ("dtype", "values")

    def __init__(self, values: Iterable[float], dtype: Literal["f64", "f32"] = "f64") -> None:
        if dtype not in ("f64", "f32"):
            raise ValueError(f"dtype must be 'f64' or 'f32', not {dtype!r}")
        out: list[float] = []
        for x in values:
            # float() accepts numpy scalars. Marking the array is the explicit conversion.
            if isinstance(x, bool) or (
                not isinstance(x, (int, float)) and not hasattr(x, "__float__")
            ):
                raise FormatError("invalid-value", f"vector: {type(x).__name__} isn't a number")
            out.append(float(x))
        if not out:
            raise FormatError("invalid-value", "vector: empty")
        self.values: tuple[float, ...] = tuple(out)
        self.dtype: Literal["f64", "f32"] = dtype

    def __repr__(self) -> str:
        return f"Vector(<{len(self.values)} values>, dtype={self.dtype!r})"

    def to_bytes(self) -> bytes:
        for x in self.values:
            check_number(x, "vector")  # finite, not -0 (§1 applies to what the caller passes)
        n = len(self.values)
        if self.dtype == "f64":
            return struct.pack(f"<{n}d", *self.values)
        try:
            return struct.pack(f"<{n}f", *self.values)
        except OverflowError:
            raise FormatError("invalid-value", "vector: value outside float32 range") from None


class HashOnly:
    """Marks a request value to be stored by its hash only (#14, spec §3.2 and §4.2).

        url = HashOnly(data_url)  # e.g. a picture that mustn't be published
        request = OpenRouter.embeddings_request({"model": ..., "input": [... url ...]})

    The backend gets the value itself. The key stores only the SHA-256 of the value's
    canonical JSON, and no file holds the value, so the cache can be committed without it.
    The same value hits; a different one misses. `value` is any JSON value.

    The hash hides the value, not whether a guessed value was used: anyone holding a
    candidate can hash it and compare. That's fine for pictures and documents, but not
    for short or guessable values.

    A key read back from the cache (`Entry.key`) holds a `HashOnly` with only the hash:
    its `value` raises `ValueError`. It still makes the same key, so it can be looked up.
    """

    __slots__ = ("_has_value", "_sha256", "_value")

    def __init__(self, value: object) -> None:
        self._value = value
        self._has_value = True
        try:
            # A HashOnly inside the value isn't a JSON value, so it's rejected here.
            self._sha256 = sha256_hex(canonical_bytes(value))
        except FormatError as e:
            raise FormatError("invalid-value", f"HashOnly: {e}") from None

    @classmethod
    def _read_back(cls, sha256: str) -> HashOnly:
        """A hash-only value read from a stored key: the hash, without the value."""
        h = cls.__new__(cls)
        h._value, h._has_value, h._sha256 = None, False, sha256
        return h

    @property
    def sha256(self) -> str:
        """The SHA-256 of the value's canonical JSON (spec §2), as lowercase hex."""
        return self._sha256

    @property
    def has_value(self) -> bool:
        """False for one read back from the cache, which holds only the hash."""
        return self._has_value

    @property
    def value(self) -> object:
        """The value. Raises `ValueError` if only the hash is known (`has_value` is False)."""
        if not self._has_value:
            raise ValueError("only the hash of this value is stored in the cache")
        return self._value

    def __eq__(self, other: object) -> bool:
        return isinstance(other, HashOnly) and other._sha256 == self._sha256

    def __hash__(self) -> int:
        return hash(self._sha256)

    def __repr__(self) -> str:
        # Not the hash: it's a fingerprint of the value (K11).
        return "HashOnly(<hidden>)" if self._has_value else "HashOnly(<hidden>, value not stored)"

    def _ref(self) -> dict[str, str]:
        return {HASH_ONLY_REF: self._sha256}


def hashed_form(v: object) -> Any:
    """§3.2: the value as hashed and compared, with each HashOnly as its reference."""
    if isinstance(v, HashOnly):
        return v._ref()
    if isinstance(v, list):
        return [hashed_form(item) for item in v]
    if isinstance(v, dict):
        return {k: hashed_form(item) for k, item in v.items()}
    return v


def has_hash_only(v: object) -> bool:
    if isinstance(v, HashOnly):
        return True
    if isinstance(v, list):
        return any(has_hash_only(item) for item in v)
    if isinstance(v, dict):
        return any(has_hash_only(item) for item in v.values())
    return False


def without_hash_only(v: object) -> Any:
    """The request a backend gets: every HashOnly replaced by its value."""
    if isinstance(v, HashOnly):
        return v.value
    if isinstance(v, list):
        return [without_hash_only(item) for item in v]
    if isinstance(v, dict):
        return {k: without_hash_only(item) for k, item in v.items()}
    return v


def has_hash_only_ref(v: object) -> bool:
    """Whether a stored value (syntax already checked) holds a hash-only reference."""
    if isinstance(v, list):
        return any(has_hash_only_ref(item) for item in v)
    if isinstance(v, dict):
        return HASH_ONLY_REF in v or any(has_hash_only_ref(item) for item in v.values())
    return False


def stores_as_text(s: str) -> bool:
    """§4.4: a string with a line feed, or over 512 UTF-8 bytes, goes in a .txt file."""
    return "\n" in s or (len(s) > TEXT_INLINE_MAX_BYTES // 4 and len(s.encode()) > 512)


def to_stored(v: object, where: Where, blobs: dict[str, bytes]) -> Any:
    """Logical value -> stored value (§4.6). Adds files to write to `blobs` (name -> bytes).

    Raises FormatError("invalid-value") if v isn't a JSON value (with Vectors in a reply,
    and HashOnly values in a key).
    """
    if isinstance(v, HashOnly):
        if where != "key":
            raise FormatError(
                "invalid-value", f"HashOnly values are allowed only in the key, not {where}"
            )
        return v._ref()  # no file (§4.2)
    if isinstance(v, Vector):
        if where != "reply":
            raise FormatError(
                "invalid-value", f"vectors are allowed only in the reply, not {where}"
            )
        data = v.to_bytes()
        h = sha256_hex(data)
        blobs[f"{h}.{v.dtype}"] = data
        return {f"$llmemo.{v.dtype}": h}
    if type(v) is str:
        check_string(v, where)
        if stores_as_text(v):
            data = v.encode("utf-8")
            h = sha256_hex(data)
            blobs[f"{h}.txt"] = data
            return {"$llmemo.text": h}
        return v
    if isinstance(v, list):
        return [to_stored(item, where, blobs) for item in v]
    if isinstance(v, dict):
        out: dict[str, Any] = {}
        for k, item in v.items():
            if type(k) is not str:
                raise FormatError("invalid-value", f"{where}: member name {k!r} isn't a string")
            check_string(k, f"{where} member name")
            out["$" + k if _NEEDS_ESCAPE.match(k) else k] = to_stored(item, where, blobs)
        return out
    check_value(v, where)
    return v


def check_refs(v: object, where: Where) -> None:
    """Check the reference and escaping syntax of a stored value (§4.2, §4.3)."""
    if isinstance(v, list):
        for item in v:
            check_refs(item, where)
    elif isinstance(v, dict) and _ref(v, where) is None:
        for item in v.values():
            check_refs(item, where)


def refs(v: object, where: Where) -> Iterator[str]:
    """The names (`<sha256>.<ext>`) of the text and vector files a stored value refers to.
    The syntax must already be checked."""
    if isinstance(v, list):
        for item in v:
            yield from refs(item, where)
    elif isinstance(v, dict):
        ref = _ref(v, where)
        if ref is not None:
            if ref[1] != "sha256":  # a hash-only value has no file
                yield f"{ref[0]}.{ref[1]}"
        else:
            for item in v.values():
                yield from refs(item, where)


def _ref(v: dict[str, Any], where: Where) -> tuple[str, str] | None:
    """(hash, extension) if v is a reference, None if it's an ordinary object. A hash-only
    reference, which has no file, gives the extension `sha256`."""
    for name in v:
        if _RESERVED.match(name):
            break
    else:
        return None
    ext = "sha256" if name == HASH_ONLY_REF else _REF_EXT.get(name)
    if len(v) != 1 or ext is None:
        raise FormatError("schema", f"{where}: malformed reference {sorted(v)}")
    if ext == "sha256" and where != "key":
        raise FormatError("schema", f"{where}: hash-only reference outside the key")
    if ext in ("f64", "f32") and where != "reply":
        raise FormatError("schema", f"{where}: vector reference outside the reply")
    h = v[name]
    if not isinstance(h, str) or not HEX64.fullmatch(h):
        raise FormatError("schema", f"{where}: a reference isn't 64 lowercase hex digits")
    return h, ext


LoadBlob = Callable[[str], bytes]
"""Returns a text or vector file's bytes by name (`<sha256>.<ext>`), already checked
against its hash and size limit, or raises FormatError (blob-missing, too-large, ...)."""


def decode_blob(data: bytes, ext: str) -> str | list[float]:
    if ext == "txt":
        try:
            text = data.decode("utf-8")  # strict, and keeps a leading BOM (§4.4)
        except UnicodeDecodeError:
            raise FormatError("blob-invalid", "text file isn't valid UTF-8") from None
        return text  # Python's strict decoder already rejects encoded surrogates
    size = 8 if ext == "f64" else 4
    if not data or len(data) % size:
        raise FormatError("blob-invalid", f"vector file length {len(data)}")
    values = list(struct.unpack(f"<{len(data) // size}{'d' if size == 8 else 'f'}", data))
    if not all(map(math.isfinite, values)):
        raise FormatError("blob-invalid", "vector value isn't finite")
    return values


def from_stored(v: object, where: Where, load: LoadBlob) -> Any:
    """Stored value -> logical value (§4.6). The syntax must already be checked."""
    if isinstance(v, list):
        return [from_stored(item, where, load) for item in v]
    if not isinstance(v, dict):
        return v
    ref = _ref(v, where)
    if ref is not None:
        h, ext = ref
        if ext == "sha256":
            return HashOnly._read_back(h)
        return decode_blob(load(f"{h}.{ext}"), ext)
    return {(k[1:] if _ESCAPED.match(k) else k): from_stored(x, where, load) for k, x in v.items()}
