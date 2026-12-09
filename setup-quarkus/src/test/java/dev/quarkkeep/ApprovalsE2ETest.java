package dev.quarkkeep;

import static io.restassured.RestAssured.given;
import static org.junit.jupiter.api.Assertions.assertDoesNotThrow;
import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertTrue;

import com.sun.net.httpserver.HttpServer;
import io.quarkus.test.common.QuarkusTestResource;
import io.quarkus.test.common.QuarkusTestResourceLifecycleManager;
import io.quarkus.test.junit.QuarkusTest;
import io.restassured.http.ContentType;
import io.restassured.response.Response;
import java.io.IOException;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.sql.Connection;
import java.sql.DriverManager;
import java.sql.PreparedStatement;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.sql.Statement;
import java.time.Instant;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicInteger;
import org.eclipse.microprofile.config.ConfigProvider;
import org.junit.jupiter.api.Test;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.json.JsonMapper;
import tools.jackson.databind.node.ArrayNode;
import tools.jackson.databind.node.ObjectNode;

/**
 * End-to-end HTTP tests for the Milestone 3 human-in-the-loop approval flow.
 *
 * <p>These tests drive the real Quarkus app through its REST surface while a real local
 * {@link HttpServer} plays the part of the OpenAI-compatible {@code llama.cpp} backend, and
 * verify the contract in {@code contracts/approvals.schema.yaml} from the operator's side:
 *
 * <ul>
 *   <li>a {@code require_approval} policy outcome raises a durable {@code tool_approvals} ticket
 *       instead of executing the tool, on both {@code POST /v1/tool-calls} and the guarded
 *       {@code POST /v1/chat/completions} loop,</li>
 *   <li>the ticket id is handed back to the model and to the REST caller,</li>
 *   <li>an operator decision transitions {@code pending -> approved} / {@code pending -> rejected}
 *       exactly once, persists the reviewer, and appends an {@code tool_audit_log} row,</li>
 *   <li>a second decision on the same ticket is a 409, and an unknown ticket is a 404.</li>
 * </ul>
 *
 * <p>Persistence is asserted by reading the SQLite file through a second connection, so a test
 * can never pass on the strength of an in-process cache alone.
 *
 * <p>Mirrors {@code setup-python/tests/test_approvals_e2e.py} case for case.
 */
@QuarkusTest
// restrictToAnnotatedClass keeps this scripted mock from being merged into every other test
// class in the module: Quarkus starts *all* @QuarkusTestResource managers module-wide, and
// ChatCompletionsE2ETest's own mock publishes the same quarkkeep.model.base-url key.
@QuarkusTestResource(value = ApprovalsE2ETest.ScriptedMockOpenAi.class, restrictToAnnotatedClass = true)
class ApprovalsE2ETest {

    private static final String MOCK_MODEL = "local-default";
    private static final String TOOL_CALLS_ENDPOINT = "/v1/tool-calls";
    private static final String CHAT_ENDPOINT = "/v1/chat/completions";
    private static final String APPROVALS_ENDPOINT = "/v1/approvals";

    // The default policy allows reads inside /workspace, requires approval for writes inside
    // /workspace, and denies everything else.
    private static final String WRITE_TOOL = "fs.write_file";
    private static final String WRITE_PATH = "/workspace/out.txt";
    private static final String WRITE_RULE_ID = "approve-workspace-write";
    private static final String WRITE_REASON = "File mutations require operator approval.";

    private static final String CLEAN_ANSWER = "The write is on hold until an operator approves it.";
    private static final String UNKNOWN_APPROVAL_ID = UUID.randomUUID().toString();

    // Sentinel columns the decision audit row records because tool_approvals does not persist a
    // model id or a turn index (see contracts/approvals.schema.yaml).
    private static final String DECISION_AUDIT_MODEL_ID = "unknown";
    private static final int DECISION_AUDIT_TURN_INDEX = 0;

    // ----------------------------------------------------------------------- //
    // 1. POST /v1/tool-calls raises a ticket
    // ----------------------------------------------------------------------- //

