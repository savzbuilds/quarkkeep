package dev.quarkkeep;

import static io.restassured.RestAssured.given;
import static org.hamcrest.Matchers.equalTo;
import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertTrue;

import dev.quarkkeep.audit.AuditRecord;
import dev.quarkkeep.audit.AuditRepository;
import dev.quarkkeep.policy.PolicyEngine;
import dev.quarkkeep.policy.PolicyLoader;
import dev.quarkkeep.policy.PolicyModels.PolicyDecision;
import io.quarkus.test.junit.QuarkusTest;
import io.restassured.http.ContentType;
import io.restassured.response.Response;
import jakarta.inject.Inject;
import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Instant;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.UUID;
import org.junit.jupiter.api.Test;
import org.yaml.snakeyaml.LoaderOptions;
import org.yaml.snakeyaml.Yaml;
import org.yaml.snakeyaml.constructor.SafeConstructor;

@QuarkusTest
class PolicyVectorsTest {

    private static final Path DEFAULT_POLICY_PATH = Path.of("../contracts/default-policy.yaml");
    private static final Path VECTORS_PATH = Path.of("../contracts/test-vectors/policy-cases.yaml");

    @Inject
    AuditRepository auditRepository;

    @Test
    void healthExposesExactPolicySha256() throws IOException {
        String expectedHash = PolicyLoader.sha256Hex(Files.readAllBytes(DEFAULT_POLICY_PATH));

        given()
                .when()
                .get("/health")
                .then()
                .statusCode(200)
                .body("status", equalTo("ok"))
                .body("stack", equalTo("quarkus-jvm"))
                .body("policy_sha256", equalTo(expectedHash));
    }

