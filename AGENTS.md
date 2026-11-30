# Garmin Run Analyzer development

Communicate with the user in Dutch. Write new repository artifacts in English, including source code, identifiers, comments, docstrings, logs, errors, test names, documentation, generated output, and commit messages. Preserve existing text in other languages unless asked to change it.

For each completed task that changes files, use an imperative Conventional Commit message of at most 72 characters without a trailing period. Commit and push the changes. End the completion summary with `Commit-Message: <message>` on its own line. For an incomplete task, use `Commit-Message: SKIP Task incomplete`.

Keep the application private and single-user. Use only Garmin's official Personal API and synthetic data in tests. Never use real credentials, access real accounts, deliver email, or deploy during development. Review every field added to the recursive payload allowlist and schema. Keep storage and CLI changes covered with offline tests.
