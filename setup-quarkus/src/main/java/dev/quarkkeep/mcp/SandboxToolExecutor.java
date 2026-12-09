package dev.quarkkeep.mcp;

import jakarta.annotation.PostConstruct;
import jakarta.enterprise.context.ApplicationScoped;
import java.io.IOException;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.LinkOption;
import java.nio.file.Path;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.Optional;
import org.eclipse.microprofile.config.inject.ConfigProperty;

/**
 * Sandboxed workspace tool executor for the {@code fs.*} MCP tools.
 *
 * <p>Milestone 3c turns the deterministic tool stub into a real executor whose only reach is the
 * directory configured through {@code quarkkeep.workspace.dir}
 * ({@code QUARKKEEP_WORKSPACE_DIR}):
 *
 * <ul>
 *   <li><b>Unconfigured (default).</b> The workspace dir is empty or blank, so
 *       {@link #executeTool(String, Map)} returns the exact deterministic stub
 *       {@code {"status": "ok", "tool": <name>, "arguments": <args>}} the gateway has always
 *       produced. Every pre-Milestone-3c test and benchmark therefore keeps passing untouched.</li>
 *   <li><b>Configured.</b> Virtual {@code /workspace/<rel>} paths are mapped onto
 *       {@code <workspace_dir>/<rel>}. Every candidate is collapsed with {@link Path#normalize()}
 *       and then followed with {@link Path#toRealPath()}, and the canonical target is checked
 *       against the resolved workspace root, so neither a {@code /workspace/../etc/passwd}
 *       traversal nor a symlink planted inside the workspace can ever name a file outside the
 *       sandbox. Escapes are rejected with {@code error_code} {@code path_traversal_denied} and
 *       never touch the filesystem.</li>
 * </ul>
 *
 * <p>The executor never raises: filesystem failures are folded into an {@code error} envelope so
 * the guarded loop can hand the reason back to the model instead of collapsing the whole chat
 * completion into a 500. It is deliberately synchronous — it performs short, bounded file I/O —
 * and every caller (the chat loop and the approval endpoint) runs behind a virtual thread, exactly
 * like the SQLite repositories.
 *
 * <p>Mirrors {@code quarkkeep_py.mcp_server.sandbox.SandboxToolExecutor} method for method.
 */
@ApplicationScoped
public class SandboxToolExecutor {

    /** Virtual mount point every sandbox path must live under. */
    public static final String WORKSPACE_MOUNT_PREFIX = "/workspace";

    /**
     * Reads are capped so one tool call can never stream an unbounded file back into a model
     * context window.
     */
    public static final int MAX_READ_BYTES = 64 * 1024;

    public static final String ERROR_PATH_TRAVERSAL_DENIED = "path_traversal_denied";
    public static final String ERROR_FILE_NOT_FOUND = "file_not_found";
    public static final String ERROR_INVALID_ARGUMENTS = "invalid_arguments";
    public static final String ERROR_READ_FAILED = "read_failed";
    public static final String ERROR_WRITE_FAILED = "write_failed";

    public static final String TRAVERSAL_DENIED_REASON = "Path escapes sandbox workspace.";

    private static final String TOOL_READ_FILE = "fs.read_file";
    private static final String TOOL_WRITE_FILE = "fs.write_file";

    private static final String STATUS_OK = "ok";
    private static final String STATUS_ERROR = "error";

    @ConfigProperty(name = "quarkkeep.workspace.dir", defaultValue = "")
    Optional<String> workspaceDirConfig;

    /**
     * The resolved workspace root, or {@code null} when unconfigured. Resolved once at startup so
     * the containment check compares two fully canonical paths, never a symlinked root against a
     * resolved candidate.
     */
    private Path root;

    @PostConstruct
    void initRoot() {
        String configured = workspaceDirConfig == null ? null : workspaceDirConfig.orElse(null);
        this.root = isBlank(configured) ? null : resolveRoot(configured.strip());
    }

    /** {@code true} when a real workspace directory was provided. */
    public boolean isConfigured() {
        return root != null;
    }

