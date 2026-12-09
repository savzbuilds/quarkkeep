package dev.quarkkeep;

import static io.restassured.RestAssured.given;
import static org.hamcrest.Matchers.equalTo;

import io.quarkus.test.junit.QuarkusTest;
import io.quarkus.test.junit.QuarkusTestProfile;
import io.quarkus.test.junit.TestProfile;
import io.restassured.http.ContentType;
import java.time.Instant;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.UUID;
import org.junit.jupiter.api.Test;

@QuarkusTest
@TestProfile(FailClosedGatewayTest.MalformedPolicyProfile.class)
class FailClosedGatewayTest {

    public static class MalformedPolicyProfile implements QuarkusTestProfile {
        @Override
        public Map<String, String> getConfigOverrides() {
            return Map.of(
                    "quarkkeep.policy.path", "src/test/resources/malformed-policy.yaml",
                    "quarkkeep.audit.jdbc-url", "jdbc:sqlite:target/quarkkeep-failclosed-audit.db");
        }
    }

    @Test
    void malformedPolicyFailsClosedOverHttp() {
        given()
                .when()
                .get("/health")
                .then()
                .statusCode(200)
                .body("status", equalTo("ok"))
                .body("policy_sha256", equalTo("unloaded"));

        String callId = UUID.randomUUID().toString();
        Map<String, Object> payload = new LinkedHashMap<>();
        payload.put("call_id", callId);
        payload.put("trace_id", UUID.randomUUID().toString().replace("-", ""));
        payload.put("session_id", "fail-closed-session");
        payload.put("turn_index", 0);
        payload.put("tool_name", "fs.read_file");
        payload.put("arguments", Map.of("path", "/workspace/README.md"));
        payload.put("requested_at_utc", Instant.now().toString());

        given()
                .contentType(ContentType.JSON)
                .body(payload)
                .when()
                .post("/v1/tool-calls")
                .then()
                .statusCode(200)
                .body("call_id", equalTo(callId))
                .body("policy_sha256", equalTo("unloaded"))
                .body("decision.action", equalTo("deny"))
                .body("decision.matched_rule_id", equalTo("policy_load_error"))
                .body("result.status", equalTo("denied"));
    }
}
