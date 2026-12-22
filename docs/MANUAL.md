# podkop-manager

A web interface on a Linux server for [podkop](https://github.com/itdoginfo/podkop)
on one or more OpenWrt routers: rules and settings, a nightly test of your VPN
subscriptions ("keys"), saved configs, backups, logs and a history of every
change. The probe needs
[podkop-engine](https://github.com/FiyeroT/podkop-engine) on the router.

```
server: podkop-manager ── SSH, a key that may run only podkop-agent ──▶ router: podkop-agent
  web UI, schedule, history                                            checks, applies, undoes,
                                                                       watchdog, pins, probe
```

Every change is checked before podkop is touched. If podkop doesn't come up
with it, the router puts the old settings back within about 30 s, even when
the manager is offline.

## Install on the server

Needs Docker with the compose plugin.

```sh
git clone https://github.com/dkagramanyan/podkop-manager
cd podkop-manager
cp .env.example .env && chmod 600 .env   # set your login, password and time zone (TZ) in it
docker compose up -d --build
```

Open `http://<server>:8080`. Everything you set lives in `.env`: the port,
the web login and password, the time zone. After changing
it: `docker compose up -d`. `TZ` is the clock of the nightly probe, the
quiet hours, the daily summary and the keys' reset times; the pages say
"Server time" beside such a time when your browser's clock differs.
Update: `git pull && docker compose up -d --build` (see
[Going back after an update](#going-back-after-an-update)).
Data (database, SSH keys) is in the `podkop-manager_data` volume; a copy of
it, without the stored logs, is saved there daily (the last 14 kept, listed
and downloadable under **Settings → Backup**); a notification says when that
fails. Those copies are lost with the volume or the disk: keep one on
another machine. Logs: `docker compose logs -f`. `GET /health` answers
without a login (Docker's health check uses it: `docker compose ps` shows
*unhealthy* when the interface stops answering). Behind a reverse proxy with
HTTPS set `PODKOP_MANAGER_HTTPS=1` in `.env`, so the login cookie is sent
over HTTPS only. If the proxy runs on this server, also set
`PODKOP_MANAGER_BIND=127.0.0.1`: the port is open on every address of the
server otherwise, past the proxy. (A proxy in a Docker bridge network does
not reach 127.0.0.1; close the port with a firewall there.) Ten wrong logins
from one address lock it out for ten minutes. With
`PODKOP_MANAGER_HTTPS=1` that is the address the proxy reports, and fifty
wrong logins through one proxy lock out everybody behind it.

Router agents are updated separately. After updating Manager, open
**Settings → Update agent** (also available in **Connection health**) and
click **Update from this manager**: the manager sends its own router files
over SSH and the agent installs them (agent 0.10 or newer; an older agent
needs the command shown under "Or run a command" pasted once, as root on the
router). Either way SSH keys, forwarding access, firewall rules, service
state and Podkop settings are preserved, and a failed update restores the
previous agent. Connection health needs agent 0.8.0 or
newer with its `reliability.sh` helper; older agents show an upgrade message.
Use agent 0.8.2 or newer on routers without a `timeout` command: DNS checks
enforce their own six-second limit and do not require extra packages.
Agent 0.8.3 also supports OpenWrt's standard jq package without regex support;
`jq-full` is not required for diagnostics or automatic recovery.
Self-heal (below) needs agent 0.9.0 or newer; updating from the manager
needs agent 0.10.0; the IPv6 switch needs agent 0.11.0; the kill switch needs
agent 0.16.0 (0.17.0 with self-heal off).
For an already paired router, the command for this release is:

```sh
wget -qO /tmp/podkop-install.sh https://github.com/dkagramanyan/podkop-manager/releases/download/v1.47.0/install.sh && sh /tmp/podkop-install.sh --upgrade --release v1.47.0
```

### Going back after an update

Before an update, **Settings → Backup → Download backup** and keep the file
on another machine. To go back to the version you had (its tag is in
[CHANGELOG.md](../CHANGELOG.md)):

```sh
git checkout v1.70.0                     # the version before the update
docker compose up -d --build
```

Then **Settings → Backup → Restore…** with that file. Routers keep the agent
they have. The next update starts with `git checkout main`.

### Outside Russia

A few defaults suit a line in Russia. Elsewhere, look at these:

- `TZ` in `.env`: the example has `Europe/Moscow`.
- A rule with the YouTube list that takes links from the probe starts with
  **YouTube region** set to *RU, no ads*: only servers where YouTube sees
  Russia are taken. In the rule's probe parameters choose *Any, video plays*
  or another country.
- **Global settings → DNS → Bootstrap server** is podkop's own default,
  77.88.8.8 (Yandex); any other resolver you trust will do.

## Add a router

**Settings → Add router** shows a command: run it on the router as root
over SSH. It installs podkop-agent with a watchdog,
podkop-probe and the manager's key (allowed to run only podkop-agent), and
optionally closes podkop's Clash API (port 9090) to the LAN, except the
computers you list, and adds the manager's forwarding-only key (to test
servers on the manager's server). At the end it prints a line
`podkop-router <address> <port> <host key>`: paste it into Add router, which
checks that the manager reaches that router with its key. No password is
needed; **Reinstall agent** shows the command again. podkop itself is not changed: its
settings are saved in **Configs**, and the keys and lists of a podkop-probe
that already runs there are taken into **Keys and usage** and the rules.
**Settings → Remove** undoes all of it.

## Good to know

- A change that touches only servers, a rule's own domains or its URLTest
  settings is applied in about a second (sing-box reloads in place); other
  changes restart podkop, 20–30 s without proxy (agent 0.14).
- Changes collect in a draft until **Review and apply**. There, **When →
  Later** applies them at a day and time you pick (your browser's clock),
  even with no browser open: the change waits in **History → Scheduled**
  (Apply now, Back to draft, Cancel) and Rules shows it is coming. At that
  time only what the change touches is applied, on top of what the router
  has then (e.g. servers the nightly probe put in meanwhile stay); if the
  same setting was changed on the router in between, nothing is applied and
  you get an alert. A router that is away is tried again for an hour.
- **Keys and usage** lists every key: a subscription (its servers come from
  the provider) or a single link of your own; the probe tests the servers of
  both at every run. Each row shows today's usage with the limit, the period,
  what the last probe found of the key's servers and the rules that use it;
  a row opens to its chart and the split by rule. Single links need agent
  0.10.0 to be tested.
- A **Fastest (URLTest)** rule can take **Servers from keys**: every
  server of the keys you pick (e.g. one provider, or a single link), plus
  your own servers if you add some. When a provider changes its servers, the
  manager applies the new list by itself and keeps your own.
- A **Fastest (URLTest)** rule can **Take links from probe**: region,
  protocol, exit IP, name, ping, speed, YouTube and how many to keep, from
  the rule's keys if it has some. Its
  servers are refreshed after every probe run; **Run probe** is in the rule.
- **Nightly probe** (time, apply by itself, TLS fingerprint, where servers
  are tested): in every rule that takes links from the probe, under its
  parameters. It is one run for all those rules, so the settings are shared.
- **Site checks** (on by default, **Connection health → Site checks**,
  agent 0.35): every minute (30 s to 10 min) the router opens each proxy
  and VPN rule's sites the way a LAN device does (the router's DNS, then
  HTTPS through podkop). A rule's dot is green only while they answer,
  yellow when some fail, red when none answer, gray when not checked. A
  rule's site is its first domain or its community list's site; give a rule
  up to 3 sites of its own on the same card. The requests start on the
  router, so rules limited to some devices do not see them. When none of a
  URLTest rule's sites opens twice in a row, or its server times out 3 times
  in 5 minutes in sing-box's log, the rule moves to the fastest of its
  servers that opens the site, for 30 minutes (RAM only; pinned rules are
  left alone; **Back to automatic** on Overview ends it). A segment that
  sends through another rule's servers counts for that rule. A failing rule
  that cannot be moved (e.g. it has one server) is in the events, at most
  once an hour. Nothing is moved in safe mode.
- **Restart podkop when a rule's sites stay shut** (on by default, same
  card, manager 0.56): when a rule's sites do not open for 10 minutes (5 to
  30) while another rule's do, podkop is restarted. Only for rules seen
  working since the manager started; not for pinned or VPN rules or rules
  self-heal has down; at most once an hour; a rule a restart did not bring
  back does not ask again until its sites open. A router busy with an apply
  is asked again after 5 minutes.
- **podkop's IP lists** (**Connection health → Protection and settings**,
  agent 0.38): podkop downloads its community subnet lists from GitHub at
  every start and every hour, and a start empties them. The router keeps a
  copy (RAM) of the lists after each update that worked, the manager keeps
  one too. When an update fails or hangs and the lists are short of the
  copy, the copy goes back in, and podkop's update runs again after 10
  minutes, then less often. With no copy the router downloads the lists
  itself (GitHub, else the jsDelivr mirrors). After a reboot the manager
  sends its copy when the first update fails.
- **Keep the server while it works** (a switch on a URLTest rule's page,
  agent 0.36): the rule stays on its server instead of following URLTest's
  fastest, and moves (and stays) only when its sites stop opening or its
  server keeps failing. Fewer switches, so fewer dropped connections;
  **Connection health → Server switches** counts them per rule.
- **Servers kept out** (**Keys and usage**): a server whose real
  connections fail in bursts twice in a day is left out of the nightly pick
  and of moves for 7 days; **Forgive** takes it back at once. When 3 or more
  servers fail within 5 minutes, the line is at fault and none is marked.
- **Router load** (agent 0.39): the router's CPU, memory, traffic,
  connections, temperature and free flash over the last hour to 14 days, a
  sample every minute (**Record**: 10 s to 5 min, or off). A sample is the
  average between two readings of the router's counters; a chart's point is
  the highest sample in its step. For a speed test, set 10 s first. **CPU
  was full** counts the time with 90% of the CPU or 95% of one core in use:
  then the router is the limit, not the server or the line. With hardware
  flow offloading the line's traffic may count too low. **Download CSV**
  gives every sample as a table, without addresses or sites.
- **Self-heal** (on by default, **Connection health → Self-heal**): the
  router tests the server each URLTest rule uses every 30 s; when none of the
  rule's own servers answers in two checks in a row (30–75 s) while the
  router's line works, the router lends it up to 3
  working servers of other rules at once, in memory only. If there is
  nothing to lend, the manager adds servers the rule had in earlier applied
  versions. The manager then runs a quick probe (the down rules' countries,
  pings only, no speed test) and gives those rules its servers; the other
  rules keep theirs until the nightly probe. Borrowed
  servers go away when the rule's own servers answer again or its settings
  change, and podkop's lists are downloaded again if they failed while the
  rule was down. Rules switched off there (e.g. one that must keep its own
  exit country) are never changed and never lend servers.
- **Notifications** (**Settings → Notifications**): a Telegram bot (create
  one with @BotFather, write to it once, put its token and your chat id in)
  and/or a webhook that gets `{"text", "router", "event", "data"}` as JSON.
  A message goes out when a rule loses all its servers or recovers, a kill
  switch closes or opens, podkop goes down, a change is reverted or not
  applied, a probe fails, or a router is out of reach for 5 minutes. If this
  server reaches the internet through the router that is down, the message
  is tried again for about 13 minutes.
- **Kill switch** (a switch on a Fastest rule, or on a rule that sends
  through one): the rule's traffic goes through its servers or nowhere.
  Self-heal never lends a kill-switch rule other rules' servers; while none
  of its servers answers, connections are refused at once instead of
  hanging, and open again the moment one answers. While podkop itself is
  down or restarting, the rule's domains answer NXDOMAIN on the router; its
  subnets and the addresses its own domains resolve to (refreshed hourly)
  are blocked at all times, which also catches a device with its own DNS.
  It works with self-heal off too: the rule's servers (or those of the rule
  it sends through) are still watched, only nothing is borrowed.
  After a reboot the block list is in place before the firewall starts
  (a copy kept on the router, agent 0.25), so nothing goes out direct in
  the minute before podkop is up; Connection health shows how many packets
  it refused, and a table that something changed is put back.
