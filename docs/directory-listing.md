# Claude directory listing: copy for the submission portal

Paste-ready answers for <https://claude.ai/directory/manage>. Limits are the
portal's: name 100 characters, one-liner 200, description 2,000.

## Listing

| Field | Value |
| --- | --- |
| Server name | REGON (Polish business register) |
| URL slug (permanent once published) | `regon` |
| Server URL | `https://mcp.smartmobilehouse.com/regon` |
| Transport | Streamable HTTP |
| Authentication | Request header `X-Regon-Api-Key`, entered by each user (leave "Anthropic holds one shared value" unchecked). Without it, lookups return GUS test data only |
| Categories | Business data; Finance and accounting; Legal and compliance (pick the closest the portal offers) |
| Documentation URL | <https://github.com/SmartMobileHouse/regon-mcp#readme> |
| Privacy policy URL | <https://github.com/SmartMobileHouse/regon-mcp/blob/main/PRIVACY.md> |
| Support contact | <https://github.com/SmartMobileHouse/regon-mcp/issues> |
| Icon | The Smart Mobile House logo: `docs/icon.svg` (vector) or `docs/icon.png` (512 × 512, white background) |
| Company | Smart Mobile House, <https://smartmobilehouse.com> |

**One-liner**

> Look up any Polish company in the official REGON register by NIP, REGON or KRS: name, address, legal form and activity codes.

**Description**

> REGON is the official register of business entities in Poland, kept by
> Statistics Poland (GUS). This connector lets Claude look a company up by its
> tax number (NIP), statistical number (REGON) or court-register number (KRS)
> and read back the registered name, address, legal form, start and end dates
> and PKD activity codes.
>
> Use it to check a contractor before signing or invoicing, fill in company
> details from a tax number, verify up to 20 companies in one request, or pull
> the detailed report for a company, a sole trader or one of its local units.
>
> Every tool is read-only. NIP and REGON numbers are checked for a valid
> checksum before any request is made, and every answer names its source and retrieval time so
> the data can be cited as "REGON, GUS".
>
> The connector is open source (MIT) and can also be run locally with your own
> GUS key. It is built by Smart Mobile House and is not affiliated with or
> endorsed by GUS. Data comes from the public GUS BIR1 service.

## Use cases and example prompts

1. **Check a contractor.** "Look up the company with NIP 526-104-08-28 and
   give me its registered name and address."
2. **Verify a list.** "Check these NIPs and tell me which ones no longer run a
   business: 5261040828, 7740001454, 5250007738."
3. **Get the detail.** "Get the full REGON report for KRS 0000028860,
   including its PKD activity codes."

Prerequisites for the user: a free GUS production key (request it from regon_bir@stat.gov.pl) for live data. Read/write: read-only.

## Tools

| Tool | Title | Read-only | What it does |
| --- | --- | --- | --- |
| `search_by_nip` | Search REGON by NIP | yes | Basic record for one NIP. |
| `search_by_regon` | Search REGON by REGON number | yes | Basic record for one REGON. |
| `search_by_krs` | Search REGON by KRS | yes | Basic record for one KRS. |
| `search_bulk` | Search REGON in bulk | yes | Up to 20 identifiers of one type. |
| `get_full_report` | Get full REGON report | yes | Detailed report for one entity. |
| `list_report_types` | List REGON report types | yes | Valid report names and when to use each. |

## Data handling answers

- **Underlying API:** the GUS BIR1 service, a third party's API. See
  "API ownership" below for which portal option to choose.
- **Personal health data:** no. **Sponsored content:** no.
- **Financial transactions:** no. **AI media generation:** no.
- **Conversation data:** none collected; the server receives only tool
  arguments and stores nothing (see `PRIVACY.md`).
- **Test account:** there are no accounts. A reviewer needs a GUS key to see live data; do not put one in the portal, send it when the reviewer asks.
- **User credentials:** a user's GUS key is used for one request and never stored (see `PRIVACY.md`).

## Before submitting

- [ ] Hosted server is live over HTTPS. It has no production key of its own,
      so anyone who has not entered a key (including the automated review)
      gets the GUS test database, where only a few lookups return data. Say
      so in the reviewer notes and offer a key on request.
- [ ] Confirm on the server that Caddy has no `log` directive for the `mcp`
      site, since `PRIVACY.md` says no access logs are kept.
- [ ] Add the server in Claude as a custom connector and run the three prompts
      above.
- [ ] The portal's tool scan shows a title and read-only hint on all six tools.

## API ownership ("legitimate proxy")

What the rules say:

- Directory policy 3.F: "Developers must verify that they own or control any
  API endpoint, domain, or user interface their Software connects to."
- Pre-submission checklist: "Your server must call your own first-party APIs,
  or APIs you legitimately proxy."
- The portal asks whether the API is your own, "proxied from a partner with
  permission", or "a third party's you don't control". "Legitimately proxy" is
  not defined anywhere.

Where this connector stands:

- It calls the GUS BIR1 API, which Smart Mobile House does not own. The
  accurate portal answer is **"a third party's you don't control"**.
- Each user brings their own GUS key, issued to them under GUS's terms, and
  the hosted server holds no production key of its own. So the server is a
  protocol adapter for the user's own access, not a reseller of ours, and no
  separate permission from GUS is needed for the operator.
- The register is public by statute ("jawny i powszechnie dostępny") and the
  API is free for commercial use
  (<https://api.stat.gov.pl/Home/RegonApi>).

What that portal answer triggers is not documented. Asking first is optional
and costs only time:

### Optional email to Anthropic (mcp-review@anthropic.com)

> Subject: Pre-submission question: connector for a public government API
>
> We maintain regon-mcp (https://github.com/SmartMobileHouse/regon-mcp), an
> open-source, read-only MCP server for REGON, Poland's official business
> register, which is run by Statistics Poland (GUS). We plan to host it at
> https://mcp.smartmobilehouse.com/regon and submit it to the directory.
>
> The server calls the GUS BIR1 API. We do not own that API and are not
> affiliated with GUS. The register is public by statute and the API is free.
> Each user enters their own GUS API key as a request header; our server
> stores no keys and holds no production key of its own.
>
> Does this meet the "APIs you legitimately proxy" criterion, and is "a third
> party's you don't control" the right option in the Data handling step?
