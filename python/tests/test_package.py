"""The package imports, exports what it says, and ships its type marker."""

import re
from importlib.resources import files
from pathlib import Path

import llmemo


def test_exports() -> None:
    for name in llmemo.__all__:
        assert hasattr(llmemo, name), name
    assert "Cache" in llmemo.__all__


def test_typed() -> None:
    # A6: callers' strict type checks see llmemo's hints only if py.typed is shipped.
    assert files("llmemo").joinpath("py.typed").is_file()


def test_every_key_hash_reveal_says_why() -> None:
    """K11: a key hash leaves its KeyHash only where a `# key-hash-ok:` comment says why."""
    root = Path(__file__).parent.parent
    unmarked = []
    marked = 0
    for path in sorted([*root.glob("src/llmemo/*.py"), *root.glob("tests/*.py")]):
        for n, line in enumerate(path.read_text().splitlines(), 1):
            if not re.search(r"\.reveal_key_hash\(", line):
                continue  # only calls count, not the definition or mentions in docs
            if re.search(r"# key-hash-ok: \S", line):
                marked += 1
            else:
                unmarked.append(f"{path.relative_to(root)}:{n}: {line.strip()}")
    assert not unmarked, (
        "add a `# key-hash-ok: <reason>` comment on the same line as the call. Keep the line"
        " short enough that the formatter won't wrap it, and put a longer explanation on the"
        " line above:\n" + "\n".join(unmarked)
    )
    assert marked > 0
