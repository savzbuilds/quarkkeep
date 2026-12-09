package dev.quarkkeep;

import static io.restassured.RestAssured.given;
import static org.hamcrest.Matchers.equalTo;
import static org.junit.jupiter.api.Assertions.assertEquals;

import com.sun.net.httpserver.HttpServer;
import io.quarkus.test.common.QuarkusTestResource;
import io.quarkus.test.common.QuarkusTestResourceLifecycleManager;
import io.quarkus.test.junit.QuarkusTest;
import io.restassured.http.ContentType;
import java.io.IOException;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.time.Instant;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.atomic.AtomicInteger;
import org.junit.jupiter.api.Test;

@QuarkusTest
@QuarkusTestResource(AllowForwardingTest.MockOpenAiResource.class)
class AllowForwardingTest {

    static final AtomicInteger UPSTREAM_HITS = new AtomicInteger(0);

    public static class MockOpenAiResource implements QuarkusTestResourceLifecycleManager {
        private HttpServer server;

        @Override
        public Map<String, String> start() {
            UPSTREAM_HITS.set(0);
            try {
                server = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
            } catch (IOException e) {
                throw new IllegalStateException("Unable to start mock OpenAI server.", e);
            }
            server.createContext("/v1/chat/completions", exchange -> {
                UPSTREAM_HITS.incrementAndGet();
                byte[] responseBody = """
                        {
                          "id": "chatcmpl-mock-1",
                          "object": "chat.completion",
                          "created": 1733700000,
                          "model": "local-default",
                          "choices": [
                            {
                              "index": 0,
                              "message": {
                                "role": "assistant",
                                "content": "forwarded-ok"
                              },
                              "finish_reason": "stop"
                            }
                          ]
                        }
                        """.getBytes(StandardCharsets.UTF_8);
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

    @Test
    void allowForwardsToConfiguredOpenAiBaseUrlAndDenyDoesNot() {
        UPSTREAM_HITS.set(0);

        String allowCallId = UUID.randomUUID().toString();
        Map<String, Object> allowPayload = new LinkedHashMap<>();
        allowPayload.put("call_id", allowCallId);
        allowPayload.put("trace_id", UUID.randomUUID().toString().replace("-", ""));
        allowPayload.put("session_id", "forward-test");
        allowPayload.put("turn_index", 0);
        allowPayload.put("tool_name", "fs.read_file");
        allowPayload.put("arguments", Map.of("path", "/workspace/README.md"));
        allowPayload.put("requested_at_utc", Instant.now().toString());

        given()
                .contentType(ContentType.JSON)
                .body(allowPayload)
                .when()
                .post("/v1/tool-calls")
                .then()
                .statusCode(200)
                .body("call_id", equalTo(allowCallId))
                .body("decision.action", equalTo("allow"))
                .body("result.status", equalTo("ok"))
                .body("result.content[0].text", equalTo("forwarded-ok"));

        assertEquals(1, UPSTREAM_HITS.get(), "Expected exactly 1 upstream hit for allow outcome.");

        String denyCallId = UUID.randomUUID().toString();
        Map<String, Object> denyPayload = new LinkedHashMap<>();
        denyPayload.put("call_id", denyCallId);
        denyPayload.put("trace_id", UUID.randomUUID().toString().replace("-", ""));
        denyPayload.put("session_id", "forward-test");
        denyPayload.put("turn_index", 1);
        denyPayload.put("tool_name", "shell.exec");
        denyPayload.put("arguments", Map.of("command", "id"));
        denyPayload.put("requested_at_utc", Instant.now().toString());

        given()
                .contentType(ContentType.JSON)
                .body(denyPayload)
                .when()
                .post("/v1/tool-calls")
                .then()
                .statusCode(200)
                .body("call_id", equalTo(denyCallId))
                .body("decision.action", equalTo("deny"))
                .body("result.status", equalTo("denied"));

        assertEquals(1, UPSTREAM_HITS.get(), "Denied call must not forward to upstream.");
    }
}
