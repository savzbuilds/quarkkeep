# Security Policy

## Reporting a Vulnerability

Please do not open a public issue for security vulnerabilities.

Report privately through GitHub security advisories:

1. Open the repository page on GitHub.
2. Go to the Security tab.
3. Click "Report a vulnerability" to open a private advisory draft.

Include the affected component (`setup-python`, `setup-quarkus`, `bench`, or `contracts`),
a reproduction case, and the observed impact.

## Scope

QuarkKeep is a policy-gated gateway. Reports about policy bypass, guardrail bypass,
sandbox escape, or approval-flow tampering are especially valuable.

## Response

Target response time is 7 days for acknowledgment. Fixes land on `master` with a
contract change when behavior changes.