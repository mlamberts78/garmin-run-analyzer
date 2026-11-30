# Linux runbook

## First start

Use Docker Engine and Docker Compose v2. Clone this repository anywhere you normally keep your projects, then run the commands from the checkout.

```sh
git clone https://github.com/mlamberts78/garmin-run-analyzer.git
cd garmin-run-analyzer
install -m 600 docker-compose.yml.example docker-compose.yml
```

Edit `docker-compose.yml`. Put your Garmin Personal API key under `GARMIN_API_KEY` and choose a password for `DASHBOARD_PASSWORD`. Keep `DELIVERY_MODE: local` until you decide to send reports. The template has empty credential fields and Git ignores the local copy. Keep the local file private. These values are passed to their respective containers and can be read by anyone with Docker administration access. Use `docker compose config --quiet` to validate the file without printing credentials. When entering a literal dollar sign in a Compose value, write it as `$$`. [Garmin Personal API key portal](https://connect.garmin.com/app/settings/personalApiToken) · [Compose interpolation](https://docs.docker.com/reference/compose-file/interpolation/)

```sh
docker compose up -d --build
docker compose logs -f analyzer
```

An empty Docker volume triggers a local bootstrap of the last `HISTORY_DAYS` days. The default is 42. Bootstrap stores summaries and sends no email. It runs once after a successful listing. Normal polling then detects new runs and imports FIT detail. Docker retains the database, exports, and prompt in the named `data` volume when you stop or recreate the containers.

```sh
docker compose ps
docker compose exec analyzer garmin-run-analyzer status
```

The status should show an initialized database and a healthy worker after the first successful listing. To compare a live FIT with Garmin Connect, run `docker compose exec -T analyzer garmin-run-analyzer preview --latest`. Confirm the time offset, timer/moving/elapsed time, distance, cadence, laps and available metrics. A successful local import adds an export with an empty outbox in local mode.

## Private dashboard

Open `http://<server-ip>:2000` from any machine on your local network, or use [127.0.0.1:2000](http://127.0.0.1:2000) on the Docker host. A server hostname also works if your network resolves it. Sign in as `analyzer` with `DASHBOARD_PASSWORD`. Docker publishes port 2000 on the host's interfaces. If the host has a firewall, allow TCP port 2000 from your LAN. Keep the HTTP dashboard on your trusted local network. [Docker port publishing](https://docs.docker.com/engine/network/port-publishing/)

The dashboard shows worker status, recent activities, individual measurements, training history, and downloadable JSON. Initial bootstrap entries are marked **Summary only**. Their available run totals and averages are shown, while laps and time-series samples require the activity FIT file. Use **Fetch run details** on the overview to queue the available summaries. An idle worker checks for requests every two seconds and starts the first batch between scheduled listings. New activities take priority, followed by the most recent historical summaries. Remaining imports and retries continue during scheduled polls. The overview shows how many historical runs remain. Open a run for its detail status and any retry time. Historical enrichment does not queue email. It defers changes to the report while a delivery remains pending or failed, and can update the report after SMTP acceptance. If Garmin has no usable FIT data, the entry stays partial and shows a reason.

Open an activity to see its report and the **Coaching** section. In SMTP mode, **Request coaching by email** prompts the worker to queue and send the stored report, even between Garmin polls. After acceptance, use **Send coaching email again** to send a new message with the current report. A failed delivery offers **Retry coaching email**. The run can have one delivery pending at a time. Request the FIT details first if you want them included for an older summary. Refresh the run page to see whether the latest request is waiting for Garmin, awaiting SMTP delivery, accepted by the server, or failed. For pending deliveries with an error, the page shows when the next attempt becomes eligible. Use **Scheduled** in ChatGPT to read the coaching result when a Gmail task is configured. In local mode, download the run JSON and provide it to ChatGPT with the saved coaching prompt. [ChatGPT Work setup](chatgpt.md)

The prompt editor stores text in the Docker volume. Its default is in Dutch and can also be downloaded separately. Copy the saved prompt into ChatGPT Work to apply it there. To use a different host port, edit the first number in `2000:2000`.

## Optional Gmail delivery

Review Garmin's terms and the data transfer to Gmail and ChatGPT. Enable Google 2-Step Verification and create an app password if your account permits it. Add `SMTP_USER`, `SMTP_FROM`, `SMTP_TO`, and `SMTP_APP_PASSWORD` to the analyzer environment in `docker-compose.yml`. Remove display spaces from the app password. Gmail defaults to implicit TLS on port 465. [Google app passwords](https://support.google.com/accounts/answer/185833) · [Gmail server settings](https://support.google.com/mail/answer/7104828)

```sh
docker compose run --rm analyzer test-mail
```

`test-mail` can run during a Garmin poll. If it reports `smtp_lock_busy`, another SMTP send is in progress. Retry after that send completes. DNS, timeout, refused connection, and TLS problems have separate `smtp_*` codes. A certificate error can indicate a trust-store or certificate problem. `smtp_status_535` means the server rejected authentication. Check the Gmail address and app password in that case.

For `smtp.gmail.com`, the analyzer uses `AUTH LOGIN` when Gmail advertises it on the verified TLS connection. If Gmail reports `smtp_app_password_required`, create an app password for the Google account in `SMTP_USER` and put it in `SMTP_APP_PASSWORD`. If it reports `smtp_browser_sign_in_required`, complete the account sign-in in your browser before retrying. Other variants of reply 534 appear as `smtp_status_534`. [Gmail SMTP error codes](https://support.google.com/mail/answer/3726730) · [Google app passwords](https://support.google.com/accounts/answer/185833)

If port 465 times out or refuses the connection, check outbound SMTP access from the Docker host. Gmail also supports STARTTLS. To try it, set both `SMTP_PORT: "587"` and `SMTP_TLS_MODE: starttls` in the analyzer environment in `docker-compose.yml` and rerun `test-mail`. [Gmail server settings](https://support.google.com/mail/answer/7104828)

Confirm the synthetic test arrives. Set `DELIVERY_MODE: smtp` in `docker-compose.yml`, then apply the change. To send an earlier local run, open it in the dashboard and choose **Request coaching by email**. You can also queue the most recent stored run explicitly with `enqueue --latest`. [ChatGPT Work trigger and coaching prompt](chatgpt.md)

```sh
docker compose up -d analyzer
```

The worker sends queued reports during scheduled cycles and when handling a new dashboard request. To pause SMTP, set `DELIVERY_MODE: local` and apply it with `docker compose up -d analyzer`. You can always download an activity's JSON in the dashboard.

## Operation and recovery

- `docker compose logs -f analyzer` follows the worker log. Use `docker compose logs -f dashboard` for the web service.
- When the dashboard cannot read data or save a request, the page and the dashboard log show a diagnostic code. For a detail or coaching request that remains pending beyond the poll interval, check the run page and analyzer log for errors.
- `status` includes unclaimed dashboard requests, queued historical imports, the last complete listing, gaps in data coverage, errors, and delivery state. A healthy worker can still have a pending or failed email. `doctor` checks the configuration and database. Add `--online` for an authenticated Garmin list check. If a one-shot command reports `worker_lock_busy`, retry after the active cycle.
- `fit_timeout` means the local FIT subprocess exceeded its time limit. The worker retries pending imports according to their backoff and may publish a partial report after the import grace period. A coaching request for a run with details still pending waits for that report. The dashboard keeps recent errors for reference after a successful retry.
- `health` checks worker liveness and listing freshness. Docker Compose reports an unhealthy service. The restart policy acts on process exit. Check status and logs if the worker repeatedly fails.
- A terminal outbox failure retains its payload. After checking Gmail for prior acceptance and correcting the error, run `docker compose exec analyzer garmin-run-analyzer retry-failed <activity_id>`. The Message-ID remains stable.
- To rotate a key or password, update the value in `docker-compose.yml` and run `docker compose up -d`. The token cache is scoped to the Garmin key. Revoke the old credential after verifying the replacement.
- For an update, keep your local Compose file, pull the new code, and run `docker compose up -d --build` again. Review changes to the example for any settings you want to adopt.

## Backup and restore

Stop the services and finish all one-shot commands before saving the database and its write-ahead log together. This backup also contains exports and the saved prompt when present. The included SQLite files and exports contain personal run data.

```sh
docker compose stop
mkdir -p backups
(umask 077; docker compose run --rm --no-deps -T --entrypoint sh analyzer -ec '
  cd /data
  set -- analyzer.sqlite3
  for item in analyzer.sqlite3-wal exports coaching-prompt.md \
    .enrichment-request .enrichment-request.processing .coaching-request-*; do
    if [ -e "$item" ]; then set -- "$@" "$item"; fi
  done
  tar -cf - "$@"
' > "backups/state-$(date -u +%Y%m%dT%H%M%SZ).tar")
docker compose up -d
```

Back up your private Compose file separately. To restore a trusted backup, inspect it with `tar -tf`, keep delivery in local mode, and use an empty volume with the services stopped. Replace the archive path in this example.

```sh
docker compose run --rm --no-deps -T --entrypoint sh analyzer -ec '
  cd /data
  test ! -e analyzer.sqlite3
  test ! -e exports
  test ! -e coaching-prompt.md
  umask 077
  tar -xf - --no-same-owner
' < backups/state-YYYYMMDDTHHMMSSZ.tar
docker compose run --rm analyzer doctor
docker compose up -d
```

For a rollback across a database schema change, restore a compatible backup with the earlier app image. Check restored pending deliveries against Gmail before re-enabling SMTP.