    @Test
    void workspaceWriteRaisesAPendingApprovalTicket() throws SQLException {
        ScriptedMockOpenAi.reset(List.of(assistantCompletion("unused", null)));

        String callId = UUID.randomUUID().toString();
        Map<String, Object> requestBody = toolCallRequest(callId, WRITE_TOOL, Map.of("path", WRITE_PATH));
        Response response = given()
                .contentType(ContentType.JSON)
                .body(requestBody)
                .when()
                .post(TOOL_CALLS_ENDPOINT)
                .then()
                .extract()
                .response();
        Response listed = given()
                .when()
                .queryParam("status", "pending")
                .get(APPROVALS_ENDPOINT)
                .then()
                .extract()
                .response();

        // The response stays backwards-compatible: same envelope, one new optional field.
        assertEquals(200, response.statusCode(), response.asString());
        assertEquals("require_approval", response.jsonPath().getString("decision.action"));
        assertEquals(WRITE_RULE_ID, response.jsonPath().getString("decision.matched_rule_id"));
        assertEquals("pending_approval", response.jsonPath().getString("result.status"));
        assertEquals("approval_required", response.jsonPath().getString("result.error_code"));
        assertEquals(WRITE_REASON, response.jsonPath().getString("result.content[0].text"));

        String approvalId = response.jsonPath().getString("result.approval_id");
        assertNotNull(approvalId);
        assertDoesNotThrow(() -> UUID.fromString(approvalId), "Ticket ids are UUIDs: " + approvalId);

        assertEquals(200, listed.statusCode(), listed.asString());
        assertEquals("list", listed.jsonPath().getString("object"));
        assertTrue(
                listed.jsonPath().getList("data.approval_id").contains(approvalId),
                "The raised ticket must be listed as pending: " + listed.asString());
        assertPendingTicket(listed, approvalId, callId);

        // The tool itself was never executed or forwarded upstream.
        assertEquals(0, ScriptedMockOpenAi.callCount(), "A held tool call must never reach the model.");

        // Both tables live in the one WAL-mode database file.
        try (Connection connection = openAuditDatabase()) {
            try (Statement statement = connection.createStatement();
                 ResultSet resultSet = statement.executeQuery("PRAGMA journal_mode")) {
                assertTrue(resultSet.next());
                assertEquals("wal", resultSet.getString(1));
            }
            try (Statement statement = connection.createStatement();
                 ResultSet resultSet = statement.executeQuery(
                         "SELECT name FROM sqlite_master WHERE type = 'table'")) {
                List<String> tables = new ArrayList<>();
                while (resultSet.next()) {
                    tables.add(resultSet.getString(1));
                }
                assertTrue(tables.containsAll(List.of("tool_audit_log", "tool_approvals")), tables.toString());
            }
        }

        Map<String, Object> stored = approvalRowFor(approvalId);
        assertNotNull(stored, "The ticket must be persisted in tool_approvals.");
        assertEquals(callId, stored.get("call_id"));
        assertEquals(requestBody.get("trace_id"), stored.get("trace_id"));
        assertEquals(requestBody.get("session_id"), stored.get("session_id"));
        assertEquals(WRITE_TOOL, stored.get("tool_name"));
        assertEquals(json("{\"path\":\"" + WRITE_PATH + "\"}"), MAPPER.readTree((String) stored.get("arguments_json")));
        assertEquals(WRITE_RULE_ID, stored.get("matched_rule_id"));
        assertEquals(WRITE_REASON, stored.get("reason"));
        assertEquals("pending", stored.get("status"));
        assertNull(stored.get("reviewer"));
        assertNull(stored.get("reviewed_at_utc"));

        // The interception audit row is unchanged by the ticket.
        Map<String, Object> audited = auditRowFor(callId);
        assertNotNull(audited);
        assertEquals("require_approval", audited.get("decision_action"));
        assertEquals(WRITE_RULE_ID, audited.get("matched_rule_id"));
        assertEquals("pending_approval", audited.get("execution_status"));
    }

