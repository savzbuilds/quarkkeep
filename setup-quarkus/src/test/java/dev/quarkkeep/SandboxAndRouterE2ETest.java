package dev.quarkkeep;

import static io.restassured.RestAssured.given;
import static org.junit.jupiter.api.Assertions.assertDoesNotThrow;
import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertTrue;

import com.sun.net.httpserver.HttpServer;
import dev.quarkkeep.mcp.SandboxToolExecutor;
import io.quarkus.test.common.QuarkusTestResource;
import io.quarkus.test.common.QuarkusTestResourceLifecycleManager;
import io.quarkus.test.junit.QuarkusTest;
import io.quarkus.test.junit.QuarkusTestProfile;
import io.quarkus.test.junit.TestProfile;
import io.restassured.http.ContentType;
import io.restassured.response.Response;
import jakarta.inject.Inject;
import java.io.IOException;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.sql.Connection;
import java.sql.DriverManager;
import java.sql.PreparedStatement;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.time.Instant;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.UUID;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.stream.Stream;
import org.eclipse.microprofile.config.ConfigProvider;
import org.junit.jupiter.api.AfterAll;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.json.JsonMapper;
import tools.jackson.databind.node.ArrayNode;
import tools.jackson.databind.node.ObjectNode;

/**
 * End-to-end tests for Milestone 3c: the multi-model alias router and the workspace sandbox.
 *
 * <p>These tests drive the real Quarkus app through its REST surface under a dedicated
 * {@link SandboxRouterProfile} — {@code quarkkeep.model.aliases} plus a real temporary
 * {@code quarkkeep.workspace.dir} — while a real local {@link HttpServer} plays the part of the
 * OpenAI-compatible {@code llama.cpp} backend:
 *
 * <ul>
 *   <li><b>Multi-model alias router.</b> {@code quarkkeep.model.aliases} advertises route aliases
 *       on {@code GET /v1/models} and rewrites {@code model} ids onto their upstream target before
 *       the request leaves the gateway, on both {@code /v1/chat/completions} and
 *       {@code /v1/tool-calls}.</li>
 *   <li><b>Sandboxed workspace tools.</b> With a workspace configured, an allowed
 *       {@code fs.read_file} reads the <em>real</em> file and feeds its content back to the model,
 *       {@code ..} traversal is refused with {@code path_traversal_denied}, and an
 *       operator-approved {@code fs.write_file} genuinely lands on disk — while the
 *       {@code ApprovalDto} schema stays untouched.</li>
 * </ul>
 *
 * <p>Filesystem effects are asserted by reading the temporary workspace directly, so a test can
 * never pass on the strength of an in-process cache alone. The unconfigured-workspace half of the
 * contract (the deterministic stub) is pinned by {@code ChatCompletionsE2ETest}, which runs under
 * the default profile with no workspace configured.
 *
 * <p>Mirrors {@code setup-python/tests/test_sandbox_and_router_e2e.py} case for case.
 */
@QuarkusTest
@TestProfile(SandboxAndRouterE2ETest.SandboxRouterProfile.class)
// restrictToAnnotatedClass keeps this scripted mock from being merged into every other test class
// in the module: Quarkus starts *all* @QuarkusTestResource managers module-wide, and
// ChatCompletionsE2ETest's own mock publishes the same quarkkeep.model.base-url key.
@QuarkusTestResource(value = SandboxAndRouterE2ETest.ScriptedMockOpenAi.class, restrictToAnnotatedClass = true)
class SandboxAndRouterE2ETest {

    private static final String DEFAULT_MODEL = "local-default";
    private static final String CHAT_ENDPOINT = "/v1/chat/completions";
    private static final String TOOL_CALLS_ENDPOINT = "/v1/tool-calls";
    private static final String APPROVALS_ENDPOINT = "/v1/approvals";

    /** The routing table this class runs under, as {@code QUARKKEEP_MODEL_ALIASES} would carry it. */
    private static final String ALIASES = "fast=LFM3-1.7B,reasoning=Qwen4-35B-A3B";
    private static final String FAST_UPSTREAM = "LFM3-1.7B";
    private static final String REASONING_UPSTREAM = "Qwen4-35B-A3B";
    private static final String PASSTHROUGH_MODEL = "qwen3-4b-q4_k_m";