- **Protected** (a switch on a rule, agent 0.24): podkop-agent leaves the
  rule exactly as podkop builds it (nothing borrowed into it, none of its
  servers kept out; a sing-box config that changes it is not written).
  **podkop-sentinel**, a small watcher of its own on the router, restarts
  an agent daemon that stands still, and when a protected rule stops
  answering for 5 minutes while the provider's line is up it tries **safe
  mode**: plain podkop without the agent's additions. Safe mode stays only
  if the rule works with it (otherwise the agent is back and the next try
  comes 6 hours later); Overview shows it with **Leave safe mode**. While
  it is on there are no applies, self-heal or kill switch updates. Nothing
  is protected until you switch it on; main is the usual choice.
- **IPv6** (**Connection health → IPv6**): podkop routes IPv4 only. If the
  router gives the LAN IPv6, a device with its own DNS reaches any site over
  IPv6 past podkop; one switch adds a firewall rule that keeps IPv6 from the
  LAN off the internet (devices fall back to IPv4 at once). Overview warns
  while the LAN has IPv6 and the rule is off.
- **Devices' own DNS** (**Connection health**, agent 0.26, off by default): a
  rule by domain works through the router's DNS. One switch makes the LAN use
  it: plain DNS is answered by the router, DNS over TLS and DNS over HTTPS to
  the well-known public resolvers are refused.
