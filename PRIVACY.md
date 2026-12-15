# Privacy policy for regon-mcp

_Last updated: 15 December 2026_

regon-mcp is an open-source connector that lets an AI assistant look up
businesses in REGON, the public register of Polish business entities kept by
Statistics Poland (Główny Urząd Statystyczny, GUS). It is published by Smart
Mobile House. This policy covers both ways of using it:

- **Self-hosted**: you run the program on your own computer with your own GUS
  key. Smart Mobile House receives nothing.
- **Hosted**: you connect to the server Smart Mobile House runs at
  `https://mcp.smartmobilehouse.com/regon`.

## What the connector receives

The tool calls your assistant makes: a NIP, REGON or KRS number and the name
of a report, together with the technical details every web request carries
(request headers and MCP protocol metadata such as the client's name). It does not receive your conversation, your
files, your Claude account details or any memory of earlier chats, and it does
not ask for them.

The hosted server has no user accounts. It does not know who you are and
sets no cookies.

**Your GUS key.** To connect, you sign in with your own GUS API key on a page
served by the hosted server. The key is checked with GUS once, then sealed
(encrypted, so only the hosted server can read it) into the sign-in tokens
that the app you connect, such as Claude, keeps for you. With each call the
app sends the token back; the server opens it, uses the key to open a session
with GUS for that one call, asks GUS to close the session, and discards it.
The server itself **never stores, logs or caches** your key, never includes it
in a response, and sends it nowhere except directly to GUS.

The tokens expire: an access token after one hour, the token that renews it
30 days after it was last used, and every sign-in 90 days after you entered
your key. Disconnecting the connector removes them from
the app. Because the server keeps no record of tokens it cannot cancel one
early, but it can cancel all of them at once by changing its encryption key.

## What it does with them

Each identifier is sent to the GUS BIR1 service
(`wyszukiwarkaregon.stat.gov.pl`) to fetch the matching register record, and
the record is returned to your assistant. That is the only use.

- Identifiers and results are held in memory for the length of one request and
  are **not written to disk, logged or cached** by the connector.
- Nothing is used for analytics, advertising or profiling, and nothing is sold
  or shared with anyone other than GUS.
- GUS receives the identifier and the address of the server that sent it. For
  the hosted server that is our server's address, not yours. GUS handles it
  under its own terms: <https://api.stat.gov.pl/Home/RegonApi>.

## Server logs and rate limiting (hosted server only)

The hosted server keeps no access logs: it does not record your IP address,
the identifiers you look up or your GUS key. Technical messages from the
software itself (for example that a request to GUS was made or failed) may be
logged to keep the service running; they contain none of these. If a request
fails because the service is unavailable, the web server records an error
entry with the time and a shortened IP address (its last part removed), never
your GUS key or what you looked up.

To stop one user from crowding out the others, the server keeps in memory,
for a short time (normally under half a minute after the last request), a
fingerprint of each recent user's GUS key (a one-way hash, from which the key
cannot be recovered) and the IP address of recent sign-in attempts. Neither is
written to disk.

## Personal data in the register

REGON is a public register. Records of sole traders (natural persons running a
business) contain the person's name and business address. The connector returns
these records with their fields renamed to English and keeps no copy. If you store or reuse them,
you are responsible for doing so lawfully, including under the GDPR. Requests
to correct a register entry go to GUS, which is the controller of the register.

## Your rights and how to reach us

Because the hosted server stores no lookups and no account data, there is
nothing about you for us to show, correct or delete. For any privacy question or request, write to
**privacy@smartmobilehouse.com**.

Smart Mobile House, <https://smartmobilehouse.com>.

## Changes

Changes to this policy are published in this file, with the date above
updated. The history is public in the
[repository](https://github.com/SmartMobileHouse/regon-mcp/commits/main/PRIVACY.md).
