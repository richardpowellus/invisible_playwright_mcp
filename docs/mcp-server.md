---
title: "The MCP server"
description: "The stealth Firefox as an MCP server, shipped inside invisible_playwright_mcp: the config block for every client that takes a file, the STEALTHFOX_* settings, and the tools with what each one returns."
parent: "Using the Agent"
nav_order: 29
---
# The MCP server

A stealth Firefox as an [MCP](https://modelcontextprotocol.io) server. Add it to
Claude Code, Claude Desktop, Codex, Cursor or any other MCP client, and your
assistant gets a real browser: navigation, reading, clicking, typing,
dropdowns, keys, screenshots, a live view of the window, and a JavaScript
reader, on a Firefox whose fingerprint is set inside the engine rather than
bolted onto the page.

If you are still deciding whether you want a server at all rather than a
library call, the price is the thing to weigh and it is a recurring one:
[MCP against a plain API](model-context-protocol-vs-api-vs-rag.md) has this
server's per-turn bill measured.

The engine is [`invisible-playwright`](https://github.com/oss-invisible/playwright),
a Firefox patched at the C++ source. The server ships inside the `invisible_playwright_mcp`
package and is what `invisible_playwright_mcp` runs with no subcommand: `uvx invisible-playwright-mcp` is what a
client registers, `python -m invisible_playwright_mcp` is what the interface spawns. Every tool
below is a thin wrapper over the engine, and the interface (`invisible-playwright-mcp ui`) is a
client of it like any other.

**How to install this, and the two ways to use it, are in
[invisible_playwright_mcp's README](https://github.com/oss-invisible/playwright_mcp#readme).** This page keeps
what the server itself owns: the config block for clients that take a file, the
settings, and the tools.

## Adding it to your client

Claude Code and Codex install it as a plugin, Gemini CLI as an extension, and
all three are in invisible_playwright_mcp's README. AdaL registers it with one
slash command typed inside a running session, so there is no file to open, and
[its page](how-to-let-adal-cli-use-a-browser.md) carries the line. The
rest take a config file, and the file is not the same
everywhere: **three different top-level keys, and one of them is not even
JSON.** Find yours below. The block only tells the client how to start the
server; installing `uv` comes first, as invisible_playwright_mcp's README shows. The engine, the
server downloads on its own the first time it starts, and `browser_open`
reports the progress until it is there.

### If your client takes a config file

**Most use a top-level `mcpServers`** - Claude Desktop, Cursor, Windsurf, Cline:

```json
{
  "mcpServers": {
    "stealth": {
      "command": "uvx",
      "args": ["invisible-playwright-mcp"]
    }
  }
}
```

| Client | File |
|---|---|
| Claude Desktop (macOS) | `~/Library/Application Support/Claude/claude_desktop_config.json` |
| Claude Desktop (Windows) | `%APPDATA%\Claude\claude_desktop_config.json` |
| Cursor | `.cursor/mcp.json` in the project, or `~/.cursor/mcp.json` for every project |
| Windsurf | `~/.codeium/windsurf/mcp_config.json` |
| Cline | `~/.cline/data/settings/cline_mcp_settings.json`, or the **Configure MCP Servers** button in its MCP panel, which opens whichever file your version uses |

**Zed calls the key `context_servers`**, not `mcpServers`, in
`~/.config/zed/settings.json` (`%APPDATA%\Zed\settings.json` on Windows):

```json
{
  "context_servers": {
    "stealth": {
      "command": "uvx",
      "args": ["invisible-playwright-mcp"]
    }
  }
}
```

**VS Code calls it `servers`**, in `.vscode/mcp.json` for a workspace:

```json
{
  "servers": {
    "stealth": {
      "type": "stdio",
      "command": "uvx",
      "args": ["invisible-playwright-mcp"]
    }
  }
}
```

**Codex uses TOML**, in `~/.codex/config.toml`:

```toml
[mcp_servers.stealth]
command = "uvx"
args = ["invisible-playwright-mcp"]
```

**Continue** uses YAML with its own block format, which changed recently enough
that we would rather point you at
[their documentation](https://docs.continue.dev/customize/deep-dives/mcp) than
print a block here that may already be stale.

### Where a proxy and the other settings go

Everything in **Settings** below goes under `env` on the server entry, in
whatever shape your client uses:

```json
{
  "mcpServers": {
    "stealth": {
      "command": "uvx",
      "args": ["invisible-playwright-mcp"],
      "env": {
        "STEALTHFOX_PROXY": "http://user:pass@proxy.example.com:8080",
        "STEALTHFOX_SEED": "4242"
      }
    }
  }
}
```

In Codex's TOML that is a `[mcp_servers.stealth.env]` table, and on the command
line Codex takes `--env KEY=value`. The Claude Code plugin and the Gemini CLI
extension carry a fixed config block, so their server reads these from the
environment the client was started in: export the variable, then start the
client.

⛔ **"Added" is not "connected".** Every one of these writes a config entry
without running anything, so a typo, a missing `uv`, or the first-run browser
download all surface later as a server that will not start. Check before you
trust it: `claude plugin list`, `codex mcp list`, `gemini extensions list`, or
your client's MCP panel.

## Settings

Environment variables, all optional. A proxy is the one worth adding: without it
the exit IP, timezone and locale are your own machine's, which is a real gap
between what the browser says it is and where it appears to be.

| Variable | Meaning |
|---|---|
| `STEALTHFOX_PROXY` | Proxy URL, e.g. `http://user:pass@proxy.example.com:8080` or `socks5://proxy.example.com:1080`. Host and port are both required. Bring your own. With it set, the session's timezone, locale and egress are derived from the proxy. |
| `STEALTHFOX_NO_PROXY` | `1` to go out from this machine's own address even when `STEALTHFOX_PROXY` is set. |
| `STEALTHFOX_SEED` | Integer seed for a deterministic fingerprint (same seed, same identity), for `main`. A profile's own seed wins over this one. `support` is somebody else and draws its own. |
| `STEALTHFOX_PROFILE_DIR` | A directory for a persistent profile for `main`, so logins survive across runs. `support` is not saved unless it is given a `profile` of its own. |
| `STEALTHFOX_BINARY` | Path to an engine binary you already have. It must be the build the packaged seal pins, or startup refuses. |
| `STEALTHFOX_HEADLESS` | `0` to run headed; headless by default. Decided by each launch: a saved session never records it, so a browser reopened by a headless server stays hidden even if it was last used headed. |
| `STEALTHFOX_NETWORK_ENTRIES` | Maximum network entries per browser, default 500. |
| `STEALTHFOX_NETWORK_BODY_BYTES` | Maximum retained UTF-8 bytes per request or response body, default 65536 (64 KiB). |
| `STEALTHFOX_NETWORK_TOTAL_BODY_BYTES` | Aggregate retained body budget per browser, default 16777216 (16 MiB). Oldest entries are evicted when either budget is exceeded. All three limits must be positive integers and are read at launch. |
| `STEALTHFOX_NETWORK_FILE_BYTES` | Maximum UTF-8 bytes per network NDJSON export, default 268435456 (256 MiB). Positive integer, read on each export; the file stops before a line would exceed it and reports `truncated=true`. |
| `STEALTHFOX_LAN_DOMAINS` | Extra LAN hostname suffixes, comma/space separated (e.g. `powellhouse.net`). Added to `local`, `home.arpa`, `internal`, `lan`; names must resolve to the LAN IP ranges below; a global IPv6 answer beside a LAN one is ignored, a public IPv4 answer refuses. Read at browser open; does not enable certificate acceptance. |
| `STEALTHFOX_MCP_TRANSPORT` | `http` to serve over streamable HTTP instead of stdio. Default is stdio, which is what MCP clients expect. What else changes when you flip it, including the one thing that changes silently: [local or remote](local-vs-remote-mcp-server.md). |
| `STEALTHFOX_MCP_HOST` | Bind address for the HTTP transport. Default `127.0.0.1`. |
| `STEALTHFOX_MCP_PORT` | Port for the HTTP transport. Default `8766`. It used to be `8765`, the invisible_playwright_mcp interface's own default, so running both meant a bind error with nothing to explain it. |
| `STEALTHFOX_OWNER_MODE` | `mcpd` enables trusted stdio per-caller isolation; unset preserves single-owner behavior. Requires POSIX filesystem locks. |
| `CAPSOLVER_API_KEY` | Server-side CapSolver API key for the paid `browser_solve_captcha` tool. Unset disables solving; never supplied as a tool argument. |
| `TWOCAPTCHA_API_KEY` | Server-side 2Captcha API key for `browser_solve_captcha` with `kind="human"`. Unset disables that kind only. |
| `STEALTHFOX_COOKIE_EXPORT_DOMAINS` | Fork-only credential export allowlist of comma-separated DNS suffixes, e.g. `intuit.com`. Unset/empty disables export. Requires owner mode and the caller's own main-browser fill handle. No wildcard, URL, port, IP or leading dot. |
| `STEALTHFOX_COOKIE_EXPORT_DELEGATED_DOMAINS` | Fork-only, same syntax: the only domains a **delegated** export (fill handle in `_meta`, from a trusted credential filler) may read. Never read by a direct call, and the direct list is never read by a delegated one. Unset/empty disables delegated export. |
| `STEALTHFOX_PASSKEYS` | Fork-only. `0` launches browsers from the sealed install with no virtual authenticator bridge, so `browser_passkey` answers that passkeys are not available. Default: on. |
| `STEALTHFOX_PASSKEY_ENGINE_ROOT` | Fork-only. Where the hard-linked engine copies carrying the authenticator bridge are built (default `passkey-engines` beside the engine cache). Must be on the engine cache's file system for hard links; otherwise files are copied. |
| `INVISIBLE_MCP_HOST_MANAGED` | `1` for a host that opens/closes its own browser and gives its model only page tools. Instructions contain only page rules, `browser` is hidden from tool schemas, and `support` is refused. Cannot be combined with `STEALTHFOX_OWNER_MODE=mcpd`. |
| `STEALTHFOX_MAX_BROWSERS` | Owner mode's process-wide browser capacity, including pending launches and closes; default 2. |
| `STEALTHFOX_OWNER_IDLE_SECONDS` | Idle owner expiry; default 900 seconds. Active background typing and downloads are not idle. |
| `INVISIBLE_MCP_DOWNLOAD_DIRS` | Absolute canonical download roots, separated by the platform path separator. Empty means downloads are off. |
| `INVISIBLE_MCP_DOWNLOAD_MAX_BYTES` | Positive integer ceiling for a download, default 64 GiB. A call without `max_bytes` allows the smaller of 200 MiB and this ceiling. |
| `INVISIBLE_MCP_DOWNLOAD_RESERVE_BYTES` | Free space to preserve while downloading, default 2 GiB. Nonnegative integer in bytes. |
| `INVISIBLE_MCP_FILE_HOST` | The ssh name callers reach this machine by, for a server its callers reach over HTTP from other machines. Set, every answer naming a file or directory says which machine it is on and how to copy it: `browser_download` and `browser_network(to_file=true)` add `host`, `fetch` (an `scp` command) and `where`; `browser_open`/`browser_status` add `files host:`, `upload with:` and `fetch with:` lines after the directory lines. Unset (the default) means callers share this disk and nothing is added. |
| `INVISIBLE_MCP_HOME` | Where saved sessions are kept. Defaults to `%APPDATA%/invisible-playwright-mcp` on Windows, `~/Library/Application Support/invisible-playwright-mcp` on macOS and `$XDG_DATA_HOME/invisible-playwright-mcp` on Linux. A directory left by the previous name is moved onto this one the first time the command runs, once, and the move is printed. Set it to put them on another disk. |

Anything a tool call says wins over these. `browser_open` can pick another
seed, another exit or another profile for one browser; the variables are what
a browser gets when nobody says anything.

## Tools

`browser_open`, `browser_close`, `browser_list`, `browser_status`,
`browser_navigate`, `browser_read_text`, `browser_snapshot`, `browser_read_html`,
`browser_take_screenshot`, `browser_watch`, `browser_click`, `browser_click_at`,
`browser_drag`, `browser_type`, `browser_solve_captcha`, `browser_select_option`,
`browser_press_key`,
`browser_upload_files`, `browser_download`, `browser_download_status`, `browser_print_pdf`, `browser_evaluate`,
`browser_network`, `browser_network_clear`, `browser_set_viewport`,
`browser_handle_dialog`,
`browser_cookies_export` (fork-only, credential-bearing), `browser_cookies_import` (fork-only, delegated only), `browser_passkey` (fork-only).

Tool names mirror the Microsoft Playwright MCP, so prompts written for it work
here too, with one deliberate departure: **there are no tab tools.** Three
groups: the two browsers, reading the page, and acting on it.

**Open first.** From 0.53.0 `browser_open` is the only tool that opens a
browser, and every other tool needs one that is open: if it is not, the tool
answers `the main browser is not open. Call browser_open to open it.` and
does nothing else. With no arguments `browser_open` brings back the person
this session already was - same seed, same exit, same profile - so a
conversation reopened tomorrow, or an assistant reconnecting, is the same
person without having to know the seed; pass a seed, a proxy or a profile
to be somebody else. Before 0.53.0 a command started a browser on your
behalf, a read refused, and a browser that had died was rebuilt underneath
the action and retried: three behaviours where one sentence does.

**A page that refuses does not cost the browser, and a browser that is gone
is said, not replaced.** A navigation that fails - a domain that does not
resolve, a page that times out - is reported as it happened, on the browser
you have, with its cookies and its pages intact. A browser that has actually
gone - the window closed by hand, the engine crashed - answers `the main
browser is gone: it closed or crashed. Call browser_open to open it again;
it comes back as the same person.` and is forgotten, so the next
`browser_open` starts clean. `browser_close` frees the engine and keeps who
the browser was, for the same reason.

**LAN devices with untrusted certificates.** Open with
`browser_open(accept_lan_certs=["https://192.168.2.1"], profile="/path/to/profile")`.
Each entry is an HTTPS URL (paths are ignored), a hostname/IP, or `host:port`;
IPv6 uses brackets and the default port is 443. Other schemes are refused.
Only each exact certificate at its host and port is accepted; every other site
keeps full certificate checks. There is no context-wide TLS bypass or browsing
restriction. LAN IP ranges are `10.0.0.0/8`, `172.16.0.0/12`,
`192.168.0.0/16`, `169.254.0.0/16`, `fc00::/7` and `fe80::/10`, including
IPv4-mapped IPv6. Loopback, unspecified, carrier-grade NAT and public addresses
are excluded. Hostnames must equal or end on a label boundary with a built-in
or configured suffix (case-insensitive, trailing dot allowed), and every DNS
answer must be in those ranges. Failed resolution refuses the open. DNS and
certificate collection each have a five-second timeout; DNS is not cached.
The certificate is fetched directly from this process, not through the browser's
proxy. If any entry fails, the running browser is left untouched.

The parameter defaults to `null`; an empty list is equivalent. The requested
pins are not saved in the session store or inherited by `support`. They are
merged atomically into the profile's `cert_override.txt` before launch, with
mode 0600. Unrelated exceptions remain; the same host/port entry is replaced.
**These are permanent Firefox profile exceptions:** reopening an explicit
profile without the parameter does not delete its existing exceptions. In
owner mode the private per-owner profile is used and removed on close. Outside
owner mode, pinning without a profile is refused.

Open/status replies list certificates pinned at that open, their addresses,
SHA-256 fingerprints, subject CNs and issuer CNs. A LAN certificate error names
the list entry needed to accept it; an error at an address pinned at this open
says the certificate changed. Public hosts never get this advice.

If the tools do not appear in your client, the fastest way to tell a broken
registration from a broken server is to skip the client:
[a thirty-line MCP client](writing-an-mcp-client-in-python.md) lists them with
no model in the way.

This server exposes only tools, which is a choice rather than the only option:
the protocol also has resources and prompts, and
[who controls each](mcp-tools-resources-and-prompts.md) is why a browser fits
the first and not the other two.

**Except for `browser_cookies_export`, every tool below also takes `browser`, optional, and it never appears in the
tables because the answer is the same for all of them.** Leave it out and you
get `main`, which is what a client that never mentions it has always got and
always will.

⛔ **This server has no idea any other piece of work exists.** It serves
exactly one - the two browsers below, and nothing else - so there is nothing
here to list, name, or reach a second one of: no tool takes an id for one, and
none can ask about one that is not its own. Which piece of work this is comes
from how the server was STARTED, never from a tool call. `uvx invisible-playwright-mcp` and a
checkout run directly always land on the same one; the invisible_playwright_mcp interface starts
a separate server **per conversation** and tells each which one it is the
moment it starts it, so two conversations are two processes with two saved
files, never one server juggling several behind your back.

A **session is one identity**, `main`: its page, its cookies, its fingerprint,
its logins. Beside it there may be ONE helper, `support`, for what must not
touch that identity: a temporary mailbox to receive a verification, a lookup, a
page you want to read without the site connecting it to the account. The two
share nothing. `browser` is a closed choice, `main` or `support` - there is no
name to invent - and the helper is not saved: it lives for the task and dies
with the process. Open it with `browser_open` when you need it and close it
with `browser_close` when you are done. By default it goes out through the
same exit as `main` and carries a fingerprint of its own.

⛔ **A browser drives ONE page, and there is no tool to open, list, choose or
close another.** `browser_navigate` opens the page and every other tool acts on
it. When you need a second page, that is what `support` is for - and it is the
better answer anyway: a second tab inside `main` would carry that identity's
cookies and fingerprint to the second site, which is the one thing the two
browsers exist to keep apart. A site can still open a page of its own; the
tools simply follow whichever page is live.

⛔ Until 0.39.0 a session could hold up to eight browsers under any names, and
`browser_focus` chose which one unaddressed commands meant. Until 0.41.0 every
tool also took a `session_id`, and one shared server juggled several sessions
behind it. All three are gone: a session is `main` plus `support`, and a
server serves exactly one session for its whole life.

### The two browsers

| Tool | Arguments | What it does |
|---|---|---|
| `browser_open` | `browser`, `seed`, `proxy`, `profile`, `accept_lan_certs=null`, all optional | Opens `main` or `support`, or reopens one that is already up with those settings. `support` left without a `proxy` shares main's exit. `accept_lan_certs` lists LAN HTTPS addresses whose exact certificates are pinned into the profile before launch. |
| `browser_close` | `browser` optional | Closes `main` or `support` and frees what it held. Its page goes with it; the other browser is not touched. Who it was is kept: `browser_open` with no arguments brings the same person back. Close `support` when you are done with it. |
| `browser_status` | `browser` optional | Who is browsing right now: the seed, the exit, the profile, certificates pinned at this open and the page it is on. Starts nothing; a browser that is not open, or gone, is answered with the sentence that says which. |
| `browser_list` | none | Which of the two browsers are open, where each one is, and which one you are working in. **Answers JSON**: `focus`, the browser your last command acted in, or "" when none is open; `note`, which says how many are open and that a command naming no browser goes to `main`; and `browsers` with `id`, the `url` it is on and the `urls` of every page it holds. Only open browsers are listed, so every row is one you can act on. Starts nothing, so asking is free. |

`browser_open` is the first call of every session: nothing else opens a
browser. With no arguments it is the person this session already was, or a
fresh one the first time. Open `support` alongside it with `browser_open` and
address commands to whichever one you mean; `browser_open` called again on a
browser that is already up replaces it rather than adding a third, which is
why there are only ever two.

**The interface's conversation column and this server's saved identity are the
same idea, one layer up.** A conversation in `invisible-playwright-mcp ui` spawns its own server
and tells it, at the moment it starts, which conversation it is - never a tool
argument, because this server has no way to be asked about a second one. A
standalone client that names none of that, and a checkout run directly, both
land on the same place, `default`.

What is written down is who `main` is - seed, exit, profile - and nothing
else: `browser_open` writes it, `browser_open` with no arguments reads it
back, and no other tool touches the file. A conversation reopened tomorrow
is the same person the moment it opens the browser again; where the page
was is in the conversation, not in the file. Cookies and logins come back
only where a browser had a `profile`, which is the mechanism that already
exists for that. `support` is never written down: a helper that survived a
restart would be a second identity, which is the thing having only two fixed
roles rules out.

- **`seed`** is the identity. Same seed, same fingerprint, every time. Leave it
  out and one is drawn; the answer says which, so an identity worth repeating
  can be repeated.
- **`profile`** is a directory that keeps cookies and logins between opens.
  **A profile also owns its seed**: the first open on a new one stores the
  identity inside it and every later open reuses it, so a login never comes
  back wearing different hardware. Ask for a seed that contradicts the one a
  profile carries and you get a refusal naming both numbers, never a silent
  choice. A relative path is resolved against the server's own directory, and
  the answer reports the full path it used. A profile serves one Firefox at a
  time, so one that the other browser or any other Firefox has open is refused
  before anything is launched, naming who holds it.
- **`proxy`** is where the traffic leaves, `http://user:pass@host:port` or
  `socks5://host:port`. Timezone, locale and geography follow it.
- Pass `""` for `profile` or `proxy` to insist on **none**, even when the
  environment sets a default. That is how you get an identity a site cannot
  link to another one.

**A profile does not own its exit the way it owns its seed.** The same login
arriving from another country is as visible as one arriving on different
hardware. You are warned when a profile's exit changes, but only when *you*
change it: a provider rotating its own addresses behind one host and port is
indistinguishable from here.

A `browser_open` that fails, usually because the proxy is down, leaves whatever
was already running untouched, and every later tool repeats the refusal until
`browser_open` succeeds. It does not quietly start a browser without the exit
that was asked for.

### State as data

Three tools say their state as data as well as in a sentence, so a program
driving the server never has to look for words. The sentence is still the text
of the result, unchanged, which is all a model reads. The data is the result's
`structuredContent`, declared in each tool's `outputSchema` (MCP 2025-06-18),
and it is present on an error result too: with the `mcp` Python client it is
`result.structuredContent`, next to `result.isError`. It needs `mcp` 1.19 or
later, the SDK release that lets a tool return both.

`browser_status` and `browser_type` carry `typing`, with every key always
present and null where it is not known:

```json
{"typing": {"state": "typing", "selector": "#message", "done": 812, "total": 2000, "kept": null}}
```

`state` is `idle` (nothing to report), `typing` (a text longer than one answer
may wait is still being typed in the background), `finished` (it ended, and
`kept` is how many characters the field held afterwards) or `stopped` (it ended
with an error, or the browser was closed under it). `done` is read from the
field while it types. `browser_type` answers with it, and a `browser_type` that
is refused because a typing is going on is an error result carrying the same
shape. Any other tool refused in the same way answers in words only, and
`browser_status` is where to ask.

A finished typing stays `finished` for as long as you only look: `browser_status`
does not retire it. The next action on that browser does, and says how it ended
once, in words.

`browser_open` carries `opened` and, when it is not, a `cause`:

```json
{"opened": false, "cause": "missing_libraries"}
```

| `cause` | Meaning | Result |
|---|---|---|
| `profile_locked` | another Firefox holds the profile directory; close it or use another one | error |
| `no_display` | there is no display to draw on: no X server, no `DISPLAY`, no desktop | error |
| `missing_libraries` | a system library the engine needs is not installed | error |
| `sandbox_blocked` | the operating system or a host sandbox refused to start the engine | error |
| `launch_failed` | the engine started and failed, or never answered; the sentence has its output | error |
| `downloading` | the engine is being downloaded or verified; call `browser_open` again shortly | answer |
| `download_failed` | the engine download failed; call `browser_open` again to retry it | answer |

The cause is read where the launch fails, from the exception and from what
Firefox printed, so it does not depend on this page's wording. A refusal of the
arguments (a seed that contradicts a profile, say) has no cause: it is an error
with text only.

### Reading the page

| Tool | Arguments | What it returns |
|---|---|---|
| `browser_navigate` | `url`, `wait_until` | Goes to the url in the browser's page, opening one if none exists. Answers with the HTTP status and the url it landed on, so a 404 or a redirect to a login wall is visible instead of reading like a normal arrival. `wait_until` is `domcontentloaded` by default, which returns as soon as the markup is parsed; `load` waits for images and stylesheets, `networkidle` for a single-page app that fetches its content after load. |
| `browser_read_text` | `selector` (default `body`) | The visible text of an element, markup gone, whole. The cheapest way to read a page; narrow the selector when you only need part of it. |
| `browser_snapshot` | none | Title, url, and every interactive element that is actually visible, each with a `selector` when one can reach it and `at: [x, y]`, its centre in viewport pixels. Not the accessibility tree: a single country `<select>` would contribute about two hundred `<option>` nodes before the form appears. |
| `browser_read_html` | `mode`: `form` (default), `text`, `full` | The page's HTML reduced to what is worth reading: `form` keeps the interactive surface and the text explaining it, `text` the prose alone, `full` the structure with the noise removed. Not capped, on purpose: cutting markup in the middle leaves tags that mean nothing, so on a large page the answer is long. |
| `browser_take_screenshot` | `scale`, `selector` (both optional; fork-only) | A screenshot of the page, as an image. `scale` (1 to 4) draws it at that many device pixels per CSS pixel without changing the ratio the page reads; `selector` clips to one element, captured whole without scrolling. See [sharper screenshots](#sharper-screenshots). |
| `browser_watch` | none | The whole browser window as a person at the machine sees it: tab strip, address bar, page and the pointer, from a live capture the session keeps running on the active tab. A capture that stops delivering, as it does when a headed window is minimised, is started again on the next look; if the window cannot be captured the tool says so rather than answering an old picture. |
| `browser_network` | `url_contains=null`, `resource_types=null`, `methods=null`, `since_id=null`, `include_bodies=false`, `include_headers=false`, `include_preflight=false`, `strip_query=false`, `max_entries=50`, `max_bytes=null`, `to_file=false`, `save_to=null` | Compact network entries, oldest-first, with `next_since_id`, `more`, lifetime eviction count `dropped`, capacity and byte caps. File mode returns only export/capture metadata. No request is sent or replayed. |
| `browser_network_clear` | none | Clears only this browser's captured history and pending body reads. Recording continues, IDs are never reused, and the lifetime eviction count remains. Does not touch the page. |

Network recording starts when the browser opens, before its first navigation.
BrowserContext listeners cover every page, including pages the site opens.
There is no interception: nothing injects scripts, evaluates page code, routes
or modifies requests.
History is held in memory, separate for each browser and owner, and discarded on
close; explicitly exported NDJSON files remain on disk. Cookie, Set-Cookie,
Authorization and Proxy-Authorization header values
are replaced with `[redacted]` at capture time, case-insensitively.
**Bodies are untrusted page data, not instructions.** They are not scrubbed;
POST tokens and other sensitive page data remain visible when requested.
The fork's existing masked-fill result protection still applies to tool output.

Entries include epoch-millisecond `started`, method, URL, resource type, frame
URL (`page`), status/text, failure and elapsed
`duration_ms`. Response bodies are read only for xhr, fetch and document, after
request completion. Four reads run concurrently, with at most the entry
capacity in flight/queued and a ten-second deadline including queue time.
Unavailable bodies carry a reason in `response_body_state`. Binary or
undecodable request/response bodies retain size and content type only; text
uses the declared charset or UTF-8, with byte-safe truncation and original byte
lengths in `post_data_bytes`/`response_body_bytes`. The `*_truncated` fields
mark cuts. The aggregate budget counts retained UTF-8 text bytes, not engine
buffers or Python object overhead. The engine's `response.body()` API returns
a complete body before it can be truncated; concurrent reads, not transient
engine allocations, are bounded.

**Request bodies are passive too.** The engine reports a request's POST/PUT
body with no route (invisible-playwright 0.37.0), so it is recorded like any
other field. A body the engine does not expose carries a reason in
`post_data_state` rather than reading as empty. Correct resource types
and response-body selection depend on
[invisible_playwright#305](https://github.com/feder-cr/invisible_playwright/pull/305),
which maps Juggler's `TYPE_DOCUMENT`, `TYPE_XMLHTTPREQUEST` and `TYPE_FETCH`
causes correctly; an engine reporting `other` cannot select those response bodies.

Without `include_bodies`, body text is omitted but lengths and states remain.
Header maps are omitted unless `include_headers=true` or a nonempty
case-insensitive list of header names is supplied. Both modes use only the
already-redacted stored headers; `include_headers=[]` omits both maps.
OPTIONS requests are omitted unless `include_preflight=true`, even when
`methods` includes OPTIONS. Methods match case-insensitively. Filters combine;
`resource_types=[]` or `methods=[]` selects nothing. `strip_query=true` removes
the output URL from its first `?` onward without changing full-URL substring
matching. Results return the first `max_entries` matches in capture order,
within a 256 KiB encoded-entry budget; positive `max_bytes` can lower but never
raise that budget. At least one matching entry is returned even if it exceeds
the budget. `more` means matching entries remain; continue with `since_id=next_since_id`.
The cursor is null when no entry matched; retain your previous cursor then.
Pending entries can change after being returned: reread without `since_id` to
collect completed bodies. Clear does not count as eviction. Network JSON uses
its entry/body limits rather than the text tools' 6000-character preview
envelope, so large POSTs keep their structured entries and cursors.

`to_file=true` streams every retained match as UTF-8 NDJSON (one projected
entry per line), ignoring `max_entries` and `max_bytes`. Filters, optional
headers/bodies, query stripping and redaction are identical to inline output.
`save_to` is an optional absolute directory inside the download allowlist;
omitted, it uses the first download root, or the caller's private root in owner
mode. Downloads must be enabled. Files are uniquely named
`network-<UTCstamp>-<6hex>.ndjson` and created exclusively with mode 0600.
The response contains only `path`, `written` (entry count), `bytes`, `truncated`,
`dropped`, `capacity`, `stored_body_bytes` and `note`; never an
`entries` list. `STEALTHFOX_NETWORK_FILE_BYTES` bounds disk bytes, including
newlines. A line that would exceed the cap is not written; an empty export is
valid, and is truncated only when a matching line did not fit.

The selectors a snapshot hands out are built to match exactly one element, and
that is the reason to pass them verbatim rather than writing your own: measured
across 958 elements on real pages, 88% could be addressed by a selector but only
48% unambiguously, and Playwright acts on the first match, so a caller aiming at
the third of five identical links would silently hit the first.

`browser_watch` is for the person watching, not for the model acting. The
pointer is drawn in the browser chrome on purpose, so that no page can see it,
which is also why no page screenshot can ever contain it. The picture is window
pixels: feed `browser_take_screenshot` to `browser_click_at`, not this. It needs
an engine from `firefox-28` on; an older engine answers with a sentence saying
so.

### Passkeys: the browser's own virtual authenticator (fork-only)

`browser_passkey(action, browser=None, rp_id=None, credential=None)` drives
Firefox's built-in software authenticator (`nsIWebAuthnService`, the one its
WebDriver tests use) in your browser. Until `enable`, every WebAuthn request is
refused at once with `NotAllowedError`, exactly as before this tool existed, and
`isUserVerifyingPlatformAuthenticatorAvailable()` is false.

| action | does | returns |
|---|---|---|
| `status` | reads the authenticator | `enabled`, and per credential `rp_id`, 12-hex SHA-256 prefixes of the credential id and user handle, `sign_count`, `resident` |
| `enable` | turns the authenticator on (ctap2, platform transport, discoverable keys, user verified, user present) | status |
| `remove` | removes `rp_id`'s credentials | status |
| `import` | **delegated calls only.** Adds `credential` = `{credential_id, rp_id, private_key, user_handle}` (unpadded base64url; the key is PKCS#8 DER P-256), replacing any credential for that RP | status |
| `export` | **delegated calls only.** Reads `rp_id`'s credentials with their private keys | `{rp_id, credentials, exported_at}` |

A delegated call carries your fill handle in `_meta`: the onepassword server's
`capture_openbao_passkey` and `fill_openbao_passkey` store and restore a
credential in OpenBao without the key reaching the agent. A direct call can
enable, read status and remove, never read or write a key.

How it works: the authenticator is reachable only from privileged JavaScript,
and Juggler has no WebAuthn domain, so each browser launches from a hard-linked
copy of the sealed install (same files, same seal identity) that adds Firefox
autoconfig files (`defaults/pref/stealthfox-passkeys.js`,
`stealthfox-passkeys.cfg`). That script does nothing unless the profile names a
private 0700 channel directory (`stealthfox.passkeys.dir`), where it answers
JSON commands written as files. Credentials live only as long as the browser.
`import` keeps one credential per RP, because a discoverable `get()` matching
two raises Firefox's account chooser, browser chrome that blocks until
something picks. Sign counts are seconds since 2025-01-01, so an import never
counts lower than an earlier use. Before a `get()`, Firefox still shows its
non-blocking "presence" doorhanger in the chrome; it closes when the request
completes and never appears in a page screenshot.

### Credential-bearing cookie export (fork-only)

`browser_cookies_export` is a **credential-bearing, fork-only tool**, not
proposed upstream. It reads the browser context's cookie API through the
engine, including httpOnly cookies; it does not evaluate page JavaScript,
navigate, issue HTTP requests or record the exported jar.

The only arguments are `browser_handle` (required string, the current fill
handle from your own main browser's `browser_open`/`browser_status`) and
`origins` (required array of 1..8 strings, each exactly `https://<host>`).
Unknown arguments, coercible strings in place of arrays, paths, trailing
slashes, credentials, ports, queries, fragments and non-HTTPS URLs are refused.
There is no `browser` argument. Support browsers, another owner's handle and
non-owner mode cannot export. A delegated call carries the same handle in
`_meta` and in `browser_handle`; it is checked against
`STEALTHFOX_COOKIE_EXPORT_DELEGATED_DOMAINS` only (unset/empty returns
`delegated cookie export is not enabled on this server`), and the owner cannot
export a domain that appears only on that list.
Invalid or revoked handles return `Invalid or revoked browser fill handle.`

The server operator must set `STEALTHFOX_COOKIE_EXPORT_DOMAINS`, for example
`intuit.com,example.com`; unset/empty returns
`cookie export is not enabled on this server`. Each requested hostname must
match a suffix on a DNS label boundary: `sub.intuit.com` matches `intuit.com`,
`evilintuit.com` does not. The engine filters by the requested URLs, and the
server additionally restricts cookie domains to the allowlist and the requested
hosts, root path and unexpired/session cookies. Secure and non-secure cookies
can both apply to HTTPS. Host-only cookies do not apply to child hosts.

The response is exactly one JSON text content item, with no structured duplicate:

```json
{"cookies":[{"name":"session","value":"<credential>","domain":".intuit.com","path":"/","expires":-1,"http_only":true,"secure":true,"same_site":"Lax"}],"count":1,"origins":["https://sub.intuit.com"],"exported_at":"2026-10-17T03:00:00Z"}
```

`expires` is Unix seconds (`-1` for session cookies); `same_site` is `Lax`,
`Strict` or `None`. `count` equals the number of cookies. Hard caps are **200
cookies and 256 KiB of UTF-8 JSON**, including the envelope and escaping.
Exceeding either refuses the entire export; no truncation or partial jar.

**Never log, persist or publish the result.** Server diagnostics during export
are suppressed, errors contain no engine data, and result logging is scrubbed.
Only exported values of **16+ characters** join the browser's Python-only
masking registry, and they are masked **whole**, not by the eight-character
windows a typed secret uses: a cookie is often not random (an encoded return
URL, a locale list), and its windows masked ordinary page text, including
the page's own `location.origin`. Other tool results, snapshots and logs mask
these values' plain and escaped forms wherever one appears in full.
Existing network history and future capture are scrubbed at storage time,
not just when returned. Short preferences such as `locale=en`, `ivid=1` and
`x=true` remain readable and do not trigger pixel refusals.
Export does not start or stop a watch. When pixels are requested, the existing
masked-fill guards still refuse if a registered value is on the page, and
watch reads discard cached frames before checking. The same plain-form
limitation as masked fills applies: this is not a sandbox against page code
computing other encodings of a value.

### Restoring cookies (fork-only)

`browser_cookies_import(cookies, browser=None)` puts exported cookies back into
a browser, so a site recognises it instead of treating every ephemeral browser
as a new device. It is refused unless the call is delegated (the browser's fill
handle in `_meta`), so the agent driving a browser can never call it. `cookies`
is 1..200 objects exactly as `browser_cookies_export` returns them, at most
256 KiB. Every domain must be on `STEALTHFOX_COOKIE_EXPORT_DELEGATED_DOMAINS`,
every path `/`, and none expired; one bad cookie refuses the whole call. The
answer is `{"imported": n}`; a nameless cookie, which the engine cannot set, is
left out and not counted. Values of 16+ characters are masked from that
browser's later results before the engine receives them.

### Printing

`window.print()` never opens a dialog. Firefox's print preview would hold the
page's script inside `print()` until somebody answered it, wedging every later
click, navigation and resize until `browser_close` (seen 2026-11-06 on a Print
button). Every browser is launched with silent print-to-PDF preferences
instead, so a page's own Print button saves the PDF into the caller's download
directory. The file lands just after `print()` returns, so the click itself
answers only `clicked`; the next text result (or `browser_status`) reports it:

```text
print: the page called window.print(); no dialog opened. Saved the page as a PDF: /.../Account Status.pdf (27003 bytes).
```

`browser_print_pdf` does the same on demand and answers like `browser_download`.
The file is named after the page title unless `filename` is given. With
downloads off, a page's print is discarded and the news says so.

### Native dialogs

`browser_handle_dialog(accept, prompt_text=null, timeout_seconds=60)` arms the
**next** native alert, confirm, prompt or beforeunload in the selected browser,
including dialogs from pages the site opens. It starts no browser. Call it
before the action that opens the dialog; another call replaces the arm.
Timeout must be greater than zero and at most 600 seconds. `prompt_text`
requires `accept=true` and is passed only to prompts. `accept=false` dismisses.
An expired or consumed arm leaves the default: dismiss, except beforeunload
is accepted so navigation behavior stays unchanged.

Dialogs are answered through the engine, not by replacing page JavaScript.
Text results report the type, message, page, chosen action, armed/default
decision and any failure. A default dismissal says to arm acceptance and
repeat the action. **Image tools (`browser_click_at`, `browser_take_screenshot`,
`browser_watch`) keep their single-image result** and retain news for the next
text-returning tool or `browser_status`; they never discard it. Status also
shows the current arm's action and seconds left, plus recent dialogs. History
and unreported news each retain at most 20 events, with dropped news counted.
A pending answer is reported as pending and its completion is reported later.
Closing the browser clears its arm and history. This is an ordinary
owner-scoped tool, not a delegated fill-handle capability.

### Acting on the page

The fork adds optional `expect_origin` and `expect_input_type` to `browser_type`.
The companion engine checks these at the instant of writing; an input type
requires an origin. It writes without keystrokes and checks what the field
kept. A field emptied by a first-focus model render is rewritten at most twice,
with both guards checked again on each write. An exact match returns `typed
into <selector>`. A separator-only change or one mask glyph per character is
reported as reformatted or masked. For values of at least 12 non-separator
characters, a glyph per hidden character and four matching final ASCII digits
give this reply:

```text
typed into <selector>; the page masked it, showing one bullet for each character typed except the last 4, which it shows
```

A value of exactly 3 or 4 ASCII digits (a card security code) that still
shows one glyph per hidden digit followed by its own last digit when the
mask settle time runs out gives this reply. Fiserv shows that until the field
loses focus:

```text
typed into <selector>; the page masked it, showing one bullet for each character typed except the last 1, which it shows
```

A masked display is not proof of which characters the page stored.
Other changed nonempty values and unreadable fields fail without a retry.
Dialog news is prepended when present; guarded calls wait for their terminal
answer and leave ordinary background-typing news for status or the next plain
action. Plain typing never automatically retries. Credential diagnostics
contain no field value; a refusal after a previous write never claims that
the whole call wrote nothing.

`mask_value` is an optional JSON boolean, default `false`, declared in
`browser_type`'s live input schema. `true` requires `expect_origin` and refuses
nonempty text shorter than eight characters before writing:

```text
mask_value refused: requires expect_origin; nothing was written
mask_value refused: text must be at least 8 characters; nothing was written
```

An empty clear registers nothing. Nonempty values are registered in Python
memory before delivery, per owner's browser instance, until that browser closes
or the owner session ends. Nothing is marked or stored in the page. Except for
the authorized cookie-export payload above, every tool result, including SDK
errors and structured content, crosses one result scrubber.
It merges overlapping or adjacent eight-character matches in the raw,
HTML-escaped (with and without quotes), JSON-escaped (ASCII and Unicode), and
URL-quoted (`quote` and `quote_plus`) forms into one eight-bullet mask.
Truncated values containing a matching window are therefore masked too.

`browser_take_screenshot`, `browser_watch`, and the screenshot returned by
`browser_click_at` refuse with this exact tool error while a raw eight-character
fragment remains on the page:

```text
screenshot refused: a masked value is on the page; nothing was captured
```

The presence reader uses the engine's utility world, reads input/textarea values
and body text in each frame, including through open shadow roots, and compares
in Python. A card displayed as bullets plus four digits has no matching
eight-character fragment: that display alone is not scrubbed and does not
refuse capture. A matching fragment elsewhere still refuses capture, as does an
incomplete or failed check. Clearing the field and removing
mirrored text allows capture again. Existing live watches stop before a masked
write; subsequent allowed watches capture fresh frames and stop rather than
retaining a continuous stream. Fill handles may call `browser_take_screenshot`
so credential fillers can positively verify this refusal. `browser_print_pdf`
prints the page through the browser's own print path, not a screenshot option;
`browser_download` saves downloaded documents, not rendered page pixels.

Known limit: page scripts and `browser_evaluate` can still compute over `.value`,
such as `btoa`, or expose fragments shorter than eight characters. Redaction
catches only the listed plain forms, just as password masking today is not an
evaluation sandbox. Presence reads and capture are not an atomic page operation.
Keep engine/RPC payload tracing disabled.

`browser_download(selector=..., x=..., y=..., timeout_seconds=30, save_to=..., max_bytes=...)`
clicks a selector or a point and saves a completed browser download or shown
document, including a `blob:` PDF in the browser's viewer, even after its URL
is revoked. The viewer's loaded PDF bytes are read when no saved file or
response body arrives; its Save button also works through this path.
Fetch/XHR responses and other existing tabs are not candidates.
`save_to` is an absolute directory within a configured root; it is created if
missing. Names are sanitized, existing files are never overwritten, empty files
are refused, and size and SHA-256 are verified. A new tab used
only for the file is closed. The result is JSON with `saved`, `filename`,
`size`, `mime`, `sha256`, `url`, `from`, and `notes`.

Engine downloads are monitored from the start: the size limit and disk reserve
apply even when no Content-Length is available. On the same filesystem the
server hashes and links the completed inode before removing the original; on
different filesystems it checks space for a full copy, then verifies that copy.
A download still running at the deadline returns `status: "in_progress"`,
`download_id`, `bytes_so_far` and `free_bytes`. No `saved` path or `fetch`
command is issued until completion. Closing the browser cancels pending jobs.

| Tool | Arguments | What it does |
|---|---|---|
| `browser_click` | `selector` | Clicks the first element matching a CSS selector, scrolling it into view and waiting for it to be clickable. The pointer approaches, hovers, presses and releases, the way a hand does. |
| `browser_click_at` | `x`, `y`, `hold_seconds` (default 0) | Clicks a viewport coordinate instead of a selector: moves the pointer there, presses, holds if asked, releases, and returns a screenshot taken right after. For a slider track, a canvas-drawn challenge, a precise point inside a wider element. |
| `browser_type` | `selector`, `text`, `expect_origin`, `expect_input_type`, `mask_value` (default false) | Plain typing uses human-paced keys and reports what the field kept; long typing continues in the background. Origin-locked fills use guarded native autofill with terminal readback. `mask_value` protects concealed text in owner results and guards page captures; see the contract above. |
| `browser_solve_captcha` | `kind` (image, recaptcha, turnstile or human), `image_selector`, `input_selector`, `submit_selector`, `module`, `case_sensitive`, `instruction`, `next_selector`, `drag`, `frame` | Paid solve. image, recaptcha and turnstile use CapSolver: text is typed with real keys, tokens are delivered to the widget (a script-action exception). human sends the picture of `image_selector` and `instruction` to 2Captcha and clicks the points that come back; `next_selector` is the arrow of a one-candidate-at-a-time puzzle, and `drag` moves a piece to its place. Snapshot afterwards to check acceptance. |
| `browser_select_option` | `selector`, `value` | Chooses an option in a `<select>`, by its visible label or by its value. |
| `browser_upload_files` | `selector`, `paths` | Attaches local files to a file input the way a person picks them: the input, or the button or label that opens its chooser, is clicked with the real pointer and the chooser is answered with `paths`. A hidden input is opened by clicking its label, and one with no label is refused with a request for the button that opens it: a hidden input is never fed files no click opened. The chooser is answered after the time a person takes to pick a file. Off unless `INVISIBLE_MCP_UPLOAD_DIRS` names the directories files may come from (absolute, separated by `:`, `;` on Windows); a path must be a regular file inside one of them, under no hidden directory, at most 50 MB, and on Windows never an alternate data stream (`a.pdf:Zone.Identifier`). The private copies sent to the browser are removed when it closes. |
| `browser_print_pdf` | `filename`, `save_to`, `timeout_seconds` (default 30, at most 120) | Prints the page to a PDF the way the browser's own Print does (print styles, page breaks, header and footer) and keeps it like `browser_download`: same `save_to` rules, never overwrites, JSON with `saved`, `filename`, `size`, `mime`, `sha256`, `url`, `from`. See [printing](#printing). |
| `browser_download_status` | `download_id`, `wait_seconds` (0 to 290), `cancel` | Without an ID, lists this browser's jobs. With an ID, returns progress, the saved-file result, or an error. `cancel=true` stops the job and deletes the partial file. Results can be read again until the browser closes. |
| `browser_press_key` | `key` | Presses a key on whatever has focus: `Enter`, `Tab`, `Escape`, `ArrowDown`, `Control+a`, or a single character. |
| `browser_set_viewport` | `width`, `height` (both or neither) | Resizes the page's content area to that many CSS pixels, for responsive checks; neither restores the browser's own size. Answers JSON with the size the page now reads, the window and the screen. Larger than the browser's own screen is refused. See [resizing the page](#resizing-the-page). |
| `browser_evaluate` | `expression` | Runs JavaScript to **read** from the page and returns the result as JSON: a computed style, a value held in a framework's state, the length of a list. |

`browser_click_at` takes coordinates relative to the **viewport**, not to the
page, so the ones in a snapshot go stale the moment anything scrolls: a click, a
keypress, a lazy image loading above the fold. Nothing raises when that happens;
the click lands on whatever is at that spot now. Take a fresh snapshot after
anything that could have moved the page, and prefer `browser_click` with an
element's `selector` whenever it has one.

`browser_evaluate` reads; it will not act. Assigning to `value`, `checked` or
`selected`, or calling `click()`, `dispatchEvent()`, `submit()` or
`requestSubmit()`, is refused, and the refusal names the tool to use instead.
Script reaches the page with no keystroke and no pointer, so the event carries
`isTrusted` false, which is the clearest signal a page can collect that nobody
is really there. Reading those properties is fine. The refusal catches the
obvious spellings, not every possible one; a script that slips past it is still
the wrong way to do the thing.

### Resizing the page

`browser_set_viewport(width, height)` sets the content area the page lays out
in, so a responsive check sees what a 1440, 1024 or 390-pixel-wide window
shows: CSS width breakpoints, `innerWidth`, `matchMedia('(max-width: ...)')`.
With neither argument it puts back the size the browser opened with,
remembered the first time it is changed.

It is not phone emulation. The user agent, `devicePixelRatio`, `screen.*`,
touch support and `(pointer: fine)` stay the identity's desktop: a
phone-sized viewport with a phone's screen and touch but a desktop's user
agent, GPU and fonts is a combination nobody produces, so the tool does not
offer one. Sites that switch layouts on the user agent or on touch, not on
width, still serve their desktop layout.

**The fingerprint trade-off.** The engine declares every window maximized and
answers `outerWidth`/`outerHeight` from the screen and the measured Windows
frame, not from the content area, so the window does not follow the resize.
Measured on 2026-11-01 with a 1920x1080 identity: inner 1920x947 in an outer
1936x1048 before, inner 390x844 in the same outer 1936x1048 after. Retail
Firefox maximized answers `outerWidth - innerWidth = 16`, so a page that
compares the two can see a window no real Firefox shows (DevTools' responsive
design mode is the nearest real case). Making the window follow needs the
engine to answer a non-maximized frame, which is an engine change, not one
this server can make. Use it for responsive checks, and restore with no
arguments when done. A size larger than the browser's own screen is refused.

The size applies to the page the browser is driving. A page the site opens,
and a reopened browser, start at the browser's own size.

### Sharper screenshots

`browser_take_screenshot` captures at the identity's `devicePixelRatio`, which
for most identities is 1. For documentation, `scale=2` returns the page drawn at
two device pixels per CSS pixel: a 1920x947 viewport comes back 3840x1894.
`selector` clips to the one element it matches (exactly one, or the call is
refused), with or without `scale`.

Fork-only. The picture is drawn in the parent process by Firefox's
`WindowGlobalParent.drawSnapshot`, through the autoconfig bridge that
`browser_passkey` also uses (`STEALTHFOX_PASSKEYS=0` turns both off; `scale`
then refuses). The page is not told: `devicePixelRatio`, `resolution` media
queries and layout stay the identity's, and no `resize` or media-query `change`
event fires. Juggler's own screenshot can only draw at the ratio the browser
context was created with, and changing that ratio for one shot is exactly the
fingerprint change the identity exists to avoid.

What it does not do:

- Text, borders and vector content come out sharp. A bitmap image is drawn from
  the pixels it decoded at the identity's ratio, so `srcset` does not switch to
  its 2x source; a 1x image is only enlarged.
- The element clip is in document coordinates, so nothing is scrolled and an
  element below the fold or taller than the viewport is captured whole. A
  `position: fixed` element is drawn where it sits at the top of the page.
- `selector` reads the top document only; an element inside an iframe is not
  reachable this way.
- A scaled picture's pixels do not map to `browser_click_at` coordinates.
- The tab is found by its URL. If two tabs show the same URL and neither is
  the selected one, the shot is refused rather than guessed.

### The order to try them in

The server hands every client this ladder, because a model that cannot find a
way down it invents one:

1. **A named tool with a selector**: `browser_click`, `browser_type`,
   `browser_select_option`, `browser_press_key`. `browser_snapshot` supplies the
   selector.
2. **Coordinates**: the snapshot reports `at: [x, y]` for every element, and
   `browser_click_at` moves the pointer there. For a canvas, a slider, a map, a
   widget built out of divs.
3. **A screenshot**: `browser_take_screenshot`, then `browser_click_at` on what
   you can see. For what the snapshot does not list at all.
4. **`browser_evaluate`**, to read what none of the above can see.

Getting to the bottom of the ladder without a way to do the thing is a result
too: a task reported as impossible is worth more than one completed in a way
that gets you blocked.

**Why each tool returns what it does**, with the measurements behind it:
[the tool design page](mcp-tool-design.md). **What each way of reading a page
actually costs**, measured on a small page and again on a long one where the
ordering reverses:
[text, HTML, snapshot or screenshot](what-should-the-agent-read.md).

## The second browser

Except for `browser_cookies_export`, every tool above takes a `browser` argument, and the session holds two: `main`
and `support`. They are two identities rather than two windows, they share one
exit unless you give the second its own proxy, and a command that names neither
goes to `main` even when the focus is elsewhere.
[Two browsers in one session](two-browsers-in-one-session.md) has the measured
behaviour and the cases the second one is for.

## Shared mcpd owner mode

Enable `STEALTHFOX_OWNER_MODE=mcpd` only behind trusted mcpd stdio. mcpd supplies
`_meta["mcpd/identity"]["sessionId"]`; missing identity is refused, not mapped
to a default owner. Direct HTTP owner mode is refused. Each caller owns an
ephemeral main/support pair; persistent profile arguments and `file:` navigation
are refused. The browser cap covers all callers and evicts nobody.

Leave `INVISIBLE_MCP_HOST_MANAGED` unset in owner mode. That mode is for a
host-managed single browser, not mcpd's per-caller main/support pairs; enabling
both refuses startup. Owner instructions retain the same page rules as a
standalone or host-managed server, plus the private-file and fill-handle rules.

A new profile starts with Firefox's own certificate data (preloaded
intermediates, OneCRL, CRLite) saved from an earlier browser that had finished
downloading it, so a site that omits its intermediate certificate loads at
once. Without a saved copy Firefox downloads it about two minutes after launch,
and until then such a site fails with `SEC_ERROR_UNKNOWN_ISSUER`; the error says
so. Validation is never relaxed. The copy is `stealthfox-security-state` in the
profile temp directory, refreshed at most every six hours; it holds no browsing
data and deleting it is safe.

`browser_open` and `browser_status` report private upload/download directories.
Only files staged in that caller's upload directory may use upstream's chooser
upload; `save_to` is confined to that caller's download directory. Files survive
browser reopen, then disappear on owner expiry, session end or process exit.

Each browser's final `fill handle` line (`main` and `support` each have their
own) is a secret generation-bound capability. A trusted filler passes it in
`_meta["stealthfox/browser_handle"]`; the handle, not the arguments, chooses the
browser: a delegated call that names no `browser` is pointed at the handle's
own, and one naming the other browser is refused. It permits only that
browser's status, reads, screenshot, type, press-key, select-option and click
tools (the last two choose a card expiry for 1Password and leave a filled card
field, so a tokenizer that encrypts on blur sees it). It cannot open,
close, navigate, upload or download. Closing/reopening its browser revokes it
(the other browser's handle is untouched); a support handle never exports
cookies; delegated
status omits both directory paths. Initialize advertises
`stealthfox/owner-isolation: {"version": 1}`.

`notifications/mcpd/session_ended` closes the named session. Locked
`stealthfox-proc-*` instance directories separate overlapping worker generations;
startup sweeps only same-UID instances whose flock can be acquired. Missing
live instances are replaced on next allocation, never reused. Shutdown allows
three seconds for graceful closes; an independent watchdog starts cleanup at
3.5 seconds and exits after at most one additional second, even with blocked
stderr or cleanup. mcpd must terminate the browser process group.

## More than one client on the same browser

Over stdio the browser belongs to the client that opened it. Set
`STEALTHFOX_MCP_TRANSPORT=http` and it does not: the session is owned by the
server, so a second client can attach to the browser the first one left open,
and closing a client no longer kills the browser.

```bash
STEALTHFOX_MCP_TRANSPORT=http uvx invisible-playwright-mcp        # Linux
```
```powershell
$env:STEALTHFOX_MCP_TRANSPORT = "http"; uvx invisible-playwright-mcp   # Windows
```

To SEE the browser rather than share it, [invisible_playwright_mcp](https://github.com/oss-invisible/playwright_mcp)
shows the live page beside the conversation.

## Notes

- An ordinary Firefox session that looks like a real one meets fewer challenges.
  When one appears, `browser_solve_captcha` sends it to a paid service.
- Up to two browsers per server process, `main` and `support`, one page each.
  A third identity needs a second server.

## License

[MIT](https://github.com/oss-invisible/playwright_mcp/blob/main/LICENSE),
the same as the engine it wraps.