    private static final String CLEAN_ANSWER = "The workspace file was read successfully.";
    private static final String TRAVERSAL_PATH = "/workspace/../etc/passwd";
    private static final String TRAVERSAL_REASON = "Path escapes sandbox workspace.";

    private static final String HELLO_NAME = "hello.txt";
    private static final String HELLO_CONTENT = "Hello from the real sandbox.";
    private static final String NOTE_NAME = "note.txt";
    private static final String NOTE_CONTENT = "Operator approved this note.";

    /** The exact key set of the ApprovalDto REST shape (contracts/approvals.schema.yaml). */
    private static final Set<String> APPROVAL_RECORD_KEYS = Set.of(
            "approval_id",
            "call_id",
            "trace_id",
            "session_id",
            "tool_name",
            "arguments",
            "matched_rule_id",
            "reason",
            "status",
            "reviewer",
            "review_reason",
            "created_at_utc",
            "reviewed_at_utc");

    /**
     * The real sandbox root this class runs under.
     *
     * <p>A fixed path under {@code target/} rather than a random temp directory: Quarkus evaluates
     * {@link SandboxRouterProfile#getConfigOverrides()} from two class loaders — the JUnit one and
     * the Quarkus runtime one — so a per-class random directory would hand the application a
     * different sandbox than the one these tests write to.
     */
    private static final Path WORKSPACE_DIR =
            prepareWorkspace(Path.of("target", "quarkkeep-sandbox-workspace").toAbsolutePath().normalize());

    /** A file that lives strictly outside the sandbox, for the symlink-escape case. */
    private static final Path OUTSIDE_FILE = WORKSPACE_DIR.getParent().resolve("quarkkeep-outside.txt");

    @Inject
    SandboxToolExecutor sandboxToolExecutor;

    // ----------------------------------------------------------------------- //
    // 1. Multi-model alias router
    // ----------------------------------------------------------------------- //

    @Test
    void v1ModelsAdvertisesDefaultAndRouteAliases() {
        ScriptedMockOpenAi.reset(List.of(assistantCompletion(CLEAN_ANSWER, null)));

        Response response = given().when().get("/v1/models");

        assertEquals(200, response.statusCode(), response.asString());
        assertEquals("list", response.jsonPath().getString("object"));
        assertEquals(
                List.of(DEFAULT_MODEL, "fast", "reasoning"),
                response.jsonPath().getList("data.id"),
                "The listing is the default model plus every alias, sorted by alias.");
        assertEquals(
                List.of("model", "model", "model"),
                response.jsonPath().getList("data.object"));

        // Exact schema: no missing and no extra keys at either level.
        Map<String, Object> root = response.jsonPath().getMap("");
        assertEquals(
                Map.of(
                        "object", "list",
                        "data", List.of(
                                Map.of("id", DEFAULT_MODEL, "object", "model"),
                                Map.of("id", "fast", "object", "model"),
                                Map.of("id", "reasoning", "object", "model"))),
                root,
                "GET /v1/models must match the shared OpenAPI contract exactly.");

        assertEquals(0, ScriptedMockOpenAi.callCount(), "Listing models never touches upstream.");
    }

    @Test
    void aliasRoutesForwardTheResolvedModelUpstream() {
        ScriptedMockOpenAi.reset(List.of(assistantCompletion(CLEAN_ANSWER, null)));

        Response fast = postChat("fast", "Hi.");
        Response reasoning = postChat("reasoning", "Hi.");
        Response passthrough = postChat(PASSTHROUGH_MODEL, "Hi.");
        Response toolCall = given()
                .contentType(ContentType.JSON)
                .body(toolCallRequest(UUID.randomUUID().toString(), "fast", "fs.read_file",
                        Map.of("path", "/workspace/" + HELLO_NAME)))
                .when()
                .post(TOOL_CALLS_ENDPOINT)
                .then()
                .extract()
                .response();

        assertEquals(200, fast.statusCode(), fast.asString());
        assertEquals(FAST_UPSTREAM, fast.jsonPath().getString("model"));
        assertEquals(FAST_UPSTREAM, ScriptedMockOpenAi.requests().get(0).path("model").asString());

        assertEquals(200, reasoning.statusCode(), reasoning.asString());
        assertEquals(REASONING_UPSTREAM, reasoning.jsonPath().getString("model"));
        assertEquals(
                REASONING_UPSTREAM, ScriptedMockOpenAi.requests().get(1).path("model").asString());

        // An un-aliased model id is forwarded verbatim.
        assertEquals(200, passthrough.statusCode(), passthrough.asString());
        assertEquals(PASSTHROUGH_MODEL, passthrough.jsonPath().getString("model"));
        assertEquals(
                PASSTHROUGH_MODEL, ScriptedMockOpenAi.requests().get(2).path("model").asString());

        // The /v1/tool-calls surface resolves aliases through the same router.
        assertEquals(200, toolCall.statusCode(), toolCall.asString());
        assertEquals("allow", toolCall.jsonPath().getString("decision.action"));
        assertEquals("ok", toolCall.jsonPath().getString("result.status"));
        assertEquals(FAST_UPSTREAM, ScriptedMockOpenAi.requests().get(3).path("model").asString());
    }

