# Garmin MCP for ChatGPT Work

The MCP server and private tunnel connect ChatGPT Work to the official Garmin Personal API through the analyzer. After your watch syncs with Garmin Connect, ask Work for your latest run. The live tool can find it between scheduled polls. The analyzer returns the same sanitized measurements, trends, laps and history as the dashboard. Work writes the coaching response in the conversation.

## Start on Rocky

1. In OpenAI Platform, create a Secure MCP Tunnel associated with the same ChatGPT workspace where you will create the plugin. Create a restricted tunnel runtime key with Tunnels Read + Use. Creating or managing the tunnel requires Tunnels Read + Manage. Keep the tunnel ID and runtime key for the next step. [OpenAI Secure MCP Tunnel guide](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)
2. From the checkout, create `docker-compose.yml` with `install -m 600 docker-compose.yml.example docker-compose.yml` if you are setting up a new installation. Set the Garmin key and dashboard password in that file. If you already have a local Compose file, bring it up to date and keep your credentials. [Update an existing installation](runbook.md#update)
3. Create or edit the ignored `.env` in the checkout. Keep it accessible only to you. Generate the internal token with `openssl rand -hex 32`. Store the credentials locally using these names.

   ```dotenv
   OPENAI_TUNNEL_ID=
   OPENAI_TUNNEL_API_KEY=
   MCP_ACCESS_TOKEN=
   ```

4. Start the application and look for the MCP server and tunnel client in the service list.

   ```sh
   docker compose config --quiet
   docker compose up -d --build
   docker compose ps
   docker compose logs --tail=60 mcp mcp-tunnel
   ```

Both MCP containers use a separate Docker network and publish no ports. The tunnel client makes the outbound connection to OpenAI and supplies the internal access token on its requests to the MCP server. The MCP server receives the Garmin key and the internal access token. The tunnel runtime key stays with the tunnel client. [Tunnel client Docker configuration](https://github.com/openai/tunnel-client/blob/v0.0.21/docs/deployment/docker.md)

## Connect and test in Work

1. In ChatGPT on the web, select **Plugins → + → Add custom MCP server**. Name the plugin Garmin Run Analyzer, choose **Tunnel**, and select the tunnel associated with your workspace. The tunnel handles the upstream token. Select **No authentication** for the ChatGPT plugin itself if prompted. Keep the plugin private to your intended workspace. [Add a custom MCP server](https://developers.openai.com/api/docs/guides/custom-mcp-server)
2. Confirm that tool discovery lists `get_latest_run`, `list_recent_runs`, `get_run`, and `list_recent_activities`. In a Work conversation, select the Garmin plugin and ask, “Analyseer mijn laatste run. Was mijn tempo stabiel en wat raad je aan voor mijn volgende training?” Compare the reported activity ID and date with Garmin Connect. Ask a follow-up about that same run and check the ID again.
3. Check the **PORTS** column of `docker compose ps`. `mcp` and `mcp-tunnel` must show no host port mappings. A container port by itself is not a host mapping. If the tunnel is absent from ChatGPT, check the workspace association and tunnel permissions. If it is visible but discovery fails, check the service logs and that both services use the same internal token. [OpenAI tunnel troubleshooting](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels#troubleshooting)

## Refresh an existing Garmin connection

After updating the containers, open **Plugins** in ChatGPT on the web, open the details of your existing Garmin Run Analyzer connection, and select **Refresh**. Confirm `list_recent_activities` appears and is enabled. For an app published by your workspace, ask the workspace admin or owner to apply the update. [OpenAI instructions for refreshing plugin metadata](https://developers.openai.com/plugins/deploy/connect-chatgpt#refresh-metadata) · [Workspace app updates](https://help.openai.com/en/articles/12584461-developer-mode-and-full-mcp-connectors-in-chatgpt-beta)

Start a new Work conversation, select the Garmin plugin with `@`, and ask it to use `list_recent_activities` to list your recent training across sports. If the tool is available but returns only runs, use **Sync now** on the dashboard for recent activities or **Garmin imports → Import history → Import activities** for older history. Check that the activities appear under **Recent activities** on the dashboard and ask again.

## Tools

| Tool | Result |
| --- | --- |
| `get_latest_run` | Checks Garmin for the last seven days and returns the newest run by start time. Missing details or FIT data produce a partial report and a reason. If the live check fails, a cached result shows the last stored run with a warning. Requests within 30 seconds can reuse the latest check. |
| `list_recent_runs` | Lists up to 20 stored runs with activity ID, local start time, distance, timer time, pace and data quality. The default is five. |
| `get_run` | Retrieves a report by activity ID, including a recent live snapshot while it is waiting for the normal import. |
| `list_recent_activities` | Returns up to 20 stored activities across sports with available timer time, distance, average heart rate, power and rowing stroke rate. Filter by an exact Garmin activity type such as `walking` or `indoor_rowing`. Use **Sync now** to check for new summaries before the next poll. |

Ask your question in ChatGPT with the plugin enabled. The server includes guidance on run identity, cached results, data gaps and follow-up questions. The dashboard's **MCP tunnel** card shows when the MCP service last returned a run report, including a cached report. The readiness check and report timestamp measure separate events. [Optional Dutch coaching example](coaching-prompt-nl.txt)
