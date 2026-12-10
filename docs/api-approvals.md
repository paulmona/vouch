# Letting an agent call an API: API approvals

An agent often needs an API key: to list movies in Radarr, to open an issue, to
read a calendar. Give it the key and it has the key for good, and so does
anything that reads its files.

With an API approval the agent never has the key. It sends its request to the
credential broker, with no key in it. The broker checks that you have granted
that agent that call, asks your phone, adds the key, calls the API, and gives
the agent the answer with the key removed from it.

This guide sets up one grant from a clean install, using Radarr as the example,
and ends with an agent listing movies. It assumes the broker is installed and
your phone is paired ([Signing agents in](broker.md), steps 1, 2, 4 and 5; an
agent that only calls APIs needs no browser and no 1Password vault).

## 1. Put the key in a secret store

The broker reads a key when it is needed and keeps it in memory for a short
time. A grant holds only a reference to it, one of:

| Store | Reference | Read with |
|---|---|---|
| HashiCorp Vault (KV v2) | `vault://<mount>/<path>#<field>` | the broker's own AppRole ([`deploy/vault/README.md`](../broker/deploy/vault/README.md)) |
| 1Password | `op://<vault>/<item>/<field>` | the service account of the agent making the call |

For Radarr: copy the key from Settings, General, API Key, and save it in the
store. Put it where the broker can read it and the agent cannot. In Vault that
means a path in the broker's policy and in no agent's.

## 2. Open the admin page

The broker serves the page to its own machine only.

```sh
sudo credbroker admin set-password          # once; asks for the password twice
ssh -L 8377:127.0.0.1:8377 <the machine>    # from your own computer
```

Open `http://127.0.0.1:8377` and sign in.

## 3. Add the grant

Choose **Add a grant** and fill it in. The form opens in **Basic**, which
shows the choices most grants need: the address, the key, the agents, and
whether they may read, write or both. **Advanced** shows the rest: your own
rules, rules from the API's description, a certificate file, other ways to
send the key. Switching hides or shows settings and changes none of them.
What follows describes every setting:

- **Name**: what agents call the API, here `radarr`. Lower-case letters,
  digits, `-` and `_`. It cannot be changed later.
- **Address**: where the API is, for example `http://192.168.0.20:7878`. It
  must be `https://`, with one exception: plain `http://` to a private or
  loopback address, and only when you tick the box that allows it. The key
  then crosses your network unencrypted.
- **The key**: choose **Pick the key** and find it by name, from 1Password or
  from Vault. The page lists names and never shows a value.
- **How the key is sent**: the header the API expects, with `{secret}` where
  the key goes. Radarr takes `X-Api-Key: {secret}`. Many APIs take
  `Authorization: Bearer {secret}`. Basic authentication is a choice of its
  own.
- **Agents**: the unix user names of the agents that may use this grant.
- **Rules**: what those agents may call. Each rule has a name you will see on
  your phone, a list of calls, and the most your phone may allow for it.

A call is a method and a path. `*` stands for one part of a path and `**` for
everything that follows:

| Rule | Calls | The phone may allow |
|---|---|---|
| `read` | `GET /api/v3/**` | always |

That is a read-only grant: nothing in it matches a `POST`, `PUT` or `DELETE`,
so the broker refuses those without asking you. To let an agent add a movie,
add a second rule, for example `add` with `POST /api/v3/movie` and "once", so
that every addition is asked for.

If the API publishes a description of itself (OpenAPI 3 or Swagger 2.0, as
JSON), the page can write the rules for you. Give the description's address
and choose **Load from this address**, or choose **Look for it on the API** to
try the usual places under the grant's address. Tick the groups the agents
may call, reading and changing apart, and choose **Replace the rules below
with what is ticked**. The rules are then ordinary ones: check them, edit them
if you like, and save.

- The broker fetches the description without the key. An API that shows its
  description only to a caller with a key will not work here.
- A group's calls are written as one line ending in `/**` where the
  description lists nothing else under that path. That also allows anything
  the API serves there and does not describe.
- A path such as `/movie/*` allows every name in that place. Where that takes
  in a call from a group you did not tick, the page says which.
- Groups that may show or change credentials are marked. The mark is a hint
  from the words in the description: an unmarked group is not thereby safe.

**Test connection** checks the address, the certificate and that the key can be
read. It does not call the API. **Save** puts the grant in force at once.

The same grant as a file, for `sudo credbroker grant add radarr.toml`:

