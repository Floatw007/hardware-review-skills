"""Shared helpers for hardware-review scripts (stdlib-first, atomic I/O)."""

from __future__ import annotations

import hashlib
import json
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any

try:
    import yaml as _yaml
except ImportError:  # pragma: no cover - optional fallback
    _yaml = None


@contextmanager
def atomic_output(path: Path, *, encoding: str = "utf-8", newline: str | None = None):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        mode="w", dir=path.parent, encoding=encoding, newline=newline, delete=False
    )
    temporary = Path(handle.name)
    try:
        with handle:
            yield handle
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def write_json(path: Path, data: Any) -> None:
    with atomic_output(path) as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2, allow_nan=False)
        handle.write("\n")


def write_text(path: Path, content: str) -> None:
    with atomic_output(path) as handle:
        handle.write(content)


def read_data(path: Path) -> Any:
    raw = path.read_text(encoding="utf-8-sig")
    suffix = path.suffix.lower()
    if suffix in {".yaml", ".yml"}:
        if _yaml is None:
            raise RuntimeError(f"PyYAML is required to parse YAML input: {path}")
        return _yaml.safe_load(raw)
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        if _yaml is not None:
            return _yaml.safe_load(raw)
        raise


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


_PIN_TOKEN_RE = re.compile(r"^(.+)[-.]([^-.\s]+)$")


def split_pin_token(token: str) -> tuple[str, str] | None:
    m = _PIN_TOKEN_RE.match(token.strip())
    if not m:
        return None
    return m.group(1), m.group(2)


def normalize_net_leaf(net: str) -> str:
    raw = (net or "").strip()
    if not raw or raw == "/":
        return raw
    if "/" in raw:
        leaf = raw.rsplit("/", 1)[-1].strip()
        return leaf or raw
    return raw


def parse_protel2(text: str) -> dict[str, set[tuple[str, str]]]:
    """Parse Protel2 netlist ignoring [...] component blocks and preserving net names with parens."""
    nets: dict[str, set[tuple[str, str]]] = {}
    state = "outside"
    current_net: str | None = None
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if state == "outside":
            if line == "[":
                state = "component"
            elif line == "(":
                state = "net"
                current_net = None
            elif line.startswith("("):
                inner = (line[1:-1] if line.endswith(")") else line[1:]).strip()
                if inner:
                    parts = inner.split()
                    current_net = parts[0]
                    nets.setdefault(current_net, set())
                    for tok in parts[1:]:
                        parsed = split_pin_token(tok)
                        if parsed:
                            nets[current_net].add(parsed)
                    if line.endswith(")"):
                        current_net = None
                    else:
                        state = "net"
                elif not line.endswith(")"):
                    state = "net"
                    current_net = None
        elif state == "component":
            if line == "]":
                state = "outside"
        elif state == "net":
            if line == ")":
                state = "outside"
                current_net = None
            elif current_net is None:
                current_net = line
                nets.setdefault(current_net, set())
            else:
                tok = line.split()[0]
                parsed = split_pin_token(tok)
                if parsed:
                    nets[current_net].add(parsed)
    return nets


def parse_revision(value: Any) -> tuple[str, tuple[int, ...] | tuple[str, ...], str] | None:
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    m = re.match(r"^[vV]?(\d+(?:\.\d+)*)$", raw)
    if m:
        return ("ver", tuple(int(x) for x in m.group(1).split(".")), raw)
    m = re.match(r"^[rR](\d+(?:\.\d+)*)$", raw)
    if m:
        return ("revnum", tuple(int(x) for x in m.group(1).split(".")), raw)
    m = re.match(r"^(?:rev\s*)?([A-Za-z]+)$", raw, re.I)
    if m:
        rank = 0
        for ch in m.group(1).upper():
            rank = rank * 26 + (ord(ch) - 64)
        return ("alpha", (rank,), raw)
    return ("opaque", (raw.lower(),), raw)


def compare_revisions(current_rev: Any, expires_rev: Any) -> int | None:
    a = parse_revision(current_rev)
    b = parse_revision(expires_rev)
    if not a or not b:
        return None
    if a[2].lower() == b[2].lower():
        return 0
    if a[0] != b[0] or a[0] == "opaque":
        return None
    pa, pb = a[1], b[1]
    max_len = max(len(pa), len(pb))
    pa_pad = pa + (0,) * (max_len - len(pa))
    pb_pad = pb + (0,) * (max_len - len(pb))
    if pa_pad == pb_pad:
        return 0
    return -1 if pa_pad < pb_pad else 1