- **Devices** (**Routing → Devices**, agent 0.28): the devices the router
  sees (DHCP leases, fixed leases, neighbours), each set to go by the rules,
  everything through one rule, or never through podkop. These are podkop's
  own "Fully routed IPs" and "IPs never routed"; a change is reviewed and
  applied like any other. A device with an address from DHCP is flagged:
  give it a static lease, or its route moves with the address.
- **Where does it go?** (**Rules**, agent 0.28): type a name or an address
  (and a device, if devices have routes of their own) and the router says
  which rule takes it, by which list, the server that rule uses now and
  where it comes out, read from the rules sing-box runs, in their order.
  A community list is downloaded to the router's RAM for this once a day.
- **Worth a look** (Check and Review and apply): what podkop accepts but is
  probably not meant: a domain listed twice, a domain that a rule further
  up takes first (and so goes through that rule's servers), a community
  list in two rules, fallback servers that are the rule's own servers again,
  an empty address list, an outbound left over from an earlier type. They
  never stop an apply.
- **Services** in a rule's probe parameters: the probe asks Netflix,
  ChatGPT and/or Claude through every fast server. Netflix: servers where
  it shows only its own titles or refuses are left out. ChatGPT and Claude:
  only the country they see is checked (left out where they are not
  offered); whether one of them dislikes an address shows only after a
  login.
- **Logs** starts with the **Problems** of the chosen time (last hour, 24
  hours, 7 days or your own from and to): what does not work in plain words,
  since when, how many times and for which sites. A problem that goes on now
  is shown in full, also a VPN that is still off when nothing has asked for
  it lately ("no new errors"); one that is over is one line: a click opens it. One kind
  of failure of a rule or a server is one problem with its sites in it. **Show
  lines** shows the lines of that problem and no others, the button next to it
  opens the page where it can be fixed. (Failed DNS lookups can have fewer
  lines than their count: sing-box writes one line for several.) The lines
  below have the same time. The same error again within 5 minutes is one row
  with a count; a click on a row shows the whole line as the router wrote it.
  New lines wait below while you read. **More** has the download, the support
  report and the router's own log, read now.
- **Support report** (**Logs → More**): versions, state, settings, recent changes,
  events and the router's log in one text file. Servers become host-1,
  host-2…; ids, keys, passwords and subscription addresses are taken out.
  The rules' own domains stay: read it before you send it.
- **sing-box's open files**: an alert when sing-box holds more than 60% of
  its file limit (when they run out, DNS stops for the whole network).
- **The manager's own watch**: a hung manager ends itself and Docker starts
  it again; after a start it says for how long it was not running; with
  `PODKOP_MANAGER_HEARTBEAT_URL` in `.env` an uptime monitor of yours is
  told every minute that it works.
- A rule's probe parameters have **If none works**: when nothing in its
  countries answers, self-heal may take a server in Europe or anywhere;
  the nightly probe keeps to the rule's countries. A router with less than
  60 MB free tests servers on the manager through the router.
- The probe spreads a rule's servers across networks: at most 2 from the
  same /24 while a healthy server elsewhere is left, so one blocked address
  range can't take a whole rule down.
- **Test servers on this server, through the router** (a rule's Nightly
  probe): the router only reads the keys and builds the servers with
  podkop's own parser; the manager's container tests them, and every test
  connection goes out through the router over SSH, so the servers still see
  the router's address and the router's processor stays free. Add the line
  it shows to the router's `/etc/dropbear/authorized_keys` once: it lets the
  manager's second key forward connections and nothing else (no shell, no
  commands). Servers that use UDP (hysteria2, TUIC) can't be tested this way.
  The manager downloads podkop-engine for this by itself once, after it
  starts (~13 MB, kept in the data volume).