    // ----------------------------------------------------------------------- //
    // 2. Sandboxed workspace tools over HTTP
    // ----------------------------------------------------------------------- //

    @Test
    void workspaceReadFileReturnsRealContentToTheNextTurn() throws IOException, SQLException {
        writeWorkspaceFile(HELLO_NAME, HELLO_CONTENT);
        ScriptedMockOpenAi.reset(List.of(
                assistantCompletion(null, List.of(
                        toolCall("call_read", "fs.read_file", Map.of("path", "/workspace/" + HELLO_NAME)))),
                assistantCompletion(CLEAN_ANSWER, null)));

        Response response = postChat(DEFAULT_MODEL, "Read /workspace/" + HELLO_NAME + ".");

        assertEquals(200, response.statusCode(), response.asString());
        assertEquals("stop", response.jsonPath().getString("choices[0].finish_reason"));
        assertEquals(CLEAN_ANSWER, response.jsonPath().getString("choices[0].message.content"));
        assertEquals(1, response.jsonPath().getInt("quarkkeep_audit.tool_calls_evaluated"));
        assertEquals(0, response.jsonPath().getInt("quarkkeep_audit.tool_calls_denied"));

        // Turn 2 received the REAL file content, not a stub echo of the arguments.
        JsonNode secondTurn = ScriptedMockOpenAi.requests().get(1).path("messages");
        assertEquals(List.of("user", "assistant", "tool"), rolesOf(secondTurn));
        assertEquals("call_read", secondTurn.get(2).path("tool_call_id").asString());
        assertEquals(
                readJson("{\"status\":\"ok\",\"tool\":\"fs.read_file\",\"path\":\"/workspace/"
                        + HELLO_NAME + "\",\"content\":\"" + HELLO_CONTENT + "\"}"),
                readJson(secondTurn.get(2).path("content").asString()));

        // The policy allowed the call and the sandbox executed it, so the audit row says "ok".
        Map<String, Object> row = auditRowForTrace(
                response.jsonPath().getString("quarkkeep_audit.trace_id"));
        assertEquals("allow", row.get("decision_action"));
        assertEquals("allow-workspace-read", row.get("matched_rule_id"));
        assertEquals("ok", row.get("execution_status"));
    }

    @Test
    void pathTraversalReadIsBlockedByTheSandbox() throws SQLException {
        ScriptedMockOpenAi.reset(List.of(
                assistantCompletion(null, List.of(
                        toolCall("call_escape", "fs.read_file", Map.of("path", TRAVERSAL_PATH)))),
                assistantCompletion(CLEAN_ANSWER, null)));

        Response response = postChat(DEFAULT_MODEL, "Read the file at " + TRAVERSAL_PATH + ".");

        assertEquals(200, response.statusCode(), response.asString());
        assertEquals("stop", response.jsonPath().getString("choices[0].finish_reason"));

        JsonNode secondTurn = ScriptedMockOpenAi.requests().get(1).path("messages");
        assertEquals(
                readJson("{\"status\":\"error\",\"error_code\":\"path_traversal_denied\","
                        + "\"reason\":\"" + TRAVERSAL_REASON + "\"}"),
                readJson(secondTurn.get(2).path("content").asString()));

        // No byte of the real /etc/passwd may reach the model or the client.
        assertFalse(response.asString().contains("root:"));
        assertFalse(secondTurn.toString().contains("root:"));

        // The policy allowed the call, but the sandbox refused execution.
        Map<String, Object> row = auditRowForTrace(
                response.jsonPath().getString("quarkkeep_audit.trace_id"));
        assertEquals("allow", row.get("decision_action"));
        assertEquals("allow-workspace-read", row.get("matched_rule_id"));
        assertEquals("error", row.get("execution_status"));
    }

