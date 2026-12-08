"""Local stdio MCP for read-only Google Drive and Docs access."""

import base64
import sys
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

from gdocs import export_document_text, readonly_drive_service
from googleapiclient.errors import HttpError
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

TOKEN_FILE = Path("/srv/remote-server/gdocs-access/token.json")
GOOGLE_DOC = "application/vnd.google-apps.document"
WORKSPACE_PREFIX = "application/vnd.google-apps."
FILE_FIELDS = "id,name,mimeType,size,webViewLink,capabilities(canDownload)"
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False)

mcp = MCPServer("google-drive")


@lru_cache(maxsize=1)
def drive_service():
    return readonly_drive_service(TOKEN_FILE)


class ReadError(ValueError):
    pass


@contextmanager
def drive_request():
    try:
        yield drive_service().files()
    except ReadError:
        raise
    except HttpError as exc:
        raise ReadError(f"Google Drive read failed (HTTP {exc.resp.status}).") from None
    except Exception:  # noqa: BLE001 — do not expose OAuth or HTTP exception details to clients
        raise ReadError(
            "Google Drive read failed; check the local OAuth access and network."
        ) from None


def check_range(offset, limit):
    if offset < 0 or not 1 <= limit <= 12000:
        raise ReadError("Use a nonnegative offset and a limit from 1 to 12000.")


def read(files, file_id, offset, limit, *, doc_only=False):
    check_range(offset, limit)
    metadata = files.get(
        fileId=file_id, fields=FILE_FIELDS, supportsAllDrives=True
    ).execute()
    mime_type = metadata["mimeType"]
    if doc_only and mime_type != GOOGLE_DOC:
        raise ReadError("The ID is not a Google Doc.")
    if not metadata.pop("capabilities", {}).get("canDownload"):
        raise ReadError(
            "Google Drive does not allow downloading or exporting this file."
        )
    if mime_type == GOOGLE_DOC:
        content = export_document_text(files, file_id).decode("utf-8")
        chunk = content[offset : offset + limit]
        size = len(content)
        encoding = "text"
    elif mime_type.startswith(WORKSPACE_PREFIX):
        raise ReadError(
            "This Google Workspace file type is not supported; only Docs can be exported."
        )
    else:
        size = int(metadata["size"])
        length = max(0, min(limit, size - offset))
        data = b""
        if length:
            request = files.get_media(fileId=file_id, supportsAllDrives=True)
            request.headers["Range"] = f"bytes={offset}-{offset + length - 1}"
            data = request.execute()
            if len(data) != length:
                raise ReadError("Drive did not return the requested byte range.")
        chunk = base64.b64encode(data).decode("ascii")
        encoding = "base64"
    return {
        **metadata,
        "encoding": encoding,
        "content": chunk,
        "next_offset": offset + limit if offset + limit < size else None,
    }


@mcp.tool(annotations=READ_ONLY)
def drive_read_doc(doc_id: str, offset: int = 0, limit: int = 2000) -> dict:
    """Read a plain-text excerpt of a Google Doc by ID. Offsets and limits count characters."""
    with drive_request() as files:
        return read(files, doc_id, offset, limit, doc_only=True)


@mcp.tool(annotations=READ_ONLY)
def drive_search(name: str, limit: int = 10, page_token: str = "") -> dict:
    """Search accessible, non-trashed Drive files by name prefix. Returns metadata, not contents."""
    if not name.strip() or not 1 <= limit <= 50:
        raise ReadError("Use a nonempty name prefix and a limit from 1 to 50.")
    escaped = name.replace("\\", "\\\\").replace("'", "\\'")
    with drive_request() as files:
        return files.list(
            q=f"trashed = false and name contains '{escaped}'",
            fields="nextPageToken,files(id,name,mimeType,webViewLink)",
            pageSize=limit,
            pageToken=page_token or None,
            includeItemsFromAllDrives=True,
            supportsAllDrives=True,
        ).execute()


@mcp.tool(annotations=READ_ONLY)
def drive_read_file(file_id: str, offset: int = 0, limit: int = 2000) -> dict:
    """Read a file by Drive ID: Docs as text (character offsets), stored files as base64 (byte offsets)."""
    with drive_request() as files:
        return read(files, file_id, offset, limit)


if __name__ == "__main__":
    if not TOKEN_FILE.is_file():
        sys.exit(f"google-drive MCP: existing OAuth token file not found: {TOKEN_FILE}")
    mcp.run(transport="stdio")