- **Overview → Now routing**: each rule's server now and where its traffic
  leaves to the internet (country and exit IP).
- **Configs**: save a router's config (podkop plus each rule's probe
  parameters), download it, import a file (one from here or podkop's
  `/etc/config/podkop`) and load any saved config into a router's draft.
- **Settings → Backup**: the whole manager in one file (routers, keys, rules,
  configs, history, SSH keys; not the stored logs), and **Restore…** on a new
  server. Keep the file private: it is not encrypted.
- **Settings → Keep logs for** (1, 3, 7 or 14 days; 14 unless you change it):
  the routers' log lines and the connection errors stored here name the sites
  people open. At Log level `warn` these are the connections that failed,
  without the device; `info` and lower record every connection with the
  device's address. Older lines are deleted every hour, and backups made by
  1.71 or newer have none.
- **Keys and usage**: add subscriptions and single links here, and see each
  key's traffic against its limit (from the provider or your own). At 90% it warns, or moves the probe's rules to other keys
  until the reset.
- **Connection stability:** the agent adds HTTP/2 pings to gRPC servers
  (15 s idle, 15 s ping timeout) and preserves established connections when
  URLTest changes its selected server. A latency improvement should not abort
  a healthy signup, upload or stream. These pings detect unresponsive gRPC
  transports; they do not guarantee a timeout for every stalled request.