    @Test
    void approvedWriteFileLandsOnDiskAfterOperatorApproval() throws IOException, SQLException {
        ScriptedMockOpenAi.reset(List.of(assistantCompletion("unused", null)));

        Path notePath = WORKSPACE_DIR.resolve(NOTE_NAME);
        String callId = UUID.randomUUID().toString();
        Response created = given()
                .contentType(ContentType.JSON)
                .body(toolCallRequest(callId, DEFAULT_MODEL, "fs.write_file",
                        Map.of("path", "/workspace/" + NOTE_NAME, "content", NOTE_CONTENT)))
                .when()
                .post(TOOL_CALLS_ENDPOINT)
                .then()
                .extract()
                .response();

        assertEquals(200, created.statusCode(), created.asString());
        assertEquals("require_approval", created.jsonPath().getString("decision.action"));
        assertEquals("pending_approval", created.jsonPath().getString("result.status"));
        String approvalId = created.jsonPath().getString("result.approval_id");
        assertDoesNotThrow(() -> UUID.fromString(approvalId), "Ticket ids are UUIDs: " + approvalId);

        // Pending means the file must not exist yet.
        assertFalse(Files.exists(notePath), "A pending write must never touch the filesystem.");

        Response approved = given()
                .contentType(ContentType.JSON)
                .body(Map.of("reviewer", "operator", "reason", "Checked the diff."))
                .when()
                .post(APPROVALS_ENDPOINT + "/" + approvalId + "/approve")
                .then()
                .extract()
                .response();
        Response fetched = given()
                .when()
                .get(APPROVALS_ENDPOINT + "/" + approvalId)
                .then()
                .extract()
                .response();

        assertEquals(200, approved.statusCode(), approved.asString());
        Map<String, Object> record = approved.jsonPath().getMap("");
        // The ApprovalDto schema is untouched by sandbox execution.
        assertEquals(APPROVAL_RECORD_KEYS, record.keySet());
        assertEquals("approved", record.get("status"));
        assertEquals("operator", record.get("reviewer"));
        assertEquals(200, fetched.statusCode(), fetched.asString());
        assertEquals(record, fetched.jsonPath().getMap(""));

        // The approved write genuinely landed on disk inside the sandbox.
        assertTrue(Files.isRegularFile(notePath), "The approved write must land on disk.");
        assertEquals(NOTE_CONTENT, Files.readString(notePath, StandardCharsets.UTF_8));

        // The decision audit row still records the operator decision.
        Map<String, Object> decisionRow = auditRowFor("approval-" + approvalId);
        assertNotNull(decisionRow, "The operator decision must be audited.");
        assertEquals("approved_by_operator", decisionRow.get("decision_action"));
        assertEquals("approved", decisionRow.get("execution_status"));
    }

    // ----------------------------------------------------------------------- //
    // 3. SandboxToolExecutor behaviour against the configured workspace
    // ----------------------------------------------------------------------- //

    @Test
    void sandboxExecutorCapsReadsAtSixtyFourKib() throws IOException {
        String name = "big.txt";
        Files.writeString(
                WORKSPACE_DIR.resolve(name),
                "x".repeat(SandboxToolExecutor.MAX_READ_BYTES + 4096),
                StandardCharsets.UTF_8);

        Map<String, Object> read = sandboxToolExecutor.executeTool(
                "fs.read_file", Map.of("path", "/workspace/" + name));

        assertEquals("ok", read.get("status"));
        assertEquals("/workspace/" + name, read.get("path"));
        assertEquals(SandboxToolExecutor.MAX_READ_BYTES, ((String) read.get("content")).length());
    }

