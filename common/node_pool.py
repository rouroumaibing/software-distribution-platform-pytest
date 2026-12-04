"""Atomic allocation of machines registered in ``node_pool.yaml``.

A node is claimed for the lifetime of one session-scoped fixture. The status
field is rewritten in place so hand-written comments in the YAML survive.
"""

from __future__ import annotations

import atexit
import fcntl
import logging
import os
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import yaml

from common.config_models import NodeEntry, NodePoolConfig

logger = logging.getLogger(__name__)

_ITEM_RE = re.compile(r"^\s*-\s+ip:")
_STATUS_RE = re.compile(r"^(\s*status:\s*)(\S+)(.*)$")

DEFAULT_MAX_ATTEMPTS = 200


class NoFreeNodeError(RuntimeError):
    """No machine of the requested type is registered with an IP."""


class NodeWaitTimeoutError(RuntimeError):
    """No machine became free within the bounded wait window."""


@dataclass
class _Claim:
    path: Path
    index: int
    node: NodeEntry


_CLAIMS: list[_Claim] = []


def read_pool(path: Path) -> NodePoolConfig:
    """Parse the pool without placeholder substitution (no credentials here)."""
    document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(document, dict):
        raise TypeError(
            f"node_pool.yaml root must be a mapping, got {type(document).__name__}"
        )
    return NodePoolConfig.model_validate(document)


def _set_status(path: Path, index: int, status: str) -> None:
    """Replace one node's status value, preserving comments and line endings."""
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    starts = [i for i, line in enumerate(lines) if _ITEM_RE.match(line)]
    if index >= len(starts):
        raise IndexError(f"node #{index} not found in {path}")
    end = starts[index + 1] if index + 1 < len(starts) else len(lines)
    for line_no in range(starts[index], end):
        raw = lines[line_no].rstrip("\n")
        match = _STATUS_RE.match(raw)
        if match:
            newline = lines[line_no][len(raw) :]
            lines[line_no] = f"{match.group(1)}{status}{match.group(3)}{newline}"
            tmp = path.with_name(f"{path.name}.tmp")
            tmp.write_text("".join(lines), encoding="utf-8")
            os.replace(tmp, path)
            return
    raise ValueError(f"node #{index} has no status field in {path}")


def _release(claim: _Claim) -> None:
    """Best-effort release; never mask the original test failure."""
    try:
        with _locked(claim.path):
            _set_status(claim.path, claim.index, "free")
    except Exception:  # noqa: BLE001 - cleanup must not mask the original failure
        logger.warning("failed to release node %s at %s", claim.node.ip, claim.path)
    if claim in _CLAIMS:
        _CLAIMS.remove(claim)


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    lock_path = path.with_name(f"{path.name}.lock")
    with lock_path.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


@atexit.register
def _release_all() -> None:
    while _CLAIMS:
        _release(_CLAIMS[0])


@contextmanager
def allocated_node(
    path: Path,
    node_type: str,
    *,
    wait_timeout: float,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
) -> Iterator[NodeEntry]:
    """Claim one free node of *node_type*; wait boundedly while all are busy."""
    index = -1
    node: NodeEntry | None = None
    for attempt in range(1, max_attempts + 1):
        with _locked(path):
            pool = read_pool(path)
            configured = [
                entry
                for entry in pool.nodes
                if entry.type == node_type and entry.ip.strip()
            ]
            if not configured:
                raise NoFreeNodeError(
                    f"no {node_type} node with an IP registered in {path}"
                )
            matches = [
                (i, entry)
                for i, entry in enumerate(pool.nodes)
                if entry.type == node_type
                and entry.status == "free"
                and entry.ip.strip()
            ]
            if matches:
                index, node = matches[0]
                _set_status(path, index, "allocated")
                break
        logger.info(
            "waiting for free %s node (attempt %d/%d, next in %.1fs)",
            node_type,
            attempt,
            max_attempts,
            wait_timeout,
        )
        if attempt < max_attempts:
            time.sleep(wait_timeout)
    else:
        raise NodeWaitTimeoutError(
            f"no free {node_type} node after {max_attempts} waits of {wait_timeout}s"
        )

    claim = _Claim(
        path=path,
        index=index,
        node=node.model_copy(update={"status": "allocated"}),
    )
    _CLAIMS.append(claim)
    try:
        yield claim.node
    finally:
        _release(claim)
