# Connect an MCP client

The Model Context Protocol (MCP) is an open protocol for discovering and calling tools. Garmin Training Hub supplies activity, performance, health, and planning tools. A connected AI assistant interprets the results and can save the feedback or carry out a requested workout change. Compatible clients include Claude Code, ChatGPT through its Secure MCP Tunnel, and other clients that support the transport and authentication described here. [MCP transport specification](https://modelcontextprotocol.io/specification/latest/basic/transports)

## Connect a client

### Start the server

1. Complete [first start](runbook.md#first-start). Generate a secret with `openssl rand -hex 32`. Save it as `MCP_ACCESS_TOKEN` in the ignored `.env` next to your local Compose file, and restrict the file's permissions with `chmod 600 .env`.
2. Select your connection path below. When using an existing private route or a local client, start MCP without the OpenAI tunnel.

   ```sh
   docker compose config --quiet
   docker compose up -d --build mcp
   docker compose ps
   docker compose logs --tail=60 mcp
   ```

   Starting `mcp` also starts its analyzer dependency if needed. The dashboard can keep running independently. The [OpenAI integration guide](chatgpt.md) has the command for starting the tunnel as well.

### Choose the endpoint

| Client location | Endpoint and requirements |
| --- | --- |
| Container on the project's `mcp-link` Docker network | `http://mcp:8765/mcp`. The client sends the access-token header. |
| Process on the Docker host | Add a loopback-only mapping to the private Compose file and use `http://127.0.0.1:8765/mcp`. This includes local MCP diagnostic tools and Claude Code running on that host. |
| Client on another machine | Use a trusted private network with a secured proxy or a protected HTTPS endpoint the client can reach. The URL must include `/mcp`. |
| Supported OpenAI client | Use the [OpenAI Secure MCP Tunnel](chatgpt.md). Its client reaches the private Docker endpoint and injects the local token. |
| Claude remote connector | See the [Claude guide](claude.md) for Anthropic's HTTPS and custom-header requirements. |

For a client on the Docker host, add the following under `services.mcp` in your **private** `docker-compose.yml`, then recreate the service.

```yaml
    ports:
      - "127.0.0.1:8765:8765"
```

For an existing reverse proxy, forward `/mcp` using the Streamable HTTP transport. The server validates the upstream `Host`, which must be `mcp:8765`, `127.0.0.1:8765`, or `localhost:8765` with the default container port. Configure the proxy to send the host of the actual upstream. Keep the token header and request bodies intact, and keep the SDK's origin validation in place. If the client runs on a provider's servers, its connection must reach your secure endpoint from there. A URL that works from your LAN does not establish that reachability. [MCP transport security](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)

### Client settings

Use **Streamable HTTP** at the full URL ending in `/mcp`. The hub has one stateless HTTP endpoint with JSON responses. It provides neither a stdio entry point nor the legacy standalone SSE transport. The client must send `X-GRA-MCP-Token` with the value configured as `MCP_ACCESS_TOKEN`. A bearer token in `Authorization` alone will fail. The hub does not run an OAuth authorization server.

Generic settings for a local client are shown below. This illustrates the fields to configure in your client. The exact file format and secret handling depend on the client.

```text
Transport   Streamable HTTP
Server URL  http://127.0.0.1:8765/mcp
Header      X-GRA-MCP-Token
Value       <the locally configured MCP_ACCESS_TOKEN>
```

### Verify the connection

1. Connect the client and list tools. You should see `list_recent_activities`, `get_latest_run`, and the health and performance tools. Use the client's refresh option after a server upgrade. [MCP Inspector](https://github.com/modelcontextprotocol/inspector) can also discover tools using Streamable HTTP and the same access-token header.
2. Call `list_recent_activities` with `{"limit": 1}`. It queries local data. An empty list can be valid before bootstrap or when Garmin returned no activities.
3. Call `get_latest_run` after syncing a run to Garmin Connect. Compare the returned activity ID and date with Garmin Connect. The server checks the last seven days, shares checks for 30 seconds, and labels cached or partial results. A follow-up should use `get_run` with the same ID.
4. If you enabled workout management, check `get_workout_management_status` and [verify workout publication separately](workouts.md#verify-publication). Planning tools appear only when workout management is enabled, apart from the status tool.

## Security and permissions

Keep the MCP endpoint on a trusted network or use an authenticated, TLS-protected path (such as the private OpenAI tunnel). Keep port 8765 off the public internet. The hub's access token is shared across enabled tools and has no separate read and write scopes. A client may support tool permissions, but annotations alone do not enforce roles.

Read tools return private training and health information. Write tools can save analyses and coaching updates, change preferences, and, when enabled, publish or modify workouts. Explicit requests and existing server-side ownership and removal checks govern workout writes. Some removals require a dashboard confirmation. Data retrieved by an external client is handled under the applicable provider policies. Keep Garmin credentials on the host. [Storage and exposure](runbook.md#private-dashboard) · [Workout safeguards](workouts.md#publication-and-safeguards)

## Tools and example prompts

Discover the exact input schema and annotations with your client's tool list (`tools/list`). This guide groups tools by task. [Workout tool families](workouts.md#mcp-tools)

| Task | Tools and example |
| --- | --- |
| Analyze a run | `get_latest_run`, `list_recent_runs`, `get_run`. “Analyze my latest run. How steady were pace and heart rate?” |
| Compare sports or explain a session | `list_recent_activities`, `get_training_context`. “Compare my recent rides and rows. What can we tell from the recordings?” |
| Review longer-term performance | `get_performance_history` for running, cycling, or rowing, filtered by environment and period. “How has my aerobic efficiency changed in the last three months?” |
| Review recovery | `get_daily_health`, `get_health_history`, `get_recovery_status`. “How do my last two weeks of sleep, HRV, and resting heart rate compare?” |
| Revisit coaching feedback | `save_activity_analysis`, `get_activity_analysis`, `save_coaching_update`, `get_coaching_updates`. “What did we conclude about my last threshold session?” |
| Read the optional published calendar feed | `list_planned_workouts` lists dates and titles for the next 1–30 days. “What has Garmin published for the next week?” |
| Plan around an event and recovery | `get_coaching_context`, `get_training_preferences`, `get_garmin_events`, and the optional workout tools. “Are my Garmin race goals realistic? Plan and publish next week within my available time.” |

Health history accepts up to 90 days per query. Activity training context combines preceding days (7 by default) and available timestamped readings around the activity. Whole-day values and measurements with unknown timing remain separate from pre-workout data. An absent value is distinct from a measured zero. The result carries source, freshness, and coverage information. The [Garmin integration guide](garmin-api.md#health-availability) lists important data gaps.

## Saved activity analyses

Ask your assistant to analyze the activity and save the result. `save_activity_analysis` stores Markdown against an imported activity ID. A new analysis replaces the current entry and keeps its original creation time. A live run must be imported locally before the hub can save an analysis. Open the activity or its **Analysis** link in the calendar to see the saved text. You can also download the run JSON and provide it directly to an assistant.

## Coaching updates for training schedules

Use this workflow in a conversation or in a scheduled task if your client allows scheduled MCP access and the necessary write tools.

1. Read recent training, execution, recovery, preferences (including ambition), availability, and Garmin objectives. Use `get_coaching_context` when workout management is enabled.
2. Publish the requested week or month with the appropriate planning tools. Continue any in-progress batches and check which workouts were verified in Garmin, kept locally, skipped, or unconfirmed.
3. Call `save_coaching_update` with a date in the week or month. Keep it around 100–150 words, or shorter when little changed. Describe recent progress, realistic race objectives, the actual planned focus and volume, and reasons for material changes, including deviations from the chosen ambition when relevant.
4. After a meaningful revision, use `get_coaching_updates` to read the period's saved update and revise the planning portion while keeping earlier observations that still apply.

The hub stores one current update per week or month, preserves older periods, and displays the applicable update on the dashboard and calendar. The assistant writes the message. The hub stores and displays it. [Where to find saved coaching](user-guide.md#saved-analyses-and-coaching)

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Connection refused or timed out | Confirm the service is running, then verify the route from the client's machine or provider network. The Docker hostname `mcp` works only on the Docker network. |
| HTTP 401 | Supply exactly one `X-GRA-MCP-Token` header and match the configured value. Verify any tunnel or proxy forwards the header to MCP. |
| HTTP 421 or 403 | Check the upstream host and origin validation. A proxy should send the host of the permitted upstream to MCP. |
| Wrong transport or path | Use Streamable HTTP with the full `/mcp` path. A browser page load is not an MCP handshake. |
| Tools missing | Refresh client discovery. Make sure the client has enabled the tools. Confirm that optional workout management is enabled if you need its tools. |
| Connection works but data is empty or partial | Look at the dashboard's sync status and report warnings. Confirm the date, sport, and whether Garmin has completed syncing. [Import troubleshooting](runbook.md#troubleshooting) |