    @Test
    @SuppressWarnings("unchecked")
    void sharedTestVectorsProduceIdenticalDecisionsAndAuditRows() throws IOException {
        assertTrue(
                "wal".equalsIgnoreCase(auditRepository.getJournalMode()),
                "Expected SQLite WAL mode, got: " + auditRepository.getJournalMode());

        String expectedHash = PolicyLoader.sha256Hex(Files.readAllBytes(DEFAULT_POLICY_PATH));
        Map<String, Object> doc = loadVectors();
        List<Map<String, Object>> cases = (List<Map<String, Object>>) doc.get("cases");
        assertTrue(cases.size() >= 12, "Expected at least 12 shared test vectors.");

        int defaultCasesExecuted = 0;
        int inlineCasesExecuted = 0;

        for (Map<String, Object> testCase : cases) {
            String caseId = (String) testCase.get("id");
            String policyMode = (String) testCase.get("policy");

            if ("default".equals(policyMode)) {
                defaultCasesExecuted++;
                Map<String, Object> reqSpec = (Map<String, Object>) testCase.get("request");
                Map<String, Object> expected = (Map<String, Object>) testCase.get("expected");

                String callId = UUID.randomUUID().toString();
                String traceId = UUID.randomUUID().toString().replace("-", "");
                Map<String, Object> payload = new LinkedHashMap<>();
                payload.put("call_id", callId);
                payload.put("trace_id", traceId);
                payload.put("session_id", "quarkus-vector-suite");
                payload.put("turn_index", defaultCasesExecuted - 1);
                payload.put("model_id", "local-default");
                payload.put("tool_name", reqSpec.get("tool_name"));
                payload.put("arguments", reqSpec.get("arguments"));
                payload.put("requested_at_utc", Instant.now().toString());

                Response response = given()
                        .contentType(ContentType.JSON)
                        .body(payload)
                        .when()
                        .post("/v1/tool-calls")
                        .then()
                        .statusCode(200)
                        .extract()
                        .response();

                assertEquals(callId, response.path("call_id"), "call_id mismatch in case " + caseId);
                assertEquals(expectedHash, response.path("policy_sha256"), "policy hash mismatch in case " + caseId);
                assertEquals(
                        expected.get("action"),
                        response.path("decision.action"),
                        "action mismatch in case " + caseId);
                assertEquals(
                        expected.get("matched_rule_id"),
                        response.path("decision.matched_rule_id"),
                        "matched_rule_id mismatch in case " + caseId);

                Optional<AuditRecord> audited = auditRepository.findByCallId(callId);
                assertTrue(audited.isPresent(), "Missing SQLite audit row for case " + caseId);
                assertEquals(expected.get("action"), audited.get().decisionAction(), "Audit action mismatch in " + caseId);
                assertEquals(
                        expected.get("matched_rule_id"),
                        audited.get().matchedRuleId(),
                        "Audit rule id mismatch in " + caseId);
            } else if ("inline".equals(policyMode)) {
                inlineCasesExecuted++;
                String policyYaml = (String) testCase.get("policy_yaml");
                boolean expectPolicyError = Boolean.TRUE.equals(testCase.get("expect_policy_error"));
                PolicyEngine engine = PolicyEngine.fromYamlString(policyYaml);

                if (expectPolicyError) {
                    assertFalse(engine.isLoaded(), "Expected policy load error for case " + caseId);
                    assertEquals(PolicyEngine.UNLOADED_HASH, engine.getPolicySha256(), "Expected unloaded hash in " + caseId);
                } else {
                    assertTrue(engine.isLoaded(), "Expected valid policy for case " + caseId + ": " + engine.getLoadError());
                    assertNotNull(engine.getPolicySha256());
                }

                if (testCase.containsKey("requests")) {
                    List<Map<String, Object>> reqList = (List<Map<String, Object>>) testCase.get("requests");
                    List<Map<String, Object>> expList = (List<Map<String, Object>>) testCase.get("expected_sequence");
                    assertEquals(expList.size(), reqList.size(), "Sequence length mismatch in " + caseId);

                    for (int i = 0; i < reqList.size(); i++) {
                        Map<String, Object> req = reqList.get(i);
                        Map<String, Object> exp = expList.get(i);
                        PolicyDecision decision = engine.evaluate(
                                UUID.randomUUID().toString(),
                                (String) req.get("tool_name"),
                                (Map<String, Object>) req.get("arguments"));
                        assertEquals(
                                exp.get("action"),
                                decision.action().wireValue(),
                                "Sequence action mismatch at step " + i + " in " + caseId);
                        assertEquals(
                                exp.get("matched_rule_id"),
                                decision.matchedRuleId(),
                                "Sequence rule id mismatch at step " + i + " in " + caseId);
                    }
                } else {
                    Map<String, Object> req = (Map<String, Object>) testCase.get("request");
                    Map<String, Object> exp = (Map<String, Object>) testCase.get("expected");
                    PolicyDecision decision = engine.evaluate(
                            UUID.randomUUID().toString(),
                            (String) req.get("tool_name"),
                            (Map<String, Object>) req.get("arguments"));
                    assertEquals(
                            exp.get("action"),
                            decision.action().wireValue(),
                            "Inline action mismatch in " + caseId);
                    assertEquals(
                            exp.get("matched_rule_id"),
                            decision.matchedRuleId(),
                            "Inline rule id mismatch in " + caseId);
                }
            }
        }

        assertTrue(defaultCasesExecuted > 0, "Expected default policy cases to run.");
        assertTrue(inlineCasesExecuted > 0, "Expected inline policy cases to run.");
    }

    @Test
    void invalidPayloadReturns422() {
        Map<String, Object> invalidPayload = Map.of("tool_name", "fs.read_file");
        given()
                .contentType(ContentType.JSON)
                .body(invalidPayload)
                .when()
                .post("/v1/tool-calls")
                .then()
                .statusCode(422);
    }

    @SuppressWarnings("unchecked")
    private static Map<String, Object> loadVectors() throws IOException {
        String yamlText = Files.readString(VECTORS_PATH);
        Yaml yaml = new Yaml(new SafeConstructor(new LoaderOptions()));
        return (Map<String, Object>) yaml.load(yamlText);
    }
}