    @Test
    void allowAndDenyOutcomesCarryNoApprovalId() {
        ScriptedMockOpenAi.reset(List.of(assistantCompletion("forwarded-ok", null)));

        Response allowed = given()
                .contentType(ContentType.JSON)
                .body(toolCallRequest(UUID.randomUUID().toString(), "fs.read_file",
                        Map.of("path", "/workspace/README.md")))
                .when()
                .post(TOOL_CALLS_ENDPOINT)
                .then()
                .extract()
                .response();
        Response denied = given()
                .contentType(ContentType.JSON)
                .body(toolCallRequest(UUID.randomUUID().toString(), "shell.exec",
                        Map.of("command", "id")))
                .when()
                .post(TOOL_CALLS_ENDPOINT)
                .then()
                .extract()
                .response();

        assertEquals(200, allowed.statusCode(), allowed.asString());
        assertEquals("allow", allowed.jsonPath().getString("decision.action"));
        assertEquals("ok", allowed.jsonPath().getString("result.status"));
        assertNull(allowed.jsonPath().get("result.approval_id"));

        assertEquals(200, denied.statusCode(), denied.asString());
        assertEquals("deny", denied.jsonPath().getString("decision.action"));
        assertEquals("denied", denied.jsonPath().getString("result.status"));
        assertNull(denied.jsonPath().get("result.approval_id"));

        // The optional field is present but null, so clients written against the pre-approval
        // contract keep decoding this envelope unchanged.
        assertTrue(allowed.asString().contains("\"approval_id\":null"), allowed.asString());
        assertTrue(denied.asString().contains("\"approval_id\":null"), denied.asString());

        // Only the allowed call is forwarded upstream.
        assertEquals(1, ScriptedMockOpenAi.callCount());
    }

    // ----------------------------------------------------------------------- //
    // 2. Approving a ticket
    // ----------------------------------------------------------------------- //

    @Test
    void approvePersistsReviewerAndWritesAnAuditRow() throws SQLException {
        ScriptedMockOpenAi.reset(List.of(assistantCompletion("unused", null)));

        String callId = UUID.randomUUID().toString();
        String approvalId = createTicket(callId);

        Response approved = given()
                .contentType(ContentType.JSON)
                .body(Map.of("reviewer", "operator", "reason", "Reviewed the diff by hand."))
                .when()
                .post(APPROVALS_ENDPOINT + "/" + approvalId + "/approve")
                .then()
                .extract()
                .response();

        // A second decision on a decided ticket is a conflict, never a rewrite.
        Response conflicting = given()
                .contentType(ContentType.JSON)
                .body(Map.of("reviewer", "someone-else"))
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
        assertEquals(approvalId, approved.jsonPath().getString("approval_id"));
        assertEquals("approved", approved.jsonPath().getString("status"));
        assertEquals("operator", approved.jsonPath().getString("reviewer"));
        assertEquals("Reviewed the diff by hand.", approved.jsonPath().getString("review_reason"));
        assertTrue(approved.jsonPath().getString("reviewed_at_utc").endsWith("Z"));
        assertTrue(approved.jsonPath().getString("created_at_utc")
                .compareTo(approved.jsonPath().getString("reviewed_at_utc")) <= 0);

        assertEquals(409, conflicting.statusCode(), conflicting.asString());
        assertEquals("approval_already_decided", conflicting.jsonPath().getString("error.code"));
        assertEquals("approved", conflicting.jsonPath().getString("error.current_status"));

        assertEquals(200, fetched.statusCode(), fetched.asString());
        assertEquals(approved.jsonPath().getString("status"), fetched.jsonPath().getString("status"));
        assertEquals(approved.jsonPath().getString("reviewer"), fetched.jsonPath().getString("reviewer"));
        assertEquals(approved.jsonPath().getString("reviewed_at_utc"),
                fetched.jsonPath().getString("reviewed_at_utc"));

        // The reviewer survived the round trip into SQLite.
        Map<String, Object> stored = approvalRowFor(approvalId);
        assertNotNull(stored);
        assertEquals("approved", stored.get("status"));
        assertEquals("operator", stored.get("reviewer"));
        assertEquals("Reviewed the diff by hand.", stored.get("review_reason"));
        assertNotNull(stored.get("reviewed_at_utc"));

        // One decision audit row, keyed distinctly so the interception row survives.
        Map<String, Object> decisionRow = auditRowFor("approval-" + approvalId);
        assertNotNull(decisionRow, "A decision must append a tool_audit_log row.");
        assertEquals("approved_by_operator", decisionRow.get("decision_action"));
        assertEquals("approved", decisionRow.get("execution_status"));
        assertEquals(WRITE_TOOL, decisionRow.get("tool_name"));
        assertEquals(json("{\"path\":\"" + WRITE_PATH + "\"}"),
                MAPPER.readTree((String) decisionRow.get("arguments_json")));
        assertEquals(WRITE_RULE_ID, decisionRow.get("matched_rule_id"));
        assertEquals("Reviewed the diff by hand.", decisionRow.get("decision_reason"));
        assertEquals(DECISION_AUDIT_MODEL_ID, decisionRow.get("model_id"));
        assertEquals(DECISION_AUDIT_TURN_INDEX, decisionRow.get("turn_index"));
        assertTrue(((String) decisionRow.get("created_at_utc")).endsWith("Z"));

        Map<String, Object> original = auditRowFor(callId);
        assertNotNull(original);
        assertEquals("require_approval", original.get("decision_action"));
        assertEquals("pending_approval", original.get("execution_status"));
    }

