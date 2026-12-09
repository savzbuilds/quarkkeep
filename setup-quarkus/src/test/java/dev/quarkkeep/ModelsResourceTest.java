package dev.quarkkeep;

import static io.restassured.RestAssured.given;
import static org.hamcrest.Matchers.equalTo;
import static org.hamcrest.Matchers.hasSize;
import static org.junit.jupiter.api.Assertions.assertEquals;

import io.quarkus.test.junit.QuarkusTest;
import io.restassured.http.ContentType;
import io.restassured.response.Response;
import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.Test;

/**
 * Verifies GET /v1/models against contracts/openai-endpoint.openapi.yaml.
 */
@QuarkusTest
class ModelsResourceTest {

    private static final String DEFAULT_MODEL_NAME = "local-default";

    @Test
    void listModelsReturnsOpenAiCompatibleEnvelope() {
        Response response = given()
                .when()
                .get("/v1/models");

        response.then()
                .statusCode(200)
                .contentType(ContentType.JSON)
                .body("object", equalTo("list"))
                .body("data", hasSize(1))
                .body("data[0].id", equalTo(DEFAULT_MODEL_NAME))
                .body("data[0].object", equalTo("model"));

        // Exact schema: no missing and no extra keys at either level.
        Map<String, Object> root = response.jsonPath().getMap("");
        assertEquals(
                Map.of(
                        "object", "list",
                        "data", List.of(Map.of("id", DEFAULT_MODEL_NAME, "object", "model"))),
                root,
                "GET /v1/models must match the shared OpenAPI contract exactly.");
    }
}
