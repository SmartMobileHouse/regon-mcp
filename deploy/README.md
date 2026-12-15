# Hosting regon-mcp behind Caddy

For a server that already runs Caddy in Docker. regon-mcp runs as one more
container; Caddy terminates HTTPS and forwards `POST /regon` to it.

1. Create a network that only Caddy and regon-mcp share:

   ```bash
   docker network create mcp_edge
   ```

2. Add that network to the Caddy service in its own Compose file:

   ```yaml
   services:
     caddy:
       networks:
         - web        # whatever it already has
         - mcp_edge
   networks:
     mcp_edge:
       external: true
   ```

3. Create `deploy/.env` next to the Compose file, readable only by you:

   ```bash
   cat > deploy/.env <<EOF
   REGON_PUBLIC_URL=https://mcp.example.com/regon
   REGON_TOKEN_SECRET=$(python3 -c 'import base64,os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())')
   EOF
   chmod 600 deploy/.env
   ```

   The secret seals every sign-in token. Keep it out of git and backups you
   share. Changing it signs every user out; losing it does the same, and
   nothing else.

4. Add both parts of [`Caddyfile.snippet`](Caddyfile.snippet) to the
   Caddyfile. The global options block removes sign-in tokens and full IP
   addresses from Caddy's error log.

5. Point DNS for the hostname at the server, then start everything:

   ```bash
   docker compose -f deploy/docker-compose.yml up -d --build
   docker compose up -d caddy        # in Caddy's own project, to join the network and reload
   ```

6. Check it. Without a sign-in the server must answer `401` and point to its
   sign-in metadata, which must load:

   ```bash
   curl -si https://mcp.example.com/regon -X POST \
     -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
     -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | grep -i -E '^HTTP|www-authenticate'
   curl -s https://mcp.example.com/.well-known/oauth-authorization-server/regon
   ```

   Then add `https://mcp.example.com/regon` as a custom connector in Claude
   with no request headers; Claude opens the sign-in page.

## What is and is not protected

- The container is read-only, unprivileged and capped in memory, CPU and
  process count. The image is built from `uv.lock` on base images pinned by
  digest.
- The server refuses more than 8 lookups at once and 5 a second in total,
  more than 1 a second (bursts of 10) per signed-in GUS key, and sign-in
  attempts beyond the same rate per network address. This is built into
  regon-mcp, so it applies to this path only and Caddy needs no plugin. The
  per-address part relies on the `X-Forwarded-For` line in the snippet and on
  the container being reachable only through Caddy.
- Uploads are capped in size (64 KB) but not in time: Caddy has no default
  deadline for a slowly sent request body, so slow clients can hold
  connections. The server refuses more than 100 at once. To bound it at the
  edge, add this to Caddy's global options block; it applies to every site on
  that Caddy, so check it suits them first:

  ```
  servers {
  	timeouts {
  		read_body 30s
  	}
  }
  ```
- To update, rebuild from a newer tag. Re-pin the base image digests in the
  `Dockerfile` from time to time to pick up operating-system fixes.