- **Probe selection:** eligible servers are ranked GOOD, OK, then FLAKY.
  Within each class, picks spread across subscription keys, taking the lowest
  median latency within each key. Counts continue into fallback selection.
  Different keys may still belong to one provider: this is key diversity,
  not a guarantee of independent infrastructure. Explicit key filters remain
  in force. Duplicate links differing only in their display name count once.
- **Request errors:** Logs stores transport failures. With the router's Log
  level set to `info`, the manager can attach destination and outbound context
  from earlier lines with the same process and connection IDs. Context is
  bounded to 4096 connections per router and expires after 10 minutes without
  an update. Search Logs for a domain or connection ID. Enable info while
  reproducing a problem, then return to `warn` to reduce logging volume.
  HTTPS paths, response bodies and browser-only failures are not visible to
  the router. Use browser DevTools Network alongside Logs for those errors.
- To stop podkop, use **Stop**: otherwise the watchdog starts it again within
  about 30 s (**Disable** in LuCI turns that off).

## Connection health (manager 0.19, agent 0.8)

**Connection health** stores router errors and Kuma notifications alongside
the selected servers, configuration fingerprint, last DNS results, WAN state,
load and available memory. Network failures received within 30 seconds are
grouped into an incident; every observation remains available. An incident's
end is its last observed failure, not a measured recovery time. Router log
timestamps and Kuma's reported timestamps are retained, while grouping uses
Manager receipt time. HTTP 401/403/429 responses are access failures and never
trigger automatic proxy exclusion.

The page starts with a current-health verdict and suggested next steps, followed
by direct internet, DNS and proxy summaries. Old results, incomplete checks and
collector errors are labelled explicitly. Expand **Diagnostic evidence** for
individual HTTP results, request times, download sizes and router resources.
Server history distinguishes recommended cooldowns from runtime exclusions
confirmed at the last completed check.

**Grouped observations** combines repeated messages by source, failure type and
target, with first/last receipt times, counts and expandable latest evidence.
Choose 1 hour, 6 hours, 24 hours or 7 days and filter by source, type or text.
Counts cover the entire selected window, even when there are more than the
300 individual observations or 100 groups displayed. These are observation
counts, not outage counts; application recoveries remain separate evidence.
Monitoring settings live below the diagnostics, and unsaved edits survive
live updates. The page also refreshes every 30 seconds.

Start with **Check now**, then enable monitoring. Each round checks two
independent HTTPS destinations directly and through up to four server
configurations. Selected groups, backups and excluded nodes rotate through
the checks. Every five minutes, bounded 64 KiB downloads from two destinations
also test for stalled transfers; a detected stall is checked again next round.
This is a small availability test, not a bandwidth benchmark. Full speed tests
remain in the nightly probe.

The checks run in one temporary sing-box process on the router, with local-only
listeners, bounded request times and automatic cleanup. They exercise the
router's network and the real server configuration, including UDP transports,
but do not exercise LAN interception or an application's existing connection.
Keep Kuma's application checks for that view. Diagnostics require curl, jq,
BusyBox timeout, and at least 48 MiB of available memory; unsupported or failed
collectors are reported as such, never counted as failed proxies.