    @Test
    void blankReviewerIsRejectedWith422AndLeavesTheTicketPending() throws SQLException {
        ScriptedMockOpenAi.reset(List.of(assistantCompletion("unused", null)));

        String approvalId = createTicket(UUID.randomUUID().toString());

        Response missing = given()
                .contentType(ContentType.JSON)
                .body(Map.of())
                .when()
                .post(APPROVALS_ENDPOINT + "/" + approvalId + "/approve")
                .then()
                .extract()
                .response();

        Response blank = given()
                .contentType(ContentType.JSON)
                .body(Map.of("reviewer", "   "))
                .when()
                .post(APPROVALS_ENDPOINT + "/" + approvalId + "/approve")
                .then()
                .extract()
                .response();

        Response stillPending = given()
                .when()
                .get(APPROVALS_ENDPOINT + "/" + approvalId)
                .then()
                .extract()
                .response();

        assertEquals(422, missing.statusCode(), missing.asString());
        assertEquals(422, blank.statusCode(), blank.asString());

        // Neither malformed request touched the ticket.
        assertEquals(200, stillPending.statusCode(), stillPending.asString());
        assertEquals("pending", stillPending.jsonPath().getString("status"));
        assertNull(auditRowFor("approval-" + approvalId), "A refused decision must not be audited.");
    }

    // ----------------------------------------------------------------------- //
    // 3. The guarded chat loop raises a ticket an operator can reject
    // ----------------------------------------------------------------------- //

