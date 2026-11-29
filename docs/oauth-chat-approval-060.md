# Pet Finance 0.6.0 — Passwordless financial approval

## Security gate
The existing OAuth finance scope identifies an authorized client, not a particular human confirmation. A model-supplied `confirmed=true` is not independent evidence of human intent. Do not replace movement approval with that boolean alone. Retain the existing browser approval until a trusted platform confirmation mechanism is verified. Do not expose API keys or disable authorization.

## Target
Use OAuth access/refresh tokens for authentication. Remove repeated password entry via a trusted user-confirmation mechanism, binding confirmation to owner, client, exact canonical operation, expiry and replay protection. If the platform cannot provide verifiable confirmation, use an authenticated owner browser session with secure HttpOnly cookies, CSRF protection and explicit operation review as a fallback; this fallback does not meet the chat-only requirement.

## Acceptance tests
- Reject missing, expired, tampered, cross-client and replayed approvals; reject untrusted confirmed flags.
- Verify OAuth rotation, revocation, resource binding and least privilege.
- Verify all financial writes, exact balance and operation binding, audit, idempotency and atomicity.
- Use isolated PostgreSQL and synthetic data; run Ruff, Mypy, Pytest and staging. No production data, merge or deploy until homologated.

## Current status
Design only. Existing authorization unchanged. Chat-only confirmation capability has not been verified.
