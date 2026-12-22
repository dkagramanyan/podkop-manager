# podkop-manager

A web interface for [podkop](https://github.com/itdoginfo/podkop) on one or
more OpenWrt routers. It runs on a Linux server and talks to a small agent on
each router over SSH.

```
server: podkop-manager ── SSH, a key that may run only podkop-agent ──▶ router: podkop-agent
  web UI, schedule, history                                            checks, applies, undoes,
                                                                       watchdog, pins, probe
```

## What it does

- Edits podkop's rules and settings from the browser. Every change is checked
  first; if podkop does not come up with it, the router puts the old settings
  back within about 30 s, even when the manager is offline.
- Tests your VPN subscriptions ("keys") every night and puts the best servers
  into the rules.
- Watches the connection: restarts podkop when sing-box dies, lends working
  servers to a rule whose servers are all down, moves a rule off a server that
  stopped working, restarts podkop when a rule's sites stay shut, and can
  block a rule's sites while its proxy is down (kill switch).
- Keeps a copy of podkop's IP lists and puts it back when they do not
  download from GitHub.
- Keeps saved configs, backups, logs and a history of every change.
- Routes chosen sites through an OpenVPN connection on the router.

podkop itself is not modified. The nightly test needs
[podkop-engine](https://github.com/FiyeroT/podkop-engine) on the router.

## Install

Needs Docker with the compose plugin.

```sh
git clone https://github.com/dkagramanyan/podkop-manager
cd podkop-manager
cp .env.example .env && chmod 600 .env   # set your login, password and time zone (TZ) in it
docker compose up -d --build
```

Open `http://<server>:8080`. Update: `git pull && docker compose up -d --build`,
then **Settings → Update agent** for each router.

## Add a router

**Settings → Add router** shows a command. Run it on the router as root. It
prints a line `podkop-router <address> <port> <host key>`; paste that line
into Add router. **Settings → Remove** undoes the installation.

## More

- [docs/MANUAL.md](docs/MANUAL.md): every feature in detail, agent versions,
  podkop-probe without the manager
- [CHANGELOG.md](CHANGELOG.md)

## Layout

- `podkop_manager/`: the server (Python, FastAPI) and its web interface
- `router/`: files installed on the router: `podkop-agent`, its init script,
  `install.sh`, `probe.sh`, `reliability.sh`
- `tools/sub-check.sh`: what a subscription returns to each client app
