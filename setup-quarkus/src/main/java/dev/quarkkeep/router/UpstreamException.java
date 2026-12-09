package dev.quarkkeep.router;

/**
 * Raised when the OpenAI-compatible upstream fails, is unreachable, or answers with a body
 * the guarded loop cannot use.
 *
 * <p>Mirrors {@code quarkkeep_py.api.router_client.UpstreamError}: the chat-completion loop
 * must never silently degrade into an empty answer, so transport and non-2xx failures surface
 * here and the REST layer maps them onto HTTP 502 instead of a policy denial.
 *
 * <p>{@code statusCode} is {@code 0} when the request never produced an HTTP response
 * (connection refused, timeout, interruption), which is the Java stand-in for the
 * {@code status_code=None} of the Python baseline.
 */
public class UpstreamException extends RuntimeException {

    private final int statusCode;
    private final String errorCode;

    public UpstreamException(int statusCode, String errorCode, String message) {
        super(message);
        this.statusCode = statusCode;
        this.errorCode = errorCode;
    }

    public int getStatusCode() {
        return statusCode;
    }

    public String getErrorCode() {
        return errorCode;
    }
}