    @Test
    void chatCompletionWriteIsRejectedByTheOperator() throws SQLException {
        JsonNode writeCall = toolCall("call_write", WRITE_TOOL, Map.of("path", WRITE_PATH));
        ScriptedMockOpenAi.reset(List.of(
                assistantCompletion(null, List.of(writeCall)),
                assistantCompletion(CLEAN_ANSWER, null)));

        Map<String, Object> payload = new LinkedHashMap<>();
        payload.put("model", MOCK_MODEL);
        payload.put("messages", List.of(Map.of(
                "role", "user",
                "content", "Write the report to " + WRITE_PATH + ".")));

        Response response = given()
                .contentType(ContentType.JSON)
                .body(payload)
                .when()
                .post(CHAT_ENDPOINT)
                .then()
                .extract()
                .response();

        assertEquals(200, response.statusCode(), response.asString());
        assertEquals("stop", response.jsonPath().getString("choices[0].finish_reason"));
        assertEquals(1, response.jsonPath().getInt("quarkkeep_audit.tool_calls_evaluated"));
        assertEquals(1, response.jsonPath().getInt("quarkkeep_audit.tool_calls_denied"));
        String traceId = response.jsonPath().getString("quarkkeep_audit.trace_id");

        // The model was told about a hold, and handed the ticket id to quote back.
        JsonNode secondTurn = ScriptedMockOpenAi.requests().get(1).path("messages");
        JsonNode toolMessage = MAPPER.readTree(secondTurn.get(secondTurn.size() - 1).path("content").asString());
        assertEquals("pending_approval", toolMessage.path("status").asString());
        assertEquals("approval_required", toolMessage.path("error_code").asString());
        assertEquals(WRITE_REASON, toolMessage.path("reason").asString());
        assertEquals("call_write", secondTurn.get(secondTurn.size() - 1).path("tool_call_id").asString());
        String approvalId = toolMessage.path("approval_id").asString();
        assertDoesNotThrow(() -> UUID.fromString(approvalId), "Ticket ids are UUIDs: " + approvalId);

        // That id is the durable ticket, linked to this request's trace.
        Response listed = given()
                .when()
                .queryParam("status", "pending")
                .get(APPROVALS_ENDPOINT)
                .then()
                .extract()
                .response();
        assertEquals(200, listed.statusCode(), listed.asString());
        assertTrue(
                listed.jsonPath().getList("data.approval_id").contains(approvalId),
                "The raised ticket must be listed as pending: " + listed.asString());
        int index = listed.jsonPath().getList("data.approval_id").indexOf(approvalId);
        assertEquals(traceId, listed.jsonPath().getList("data.trace_id").get(index));
        assertEquals("call_write", listed.jsonPath().getList("data.call_id").get(index));
        assertEquals(WRITE_TOOL, listed.jsonPath().getList("data.tool_name").get(index));
        assertEquals("pending", listed.jsonPath().getList("data.status").get(index));

        Response rejected = given()
                .contentType(ContentType.JSON)
                .body(Map.of("reviewer", "operator", "reason", "Not in this session."))
                .when()
                .post(APPROVALS_ENDPOINT + "/" + approvalId + "/reject")
                .then()
                .extract()
                .response();

        assertEquals(200, rejected.statusCode(), rejected.asString());
        assertEquals("rejected", rejected.jsonPath().getString("status"));
        assertEquals("operator", rejected.jsonPath().getString("reviewer"));
        assertEquals("Not in this session.", rejected.jsonPath().getString("review_reason"));
        assertTrue(rejected.jsonPath().getString("reviewed_at_utc").endsWith("Z"));

        Response pendingAfter = given()
                .when()
                .queryParam("status", "pending")
                .get(APPROVALS_ENDPOINT)
                .then()
                .extract()
                .response();
        assertFalse(pendingAfter.jsonPath().getList("data.approval_id").contains(approvalId),
                "A decided ticket must leave the pending list.");

        Map<String, Object> stored = approvalRowFor(approvalId);
        assertNotNull(stored);
        assertEquals("rejected", stored.get("status"));
        assertEquals("operator", stored.get("reviewer"));

        Map<String, Object> decisionRow = auditRowFor("approval-" + approvalId);
        assertNotNull(decisionRow, "A decision must append a tool_audit_log row.");
        assertEquals("rejected_by_operator", decisionRow.get("decision_action"));
        assertEquals("rejected", decisionRow.get("execution_status"));
        assertEquals(WRITE_RULE_ID, decisionRow.get("matched_rule_id"));
        assertEquals(traceId, decisionRow.get("trace_id"));
        assertEquals("Not in this session.", decisionRow.get("decision_reason"));

        // The interception row still records the original require_approval outcome.
        Map<String, Object> interception = auditRowFor("call_write");
        assertNotNull(interception);
        assertEquals("require_approval", interception.get("decision_action"));
        assertEquals("pending_approval", interception.get("execution_status"));
    }

    // ----------------------------------------------------------------------- //
    // 4. Unknown tickets and listing semantics
    // ----------------------------------------------------------------------- //

    @Test
    void unknownApprovalIdReturns404OnEveryPath() throws SQLException {
        ScriptedMockOpenAi.reset(List.of(assistantCompletion("unused", null)));

        Response fetched = given()
                .when()
                .get(APPROVALS_ENDPOINT + "/" + UNKNOWN_APPROVAL_ID)
                .then()
                .extract()
                .response();
        Response approved = given()
                .contentType(ContentType.JSON)
                .body(Map.of("reviewer", "operator"))
                .when()
                .post(APPROVALS_ENDPOINT + "/" + UNKNOWN_APPROVAL_ID + "/approve")
                .then()
                .extract()
                .response();
        Response rejected = given()
                .contentType(ContentType.JSON)
                .body(Map.of("reviewer", "operator"))
                .when()
                .post(APPROVALS_ENDPOINT + "/" + UNKNOWN_APPROVAL_ID + "/reject")
                .then()
                .extract()
                .response();

        assertEquals(404, fetched.statusCode(), fetched.asString());
        assertNotFound(fetched);
        assertEquals(404, approved.statusCode(), approved.asString());
        assertNotFound(approved);
        assertEquals(404, rejected.statusCode(), rejected.asString());
        assertNotFound(rejected);

        // A 404 never leaves a stray decision audit row behind.
        assertNull(auditRowFor("approval-" + UNKNOWN_APPROVAL_ID));
    }