DNS is shown separately: resolution through Podkop, a direct primary-resolver
probe (UDP or DoH with an ordinary direct route), and the DNS offered by the
WAN provider. Other primary DNS transports/routes show **Not checked**. These
tests do not change DNS settings or bypass certificate verification. A cached
answer through Podkop alone is not proof that its upstream resolver works.

**Temporarily exclude repeatedly failing proxies** is optional and off by
default. It requires two consecutive paired failures, working direct controls
and router DNS, and a recently verified replacement in the same URLTest group.
The default cooldown is ten minutes, followed by two successful recovery
checks. A failed download needs successful download checks to recover. Unknown
results and access rejections do not count as transport failures. User pins,
pending drafts and configuration changes are respected.

Exclusions affect runtime URLTest membership; the original UCI server lists
stay intact. The agent checks and reloads the generated configuration, restores
the previous file on failure, and never restarts Podkop for these decisions.
If Manager disappears, a three-minute lease expires and the router rebuilds
the original memberships. Restoring a lease is retried at most once a minute
if it fails. Changes that require a reload can affect active sessions; retain
the existing connection-preservation settings and validate on one group first.

Probe parameters now include **Selection priorities**: browsing favors
latency, interactive favors response consistency (p90), and streaming favors
download speed. Reliability class remains first, with recent confirmed
failures considered within a class, and subscription-key diversity retained.
Independent infrastructure is still something to verify with the provider.

To correlate Kuma events, create a webhook URL in Connection health. In Kuma,
add a **Webhook** notification using POST and the default JSON body, then
attach it to the relevant monitors. Token replacement revokes the old URL.
Webhook events are observations only: even a replayed notification cannot
change routing. Notifications are retained as long as the
logs (**Settings → Keep logs for**), checks for 14 days; recent
per-server scores cover at most 120 samples in the last 24 hours.

For a useful baseline, keep separate Kuma monitors for the router's LAN
address, two independent internet destinations verified to take the direct
route, DNS, and the actual applications through Podkop. Start with two retries
before notifying and keep raw failures/latency visible; retries delay alerts.
Keep LinkedIn's 403 as an application-access failure rather than treating it
as a dead proxy. Use the existing draft/apply flow to trial one-minute URLTest
checks in one section, then compare failures, response times and router load
over 24–48 hours before broadening the change.

When upgrading from a source checkout, install both `router/podkop-agent` and
`router/reliability.sh` (the latter at
`/usr/share/podkop-agent/reliability.sh`), then restart **podkop-agent**. The
packaged installer and release include both. Preserve the existing agent's
keys and firewall rules. An older agent gives an explicit unsupported-command
error and continues its existing watchdog behavior.

## VPN: OpenVPN for some sites (manager 0.35, agent 0.21)

The **VPN** page runs an OpenVPN client on the router and sends the sites of
VPN rules through it:

1. **Install OpenVPN** (packages `openvpn-openssl` and `kmod-tun`, about
   1 MB of flash). When the package server is cut off from the router, the
   install goes through a server that answers now.
2. Import the `.ovpn` file (certificates inline, `<ca>...</ca>`), enter the
   login and password, **Save**. The password goes to the router only
   (`/etc/podkop-agent/vpn/auth`, root-only); the manager keeps none of it.
3. **Add a VPN rule** (connection type VPN, interface `pkvpn`), add its
   domains on the rule page and apply. Turn **VPN on**.
4. **Devices**: addresses (one per line) that may use the VPN rules. The
   others go on as if the rules weren't there (to the next matching rule,
   or direct). Empty: every device. Give those devices fixed DHCP leases.
5. When the VPN offers its own DNS server, the page shows it: **Use it for
   the VPN rules** makes the rules resolve their names through the tunnel
   (needed for names that exist only inside that network).

The page tries each VPN rule's first domain through the tunnel with the
settings of your draft, so you see whether a rule works before you apply
it. Rules that match by their own domains only are added, changed and
removed without a podkop restart.

The agent watches the tunnel: "VPN is down" / "up again" alerts, a
reconnect when the VPN's gateway stops answering, and no endless retries
with a wrong password (OpenVPN stops after a few failed starts; after
other fatal errors the agent starts it again every 5 minutes).