```toml
[apis.radarr]
description      = "Radarr"
upstream         = "http://192.168.0.20:7878"
allow_plain_http = true
secret           = "vault://kv/apis/radarr#api_key"
header           = "X-Api-Key: {secret}"
agents           = ["research"]

[[apis.radarr.rules]]
name    = "read"
match   = ["GET /api/v3/**"]
longest = "always"
```

## 4. The agent makes a call

The agent calls the broker, with the grant's name as the host and no key:

```sh
curl --unix-socket /run/credbroker/api.sock \
  -H 'Vouch-Reason: list the movies for the weekly report' \
  http://radarr/api/v3/movie
```

`Vouch-Reason` is optional. You see it on your phone with the request.

Your phone shows which agent, which API and rule, the method and path, and the
body if there is one. The call waits for your answer.

**A local port, for clients that cannot use a socket.** Many libraries take
only a base URL. Give the agent a port of its own:

```toml
# /etc/credbroker/config.toml
[agents.research]
api_port = 9322
```

```sh
sudo browser/setup research::9322      # the port guard; research:9222:9322 if it has a browser too
sudo systemctl restart credbroker
```

The agent then uses `http://127.0.0.1:9322/radarr` as the base URL:
`http://127.0.0.1:9322/radarr/api/v3/movie`. Only that agent's unix user can
connect to the port. See "API calls over a TCP port" in the
[broker README](../broker/README.md).

**From Claude Code.** The `credbroker-mcp` server gives the agent two tools:
`apis`, which lists its grants and what you have already allowed, and
`api_call`, which makes one call the same way. Scripts should use the socket
or the port.

**When the broker says no**, the answer has a `Vouch-Error` header and a JSON
body with `error` and `message`:

| Status | `error` | Meaning |
|---|---|---|
| 403 | `no_grant` | this agent has no grant of that name |
| 403 | `not_allowed` | no rule covers that method and path |
| 403 | `denied` | you said no |
| 504 | `timeout` | nobody answered |
| 429 | `busy` | too many calls at once, or too many in a minute |
| 502 | `store_unavailable`, `upstream_unreachable`, `response_refused` | the key could not be read, the API could not be reached, or its answer could not be searched for the key |

## 5. What you can answer

| On the phone | What it allows |
|---|---|
| **Allow once** | this one call |
| **Allow for 1 hour** | calls under this rule, by this agent, for an hour |
| **Always allow** | calls under this rule, by this agent, until you revoke it |
| **Deny** | nothing; the agent gets `denied` |

A rule's "the phone may allow" setting limits the choices you are offered:
"once" offers only once, "for an hour" adds the hour, "always" offers all
three. Use "once" for anything that writes.

An approval for an hour or for always covers one agent and one rule, exactly as
the rule was when you approved it. Change the rule or its grant and the
approval ends. You can end one yourself under **Approvals in force** on the
admin page, or with `credbroker revoke <agent> --api <name> <rule>`. An agent
can end its own. Nothing but your phone can grant one.

## 6. Changes to grants

The admin page has a password and nothing else. Whoever has it could point a
grant at another server and collect its key. Two settings in
`/etc/credbroker/config.toml`, which only root can write, are there for that:

```toml
[grants]
notify_grant_changes = true               # the default
require_phone_for_grant_changes = false   # the default
```

- **`notify_grant_changes`**: every grant added, changed or removed sends a
  notice to your phones, with where its key now goes. It asks nothing.
- **`require_phone_for_grant_changes`**: a change is held and takes effect only
  when you approve it on a phone. Denied, or not answered in five minutes, it
  is dropped.

Restart the broker after changing either. The page shows both and can change
neither.

## 7. Check it

From the agent's unix user:

```sh
curl -s --unix-socket /run/credbroker/api.sock http://radarr/api/v3/movie | head -c 300
```

Approve it on your phone. The agent gets Radarr's answer. Then check that the
key is nowhere in the agents' files:

```sh
sudo systemctl start credbroker-leakcheck
journalctl -u credbroker-leakcheck -n 5
```

The daily leak check looks for the key of every grant, along with the agents'
passwords, and alerts your phone if it finds one. `0 match(es)` is what you
want. If a key could not be read from its store that day, the check says so
and ends as failed: that key was not looked for.

## What this does not protect

The agent never gets the key from the broker. Read "Known limits" in
[`SECURITY.md`](../SECURITY.md) for what remains. In short:

- An approved call returns whatever the API returns. Only this grant's key is
  removed from it.
- An approved write can change the API's own settings, including ones that
  make it give its key away.
- Whoever can sign in to the admin page can point a grant at another server.
- Plain `http://` sends the key unencrypted.
- Root on the machine can read the broker's memory.
