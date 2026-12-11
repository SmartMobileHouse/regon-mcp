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

3. Add both parts of [`Caddyfile.snippet`](Caddyfile.snippet) to the
   Caddyfile. The global options block matters: without it Caddy can write a
   caller's GUS key to its error log.

4. Point DNS for the hostname at the server, then start everything:

   ```bash
   docker compose -f deploy/docker-compose.yml up -d --build
   docker compose up -d caddy        # in Caddy's own project, to join the network and reload
   ```

5. Check it:

   ```bash
   curl -s https://mcp.smartmobilehouse.com/regon \
     -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
     -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
   ```

## What is and is not protected

- The container is read-only, unprivileged and capped in memory, CPU and
  process count. The image is built from `uv.lock` on base images pinned by
  digest.
- The server refuses more than 8 lookups at once and 5 a second in total, and
  more than 1 a second (bursts of 10) from one address. This is built into
  regon-mcp, so it applies to this path only and Caddy needs no plugin. It
  relies on the `X-Forwarded-For` line in the snippet and on the container
  being reachable only through Caddy.
- To update, rebuild from a newer tag. Re-pin the base image digests in the
  `Dockerfile` from time to time to pick up operating-system fixes.
