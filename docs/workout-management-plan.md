# Workout management implementation

The official Personal API remains responsible for activities, FIT, health and activity workout associations. The existing MCP transport, authorization, Compose services and calendar feed remain in place. The existing database already removed email delivery.

The optional workout integration is pinned to python-garminconnect 0.3.21. Its published wheel exposes running workout upload, library pagination and detail retrieval, complete in-place updates, calendar read and scheduling, occurrence rescheduling and removal, and deletion. It supports token-store login, interactive MFA and persistent token renewal.

- [x] Audit the application, the published library wheel and upstream releases.
- [x] Implement the validated workout model and durable write approvals.
- [x] Add session administration, a workout service and MCP tools.
- [x] Add the training planner, workout editor and publication status.
- [x] Integrate conservative completion evidence and verify offline.
- [x] Document configuration and the opt-in device acceptance test.

The baseline had 129 passing tests and one Windows skip. The completed offline suite had 144 passing tests and one Windows skip. The Compose example and locked dependency set passed validation. Edge rendered the week, month, builder, approval, and detail views with synthetic data. Interactive repeat creation, reordering, and form serialization were checked at widths of 1920, 1366, and 390 pixels.

Real Garmin Connect and Fenix 8 behavior remains an opt-in acceptance step. External Garmin items are read-only, unresolved write outcomes remain protected from duplicate submission, and completion inference requires matching official activity workout evidence.