    @Test
    void listingFiltersByStatusAndRejectsUnknownStatuses() throws SQLException {
        ScriptedMockOpenAi.reset(List.of(assistantCompletion("unused", null)));

        String first = createTicket(UUID.randomUUID().toString());
        String second = createTicket(UUID.randomUUID().toString());
        Response approved = given()
                .contentType(ContentType.JSON)
                .body(Map.of("reviewer", "operator"))
                .when()
                .post(APPROVALS_ENDPOINT + "/" + first + "/approve")
                .then()
                .extract()
                .response();
        assertEquals(200, approved.statusCode(), approved.asString());

        Response everything = given().when().get(APPROVALS_ENDPOINT).then().extract().response();
        Response pending = given()
                .when()
                .queryParam("status", "pending")
                .get(APPROVALS_ENDPOINT)
                .then()
                .extract()
                .response();
        Response approvedList = given()
                .when()
                .queryParam("status", "approved")
                .get(APPROVALS_ENDPOINT)
                .then()
                .extract()
                .response();
        Response bogus = given()
                .when()
                .queryParam("status", "maybe")
                .get(APPROVALS_ENDPOINT)
                .then()
                .extract()
                .response();

        assertEquals(200, everything.statusCode(), everything.asString());
        List<Object> all = everything.jsonPath().getList("data.approval_id");
        assertTrue(all.contains(first) && all.contains(second), everything.asString());

        assertTrue(pending.jsonPath().getList("data.approval_id").contains(second), pending.asString());
        assertFalse(pending.jsonPath().getList("data.approval_id").contains(first), pending.asString());
        assertTrue(approvedList.jsonPath().getList("data.approval_id").contains(first), approvedList.asString());

        assertEquals(422, bogus.statusCode(), bogus.asString());

        // A rejected filter is a validation error, so no ticket changed state.
        assertEquals("approved", approvalRowFor(first).get("status"));
        assertEquals("pending", approvalRowFor(second).get("status"));
    }

    // ----------------------------------------------------------------------- //
    // Helpers
    // ----------------------------------------------------------------------- //

    /** Raise one {@code require_approval} ticket through {@code POST /v1/tool-calls}. */
    private static String createTicket(String callId) {
        Response response = given()
                .contentType(ContentType.JSON)
                .body(toolCallRequest(callId, WRITE_TOOL, Map.of("path", WRITE_PATH)))
                .when()
                .post(TOOL_CALLS_ENDPOINT)
                .then()
                .extract()
                .response();
        assertEquals(200, response.statusCode(), response.asString());
        assertEquals("pending_approval", response.jsonPath().getString("result.status"));
        return response.jsonPath().getString("result.approval_id");
    }

    private static Map<String, Object> toolCallRequest(
            String callId, String toolName, Map<String, Object> arguments) {
        Map<String, Object> payload = new LinkedHashMap<>();
        payload.put("call_id", callId);
        payload.put("trace_id", UUID.randomUUID().toString().replace("-", ""));
        payload.put("session_id", "approvals-e2e");
        payload.put("turn_index", 0);
        payload.put("model_id", MOCK_MODEL);
        payload.put("tool_name", toolName);
        payload.put("arguments", arguments);
        payload.put("requested_at_utc", Instant.now().toString());
        return payload;
    }

