# mcp_oauth_agent

An agent whose MCP tool is guarded by **ADK-native OAuth (OIDC)**. When the MCP
server rejects a `tools/call` with `401` until a bearer token is presented,
google-adk runs the OAuth flow for you: it emits an `adk_request_credential`
event with an authorize URL, an OAuth-capable client prompts for authorization, the user logs in, and ADK exchanges the code for a token and retries the
call with `Authorization: Bearer <token>`.

Only two `McpToolset` arguments turn this on:

```python
McpToolset(
    connection_params=StreamableHTTPConnectionParams(url=...),
    auth_scheme=OpenIdConnectWithConfig(authorization_endpoint=..., token_endpoint=..., scopes=[...]),
    auth_credential=AuthCredential(
        auth_type=AuthCredentialTypes.OPEN_ID_CONNECT,
        oauth2=OAuth2Auth(client_id=..., client_secret=..., redirect_uri=...),
    ),
)
```

## Setup

1. Register an OAuth client with your OIDC provider (e.g. a Volcengine user
   pool). Register the exact callback URI used by your OAuth-capable client.
2. Provide the settings via environment (a `.env` file next to your run works):

   ```dotenv
   MCP_OAUTH_URL=https://<your-mcp-server>/mcp
   OIDC_ISSUER=https://<your-user-pool>/           # authorize/token derived from this
   OIDC_CLIENT_ID=<client id>
   OIDC_CLIENT_SECRET=<client secret>
   OIDC_REDIRECT_URI=https://<your-client>/callback
   # optional:
   # OIDC_SCOPES=openid profile email
   # OIDC_AUTHORIZATION_ENDPOINT=https://.../authorize
   # OIDC_TOKEN_ENDPOINT=https://.../oauth/token
   ```

   The issuer's endpoints can be read from
   `<issuer>/.well-known/openid-configuration`.

3. Run `adk api_server examples`, connect your OAuth-capable client, and select
   **mcp_oauth_agent**. Complete the authorization prompt when a tool requests access.

## Notes

- `client_secret` stays on the server that runs the agent; it is never sent to
  the browser. Sharing the running service is fine — each user logs in with
  their own account.
- The redirect URI must exactly match one registered on the OAuth client, or the
  provider returns `redirect_uri mismatch`.