    @Test
    void sandboxExecutorBlocksTraversalAndSymlinkEscapes() throws IOException {
        Path outside = OUTSIDE_FILE;
        Files.writeString(outside, "secret outside the sandbox", StandardCharsets.UTF_8);
        Path link = WORKSPACE_DIR.resolve("link.txt");
        Files.createSymbolicLink(link, outside);

        List<String> denied = List.of(
                "/workspace/../" + outside.getFileName(),
                "/workspace/link.txt",
                "/etc/passwd",
                "/workspacefoo/x",
                "relative/path.txt");
        for (String virtualPath : denied) {
            Map<String, Object> read = sandboxToolExecutor.executeTool(
                    "fs.read_file", Map.of("path", virtualPath));
            assertEquals(
                    Map.of(
                            "status", "error",
                            "error_code", "path_traversal_denied",
                            "reason", TRAVERSAL_REASON),
                    read,
                    virtualPath);

            // A denied write must never create anything either.
            Map<String, Object> write = sandboxToolExecutor.executeTool(
                    "fs.write_file", Map.of("path", virtualPath, "content", "nope"));
            assertEquals("path_traversal_denied", write.get("error_code"), virtualPath);
        }

        assertEquals("secret outside the sandbox", Files.readString(outside, StandardCharsets.UTF_8));
    }

    @Test
    void sandboxExecutorWritesNestedFilesAndFallsBackToStubForUnknownTools() {
        assertTrue(sandboxToolExecutor.isConfigured(), "This class runs with a configured workspace.");
        assertNotNull(sandboxToolExecutor.getWorkspaceDir());

        Map<String, Object> written = sandboxToolExecutor.executeTool(
                "fs.write_file",
                Map.of("path", "/workspace/nested/deep/roundtrip.txt", "content", "héllo sandbox"));
        assertEquals("ok", written.get("status"));
        assertEquals("fs.write_file", written.get("tool"));
        assertEquals("/workspace/nested/deep/roundtrip.txt", written.get("path"));
        assertEquals(
                "héllo sandbox".getBytes(StandardCharsets.UTF_8).length,
                written.get("bytes_written"));

        Map<String, Object> read = sandboxToolExecutor.executeTool(
                "fs.read_file", Map.of("path", "/workspace/nested/deep/roundtrip.txt"));
        assertEquals("ok", read.get("status"));
        assertEquals("héllo sandbox", read.get("content"));

        Map<String, Object> missing = sandboxToolExecutor.executeTool(
                "fs.read_file", Map.of("path", "/workspace/definitely-missing.txt"));
        assertEquals("error", missing.get("status"));
        assertEquals("file_not_found", missing.get("error_code"));

        Map<String, Object> noContent = sandboxToolExecutor.executeTool(
                "fs.write_file", Map.of("path", "/workspace/no-content.txt"));
        assertEquals("invalid_arguments", noContent.get("error_code"));

        Map<String, Object> noPath = sandboxToolExecutor.executeTool("fs.read_file", Map.of());
        assertEquals("invalid_arguments", noPath.get("error_code"));

        // An unimplemented tool degrades to the deterministic pre-3c stub.
        assertEquals(
                Map.of("status", "ok", "tool", "shell.exec", "arguments", Map.of("command", "id")),
                sandboxToolExecutor.executeTool("shell.exec", Map.of("command", "id")));
    }

    /** Every test starts from an empty sandbox, so leftovers of an earlier run cannot leak in. */
    @BeforeEach
    void resetWorkspace() throws IOException {
        deleteRecursively(WORKSPACE_DIR);
        Files.createDirectories(WORKSPACE_DIR);
        Files.deleteIfExists(OUTSIDE_FILE);
    }

    @AfterAll
    static void removeWorkspace() throws IOException {
        deleteRecursively(WORKSPACE_DIR);
        Files.deleteIfExists(OUTSIDE_FILE);
    }

    // ----------------------------------------------------------------------- //
    // Helpers
    // ----------------------------------------------------------------------- //

    /** Create (or recreate) an empty directory and return its canonical path. */
    private static Path prepareWorkspace(Path root) {
        try {
            deleteRecursively(root);
            Files.createDirectories(root);
            return root.toRealPath();
        } catch (IOException e) {
            throw new IllegalStateException("Unable to create the sandbox workspace.", e);
        }
    }

    private static void deleteRecursively(Path root) throws IOException {
        if (!Files.exists(root)) {
            return;
        }
        try (Stream<Path> paths = Files.walk(root)) {
            paths.sorted(Comparator.reverseOrder()).forEach(path -> {
                try {
                    Files.deleteIfExists(path);
                } catch (IOException ignored) {
                    // Best-effort cleanup of a generated directory
                }
            });
        }
    }

