# Garmin Training Hub development

Communicate with the user in Dutch. Write new repository artifacts in English, including source code, identifiers, comments, docstrings, logs, errors, test names, documentation, generated output, and commit messages. Preserve existing text in other languages unless asked to change it.

For each completed task that changes files, use an imperative Conventional Commit message of at most 72 characters without a trailing period. Commit and push the changes. End the completion summary with `Commit-Message: <message>` on its own line. For an incomplete task, use `Commit-Message: SKIP Task incomplete`.

Keep the application private and single-user. Use Garmin's official Personal API for activities, health, fitness and FIT data. Use the existing authenticated python-garminconnect session only for workouts, events and Garmin personal records, which the Personal API does not provide. Do not add other Garmin integrations or authentication mechanisms. Use synthetic data and mocked Garmin responses in tests. Never use real credentials, access real accounts, deliver email, or deploy during development. Review every field added to the recursive payload allowlist and schema. Keep storage and CLI changes covered with offline tests.

## Simplicity and functional value

- Follow KISS and YAGNI. Choose the simplest reliable solution that provides clear practical value.
- Reuse existing code and data. Remove unnecessary complexity before introducing another abstraction, setting, service, database entity, or dependency.
- Stay within demonstrated requirements. Skip speculative functionality and capabilities added solely because they are possible.
- Maintain correctness, reliability, security, and focused test coverage without overengineering.

## Website usability

- Keep athlete views simple, compact, and functional. Prioritize useful information and meaningful conclusions.
- Keep calendar entries, lists, and summary cards focused on status and navigation. Place destructive and infrequent editing actions on the existing detail page. Confirm destructive actions there. Put those controls in an overview only when explicitly requested.
- Reuse existing UI components. Add navigation, tabs, cards, tables, forms, and settings only when they help the athlete understand or act.
- Keep technical and administrative details in the views where they are needed. Show advanced details when they add value and avoid redundant presentations.
- Minimize manual administration. Prefer automatic synchronization and reuse of existing data over duplicate entry. Leave unrelated views alone for minor changes.

## Coaching responsibilities

- ChatGPT handles training recommendations, progression, periodization, race preparation, tapering, recovery, and workout selection.
- Garmin Training Hub supplies reliable data, analytics, preferences, synchronized events, and concrete workout management. Implement independent coaching decisions only when explicitly requested.
- Garmin Connect is authoritative for events and race goals. Use that information before considering separate local strategy or event management.

Before adding functionality, check whether existing data or code can achieve the same result more simply.
