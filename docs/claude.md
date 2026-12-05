# Connect Claude

Claude Code can use a Streamable HTTP server with a custom request header from the machine where the client runs. Claude's hosted custom connectors use Anthropic's network and need a reachable HTTPS endpoint. The OpenAI Secure MCP Tunnel in the Compose example is specific to OpenAI clients.

## Claude Code on the Docker host

1. [Start MCP and add its loopback-only port mapping](mcp.md#choose-the-endpoint). Use a protected HTTPS URL instead if Claude Code runs on a different machine with access to that endpoint.
2. In your Claude Code working directory, add this server to `.mcp.json`. Merge it into the existing `mcpServers` object if you already have one.

   ```json
   {
     "mcpServers": {
       "garmin-training-hub": {
         "type": "http",
         "url": "http://127.0.0.1:8765/mcp",
         "headers": {
           "X-GRA-MCP-Token": "${MCP_ACCESS_TOKEN}"
         }
       }
     }
   }
   ```

3. Make the value of `MCP_ACCESS_TOKEN` available in the environment that launches Claude Code. Setting it in Compose's `.env` does not export it to another process. Keep the secret out of the committed client configuration. Claude Code expands the environment reference in the header. [Claude Code HTTP setup and variable expansion](https://code.claude.com/docs/en/mcp#environment-variable-expansion-in-mcpjson)
4. Open Claude Code, approve the project MCP configuration if prompted, and check `/mcp`. Ask Claude to call `list_recent_activities` with `limit: 1` before trying a coaching or publication workflow. [Verify the connection](mcp.md#verify-the-connection)

## Claude web, Cowork, and Desktop

Remote connectors configured in a Claude account connect from Anthropic's infrastructure, even when opened in Claude Desktop. Anthropic documents a publicly reachable HTTPS endpoint on port 443, subject to its network and workspace requirements. A LAN address or Docker-internal URL will fail for this connection. The desktop mechanism for a locally launched subprocess is separate. This server exposes Streamable HTTP and has no stdio entry point. [Anthropic remote connectors and network requirements](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp)

If you already operate a secured HTTPS endpoint for MCP, go to Claude's **Connectors** and add a custom remote connector with the full HTTPS `/mcp` URL. Under **Sign-in method**, choose **API key** and **Custom header** if your account allows this header name. Enter `X-GRA-MCP-Token` and the hub's token. Anthropic may require approval for an unrecognized header. If your connector only supports OAuth or a bearer header and you lack a suitable authentication gateway, use the direct Claude Code connection above. Keep the dashboard private and avoid exposing the container port directly. [Proxy and upstream host requirements](mcp.md#choose-the-endpoint)

Enable the connector in a conversation and call a read tool first. These steps follow the documented client and server settings. Availability depends on network access, account policy, and whether Claude accepts the header.