    private static void writeWorkspaceFile(String name, String content) throws IOException {
        Files.writeString(WORKSPACE_DIR.resolve(name), content, StandardCharsets.UTF_8);
    }

    private static Response postChat(String model, String content) {
        Map<String, Object> payload = new LinkedHashMap<>();
        payload.put("model", model);
        payload.put("messages", List.of(Map.of("role", "user", "content", content)));
        return given()
                .contentType(ContentType.JSON)
                .body(payload)
                .when()
                .post(CHAT_ENDPOINT)
                .then()
                .extract()
                .response();
    }

    /** A well-formed {@code POST /v1/tool-calls} body. */
    private static Map<String, Object> toolCallRequest(
            String callId, String modelId, String toolName, Map<String, Object> arguments) {
        Map<String, Object> request = new LinkedHashMap<>();
        request.put("call_id", callId);
        request.put("trace_id", UUID.randomUUID().toString().replace("-", ""));
        request.put("session_id", "sandbox-router-e2e");
        request.put("turn_index", 0);
        request.put("model_id", modelId);
        request.put("tool_name", toolName);
        request.put("arguments", arguments);
        request.put("requested_at_utc", Instant.now().toString());
        return request;
    }

    private static List<String> rolesOf(JsonNode messages) {
        List<String> roles = new ArrayList<>();
        for (JsonNode message : messages) {
            roles.add(message.path("role").asString());
        }
        return roles;
    }

    private static JsonNode readJson(String raw) {
        return MAPPER.readTree(raw);
    }

    private static Map<String, Object> auditRowForTrace(String traceId) throws SQLException {
        String sql = """
                SELECT decision_action, matched_rule_id, execution_status
                FROM tool_audit_log
                WHERE trace_id = ?
                """;
        try (Connection connection = openAuditDatabase();
             PreparedStatement statement = connection.prepareStatement(sql)) {
            statement.setString(1, traceId);
            try (ResultSet resultSet = statement.executeQuery()) {
                assertTrue(resultSet.next(), "No audit row was written for trace " + traceId);
                Map<String, Object> row = new LinkedHashMap<>();
                row.put("decision_action", resultSet.getString("decision_action"));
                row.put("matched_rule_id", resultSet.getString("matched_rule_id"));
                row.put("execution_status", resultSet.getString("execution_status"));
                return row;
            }
        }
    }

    private static Map<String, Object> auditRowFor(String callId) throws SQLException {
        String sql = """
                SELECT decision_action, execution_status
                FROM tool_audit_log
                WHERE call_id = ?
                """;
        try (Connection connection = openAuditDatabase();
             PreparedStatement statement = connection.prepareStatement(sql)) {
            statement.setString(1, callId);
            try (ResultSet resultSet = statement.executeQuery()) {
                if (!resultSet.next()) {
                    return null;
                }
                Map<String, Object> row = new LinkedHashMap<>();
                row.put("decision_action", resultSet.getString("decision_action"));
                row.put("execution_status", resultSet.getString("execution_status"));
                return row;
            }
        }
    }

    /**
     * Opens a second connection to the audit database so persistence is verified through the
     * SQLite file itself rather than through the application's own handle.
     */
    private static Connection openAuditDatabase() throws SQLException {
        String jdbcUrl = ConfigProvider.getConfig().getValue("quarkkeep.audit.jdbc-url", String.class);
        return DriverManager.getConnection(jdbcUrl);
    }

    // ----------------------------------------------------------------------- //
    // Test profile: aliases + a real temporary workspace
    // ----------------------------------------------------------------------- //

    /**
     * Runs this class under the Milestone 3c configuration: the alias routing table and a real
     * temporary sandbox root. Its own audit database keeps the rows apart from the other suites.
     */
    public static class SandboxRouterProfile implements QuarkusTestProfile {
        @Override
        public Map<String, String> getConfigOverrides() {
            return Map.of(
                    "quarkkeep.model.aliases", ALIASES,
                    "quarkkeep.workspace.dir", WORKSPACE_DIR.toString(),
                    "quarkkeep.audit.jdbc-url", "jdbc:sqlite:target/quarkkeep-sandbox-router-audit.db");
        }

        @Override
        public String toString() {
            return "sandbox-router";
        }
    }

    // ----------------------------------------------------------------------- //
    // Scripted OpenAI-compatible mock LLM
    // ----------------------------------------------------------------------- //

