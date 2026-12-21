import base64
import csv
import io
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from pypdf import PdfReader

from app.core.types.common import NodeInput, NodeOutput
from app.nodes.base import BaseNode

VALID_FORMATS = {"auto", "json", "csv", "pdf"}
DEFAULT_MAX_BYTES = 10 * 1024 * 1024  # 10 MB
HARD_MAX_ROWS = 5000
HARD_MAX_PAGES = 200


def _parse_allowed_dirs(raw: Any) -> List[Path]:
    if not raw:
        return []
    parts = raw if isinstance(raw, list) else str(raw).split(",")
    dirs: List[Path] = []
    for p in parts:
        text = str(p).strip()
        if text:
            dirs.append(Path(text).expanduser().resolve())
    return dirs


def _resolve_safe_file_path(file_path: str, allowed_dirs: List[Path]) -> Path:
    if not allowed_dirs:
        raise PermissionError("Reading from 'file_path' is disabled (allowed_base_dirs is empty).")
    target = Path(file_path).expanduser().resolve()
    for base in allowed_dirs:
        try:
            target.relative_to(base)
            if not target.is_file():
                raise FileNotFoundError(f"File not found: {target.name}")
            return target
        except ValueError:
            continue
    raise PermissionError("file_path is outside allowed_base_dirs.")


def _detect_format(
    requested: str,
    *,
    filename: str = "",
    mime_type: str = "",
    raw_bytes: bytes = b"",
) -> str:
    req = (requested or "auto").strip().lower()
    if req in {"json", "csv", "pdf"}:
        return req
    if req != "auto":
        raise ValueError(f"Unsupported document format: {requested!r}")

    fname = filename.strip().lower()
    mtype = mime_type.strip().lower()
    if fname.endswith(".pdf") or mtype == "application/pdf" or raw_bytes.startswith(b"%PDF"):
        return "pdf"
    if fname.endswith(".csv") or mtype in {"text/csv", "application/csv"}:
        return "csv"
    if fname.endswith(".json") or mtype == "application/json":
        return "json"

    stripped = raw_bytes.lstrip()
    if stripped.startswith((b"{", b"[")):
        return "json"
    return "csv"


