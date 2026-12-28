"""Generic incremental reader for allowlisted local, mounted, and UNC network log files."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import stat
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import structlog

from app.core.types.common import NodeInput, NodeOutput
from app.nodes.base import BaseNode

logger = structlog.get_logger(__name__)

_BACKEND_DIR = Path(__file__).resolve().parents[5]
_DEFAULT_ALLOWED_DIRS = (_BACKEND_DIR / "logs",)
_DEFAULT_EXTENSIONS = (".jsonl", ".ndjson", ".log", ".txt")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MAX_RECENT_HASHES = 100
_CURSOR_TTL_SECONDS = 7 * 24 * 3600
_LOCAL_CURSOR_STORE: Dict[str, Dict[str, Any]] = {}


def _sanitize_line(line: str) -> str:
    return _CONTROL_CHAR_RE.sub("", line)


def _clamp_int(val: Any, default: int, lo: int, hi: int) -> int:
    try:
        parsed = int(val)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, parsed))


def _parse_extensions(raw: Any) -> Tuple[str, ...]:
    if not raw:
        return _DEFAULT_EXTENSIONS
    items = [p.strip().lower() for p in str(raw).split(",") if p.strip()]
    return tuple(items) if items else _DEFAULT_EXTENSIONS


def _is_unc_path(raw: str) -> bool:
    return raw.startswith("\\\\") or raw.startswith("//")


def _normalize_unc(raw: str) -> str:
    """Normalize UNC path slashes ('\\\\srv\\share\\a' and '//srv/share/a' -> '//srv/share/a')."""
    converted = raw.replace("\\", "/")
    rest = re.sub(r"/+", "/", converted.lstrip("/"))
    return f"//{rest}".rstrip("/")


def _header_fingerprint(fd: int, size: int) -> str:
    """Fallback file identity when network filesystems (SMB/NFS) report inode 0."""
    cur = os.lseek(fd, 0, os.SEEK_CUR)
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        sample = os.read(fd, min(256, size))
        return hashlib.sha256(sample).hexdigest()[:16]
    finally:
        os.lseek(fd, cur, os.SEEK_SET)


def _get_allowed_dirs() -> List[Path]:
    raw = os.getenv("LOG_READER_ALLOWED_DIRS", "").strip()
    if not raw:
        return [d.resolve() for d in _DEFAULT_ALLOWED_DIRS]
    dirs: List[Path] = []
    for part in raw.split(","):
        cleaned = part.strip()
        if cleaned:
            dirs.append(Path(cleaned) if _is_unc_path(cleaned) else Path(cleaned).resolve())
    return dirs or [d.resolve() for d in _DEFAULT_ALLOWED_DIRS]


def _line_hash(raw_bytes: bytes) -> str:
    return hashlib.sha256(raw_bytes).hexdigest()[:16]


def _validate_local_path(raw_path: str, allowed_dirs: List[Path], allowed_exts: Tuple[str, ...]) -> Path:
    if "\x00" in raw_path:
        raise ValueError("Invalid file path: null byte not permitted.")

    if _is_unc_path(raw_path):
        norm_target = _normalize_unc(raw_path)
        parts = [p for p in norm_target.lstrip("/").split("/") if p]
        if ".." in parts:
            raise ValueError("Invalid file path: parent traversal ('..') is not permitted.")
        allowed_unc = [_normalize_unc(str(d)) for d in allowed_dirs if _is_unc_path(str(d))]
        if not any(
            norm_target == base or norm_target.startswith(f"{base}/")
            for base in allowed_unc
        ):
            raise ValueError(
                "Invalid network path: UNC share is outside LOG_READER_ALLOWED_DIRS."
            )
        suffix = Path(norm_target).suffix.lower()
        if suffix not in allowed_exts:
            raise ValueError(
                f"Unsupported file extension '{suffix}'. Allowed: {', '.join(allowed_exts)}"
            )
        return Path(raw_path)

    candidate = Path(raw_path)
    if not candidate.is_absolute():
        candidate = allowed_dirs[0] / candidate
    if ".." in candidate.parts:
        raise ValueError("Invalid file path: parent traversal ('..') is not permitted.")
    resolved = candidate.resolve(strict=False)
    local_allowed = [d for d in allowed_dirs if not _is_unc_path(str(d))]
    if not any(resolved == base or base in resolved.parents for base in local_allowed):
        raise ValueError(
            "Invalid file path: path is outside LOG_READER_ALLOWED_DIRS."
        )
    if resolved.suffix.lower() not in allowed_exts:
        raise ValueError(
            f"Unsupported file extension '{resolved.suffix}'. Allowed: {', '.join(allowed_exts)}"
        )
    return resolved


def _read_local_chunk(
    path: Path,
    saved_cursor: Optional[Dict[str, Any]],
    start_from: str,
    max_lines: int,
    max_bytes: int,
    max_line_bytes: int,
) -> Dict[str, Any]:
    """Open file with O_NOFOLLOW + fstat and read only complete newline-terminated lines."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("Target path is not a regular file.")
        inode = st.st_ino
        size = st.st_size
        file_id = str(inode) if inode else _header_fingerprint(fd, size)
        rotated = False

        if saved_cursor is None:
            offset = size if start_from == "end" else 0
        else:
            prev_id = saved_cursor.get("file_id") or (
                str(saved_cursor["inode"]) if saved_cursor.get("inode") else None
            )
            prev_offset = int(saved_cursor.get("offset") or 0)
            if prev_id != file_id or size < prev_offset:
                rotated = True
                offset = 0
            else:
                offset = prev_offset

        if offset >= size:
            return {
                "raw_lines": [],
                "new_cursor": {
                    "inode": inode,
                    "file_id": file_id,
                    "offset": offset,
                    "recent_hashes": list((saved_cursor or {}).get("recent_hashes") or []),
                },
                "rotated": rotated,
                "file_size": size,
            }

        os.lseek(fd, offset, os.SEEK_SET)
        remaining = min(size - offset, max_bytes)
        chunks: List[bytes] = []
        read_total = 0
        while read_total < remaining:
            buf = os.read(fd, min(65536, remaining - read_total))
            if not buf:
                break
            chunks.append(buf)
            read_total += len(buf)
        data = b"".join(chunks)

        # Only consume complete '\n'-terminated lines so partial EOF writes stay unread.
        raw_lines: List[bytes] = []
        pos = 0
        lines_seen = 0
        while lines_seen < max_lines and pos < len(data):
            nl = data.find(b"\n", pos)
            if nl == -1:
                break
            line_bytes = data[pos:nl]
            pos = nl + 1
            lines_seen += 1
            if len(line_bytes) > max_line_bytes:
                line_bytes = line_bytes[:max_line_bytes]
            raw_lines.append(line_bytes)

        return {
            "raw_lines": raw_lines,
            "new_cursor": {
                "inode": inode,
                "file_id": file_id,
                "offset": offset + pos,
                "recent_hashes": list((saved_cursor or {}).get("recent_hashes") or []),
            },
            "rotated": rotated,
            "file_size": size,
        }
    finally:
        os.close(fd)