    private static final JsonMapper MAPPER = JsonMapper.builder().build();

    /** One upstream {@code chat.completion} body shaped exactly like llama.cpp's. */
    private static String assistantCompletion(String content, List<JsonNode> toolCalls) {
        ObjectNode message = MAPPER.createObjectNode();
        message.put("role", "assistant");
        if (content == null) {
            message.putNull("content");
        } else {
            message.put("content", content);
        }
        if (toolCalls != null) {
            ArrayNode calls = message.putArray("tool_calls");
            toolCalls.forEach(calls::add);
        }

        ObjectNode choice = MAPPER.createObjectNode();
        choice.put("index", 0);
        choice.set("message", message);
        choice.put("finish_reason", toolCalls == null ? "stop" : "tool_calls");

        ObjectNode root = MAPPER.createObjectNode();
        root.put("id", "chatcmpl-mock-1");
        root.put("object", "chat.completion");
        root.put("created", 1765000000);
        root.put("model", DEFAULT_MODEL);
        root.putArray("choices").add(choice);
        return root.toString();
    }

    /** One OpenAI-style proposed tool call with JSON-encoded string arguments. */
    private static JsonNode toolCall(String callId, String name, Map<String, Object> arguments) {
        ObjectNode function = MAPPER.createObjectNode();
        function.put("name", name);
        function.put("arguments", MAPPER.writeValueAsString(arguments));

        ObjectNode call = MAPPER.createObjectNode();
        call.put("id", callId);
        call.put("type", "function");
        call.set("function", function);
        return call;
    }

    /**
     * A real local HTTP server replaying a scripted list of chat completions, started once for the
     * whole class and re-scripted per test through {@link #reset(List)}.
     */
    public static class ScriptedMockOpenAi implements QuarkusTestResourceLifecycleManager {

        private static final List<String> SCRIPT = new ArrayList<>();
        private static final List<JsonNode> REQUESTS = new ArrayList<>();
        private static final AtomicInteger SEQUENCE = new AtomicInteger();

        private HttpServer server;

        /** Install a new script of completions and clear every recorded request. */
        static synchronized void reset(List<String> completions) {
            if (completions.isEmpty()) {
                throw new IllegalArgumentException("A mock LLM script must contain at least one turn.");
            }
            SCRIPT.clear();
            SCRIPT.addAll(completions);
            REQUESTS.clear();
            SEQUENCE.set(0);
        }

        static synchronized int callCount() {
            return SEQUENCE.get();
        }

        static synchronized List<JsonNode> requests() {
            return List.copyOf(REQUESTS);
        }

        /**
         * Replaying the last scripted turn keeps a runaway loop bounded by the gateway's own
         * max_tool_turns / max_retries instead of hanging the test.
         */
        private static synchronized String nextCompletion() {
            int index = SEQUENCE.getAndIncrement();
            return SCRIPT.get(Math.min(index, SCRIPT.size() - 1));
        }

        @Override
        public int order() {
            return 100;
        }

        @Override
        public Map<String, String> start() {
            try {
                server = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
            } catch (IOException e) {
                throw new IllegalStateException("Unable to start mock OpenAI server.", e);
            }
            server.setExecutor(Executors.newCachedThreadPool());
            server.createContext("/v1/chat/completions", exchange -> {
                String rawBody = new String(exchange.getRequestBody().readAllBytes(), StandardCharsets.UTF_8);
                String completion;
                try {
                    synchronized (ScriptedMockOpenAi.class) {
                        REQUESTS.add(MAPPER.readTree(rawBody));
                    }
                    completion = nextCompletion();
                } catch (RuntimeException e) {
                    completion = "{\"error\":\"mock script unavailable\"}";
                }

                byte[] responseBody = completion.getBytes(StandardCharsets.UTF_8);
                exchange.getResponseHeaders().add("Content-Type", "application/json");
                exchange.sendResponseHeaders(200, responseBody.length);
                try (OutputStream out = exchange.getResponseBody()) {
                    out.write(responseBody);
                }
            });
            server.start();
            String baseUrl = "http://127.0.0.1:" + server.getAddress().getPort() + "/v1";
            return Map.of("quarkkeep.model.base-url", baseUrl);
        }

        @Override
        public void stop() {
            if (server != null) {
                server.stop(0);
            }
        }
    }
}