    /** The resolved workspace root, or {@code null} when unconfigured. */
    public Path getWorkspaceDir() {
        return root;
    }

    /**
     * Run one policy-allowed tool call and return its JSON-ready result.
     *
     * <p>Never raises: filesystem failures are folded into an {@code error} envelope so the guarded
     * loop can hand the reason back to the model. Unknown tool names fall through to the
     * deterministic stub, so a policy that allows a tool this executor does not implement degrades
     * to the pre-Milestone-3c behaviour instead of failing the guarded loop.
     */
    public Map<String, Object> executeTool(String toolName, Map<String, Object> arguments) {
        Map<String, Object> args = arguments == null ? Map.of() : arguments;
        if (root == null) {
            return stub(toolName, args);
        }
        if (TOOL_READ_FILE.equals(toolName)) {
            return readFile(args);
        }
        if (TOOL_WRITE_FILE.equals(toolName)) {
            return writeFile(args);
        }
        return stub(toolName, args);
    }

    // ------------------------------------------------------------------ //
    // fs.read_file / fs.write_file
    // ------------------------------------------------------------------ //

    private Map<String, Object> readFile(Map<String, Object> arguments) {
        Map<String, Object> pathError = rejectMissingPath(arguments);
        if (pathError != null) {
            return pathError;
        }
        String virtualPath = (String) arguments.get("path");
        Path resolved = resolveInsideSandbox(virtualPath);
        if (resolved == null) {
            return traversalDenied();
        }
        if (!Files.isRegularFile(resolved)) {
            return error(ERROR_FILE_NOT_FOUND, "File not found inside the sandbox workspace: " + virtualPath);
        }

        String content;
        try (InputStream handle = Files.newInputStream(resolved)) {
            // readNBytes caps the read at MAX_READ_BYTES, so one call can never stream an
            // unbounded file into a model context window.
            byte[] raw = handle.readNBytes(MAX_READ_BYTES);
            // The String decoder replaces malformed sequences with U+FFFD, which keeps a
            // binary-ish file readable as text instead of failing the whole tool call on one
            // invalid byte sequence — Python's errors="replace".
            content = new String(raw, StandardCharsets.UTF_8);
        } catch (IOException e) {
            return error(ERROR_READ_FAILED, "Could not read " + virtualPath + ": " + e.getMessage());
        }

        Map<String, Object> result = new LinkedHashMap<>();
        result.put("status", STATUS_OK);
        result.put("tool", TOOL_READ_FILE);
        result.put("path", virtualPath);
        result.put("content", content);
        return result;
    }

    private Map<String, Object> writeFile(Map<String, Object> arguments) {
        Map<String, Object> pathError = rejectMissingPath(arguments);
        if (pathError != null) {
            return pathError;
        }
        String virtualPath = (String) arguments.get("path");
        Path resolved = resolveInsideSandbox(virtualPath);
        if (resolved == null) {
            return traversalDenied();
        }
        Object rawContent = arguments.get("content");
        if (!(rawContent instanceof String content)) {
            return error(ERROR_INVALID_ARGUMENTS, "fs.write_file requires a string 'content' argument.");
        }
        byte[] data = content.getBytes(StandardCharsets.UTF_8);

        try {
            // Every existing ancestor must stay inside the sandbox: the containment check above
            // only proved the leaf path is ours, and a symlinked parent directory would otherwise
            // let a write escape through a link planted inside the workspace.
            if (parentEscapesSandbox(resolved)) {
                return traversalDenied();
            }
            // createDirectories is safe here: the parent is inside the sandbox by the time the
            // containment check passed, so this can only grow the workspace.
            Files.createDirectories(resolved.getParent());
            Files.write(resolved, data);
        } catch (IOException e) {
            return error(ERROR_WRITE_FAILED, "Could not write " + virtualPath + ": " + e.getMessage());
        }

        Map<String, Object> result = new LinkedHashMap<>();
        result.put("status", STATUS_OK);
        result.put("tool", TOOL_WRITE_FILE);
        result.put("path", virtualPath);
        result.put("bytes_written", data.length);
        return result;
    }