    /** Shape assertions shared by every freshly raised ticket in this suite. */
    private static void assertPendingTicket(Response listing, String approvalId, String callId) {
        List<Object> ids = listing.jsonPath().getList("data.approval_id");
        int index = ids.indexOf(approvalId);
        assertTrue(index >= 0, "Ticket " + approvalId + " missing from " + listing.asString());

        assertEquals(callId, listing.jsonPath().getList("data.call_id").get(index));
        assertEquals(WRITE_TOOL, listing.jsonPath().getList("data.tool_name").get(index));
        assertEquals(WRITE_RULE_ID, listing.jsonPath().getList("data.matched_rule_id").get(index));
        assertEquals(WRITE_REASON, listing.jsonPath().getList("data.reason").get(index));
        assertEquals("pending", listing.jsonPath().getList("data.status").get(index));
        assertNull(listing.jsonPath().getList("data.reviewer").get(index));
        assertNull(listing.jsonPath().getList("data.review_reason").get(index));
        assertNull(listing.jsonPath().getList("data.reviewed_at_utc").get(index));
        assertTrue(((String) listing.jsonPath().getList("data.created_at_utc").get(index)).endsWith("Z"));
    }

    private static JsonNode json(String raw) {
        return MAPPER.readTree(raw);
    }

    private static void assertNotFound(Response response) {
        assertEquals("approval_not_found", response.jsonPath().getString("error.code"));
        assertFalse(response.jsonPath().getString("error.message").isBlank());
    }

    private static Map<String, Object> approvalRowFor(String approvalId) throws SQLException {
        String sql = """
                SELECT approval_id, call_id, trace_id, session_id, tool_name, arguments_json,
                       matched_rule_id, reason, status, reviewer, review_reason,
                       created_at_utc, reviewed_at_utc
                FROM tool_approvals
                WHERE approval_id = ?
                """;
        try (Connection connection = openAuditDatabase();
             PreparedStatement statement = connection.prepareStatement(sql)) {
            statement.setString(1, approvalId);
            try (ResultSet resultSet = statement.executeQuery()) {
                if (!resultSet.next()) {
                    return null;
                }
                Map<String, Object> row = new LinkedHashMap<>();
                row.put("approval_id", resultSet.getString("approval_id"));
                row.put("call_id", resultSet.getString("call_id"));
                row.put("trace_id", resultSet.getString("trace_id"));
                row.put("session_id", resultSet.getString("session_id"));
                row.put("tool_name", resultSet.getString("tool_name"));
                row.put("arguments_json", resultSet.getString("arguments_json"));
                row.put("matched_rule_id", resultSet.getString("matched_rule_id"));
                row.put("reason", resultSet.getString("reason"));
                row.put("status", resultSet.getString("status"));
                row.put("reviewer", resultSet.getString("reviewer"));
                row.put("review_reason", resultSet.getString("review_reason"));
                row.put("created_at_utc", resultSet.getString("created_at_utc"));
                row.put("reviewed_at_utc", resultSet.getString("reviewed_at_utc"));
                return row;
            }
        }
    }

    private static Map<String, Object> auditRowFor(String callId) throws SQLException {
        String sql = """
                SELECT call_id, trace_id, session_id, turn_index, model_id, tool_name,
                       arguments_json, decision_action, matched_rule_id, decision_reason,
                       execution_status, evaluation_ms, duration_ms, created_at_utc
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
                row.put("call_id", resultSet.getString("call_id"));
                row.put("trace_id", resultSet.getString("trace_id"));
                row.put("session_id", resultSet.getString("session_id"));
                row.put("turn_index", resultSet.getInt("turn_index"));
                row.put("model_id", resultSet.getString("model_id"));
                row.put("tool_name", resultSet.getString("tool_name"));
                row.put("arguments_json", resultSet.getString("arguments_json"));
                row.put("decision_action", resultSet.getString("decision_action"));
                row.put("matched_rule_id", resultSet.getString("matched_rule_id"));
                row.put("decision_reason", resultSet.getString("decision_reason"));
                row.put("execution_status", resultSet.getString("execution_status"));
                row.put("evaluation_ms", resultSet.getDouble("evaluation_ms"));
                row.put("duration_ms", resultSet.getDouble("duration_ms"));
                row.put("created_at_utc", resultSet.getString("created_at_utc"));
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
        root.put("model", MOCK_MODEL);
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
     * A real local HTTP server replaying a scripted list of chat completions, started once for
     * the whole class and re-scripted per test through {@link #reset(List)}. It doubles as a spy:
     * {@link #callCount()} proves a {@code require_approval} tool call was never forwarded.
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