class LogFileReaderNode(BaseNode):
    """Generic incremental reader for allowlisted local, mounted, and UNC network log files."""

    def _resolve_customer_id(self, inp: NodeInput) -> Optional[str]:
        ctx = inp.context or {}
        user_data = ctx.get("user_data") or {}
        cid = user_data.get("customer_id") if user_data.get("customer_id") is not None else ctx.get("customer_id")
        return str(cid).strip() if cid not in (None, "") else None

    async def _load_cursor(self, key: str, config: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        store = config.get("_cursor_store")
        if store is not None:
            return store.get(key)
        try:
            from app.core.cache import get_redis_client

            client = await get_redis_client()
            if client is not None:
                raw = await client.get(key)
                return json.loads(raw) if raw else None
        except Exception as exc:
            logger.warning("log_reader_redis_get_failed", error=str(exc))
        return _LOCAL_CURSOR_STORE.get(key)

    async def _save_cursor(self, key: str, cursor: Dict[str, Any], config: Dict[str, Any]) -> None:
        store = config.get("_cursor_store")
        if store is not None:
            store[key] = cursor
            return
        try:
            from app.core.cache import get_redis_client

            client = await get_redis_client()
            if client is not None:
                await client.set(key, json.dumps(cursor), ex=_CURSOR_TTL_SECONDS)
                return
        except Exception as exc:
            logger.warning("log_reader_redis_set_failed", error=str(exc))
        _LOCAL_CURSOR_STORE[key] = cursor

    def _error(self, inp: NodeInput, code: int, message: str) -> NodeOutput:
        return NodeOutput(
            trace_id=inp.trace_id,
            data=inp.data,
            status="failure",
            error_code=code,
            error_message=message,
            violations=["log_file_reader_error"],
        )

    async def validate_input(self, inp: NodeInput) -> Optional[NodeOutput]:
        if not self._resolve_customer_id(inp):
            return self._error(inp, 400, "missing_tenant_id: customer_id is required in execution context.")
        return None

    async def execute(self, inp: NodeInput) -> NodeOutput:
        config = inp.config or {}
        raw_data = self.get_input_data(inp)
        data = raw_data if isinstance(raw_data, dict) else {}

        customer_id = self._resolve_customer_id(inp)
        if not customer_id:
            return self._error(inp, 400, "missing_tenant_id: customer_id is required in execution context.")

        ctx = inp.context or {}
        workflow_id = str(ctx.get("workflow_id") or config.get("workflow_id") or "default")
        file_path = str(data.get("file_path") or config.get("file_path") or "").strip()
        if not file_path:
            return self._error(inp, 400, "file_path is required.")

        start_from = str(data.get("start_from") or config.get("start_from") or "end").strip().lower()
        if start_from not in ("end", "beginning"):
            start_from = "end"
        reset_cursor = bool(data.get("reset_cursor") or config.get("reset_cursor", False))
        enforce_tenant_filter = config.get("enforce_tenant_filter", False)
        if isinstance(enforce_tenant_filter, str):
            enforce_tenant_filter = enforce_tenant_filter.strip().lower() not in ("false", "0", "no")
        else:
            enforce_tenant_filter = bool(enforce_tenant_filter)

        max_lines = _clamp_int(data.get("max_lines", config.get("max_lines", 200)), 200, 1, 2000)
        max_bytes = _clamp_int(data.get("max_bytes", config.get("max_bytes", 262144)), 262144, 1024, 5 * 1024 * 1024)
        max_line_bytes = _clamp_int(
            data.get("max_line_bytes", config.get("max_line_bytes", 16384)), 16384, 256, 262144
        )
        allowed_exts = _parse_extensions(config.get("include_extensions"))

        try:
            resolved = _validate_local_path(file_path, _get_allowed_dirs(), allowed_exts)
        except ValueError as exc:
            return self._error(inp, 400, str(exc))

        canonical_source = f"local:{resolved}"
        cursor_key = (
            f"log_cursor:{customer_id}:{workflow_id}:"
            f"{hashlib.sha256(canonical_source.encode('utf-8')).hexdigest()}"
        )
        saved_cursor = None if reset_cursor else await self._load_cursor(cursor_key, config)
        try:
            read_result = await asyncio.to_thread(
                _read_local_chunk,
                resolved,
                saved_cursor,
                start_from,
                max_lines,
                max_bytes,
                max_line_bytes,
            )
        except FileNotFoundError:
            return self._error(inp, 404, f"Log file not found: {resolved.name}")
        except OSError as exc:
            return self._error(inp, 400, f"Unable to read log file safely: {exc.strerror or type(exc).__name__}")

        if read_result["rotated"]:
            logger.warning(
                "log_reader_file_rotated_or_truncated",
                customer_id=customer_id,
                workflow_id=workflow_id,
                source=str(resolved),
            )

        events: List[Dict[str, Any]] = []
        dead_letters: List[Dict[str, Any]] = []
        recent_hashes: List[str] = list(read_result["new_cursor"].get("recent_hashes") or [])
        seen_set = set(recent_hashes)
        deduped = 0
        filtered_out = 0

        for raw_line in read_result["raw_lines"]:
            stripped = raw_line.strip()
            if not stripped:
                continue
            digest = _line_hash(stripped)
            if digest in seen_set:
                deduped += 1
                continue
            seen_set.add(digest)
            recent_hashes.append(digest)
            if len(recent_hashes) > _MAX_RECENT_HASHES:
                dropped = recent_hashes.pop(0)
                seen_set.discard(dropped)

            text = _sanitize_line(stripped.decode("utf-8", errors="replace"))
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                dead_letters.append({"reason": "invalid_json", "raw_preview": text[:200]})
                continue
            if not isinstance(parsed, dict):
                dead_letters.append({"reason": "non_object_json", "raw_preview": text[:200]})
                continue
            if enforce_tenant_filter:
                event_tenant = parsed.get("customer_id")
                if event_tenant is None or str(event_tenant) != customer_id:
                    filtered_out += 1
                    continue
            events.append(parsed)

        new_cursor = dict(read_result["new_cursor"])
        new_cursor["recent_hashes"] = recent_hashes
        await self._save_cursor(cursor_key, new_cursor, config)

        payload = {
            "source_id": str(resolved),
            "events": events,
            "dead_letters": dead_letters,
            "stats": {
                "read_lines": len(read_result["raw_lines"]),
                "emitted": len(events),
                "filtered_out": filtered_out,
                "deduped": deduped,
                "dead_letters": len(dead_letters),
                "rotated": read_result["rotated"],
                "file_size": read_result["file_size"],
            },
            "cursor": {"offset": new_cursor["offset"], "key": cursor_key},
        }
        return NodeOutput(
            trace_id=inp.trace_id,
            data=json.dumps(payload),
            status="success",
            metadata={
                "emitted": len(events),
                "rotated": read_result["rotated"],
                "offset": new_cursor["offset"],
            },
        )
