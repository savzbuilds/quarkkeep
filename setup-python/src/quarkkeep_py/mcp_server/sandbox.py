"""Sandboxed workspace tool executor for the ``fs.*`` MCP tools.

Milestone 3c turns the deterministic tool stub into a real executor whose only
reach is the directory configured through ``QUARKKEEP_WORKSPACE_DIR``:

* **Unconfigured (default).** ``workspace_dir`` is ``None`` or blank, so
  :meth:`SandboxToolExecutor.execute_tool` returns the exact deterministic stub
  ``{"status": "ok", "tool": <name>, "arguments": <args>}`` the gateway has
  always produced. Every pre-Milestone-3c test and benchmark therefore keeps
  passing untouched.
* **Configured.** Virtual ``/workspace/<rel>`` paths are mapped onto
  ``<workspace_dir>/<rel>``. Every candidate is run through :meth:`Path.resolve`
  (collapsing ``..`` segments and following symlinks) and then checked with
  :meth:`Path.is_relative_to` against the resolved workspace root, so neither a
  ``/workspace/../etc/passwd`` traversal nor a symlink planted inside the
  workspace can ever name a file outside the sandbox. Escapes are rejected with
  ``error_code`` ``path_traversal_denied`` and never touch the filesystem.

The executor is deliberately synchronous: it performs short, bounded file I/O,
and both async callers (the chat loop and the approval endpoint) wrap it in
:func:`asyncio.to_thread`, exactly like the SQLite repositories.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

#: Virtual mount point every sandbox path must live under.
WORKSPACE_MOUNT_PREFIX = "/workspace"

#: Reads are capped so one tool call can never stream an unbounded file back
#: into a model context window.
MAX_READ_BYTES = 64 * 1024

ERROR_PATH_TRAVERSAL_DENIED = "path_traversal_denied"
ERROR_FILE_NOT_FOUND = "file_not_found"
ERROR_INVALID_ARGUMENTS = "invalid_arguments"
ERROR_READ_FAILED = "read_failed"
ERROR_WRITE_FAILED = "write_failed"

TRAVERSAL_DENIED_REASON = "Path escapes sandbox workspace."


class SandboxToolExecutor:
    """Executes ``fs.read_file`` / ``fs.write_file`` inside one workspace root.

    Unknown tool names fall through to the deterministic stub, so a policy that
    allows a tool this executor does not implement degrades to the pre-M3c
    behaviour instead of failing the guarded loop.
    """

    def __init__(
        self,
        workspace_dir: Path | str | None = None,
        *,
        max_read_bytes: int = MAX_READ_BYTES,
    ) -> None:
        self._max_read_bytes = max_read_bytes
        self._root: Path | None = None
        if workspace_dir is not None and str(workspace_dir).strip():
            # Resolve once at construction so the containment check compares two
            # fully canonical paths, never a symlinked root against a resolved
            # candidate.
            self._root = Path(workspace_dir).resolve()

    @property
    def is_configured(self) -> bool:
        """``True`` when a real workspace directory was provided."""
        return self._root is not None

    @property
    def workspace_dir(self) -> Path | None:
        """The resolved workspace root, or ``None`` when unconfigured."""
        return self._root

    def execute_tool(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Run one policy-allowed tool call and return its JSON-ready result.

        Never raises: filesystem failures are folded into an ``error`` envelope
        so the guarded loop can hand the reason back to the model instead of
        collapsing the whole chat completion into a 500.
        """
        if self._root is None:
            return self._stub(tool_name, arguments)
        if tool_name == "fs.read_file":
            return self._read_file(arguments)
        if tool_name == "fs.write_file":
            return self._write_file(arguments)
        return self._stub(tool_name, arguments)

    # ------------------------------------------------------------------ #
    # fs.read_file / fs.write_file
    # ------------------------------------------------------------------ #

    def _read_file(self, arguments: dict[str, Any]) -> dict[str, Any]:
        path_error = self._reject_missing_path(arguments)
        if path_error is not None:
            return path_error
        virtual_path, resolved, error = self._resolve(arguments["path"])
        if error is not None:
            return error
        assert resolved is not None
        if not resolved.is_file():
            return {
                "status": "error",
                "error_code": ERROR_FILE_NOT_FOUND,
                "reason": f"File not found inside the sandbox workspace: {virtual_path}",
            }
        try:
            with resolved.open("rb") as handle:
                raw = handle.read(self._max_read_bytes)
        except OSError as exc:
            return {
                "status": "error",
                "error_code": ERROR_READ_FAILED,
                "reason": f"Could not read {virtual_path}: {exc}",
            }
        # errors="replace" keeps a binary-ish file readable as text instead of
        # failing the whole tool call on one invalid byte sequence.
        content = raw.decode("utf-8", errors="replace")
        return {
            "status": "ok",
            "tool": "fs.read_file",
            "path": virtual_path,
            "content": content,
        }

    def _write_file(self, arguments: dict[str, Any]) -> dict[str, Any]:
        path_error = self._reject_missing_path(arguments)
        if path_error is not None:
            return path_error
        virtual_path, resolved, error = self._resolve(arguments["path"])
        if error is not None:
            return error
        assert resolved is not None
        content = arguments.get("content")
        if not isinstance(content, str):
            return {
                "status": "error",
                "error_code": ERROR_INVALID_ARGUMENTS,
                "reason": "fs.write_file requires a string 'content' argument.",
            }
        data = content.encode("utf-8")
        try:
            # mkdir is safe here: the parent is inside the sandbox by the time
            # the containment check passed, so this can only grow the workspace.
            resolved.parent.mkdir(parents=True, exist_ok=True)
            resolved.write_bytes(data)
        except OSError as exc:
            return {
                "status": "error",
                "error_code": ERROR_WRITE_FAILED,
                "reason": f"Could not write {virtual_path}: {exc}",
            }
        return {
            "status": "ok",
            "tool": "fs.write_file",
            "path": virtual_path,
            "bytes_written": len(data),
        }

    # ------------------------------------------------------------------ #
    # Path containment
    # ------------------------------------------------------------------ #

    def _resolve(
        self, raw_path: Any
    ) -> tuple[str | None, Path | None, dict[str, Any] | None]:
        """Map a virtual path onto the sandbox and prove it stays inside.

        Returns ``(virtual_path, resolved_path, None)`` on success, or
        ``(None, None, error_envelope)`` when the path is missing, does not
        live under ``/workspace``, or resolves outside the workspace root.
        """
        root = self._root
        assert root is not None
        if not isinstance(raw_path, str) or not (
            raw_path == WORKSPACE_MOUNT_PREFIX
            or raw_path.startswith(f"{WORKSPACE_MOUNT_PREFIX}/")
        ):
            # Anything outside the mount point (including a sibling directory
            # like /workspacefoo) is not a sandbox path at all.
            return None, None, self._traversal_denied()

        relative = raw_path[len(WORKSPACE_MOUNT_PREFIX):].lstrip("/")
        candidate = (root / relative).resolve()
        if not candidate.is_relative_to(root):
            # Covers both '..' traversal and a symlink inside the workspace
            # pointing at something outside it: resolve() already followed the
            # link, so the canonical target simply is not ours.
            return None, None, self._traversal_denied()
        return raw_path, candidate, None

    @staticmethod
    def _reject_missing_path(arguments: dict[str, Any]) -> dict[str, Any] | None:
        """Guard the ``path`` argument before any mapping is attempted."""
        if isinstance(arguments.get("path"), str):
            return None
        return {
            "status": "error",
            "error_code": ERROR_INVALID_ARGUMENTS,
            "reason": "Tool arguments must include a string 'path' argument.",
        }

    @staticmethod
    def _traversal_denied() -> dict[str, Any]:
        return {
            "status": "error",
            "error_code": ERROR_PATH_TRAVERSAL_DENIED,
            "reason": TRAVERSAL_DENIED_REASON,
        }

    @staticmethod
    def _stub(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """The deterministic pre-M3c tool result, kept for unknown tools."""
        return {
            "status": "ok",
            "tool": tool_name,
            "arguments": arguments,
        }