The tunnel takes no routes from the server (`route-nopull`): only the sites
of VPN rules use it. While it is off or not connected, those sites fail at
once; they never go out direct. The agent drops directives that run scripts
or change routes from the imported config. Right after a full podkop
restart, the device limit is back within seconds (the agent adds it when
podkop is up again).

## Sections for a VPN server (agent 0.27)

A VPN server whose clients go out through this router (for example
[openvpn-server](https://github.com/dkagramanyan/openvpn-server)) can show
each client's traffic by podkop section. The router sees all of them as one
address, so the server counts and the router only names the section:

```sh
echo '{"domains": ["www.youtube.com"], "addresses": ["198.18.0.40"]}' | ssh root@router podkop-agent sections
```

answers `{"domains": {"www.youtube.com": "youtube"}, "addresses":
{"198.18.0.40": {"section": "youtube", "host": "www.youtube.com"}}, ...}`;
`"subnets": true` adds podkop's address list. Up to 500 names and 500
addresses a request. The agent knows a name once a connection to it was open
during one of its 15 s polls and forgets it after 7 days without one; a name
it has not seen is left out of the answer.

Give the server a key of its own that can run nothing else: add to the
router's `/etc/dropbear/authorized_keys`

```
restrict,command="/usr/bin/podkop-agent --sections-only" ssh-ed25519 AAAA... vpn-server
```

## podkop-probe without the manager

Tests every server of your keys on the router and puts the best into podkop:
10 fastest into section `main`, 10 fastest where YouTube sees Russia (no ads)
into section `youtube`, each with 5 fallback servers. On the router:

```sh
sh <(wget -O - https://github.com/dkagramanyan/podkop-manager/releases/latest/download/probe.sh)
```

1. **Enter**, paste your keys (one per line), then an empty line.
2. **Enter** for "Europe only". Wait 2–7 minutes.
3. Tables: `*` = main, `y` = YouTube, `f` = fallback. **Enter** puts both
   lists into podkop and restarts it (`1` only main, `2` only YouTube,
   `3` other sections, `n` nothing).
4. "Repeat this every night?" **Enter** installs `podkop-probe` with your
   keys. Then in LuCI → **System → Scheduled Tasks** add
   `30 4 * * * podkop-probe --cron`.

Each night it updates itself, tests the keys and updates podkop; if podkop
doesn't start with the new lists, the old settings stay. Same servers as
before: nothing is written to the router's flash and podkop isn't restarted. Log:
`/tmp/podkop-probe.log`. Remove: `podkop-probe --uninstall`.

- Never picked: ping 700 ms or more, or 40 Mbit/s or less
  (`--max-ping`, `--min-speed`).
- Servers are built by podkop itself: vless, trojan, ss, hysteria2 and socks
  over tcp, ws, grpc or xhttp. Others (vmess, ...) are skipped.
- "Europe only" checks the name, the server IP and the exit IP, so relays
  "через 🇷🇺" are skipped.
- "Device limit reached": free a device in your provider's bot.
- Backup before every change: `/etc/config/podkop.probe-backup.<date>`.
- `-v` shows every server and why it failed; `-h` lists all options.

## Layout

- `podkop_manager/`: the server (Python, FastAPI) and its web interface
- `router/`: files installed on the router: `podkop-agent`, its init script,
  `install.sh`, `probe.sh`
- `tools/sub-check.sh`: what a subscription returns to each client app
- [CHANGELOG.md](../CHANGELOG.md)

## Коротко по-русски

Веб-интерфейс для podkop на сервере: `git clone`, `cp .env.example .env`,
впишите порт и пароль в `.env`, `docker compose up -d --build`, откройте
`http://<сервер>:<порт>` и добавьте роутер: выполните на роутере команду
из **Add router** и вставьте строку, которую она напечатает. Без сервера: выполните
команду из **podkop-probe without the manager** на роутере, вставьте ключи,
Enter — лучшие серверы попадут в podkop (`main`, `youtube` и по 5 резервных).
Каждую ночь: **Система → Планировщик**, строка `30 4 * * * podkop-probe --cron`.

OpenVPN для части сайтов: страница **VPN** — установить OpenVPN, загрузить
`.ovpn`, логин и пароль (пароль хранится только на роутере), включить; затем
правило с типом VPN и интерфейсом `pkvpn`, при желании — список устройств,
которым оно доступно. Пока VPN выключен, сайты правила не открываются.