class DocumentExtractTool(BaseNode):
    """Extract structured records or text from JSON, CSV, and PDF documents."""

    async def init(self) -> None:
        await super().init()

    async def validate_input(self, inp: NodeInput) -> Optional[NodeOutput]:
        cfg = inp.config or {}
        fmt = str(cfg.get("format") or "auto").strip().lower()
        if fmt not in VALID_FORMATS:
            return self._fail(inp, f"Unsupported format: {fmt!r}.", 400, "invalid_format")
        return None

    async def execute(self, inp: NodeInput) -> NodeOutput:
        cfg = inp.config or {}
        payload = self._parse_input_payload(inp.data)

        fmt_requested = str(payload.get("format") or cfg.get("format") or "auto").strip().lower()
        if fmt_requested not in VALID_FORMATS:
            return self._fail(inp, f"Unsupported format: {fmt_requested!r}.", 400, "invalid_format")

        max_bytes = int(cfg.get("max_bytes") or DEFAULT_MAX_BYTES)
        max_rows = min(max(1, int(cfg.get("max_rows") or 500)), HARD_MAX_ROWS)
        max_pages = min(max(1, int(cfg.get("max_pages") or 50)), HARD_MAX_PAGES)
        delimiter = str(payload.get("csv_delimiter") or cfg.get("csv_delimiter") or ",")
        if len(delimiter) != 1:
            return self._fail(inp, "csv_delimiter must be a single character.", 400, "invalid_delimiter")

        filename = str(payload.get("filename") or "")
        mime_type = str(payload.get("mime_type") or "")

        # Resolve source bytes from either allowlisted file_path or inline content.
        raw_bytes: bytes
        file_path = str(payload.get("file_path") or "").strip()
        if file_path:
            allowed_dirs = _parse_allowed_dirs(cfg.get("allowed_base_dirs"))
            try:
                safe_path = _resolve_safe_file_path(file_path, allowed_dirs)
            except PermissionError as exc:
                return self._fail(inp, str(exc), 403, "file_path_blocked")
            except FileNotFoundError as exc:
                return self._fail(inp, str(exc), 404, "file_not_found")
            if safe_path.stat().st_size > max_bytes:
                return self._fail(inp, f"File exceeds max_bytes limit ({max_bytes}).", 413, "document_too_large")
            raw_bytes = safe_path.read_bytes()
            if not filename:
                filename = safe_path.name
        else:
            raw_content = payload.get("content")
            if raw_content is None or (isinstance(raw_content, str) and not raw_content.strip()):
                return self._fail(inp, "Either 'content' or 'file_path' is required.", 400, "missing_document")
            if bool(payload.get("is_base64", False)):
                try:
                    raw_bytes = base64.b64decode(str(raw_content), validate=True)
                except Exception as exc:
                    return self._fail(inp, f"Invalid base64 content: {exc}", 400, "invalid_base64")
            elif isinstance(raw_content, (dict, list)):
                raw_bytes = json.dumps(raw_content).encode("utf-8")
            else:
                raw_bytes = str(raw_content).encode("utf-8")

        if len(raw_bytes) > max_bytes:
            return self._fail(inp, f"Document exceeds max_bytes limit ({max_bytes}).", 413, "document_too_large")

        try:
            detected_fmt = _detect_format(fmt_requested, filename=filename, mime_type=mime_type, raw_bytes=raw_bytes)
        except ValueError as exc:
            return self._fail(inp, str(exc), 400, "invalid_format")

        try:
            if detected_fmt == "json":
                result = self._extract_json(raw_bytes, max_rows=max_rows)
            elif detected_fmt == "csv":
                result = self._extract_csv(raw_bytes, delimiter=delimiter, max_rows=max_rows)
            else:
                result = self._extract_pdf(raw_bytes, max_pages=max_pages)
        except Exception as exc:
            return self._fail(inp, f"Failed to parse {detected_fmt.upper()} document: {exc}", 400, "parse_error")

        result["format"] = detected_fmt
        result["byte_size"] = len(raw_bytes)

        return NodeOutput(
            trace_id=inp.trace_id,
            data=json.dumps(result),
            status="success",
            metadata={"format": detected_fmt, "byte_size": len(raw_bytes), "truncated": result.get("truncated", False)},
        )

    @staticmethod
    def _extract_json(raw_bytes: bytes, *, max_rows: int) -> Dict[str, Any]:
        parsed = json.loads(raw_bytes.decode("utf-8"))
        if isinstance(parsed, list):
            truncated = len(parsed) > max_rows
            sliced = parsed[:max_rows]
            cols = list(sliced[0].keys()) if (sliced and isinstance(sliced[0], dict)) else []
            return {"records": sliced, "columns": cols, "row_count": len(sliced), "truncated": truncated}
        if isinstance(parsed, dict):
            return {"records": [parsed], "columns": list(parsed.keys()), "row_count": 1, "truncated": False}
        return {"records": [{"value": parsed}], "columns": ["value"], "row_count": 1, "truncated": False}

    @staticmethod
    def _extract_csv(raw_bytes: bytes, *, delimiter: str, max_rows: int) -> Dict[str, Any]:
        text = raw_bytes.decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
        columns = list(reader.fieldnames or [])
        if not columns:
            raise ValueError("CSV document has no header row.")
        records: List[Dict[str, Any]] = []
        truncated = False
        for row in reader:
            if len(records) >= max_rows:
                truncated = True
                break
            records.append(dict(row))
        return {"records": records, "columns": columns, "row_count": len(records), "truncated": truncated}

    @staticmethod
    def _extract_pdf(raw_bytes: bytes, *, max_pages: int) -> Dict[str, Any]:
        reader = PdfReader(io.BytesIO(raw_bytes))
        total_pages = len(reader.pages)
        truncated = total_pages > max_pages
        pages: List[Dict[str, Any]] = []
        text_parts: List[str] = []
        for idx, page in enumerate(reader.pages[:max_pages], start=1):
            page_text = (page.extract_text() or "").strip()
            pages.append({"page": idx, "text": page_text})
            if page_text:
                text_parts.append(page_text)
        return {
            "page_count": len(pages),
            "total_pages": total_pages,
            "pages": pages,
            "text": "\n\n".join(text_parts),
            "truncated": truncated,
        }

    @staticmethod
    def _parse_input_payload(raw_data: str) -> Dict[str, Any]:
        if not raw_data:
            return {}
        try:
            parsed = json.loads(raw_data)
            return parsed if isinstance(parsed, dict) else {"content": raw_data}
        except (json.JSONDecodeError, TypeError):
            return {"content": raw_data}

    @staticmethod
    def _fail(inp: NodeInput, message: str, code: int, violation: str) -> NodeOutput:
        return NodeOutput(
            trace_id=inp.trace_id,
            data=inp.data,
            status="failure",
            error_message=message,
            error_code=code,
            violations=[violation],
        )