    // ------------------------------------------------------------------ //
    // Path containment
    // ------------------------------------------------------------------ //

    /**
     * Map a virtual path onto the sandbox and prove it stays inside.
     *
     * @return the canonical in-sandbox path, or {@code null} when the path is missing, does not
     *     live under {@code /workspace}, or resolves outside the workspace root
     */
    private Path resolveInsideSandbox(String rawPath) {
        Path sandboxRoot = this.root;
        if (sandboxRoot == null) {
            return null;
        }
        if (rawPath == null
                || !(WORKSPACE_MOUNT_PREFIX.equals(rawPath)
                        || rawPath.startsWith(WORKSPACE_MOUNT_PREFIX + "/"))) {
            // Anything outside the mount point (including a sibling directory like /workspacefoo)
            // is not a sandbox path at all.
            return null;
        }

        String relative = rawPath.substring(WORKSPACE_MOUNT_PREFIX.length());
        while (relative.startsWith("/")) {
            relative = relative.substring(1);
        }
        Path candidate = sandboxRoot.resolve(relative).normalize();
        if (!candidate.startsWith(sandboxRoot)) {
            // Covers '..' traversal: the collapsed path simply is not under the root any more.
            return null;
        }
        try {
            // toRealPath() follows every symlink and collapses '..' a second time, so a link
            // inside the workspace pointing at something outside it resolves to a canonical
            // target that is simply not ours.
            Path canonical = candidate.toRealPath();
            return canonical.startsWith(sandboxRoot) ? canonical : null;
        } catch (IOException e) {
            // The target does not exist yet (a write), so the normalized path is the best
            // canonical form available; the parent walk guards the symlink case on write.
            return candidate;
        }
    }

    /**
     * {@code true} when an existing ancestor directory of the candidate resolves outside the
     * sandbox through a symlink.
     */
    private boolean parentEscapesSandbox(Path candidate) {
        Path sandboxRoot = this.root;
        for (Path current = candidate.getParent();
                current != null && current.startsWith(sandboxRoot);
                current = current.getParent()) {
            if (!Files.exists(current, LinkOption.NOFOLLOW_LINKS)) {
                continue;
            }
            try {
                if (!current.toRealPath().startsWith(sandboxRoot)) {
                    return true;
                }
            } catch (IOException e) {
                return true;
            }
        }
        return false;
    }

    /**
     * Guard the {@code path} argument before any mapping is attempted.
     */
    private static Map<String, Object> rejectMissingPath(Map<String, Object> arguments) {
        if (arguments.get("path") instanceof String) {
            return null;
        }
        return error(ERROR_INVALID_ARGUMENTS, "Tool arguments must include a string 'path' argument.");
    }

    private static Map<String, Object> traversalDenied() {
        return error(ERROR_PATH_TRAVERSAL_DENIED, TRAVERSAL_DENIED_REASON);
    }

    private static Map<String, Object> error(String errorCode, String reason) {
        Map<String, Object> result = new LinkedHashMap<>();
        result.put("status", STATUS_ERROR);
        result.put("error_code", errorCode);
        result.put("reason", reason);
        return result;
    }

    /**
     * The deterministic pre-M3c tool result, kept for unknown tools and an unconfigured workspace.
     */
    private static Map<String, Object> stub(String toolName, Map<String, Object> arguments) {
        Map<String, Object> result = new LinkedHashMap<>();
        result.put("status", STATUS_OK);
        result.put("tool", toolName);
        result.put("arguments", arguments);
        return result;
    }

    /**
     * Canonicalize the configured workspace root.
     *
     * <p>A root that does not exist yet degrades to an absolute normalized path instead of failing
     * startup: the executor may still be pointed at a directory the first approved write creates.
     */
    private static Path resolveRoot(String configured) {
        Path candidate = Path.of(configured).toAbsolutePath().normalize();
        try {
            return candidate.toRealPath();
        } catch (IOException e) {
            return candidate;
        }
    }

    private static boolean isBlank(String value) {
        return value == null || value.isBlank();
    }
}
