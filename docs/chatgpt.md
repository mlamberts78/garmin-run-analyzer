# OpenAI and ChatGPT via Secure MCP Tunnel

Use the optional OpenAI tunnel when your MCP server is private and you want to connect ChatGPT from an eligible workspace. The tunnel client opens an outbound connection to OpenAI and adds the hub's access token when it forwards requests to `http://mcp:8765/mcp`. The two MCP services publish no host ports in the Compose example. Other clients can use [their own MCP connection](mcp.md#connect-a-client).

## Set up the tunnel

1. Complete [first start](runbook.md#first-start). In OpenAI Platform, create a Secure MCP Tunnel and associate it with the ChatGPT workspace that will use it. Creating or editing a tunnel requires **Tunnels Read + Manage**. The runtime key and tunnel selection require **Tunnels Read + Use**. You also need permission to add a custom MCP server in the target ChatGPT workspace. [OpenAI tunnel permissions and workspace association](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)
2. Set these values in the ignored `.env` next to the local Compose file. Generate the local MCP token with `openssl rand -hex 32`. If you already set it for another client, reuse it. Restrict the file with `chmod 600 .env`.

   ```dotenv
   OPENAI_TUNNEL_ID=<tunnel-id>
   OPENAI_TUNNEL_API_KEY=<restricted-openai-runtime-key>
   MCP_ACCESS_TOKEN=<random-local-mcp-token>
   ```

   The tunnel runtime key is separate from the Garmin Personal API key and the local MCP token. Preserve the analyzer's `&garmin-api-key` anchor in Compose so MCP can read Garmin. Keep the Garmin key on the host. [Configuration reference](configuration.md#mcp-access-and-the-openai-tunnel) · [Pinned tunnel Docker guide](https://github.com/openai/tunnel-client/blob/v0.0.21/docs/deployment/docker.md)

3. Validate Compose and start the services. The documented outbound route requires HTTPS access to OpenAI.

   ```sh
   docker compose config --quiet
   docker compose up -d --build analyzer dashboard mcp mcp-tunnel
   docker compose ps
   docker compose logs --tail=60 mcp mcp-tunnel
   ```

   Check that both MCP services stay running and that neither shows a host port mapping. The dashboard's **System** view shows tunnel readiness separately from the last successful MCP run report.

## Connect and test in Work

1. Open ChatGPT on the web in the associated workspace. Choose **Plugins → + → Add custom MCP server**, name the connection **Garmin Training Hub**, and choose **Tunnel**. Select the associated tunnel. If ChatGPT asks for upstream authentication, choose **No authentication** for this tunneled connection. The tunnel client supplies the local header to the server. Keep the plugin private to the intended user or workspace and review its permissions. [Add a custom MCP server](https://developers.openai.com/api/docs/guides/custom-mcp-server)
2. Select the Garmin plugin in a conversation and ask it to list your recent activities using `list_recent_activities`. Then ask it to analyze the latest run. Check the returned activity ID and date against Garmin Connect. [Tool verification](mcp.md#verify-the-connection)
3. For scheduled Work tasks, verify that the task can use this plugin and any required write tools in your workspace. Test the publish-and-save workflow in a conversation first. A scheduled run needs access to the same MCP tools. [Scheduled tasks](https://learn.chatgpt.com/docs/automations) · [Coaching workflow](mcp.md#coaching-updates-for-training-schedules)

## Refresh an existing Garmin connection

After updating the services, open the connection's details in **Plugins** and choose **Refresh**. Confirm that activity and health tools appear and, if enabled, that the planning tools appear. For a workspace-managed plugin, ask its administrator or owner to apply the update. [Refresh plugin metadata](https://developers.openai.com/plugins/deploy/connect-chatgpt#refresh-metadata)

## Troubleshooting

- **Tunnel missing in ChatGPT.** Check the target workspace association, OpenAI Platform tunnel permissions, and permission to add custom MCP servers.
- **Tunnel visible, but discovery fails.** Check `docker compose logs --tail=60 mcp mcp-tunnel`, the tunnel runtime credentials, and the shared `MCP_ACCESS_TOKEN`. Verify that the client targets `http://mcp:8765/mcp` and uses the template's token header configuration.
- **Readiness differs from the last report.** Readiness describes the tunnel connection, while the report timestamp changes when MCP successfully returns a run. Ask for a run to exercise the full route. [OpenAI tunnel troubleshooting](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels#troubleshooting)
