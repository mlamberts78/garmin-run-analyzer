# Linux runbook

## Install and verify locally

Use Linux, Docker Engine, and Docker Compose v2. Place the checkout at `/appl/garmin-run-analyzer/repo`. Use a nonzero service UID/GID that can own the bind-mounted files. The example uses `10001:10001`. Run the following from the checkout with local sudo access.

```sh
cd /appl/garmin-run-analyzer/repo
sudo install -d -o "$(id -u)" -g "$(id -g)" -m 0700 ../runtime
sudo install -d -o 10001 -g 10001 -m 0700 ../runtime/data ../runtime/secrets
sudo install -o "$(id -u)" -g "$(id -g)" -m 0600 config/analyzer.env.example ../runtime/analyzer.env
```

Create a Garmin Personal API key in the account portal and review the terms. On the server, enter the key directly into an owner-only file with a local editor or secret manager. For a first installation, use `sudo install -o 10001 -g 10001 -m 0600 /dev/null ../runtime/secrets/garmin_api_key`, then edit it with `sudoedit ../runtime/secrets/garmin_api_key`. Verify owner and mode after editing. Put the single key in the file with an optional trailing newline. Keep keys and payloads out of Git, terminal output, CI and chat logs. [Garmin Personal API key portal](https://connect.garmin.com/app/settings/personalApiToken)

`GRA_RUNTIME_DIR`, `APP_UID` and `APP_GID` are Compose interpolation inputs. `GRA_RUNTIME_DIR` must resolve to the absolute private runtime directory outside the checkout. `compose.yaml` passes all other settings individually into the container. Shell environment variables of the same names can override values from the file. Garmin and SMTP credential values belong in their two mounted files. Leave `DELIVERY_MODE=local` during acceptance.

Pass `--env-file` on every Compose invocation from this checkout, including `logs`, `ps`, and `stop`. Compose reads the project before it can find the running container, so it still needs `GRA_RUNTIME_DIR` for an existing service.

```sh
docker compose --env-file ../runtime/analyzer.env logs -f analyzer
```

```sh
docker compose --env-file ../runtime/analyzer.env config --quiet
docker compose --env-file ../runtime/analyzer.env build
docker compose --env-file ../runtime/analyzer.env run --rm analyzer doctor
docker compose --env-file ../runtime/analyzer.env run --rm analyzer doctor --online
docker compose --env-file ../runtime/analyzer.env run --rm -T analyzer preview --latest
docker compose --env-file ../runtime/analyzer.env run --rm analyzer bootstrap --days 42
docker compose --env-file ../runtime/analyzer.env run --rm analyzer once
docker compose --env-file ../runtime/analyzer.env up -d
docker compose --env-file ../runtime/analyzer.env exec analyzer garmin-run-analyzer status
```

The online doctor request is the account authentication gate. Preview and inspect the latest run locally against Garmin Connect. Confirm the start offset, distance, timer/moving/elapsed time, cadence, laps and available Fenix 8 metrics. Check that exported fields contain no route, device serial, owner identity or free text. Sync a fresh run and confirm one new export and an empty outbox in local mode. Keep a preview or export under the same private data permissions if you redirect stdout to a file.

## Private dashboard

The dashboard is an optional Compose service. It shows the analyzer's status, saved activities and their available measurements. Summary-only bootstrap imports display as partial. The prompt editor stores your own text in `runtime/data/coaching-prompt.md`. Copy the saved text into your ChatGPT Work workflow when you want your coaching instructions to change there.

From the checkout, create an owner-only dashboard password file once. Match the configured `APP_UID` and `APP_GID` if they differ from the defaults. Use a strong password and save it to your password manager. Keep the secret out of `analyzer.env`.

```sh
sudo install -o 10001 -g 10001 -m 0600 /dev/null ../runtime/secrets/dashboard_password
sudoedit ../runtime/secrets/dashboard_password
docker compose --env-file ../runtime/analyzer.env build analyzer
docker compose --env-file ../runtime/analyzer.env --profile dashboard up -d
```

From your workstation, start a tunnel to the server. Replace `user@marc-rocky` with the SSH login you use. Then open `http://127.0.0.1:8765` and sign in as `analyzer` using the dashboard password.

```sh
ssh -N -L 8765:127.0.0.1:8765 user@marc-rocky
```

`DASHBOARD_PORT` sets the server-side loopback port. If you change it, adjust the destination port on the SSH command. The dashboard reads the same database as the analyzer and has a separate password. Keep it bound to loopback. To stop just the dashboard, use `docker compose --env-file ../runtime/analyzer.env --profile dashboard stop dashboard`.

## Optional Gmail delivery

Review Garmin's terms and the implications of transferring personal activity measurements to Gmail and ChatGPT. Enable Google 2-Step Verification and generate an app password if your account permits it. Store the app password without display spaces in `../runtime/secrets/smtp_app_password`, with the service owner and mode `0600`. Set `SMTP_USER`, `SMTP_FROM` and `SMTP_TO` to the intended account values. Use implicit TLS on port 465 or required STARTTLS on port 587. The explicit synthetic test also works in local mode. [Google app passwords](https://support.google.com/accounts/answer/185833) · [Gmail server settings](https://support.google.com/mail/answer/7104828)

```sh
docker compose --env-file ../runtime/analyzer.env stop analyzer
docker compose --env-file ../runtime/analyzer.env run --rm analyzer doctor
docker compose --env-file ../runtime/analyzer.env run --rm analyzer test-mail
```

After confirming the test arrives and does not match your trigger, configure ChatGPT Work if the incoming-email trigger is available for your account. Set `DELIVERY_MODE=smtp` in the runtime configuration, run `doctor` again, then explicitly queue one stored run and process it. `enqueue --latest` is idempotent and performs no SMTP. Review Gmail and the ChatGPT workflow to confirm each stage independently. [Dutch coaching prompt and trigger guidance](chatgpt.md)

```sh
docker compose --env-file ../runtime/analyzer.env run --rm analyzer enqueue --latest
docker compose --env-file ../runtime/analyzer.env run --rm analyzer once
docker compose --env-file ../runtime/analyzer.env up -d --force-recreate
```

Existing local-only runs are not auto-queued after switching modes. To disable delivery, set `DELIVERY_MODE=local` and recreate the service with `up -d --force-recreate`. A plain Compose restart will keep the original environment. Manual fallback is to review a JSON file in `runtime/data/exports` and share only the data you choose to provide. [Docker Compose restart](https://docs.docker.com/reference/cli/docker/compose/restart/)

## Operation and recovery

- `status` reports the last complete listing, the most recent uncovered lookback gap, recent errors, pending import/export counts, and delivery states. A gap persists as a record of missing coverage. If needed, stop the service and use `bootstrap --days N` to fill it within the supported history limit with local-only summaries.
- `health` checks the watch lease, heartbeat and listing freshness locally. `upstream_degraded` reports a Garmin error, `stale_listing` reports an overdue complete listing, `worker_cycle_failed` reports a failed local cycle, and `worker_stalled_or_stopped` reports an absent or stale heartbeat. Docker marks unhealthy containers but `restart: unless-stopped` restarts on process exit, not on healthcheck failure. Investigate recurring failures using status and bounded container logs.
- For a terminal outbox failure, fix the reported error, check Gmail for possible prior acceptance, then run `retry-failed <activity_id>` followed by `once` or allow `watch` to pick it up. Message-ID stays stable. Restoring an old database can also repeat delivery. Review the queue before re-enabling SMTP.
- Missing or corrupt FIT is retried on poll cycles until the import grace period. After that, the local export records partial data. A batch processes at most `BATCH_SIZE` imports and deliveries each cycle. Increase it only if the backlog warrants it. `MAX_LOOKBACK_DAYS` applies to live discovery and preview. Explicit bootstrap has a separate days limit of 365.
- A shared lock serializes operations that fetch Garmin data or send mail. If a one-shot command returns `worker_lock_busy`, retry between polling cycles or stop the service, run the command, and restart. Stop all service and one-shot instances before changing the files manually.
- To rotate the Garmin key, stop the service, replace the owner-only key file and remove `runtime/data/token.json`. Run `doctor --online`, revoke the old key, and start the worker. For SMTP rotation, replace the app password, verify with the synthetic `test-mail`, revoke the previous password, then start the worker.
- Rootless Docker and user-namespace remapping can change the host UID/GID that corresponds to the container identity. Map ownership to the service identity using host-specific tooling and verify with `doctor`. On SELinux use an appropriate private container label for the two bind mounts, such as a local Compose override with the appropriate SELinux bind option. Preserve mode `0700` directories and `0600` files. Keep `/data` on local persistent storage that supports SQLite WAL and file locks. [Docker bind mount options](https://docs.docker.com/reference/compose-file/services/#volumes)

## Backup, restore and rollback

Stop the worker and optional dashboard, and finish all one-shot commands to keep exports, prompt and database in sync. Take a SQLite online-backup API snapshot through Python even with the service stopped. The SQLite backup API includes committed WAL state. Store the archive in a restricted encrypted backup location outside the checkout and use its own retention policy.

```sh
docker compose --env-file ../runtime/analyzer.env --profile dashboard stop
docker compose --env-file ../runtime/analyzer.env run --rm --entrypoint python analyzer -c \
  'import os, sqlite3; os.umask(0o077); a=sqlite3.connect("file:/data/analyzer.sqlite3?mode=ro", uri=True); b=sqlite3.connect("/data/.snapshot.sqlite3"); a.backup(b); b.close(); a.close()'
sudo install -d -m 0700 /appl/garmin-run-analyzer/backups
sudo sh -c 'umask 077; cd ../runtime/data || exit; set -- .snapshot.sqlite3 exports; if [ -f coaching-prompt.md ]; then set -- "$@" coaching-prompt.md; fi; tar -czf "/appl/garmin-run-analyzer/backups/state-$(date -u +%Y%m%dT%H%M%SZ).tar.gz" "$@"'
sudo rm ../runtime/data/.snapshot.sqlite3
docker compose --env-file ../runtime/analyzer.env up -d
```

Include `--profile dashboard` in the final `up` command if you used the dashboard before the backup.

Back up credentials separately in a secret manager. The archive intentionally omits the token cache and live lock/heartbeat files. To restore, stop all analyzer instances and set the environment to local mode. Inspect the trusted archive with `tar -tzf`, extract it to a new mode-`0700` staging directory under `runtime`, and rename `.snapshot.sqlite3` to `analyzer.sqlite3`. Set the staged tree to the mapped UID/GID, with `0700` directories and `0600` files. Rename the current `data` directory to a private rollback location and move the staged directory into its place. Run offline `doctor` and `status`, then `once` locally to verify imported state and repaired exports. Re-enable SMTP only after reconciling restored pending deliveries against Gmail.

Before an update, save the running image identity, the current Git revision, runtime settings, and the SQLite-consistent backup. Stop the service, check out the intended revision, run the test and Compose checks, build, run `doctor`, and recreate. For rollback, rebuild or retag the previous image and restore its pre-update snapshot if the database schema advanced. Do not start an older image against a schema it does not support. Compare Gmail delivery state before resuming SMTP.
