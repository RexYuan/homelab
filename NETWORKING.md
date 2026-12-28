# MS-01 networking and startup readiness

Architecture and operational notes for [homelab](https://github.com/RexYuan/homelab), covering [network.yaml](network.yaml), [blocky.yaml](blocky.yaml), [caddy.yaml](caddy.yaml), and future Docker workloads.

**Start here** · [The boot race before and after](#the-boot-race-before-and-after) · [What blocks Docker startup?](#blocking-guards) · [Why two Docker bridges?](#why-two-docker-bridges) · [Follow a browser request through Caddy](#caddy) · [What does Blocky filter?](#dns-filtering)

**Live on MS-01 as of 2026-12-29.** [Blocky](#blocky) and its `svc-blocky` Tailscale sidecar run on `homelab-blocky`. [Caddy](#caddy) runs on `homelab-caddy`. Docker publishes DNS only on the reserved LAN IPv4 and HTTP on TCP 80 over IPv4 and IPv6. Neither service uses host networking. Blocky no longer needs `freeBind`.

**Boot evidence.** The December 24 journal shows the reserved lease at 15.33 s, the guard passing at 15.38 s and Docker active at 16.83 s. Tailscale had already started. This boot predates the Caddy migration. See [deployment and verification](#7-deployment-and-verification) and [failure tests](#8-failure-injection-test-plan).

## Design requirements

- Docker must not start before MS-01 has its reserved LAN IPv4 address.
- The loss of one LACP member must not prevent otherwise functional LAN services from starting.
- Tailscale is an additional access path, not a prerequisite for running Docker or LAN services.
- MS-01 must be able to resolve public DNS names without its own Docker containers.
- The same application should be reachable through `<service>.svc` on the LAN and `<service>.svc.ts` over Tailscale, where both names and routes are configured.
- Shared infrastructure dependencies belong in the host configuration. Container-specific dependencies belong with the affected workload.

The host addresses are supplied by `common.yaml`: `ms01_ip` is the reserved LAN IPv4 address, `ms01_tailscale_ip` is the host's Tailscale IPv4 address, and `reverse_proxy_ip` is the LAN address advertised for Caddy (currently MS-01).

## 1. Network topology

MS-01 uses two physical 10 GbE ports in an IEEE 802.3ad bond, managed by NetworkManager, with DHCP on the logical interface. A DHCP reservation and stable bond MAC keep its LAN IPv4 address consistent. Tailscale adds a separate virtual interface; it does not replace the LAN interface.

![LAN and tailnet clients can each reach Blocky for DNS and Caddy for HTTP on MS-01.](diagrams/ingress.svg)

The diagram shows the deployed paths. On the LAN, both requests arrive via `bond0`. On the tailnet, clients ask `svc-blocky` for the service address over UDP or TCP 53. They then open a separate HTTP connection to MS-01's own tailnet IP on TCP 80. The crossing with a gap separates these connections.

| Access path | DNS record chain | HTTP destination |
| --- | --- | --- |
| LAN | `share.svc` → `proxy.svc` → `reverse_proxy_ip` | Caddy on the LAN address |
| Tailscale | `share.svc.ts` → `proxy.svc.ts` → `ms01_tailscale_ip` | The same Caddy instance on the Tailscale address |

The CNAME identifies the reverse proxy and the A record identifies its access network. Caddy matches the original HTTP Host header and selects an upstream. A LAN upstream remains a LAN upstream even when the client reaches Caddy over Tailscale.

**Flashstor Offsite is reachable only over Tailscale.** Only `flashstor` is on the home LAN. The [inventory](inventory) uses the offsite NAS's tailnet address for SSH. For `adm-offsite.svc.ts` and `flashstor-offsite.glances.svc.ts`, the client connects to Caddy on MS-01. Caddy then reaches `flashstor_offsite_tailscale_ip` over MS-01's host VPN on port 8001 or 61208 respectively. The DNS sidecar handles the lookup only.

## 2. Incident: Docker started before DHCP completed

### The boot race before and after

Docker needs MS-01's reserved LAN address to open port 8080 for Local Content Share. **Which happens first, the address arriving or Docker trying to use it?** Read down each column. The green line marks the same late address in both.

<p align="center">
  <img src="diagrams/boot-race.svg" width="570" alt="Before, Docker tried to open port 8080 at 66.50 seconds while the LAN IP was missing. Share stayed down even after the IP arrived at 155.23 seconds. With the guard, Docker waits for the IP before attempting to open port 8080.">
</p>

**Before**, “online” was enough to start Docker. If DHCP finished first, Share could start. On December 22 Docker got there first. Share failed before its process ran, so its restart policy never rescued it. Caddy was running but had nothing to connect to on port 8080.

**Now**, NetworkManager requires IPv4. The right column illustrates the fallback if boot still reaches Docker too early. The [startup guard](#blocking-guards) checks for the exact address on `bond0` before allowing Docker to run. Every 90-second timeout leads to another attempt after about two seconds under normal systemd retry conditions. There is no timeout that lets Docker skip the check.

The guard fixed the ordering. [Caddy's bridge](#caddy) changed how requests reach port 80. Moving Caddy alone would have left the port 8080 race in place. Neither step waits for Tailscale.

### Recorded boot timeline

On 2026-12-22, the MS-01 boot journal recorded the following events. Times are seconds since boot (monotonic); addresses in the excerpts below are represented by their configuration variable.

| Boot time | Event |
| ---: | --- |
| 6.71 s | NetworkManager discovers `bond0`. |
| 24.13–24.96 s | The two physical ports attach to the bond. |
| 24.23 s | DHCPv4 transaction begins. |
| 65.55 s | NetworkManager reports successful activation and startup completion. |
| 65.56 s | The wait-online service completes and systemd starts Docker. |
| 66.50 s | Docker cannot reserve the published LAN port. |
| 67.30 s | `local-content-share` fails to start. |
| 155.07 s | DHCP receives the expected LAN IPv4 lease. |
| 155.23 s | Address conflict detection completes and the IPv4 address is installed. |

The IPv4 address became available approximately **88 seconds after the container start failed**. The eventual healthy bond and DHCP lease did not retroactively restart that container.

![Local Content Share failed at 67.30 s. The reserved IPv4 address arrived at 155.23 s, about 88 seconds later.](diagrams/incident.svg)

The Docker inspection reported an exited container and the following error (address redacted):

```text
failed to bind host port LAN_IP:8080/tcp: cannot assign requested address
```

Caddy subsequently returned HTTP 502 and logged:

```text
dial tcp LAN_IP:8080: connect: connection refused
```

DNS itself was working by the time of investigation. Direct queries to Blocky through LAN, Tailscale and the local Tailscale DNS resolver returned the expected CNAME and A record. macOS resolved the hostname, connected to Caddy, and received a 502 even when DNS was bypassed with `curl --resolve`. Thus the 502 was an upstream service failure, not a Mac DNS cache problem, a failed Caddy listener, or evidence that Blocky's DNS records were wrong.

### Root cause

The original bond configuration enabled both DHCPv4 and DHCPv6. NetworkManager reported `ipv4.may-fail=yes` and `ipv6.may-fail=yes`. Under that policy an active connection does not imply that both address families are configured. The logs conclusively establish that the LAN IPv4 address was absent when Docker tried to bind it. They do not establish exactly why DHCP was slow or that switch LACP negotiation alone caused the delay.

The stock Docker service already had `Wants=network-online.target` and `After=network-online.target`. The NetworkManager wait-online service was also enabled. Neither was missing; their readiness contract was weaker than Docker's actual address-binding dependency. Moreover, `Wants=` does not make successful activation of the wanted unit a hard prerequisite. The explicit address test runs on every Docker service start, including later restarts.

This behavior is described by [NetworkManager wait-online](https://networkmanager.dev/docs/api/latest/NetworkManager-wait-online.service.html) and [nm-online](https://networkmanager.dev/docs/api/latest/nm-online.html). In particular, the startup check can finish after activation attempts complete, and the default dual-stack policy permits an individual address family to fail.

## 3. Host-wide startup contract

### Blocking guards

**If the reserved LAN IPv4 never appears on `bond0`, Docker stays down. If Tailscale never connects, Docker can still start.** The guard runs on MS-01 before Docker restores any containers. It makes no decisions about individual web requests.

Why hold up every container? [Blocky](blocky.yaml) publishes DNS on the LAN address at port 53. [Local Content Share](local_content_share.yaml) publishes port 8080 on that same address. Without it, Docker can fail to set up a port before the application ever runs. The application's restart policy may never get a chance to help. Caddy's own port 80 accepts any host address, but Caddy waits along with everything else because the check lives on the daemon.

| Where the check runs | What it waits for | What happens if it fails |
| --- | --- | --- |
| NetworkManager activates `bond0` | IPv4 is required. DHCPv4 gets 240 seconds per attempt. One working LACP member can suffice. | IPv6 alone cannot complete activation. A different IPv4 could pass this step. |
| `NetworkManager-wait-online.service` at boot | NetworkManager finishes its startup attempts. The wait is up to 300 seconds, with a 310-second systemd limit. | Boot can proceed after a timeout. Even a successful wait cannot certify the reserved address. |
| `docker.service` before **every daemon start** | `ExecStartPre` looks for the exact `ms01_ip` on `bond0` immediately, then once a second. | After 90 seconds, systemd fails that attempt, waits two seconds and normally tries again. A wrong IP keeps Docker waiting. |

These are limits, not delays added to every boot. For example, suppose DHCP delivers the right address 100 seconds **after the Docker check begins**. The first attempt times out at 90 seconds. The next begins around 92 seconds and passes around 100 seconds. Docker can then restore the containers without a manual start. Rapid failures can still hit the [systemd start limit](#implementation).

**After startup** the check exits. If the lease disappears, Docker keeps running and connections may fail. Restoring the address can restore traffic, but the guard does not repair a stopped container. Restarting one container does not rerun the daemon check. Neither VPN, the WAN, Blocky's denylist nor an application's health is a prerequisite for this check.

Find the three settings in [network.yaml](network.yaml) under `lacp_config`, `Configure network readiness timeout` and `Require LAN IPv4 before Docker starts`. To see what is actually waiting on MS-01, run these read-only checks.

```bash
ip -br -4 address show dev bond0
systemctl show docker.service -p ActiveState -p SubState -p RestartUSec -p NRestarts
journalctl -b -u NetworkManager-wait-online.service -u docker.service \
  --no-pager -o short-monotonic --grep='Waiting for bond0|bond0 IPv4 ready|timed out|Scheduled restart|Wait Online'
```

`Waiting for bond0 IPv4` marks the start of an attempt. `bond0 IPv4 ready` means the address check passed. If that line is present for the current start, continue with [container and request checks](#9-troubleshooting-guide).

![Required LAN startup path and optional Tailscale access](diagrams/dependencies.svg)

NetworkManager brings up the bond and obtains the reserved address. Docker checks that address before restoring containers. The dashed arrows show remote access. The host VPN carries HTTP. A separate container joins the tailnet for DNS after Docker starts. Neither VPN connection gates the Docker daemon or LAN DNS.

### Boot sequence and late DHCP recovery

Follow the retry loop on the right if the address is late. The successful path continues down to container restoration.

![Docker checks for the reserved LAN IPv4 every second. A 90-second timeout fails the attempt and systemd schedules a retry.](diagrams/boot.svg)

### Implementation

| Persistent setting | Purpose |
| --- | --- |
| `/etc/netplan/01-ms01-lacp.yaml` | Defines `bond0`, its member ports, stable MAC, DHCP, IPv4-required policy and host DNS routing. |
| `/etc/systemd/system/NetworkManager-wait-online.service.d/10-lacp-readiness.conf` | Gives the normal network startup process more time. |
| `/etc/systemd/system/docker.service.d/10-lacp-readiness.conf` | Checks the exact local LAN IPv4 address before the Docker daemon starts. |
| `/etc/systemd/resolved.conf.d/10-ms01-dns.conf` | Provides independent public DNS on the host. |

The network policy and Docker check are deliberately separate:

- `ipv4.may-fail: "false"` makes IPv4 necessary for successful NetworkManager activation. IPv6 remains enabled but is not required for Docker.
- `ipv4.dhcp-timeout: "240"` gives DHCPv4 a longer opportunity to complete rather than treating a slow lease as a permanent absence.
- `NM_ONLINE_TIMEOUT=300` extends `nm-online`'s startup timeout (the inspected vendor command has no explicit `-t` override); `TimeoutStartSec=310s` leaves room for the oneshot service to exit normally.
- `ExecStartPre=` checks `ip -o -4 addr show dev bond0 scope global to LAN_IP/32` and requires an exact matching `inet LAN_IP/` field. It polls once per second, bounded by `timeout 90s`. A success logs `bond0 IPv4 ready LAN_IP`.
- `Restart=always` allows systemd to attempt another daemon start after a failed pre-start check. The observed vendor unit has `RestartSec=2`, `StartLimitIntervalSec=60` and `StartLimitBurst=3`. A full 90-second missing-address attempt is longer than that rate-limit window, so repeated full-length waits do not normally exhaust it. Unexpected immediate failures or vendor-unit changes can still hit the start limit.

The required IPv4 check protects restoration of **all** Docker workloads that bind this LAN address. It is not specific to `local-content-share`, Blocky, Caddy or any other container. This is a check of local address assignment, not a test of WAN reachability, a gateway response or a specific upstream application.

[systemd's special targets](https://www.freedesktop.org/software/systemd/man/latest/systemd.special.html) describe `network-online.target` as a startup coordination mechanism, not a continuous connectivity monitor. [systemd.service](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html) documents pre-start command failure preventing the main service from starting, and [systemd.unit](https://www.freedesktop.org/software/systemd/man/latest/systemd.unit.html) defines unit start rate limits.

### Why not require both bond members or use a fixed sleep?

The bond uses `mode: 802.3ad`, fast LACP, a 100 ms MII link-monitor interval and `layer3+4` hashing. There is no requirement for both members to be active before Docker starts. The [kernel bonding documentation](https://docs.kernel.org/networking/bonding.html) explains that the default `min_links=0` permits carrier with an active aggregator containing at least one link; requiring two sacrifices redundancy for a bandwidth requirement we do not have.

The post-boot verification accepts one or two aggregated member ports, reports a single port as degraded, and rejects zero. On initial deployment the switch must already be configured correctly for the LAG. Do not change the bond MAC or DHCP reservation casually.

A fixed sleep would either waste time on healthy boots or be too short on a delayed boot. Waiting for the actual condition is deterministic with respect to address assignment; the timeouts are bounded attempts, not assumptions about how long LACP must take.

## 4. DNS bootstrap independence

Before the revision, `resolvectl dns` showed that the host's LAN DNS was its own LAN address: Blocky, itself a Docker container. MS-01 therefore depended on a service that it had not yet started for ordinary external name resolution.

If Docker waited for Tailscale, Tailscale might need public DNS to connect. The host resolver would then ask Blocky, which could only start once Docker was running. The dashed arrow marks that conditional DNS lookup. The boot journal shows the delayed address assignment. It does not establish that this cycle occurred.

![Potential dependency cycle if Docker waits for the VPN](diagrams/cycle.svg)

The chosen solution is split DNS on the host and no mandatory Tailscale gate.

![MS-01 host resolver routes queries by longest matching domain](diagrams/dns.svg)

`systemd-resolved` selects the longest matching domain. On the audited host the routes were as follows.

- **Other names** go to the global resolvers `1.1.1.1` and `9.9.9.9`.
- **`.lan` and `.svc`** go to Blocky at MS-01's LAN address. The suffixes come from `common.yaml`.
- **`.ts`** uses the restricted resolver while Tailscale supplies that route. Inspect the active routing domains because Tailscale manages them dynamically.

### Host DNS policy

Before testing a VPN outage, inspect `resolvectl domain` and `tailscale dns status`. The host routes `~lan` and `~svc` to Blocky. If the VPN withdraws `~ts`, queries under that suffix may fall through to public DNS. Avoid private lookups in that state. Test fallback using a harmless synthetic name and resolver tracing in a lab. A global Tailscale DNS override can defeat bootstrap independence.

`systemd-resolved` remains the host DNS manager; do not overwrite `/etc/resolv.conf` with a static file. It points at the local systemd-resolved stub, ordinarily `127.0.0.53` in this installation.

The resolved drop-in sets:

```ini
[Resolve]
DNS=1.1.1.1 9.9.9.9
Domains=~.
```

The Netplan bond configuration defines the LAN DNS address and its route-only domains:

```yaml
nameservers:
  addresses:
    - "{{ ms01_ip }}"
  search:
    - "~{{ lan_domain }}"
    - "~{{ service_domain }}"

networkmanager:
  passthrough:
    ipv4.may-fail: "false"
    ipv4.dhcp-timeout: "240"
    ipv4.ignore-auto-dns: "true"
    ipv6.ignore-auto-dns: "true"
```

This keeps local records on Blocky while ordinary public queries go to the independent upstream resolvers. The DHCP lease continues to supply addresses, routes and gateways, but its DNS server/search-domain settings do not override this policy. Tailscale's more-specific DNS routes continue to be managed by Tailscale.

The longest matching routing domain takes precedence; equally specific routes may both receive a query. A global `~.` route covers names that have no more-specific match. See [systemd-resolved query routing](https://www.freedesktop.org/software/systemd/man/latest/systemd-resolved.service.html), [resolved.conf](https://www.freedesktop.org/software/systemd/man/latest/resolved.conf.html), [NetworkManager IP settings](https://networkmanager.dev/docs/api/latest/settings-ipv4.html) and [Tailscale's Linux DNS integration](https://tailscale.com/docs/reference/linux-dns).

Do not enable a competing Tailscale catch-all DNS route to Blocky without reviewing the bootstrap behavior. In the audited configuration, Tailscale had its restricted routes, including `~ts`, but no `~.` catch-all. A future tailnet DNS policy change can alter resolution behavior. Confirm the effective routes with `resolvectl domain`.

MS-01 bypasses ad filtering for ordinary public lookups. LAN clients still use Blocky. Private service names need Blocky. Public lookups require upstream connectivity. Docker's embedded DNS can differ from the host's per-link routing. Check container resolution separately when a workload needs private names.

## 5. Optional Tailscale readiness

The failure policy is intentionally asymmetric: local LAN availability is mandatory for the shared Docker daemon, but Tailscale must be allowed to fail without taking local services down.

| Service | Network dependency | Correct behavior |
| --- | --- | --- |
| Docker daemon | Reserved LAN IPv4 | Wait for it; retry failed startup. |
| Blocky | Docker publishes TCP and UDP 53 on the reserved LAN address | Start and answer independently of both VPN connections. |
| Blocky sidecar | Docker bridge, persistent node identity and tailnet connectivity | Forward DNS when connected. A sidecar outage affects tailnet DNS only. |
| Caddy | Port 80 on host interfaces | Start independently of Tailscale's address; serve it when available. |
| Local backends | Their own LAN/container listeners | Start with Docker; do not require Tailscale for LAN traffic. |
| Tailscale-only backends | Tailnet connectivity | Degrade independently; do not gate the entire Docker daemon. |

### Why two Docker bridges?

**Keep Caddy on its own bridge and put Blocky and its Tailscale sidecar together.** The deciding question is which containers need to talk directly. For `share.svc.ts`, your Mac asks Blocky for an address through the sidecar. Your Mac then opens a separate HTTP connection to Caddy at MS-01's Tailscale IP. Only the sidecar needs a direct connection to Blocky.

**Docker's production guidance.** Docker recommends user-defined bridges and describes the built-in `bridge` as legacy. Containers on the same bridge can normally reach each other's listening ports, including ports that the host never publishes. A user-defined bridge lets you choose who gets that access. Compose follows this pattern by creating a bridge for each project by default. Here Ansible creates the networks explicitly. [Docker bridge driver](https://docs.docker.com/engine/network/drivers/bridge/) · [Compose networking](https://docs.docker.com/compose/how-tos/networking/)

| Decision on MS-01 | What it buys us | What it costs |
| --- | --- | --- |
| One container on `homelab-caddy` | MS-01 forwards port 80 to Caddy. Under Docker's default rules, containers on other bridges can reach Caddy only through its published port. | One extra network to manage. To reach Share on another bridge, Caddy uses MS-01's published LAN port 8080. |
| Two containers on `homelab-blocky` | The sidecar forwards directly to Blocky at `172.22.53.2`. Docker sends LAN queries straight to Blocky even while the sidecar is offline. | We reserve a subnet and a stable forwarding address. The sidecar also needs its own Tailscale identity, persistent state and network privileges. |

**Could we use fewer bridges?** Caddy would still serve port 80 on the built-in bridge, but every container there would become a direct peer. Blocky and its sidecar could move together to another user-defined bridge if the sidecar retained a reachable, stable destination IP. Combining all three would give Caddy and the DNS containers direct access to each other's listeners with no benefit to either request path.

**What prevents a boot race?** The [LAN guard](#blocking-guards) holds Docker until the reserved address exists for ports 53 and 8080. Caddy publishes port 80 across host addresses. Blocky listens inside its container and the sidecar supplies the VPN path when it connects. A late VPN therefore delays remote access while local services can start. [Docker port publishing](https://docs.docker.com/engine/network/port-publishing/) · [Tailscale forwarding](https://tailscale.com/docs/features/containers/docker/docker-params)

### Caddy

If Caddy responds with 502 after a reboot, start with [the boot race before and after](#the-boot-race-before-and-after). The diagrams here show how a request travels once Docker is running.

**A Docker bridge is a virtual Ethernet switch inside MS-01.** Imagine plugging Caddy into that switch with a virtual cable. Caddy gets its own network interface, private IP and ports. MS-01 has a connection to the switch too, so it can deliver traffic to Caddy. On this host, Caddy is the only container plugged into `homelab-caddy`. Blocky uses a different switch.

**How does a browser reach that private IP?** It only needs MS-01's address. The [Caddy playbook](caddy.yaml) publishes `80:80/tcp`. Read the first `80` as **port on MS-01** and the second as **port inside Caddy**. Docker sets up forwarding between them. The numbers happen to match, but the two ports belong to different network environments.

Read down either column. The blue boxes show where Docker forwards a host port. The green box is where Caddy reads the HTTP request and decides which application should receive it.

<p align="center">
  <img src="diagrams/caddy-host.svg" width="354" alt="Before, Caddy listened directly on MS-01 port 80 and connected to Share through MS-01’s LAN port 8080.">
  <img src="diagrams/caddy-bridge.svg" width="354" alt="Now Docker forwards MS-01 port 80 to Caddy’s private port 80 via homelab-caddy. Caddy still connects to MS-01 LAN port 8080, which Docker forwards to Share on another bridge.">
</p>

#### Follow one request to share.svc

1. **Look up the address.** Your Mac asks Blocky for `share.svc`. The answer points through `proxy.svc` to MS-01's LAN IP. Blocky's job ends here. The browser keeps the original name `share.svc`.
2. **Browser to Caddy.** The browser connects to MS-01 on TCP 80. Docker forwards that traffic across `homelab-caddy` to Caddy's private IP on TCP 80. Docker can do this without reading the hostname.
3. **Caddy to Share.** Caddy reads `Host: share.svc` and uses its `reverse_proxy` rule to send a request over a separate connection to `ms01_ip:8080`. This goes back to the same machine. Docker forwards that published port to [Local Content Share](local_content_share.yaml) on the default bridge. The response travels back through Caddy to your browser.

For `share.svc.ts`, the DNS query goes through `svc-blocky` and the answer points to **MS-01's Tailscale IP**. The browser goes to that address on port 80. Both names select the same Caddy rule, so the trip from Caddy to Share stays identical. The DNS sidecar never carries the page.

#### What changed with the bridge?

With `network_mode: host`, Caddy shared MS-01's interfaces and could listen directly on host ports. Now Caddy has its own network namespace. For example, `127.0.0.1` inside Caddy now means Caddy itself. Using `127.0.0.1:8080` would look for Share inside Caddy. The configured LAN address works because Share publishes its port there.

Docker's [bridge driver](https://docs.docker.com/engine/network/drivers/bridge/) separates containers on different bridges by default. Publishing a port provides a way in. A listener added inside Caddy does not automatically open another port on MS-01. Caddy can still reach published services and other destinations allowed by host routing and firewall policy.

**Why can Tailscale start late?** The empty [default_host_ip](https://docs.ansible.com/projects/ansible/latest/collections/community/docker/docker_container_module.html) lets Docker publish port 80 across host addresses. No specific VPN address has to exist at startup. When the VPN becomes reachable, clients can use the same port. The [LAN startup guard](#blocking-guards) still protects Share's address-specific port 8080 and Blocky's port 53. Verify IPv6 separately because [IPv6-to-IPv4 forwarding](https://docs.docker.com/engine/network/port-publishing/) depends on Docker settings.

To see this on MS-01, compare the networks and ports below. Docker can reassign Caddy's private IP when it recreates the container. Keep that address out of DNS and the Caddyfile.

```bash
docker network inspect homelab-caddy --format '{{range .Containers}}{{.Name}} {{.IPv4Address}}{{end}}'
docker inspect --format '{{.Name}} {{range $name, $net := .NetworkSettings.Networks}}{{$name}} {{$net.IPAddress}}{{end}}' caddy local-content-share
docker port caddy
docker port local-content-share
```

Expect Caddy alone on `homelab-caddy`, Share on `bridge`, port 80 on the host's IPv4 and IPv6 wildcard addresses, and port 8080 on the LAN IPv4 only.

All 18 proxy names reach their original applications. Local Glances uses `flashstor.glances.svc` on the LAN. Offsite Glances and ADM have only `.svc.ts` names. The retired `flashstor-offsite.glances.svc` has no Blocky record or Caddy route. Caddy accepts HTTP on the LAN, so a client can still supply a valid `.svc.ts` Host header. DNS naming alone does not restrict client access.

The host served HTTP on a wildcard socket. A published port can take a different [firewall path](https://docs.docker.com/engine/network/packet-filtering-firewalls/). MS-01 had inactive UFW, an empty DOCKER-USER chain and a Tailscale forward jump before Docker's jumps. Inspect effective IPv4 and IPv6 policy, source addresses seen by the proxy, and router exposure. Do not publish to the internet. Existing HTTP and unverified ADM upstream certificates remain separate risks.

### Blocky

<p align="center">
  <img src="diagrams/blocky-host.svg" width="354" alt="Before migration, Blocky uses freeBind on MS-01's LAN and Tailscale addresses for TCP and UDP port 53.">
  <img src="diagrams/blocky-bridge.svg" width="354" alt="With the bridge, LAN DNS reaches Blocky through Docker. Only tailnet DNS passes through the svc-blocky sidecar.">
</p>

**Before.** Blocky shared the host network and bound TCP and UDP 53 at `ms01_ip` and `ms01_tailscale_ip`. [Blocky's freeBind option](https://0xerr0r.github.io/blocky/v0.35.0/configuration/#ports-addresses-configuration) allowed the second address to appear late. Dropping that option alone caused startup to fail in the isolated address test.

**Deployed bridge and sidecar.** The [playbook](blocky.yaml) gives each container its own network namespace on `homelab-blocky`. Blocky listens on port 53 inside its container. A wildcard host publication could collide with the [systemd-resolved stub](https://www.freedesktop.org/software/systemd/man/254/resolved.conf.d.html). A host publication on the VPN IP would bring back the startup race.

| Connection | Destination | Forwarding |
| --- | --- | --- |
| LAN DNS | `ms01_ip` | Docker publishes TCP and UDP 53 to Blocky only on the LAN IPv4 address. |
| Tailnet DNS | `svc-blocky` tailnet IPv4 | The `blocky-tailscale` container forwards to Blocky's fixed bridge IP with `TS_DEST_IP`. |
| Tailnet HTTP | `ms01_tailscale_ip` | Docker publishes TCP 80 to Caddy. This is still the answer for `proxy.svc.ts`. |

The bridge uses `172.22.53.0/28`. Check for route conflicts before reusing this subnet elsewhere. The playbook uses the same `blocky_ip` variable for Blocky's address and the sidecar's `TS_DEST_IP`. This keeps the forwarding target at `172.22.53.2` across container recreation. The sidecar's own bridge address is `172.22.53.3`.

**Why give each container its own network namespace?** [SkyFactory](skyfactory.yaml) joins its sidecar's network namespace, so Docker must start that sidecar first. Blocky needs to answer LAN queries even if its sidecar fails to start. Giving Blocky its own interface and publishing its LAN port directly removes that dependency.

**Identity and access.** The [sidecar](https://tailscale.com/docs/features/containers/docker/docker-params) runs in kernel mode with its own TUN interface, forwarding enabled inside the container, and no imported DNS or subnet routes. Keep its root-only `blocky/tailscale` directory private and persistent. Never copy the node identity into the repository or reuse it on a second machine. Check key expiry in the Tailscale console. The sidecar reported an expiry of 2027-06-26 UTC at enrollment. Reauthenticate before expiry and confirm the address afterwards. A lost identity may require re-enrollment and a new [restricted nameserver](https://tailscale.com/docs/reference/dns-in-tailscale) for `.ts`.

`TS_DEST_IP` forwards traffic to the destination IP across ports. Keep Blocky's listener set limited to DNS and review effective tailnet grants before adding other listeners. The pilot showed the sidecar's bridge address as the source of a forwarded TCP query. The shared denylist works with this behavior. Per-client tailnet filtering or attribution would require another design.

**Recovery.** After approval, run `ansible-playbook blocky.yaml --limit ms01 --tags sidecar` to reconcile just the bridge and VPN component. Authenticate a new identity through Tailscale's device approval flow. Use `docker exec blocky-tailscale tailscale ip -4` to check its address and `tailscale dns status` on the client to check the restricted resolver. Test both protocols before declaring recovery. See [sidecar acceptance tests](#blocky-sidecar-acceptance-tests).

#### DNS filtering

The `blocking` section of [blocky.yaml](blocky.yaml) applies the StevenBlack hosts list to the default client group. For a listed domain, Blocky's [default blocking response](https://0xerr0r.github.io/blocky/v0.35.0/configuration/#blocking) is `0.0.0.0` for A and `::` for AAAA. This affects queries that reach Blocky. A client using another resolver for public domains bypasses this filter.

Initial list downloads and upstream checks can delay DNS when the WAN is down. They run inside Blocky after Docker starts. They cannot hold up the [Docker startup guard](#blocking-guards). Test a WAN outage separately from a Tailscale outage.

## 6. Guidelines for future containers

Choose network membership by asking which services need direct access to each other's ports. Use a user-defined bridge for those peers and prefer service names when the application supports them. Reserve a fixed address when a setting like `TS_DEST_IP` requires an IP. Publish only the ports that clients outside the bridge need. See [why MS-01 uses two bridges](#why-two-docker-bridges).

| Binding or dependency | Recommended pattern |
| --- | --- |
| Publish a container service on `ms01_ip:port` | Use the host-wide LAN guard; normal restart policy. |
| Backend accessed only through Caddy | Prefer a narrowly scoped backend port or shared Docker network as appropriate; route both client-facing access paths through Caddy. |
| Listen on both LAN and Tailscale | Prefer an existing Caddy route for HTTP, or a service-supported late-binding/wildcard listener with appropriate firewall controls. |
| Publish specifically on `ms01_tailscale_ip:port` | **Not covered by the LAN guard.** Avoid this unless necessary; if it is essential, make that workload alone wait/retry for the Tailscale address. |
| Connect to a database, NAS or remote API | Use application retry/backoff and health checks for that specific dependency. |
| Require external DNS on startup | Use an independent resolver path; do not require a DNS container which is itself waiting for the workload. |

Do not change Docker's global ordering to require a single remote service, VPN peer, DNS name, internet ping or both LACP ports. Adding a VPN-specific guard to all of Docker would violate the local availability requirement.

The standard Docker container restart policies remain useful once a workload has started, but cannot be relied upon to recover a container that fails before starting, such as a host port-publishing error. The failure observed here occurred despite `unless-stopped`. See [Docker restart policies](https://docs.docker.com/engine/containers/start-containers-automatically/#restart-policy-details) and [port publishing](https://docs.docker.com/engine/network/port-publishing/).

This design uses standard production primitives (OS network readiness, an explicit service precondition, bounded retries, independent DNS, and optional-path degradation). It does not claim that every production deployment gates its entire Docker daemon; that is an MS-01-specific availability decision because future containers may publish directly on the reserved LAN IPv4.

## 7. Deployment and verification

Use the revised `network.yaml` together with the current `common.yaml`. The Ansible playbook copies the existing Netplan YAML hierarchy into a temporary root, checks the merged candidate using the public `netplan get --root-dir` command, and checks the required IPv4 and DNS settings before replacing the persistent configuration. It stages the files for reboot without applying network changes over the active SSH connection. It is safe to rerun; unchanged copies do not force a daemon restart.

The read-only merge check is not a substitute for generating and testing the actual backend at boot. Use the supported Netplan CLI rather than directly invoking private generator executables: the latter aborted with an Open vSwitch generator assertion on MS-01 during an earlier draft. Consult the [Netplan get manual](https://netplan.readthedocs.io/en/stable/netplan-get/) and [Netplan generate manual](https://netplan.readthedocs.io/en/stable/netplan-generate/).

### Host changes

Use the repository root. Start with syntax checks. For an approved run, verify SSH identity, targets and rollback access. Check mode still contacts the host.

```bash
ansible-playbook --syntax-check network.yaml blocky.yaml caddy.yaml
ansible-playbook --list-hosts network.yaml caddy.yaml
```

Skip host deployment if the current files and effective settings already match. If a host change is needed, back up Netplan and the three drop-ins in section 3, noting any absent files. Review `ansible-playbook network.yaml --check --diff`, then stage with `ansible-playbook network.yaml` only after approval. Reboot separately with console access. Never activate a replacement bond over the only management connection.

After boot, `ansible-playbook network.yaml --tags verify` checks aggregation, IPv4 policy, automatic DNS suppression, the bond resolver and domains, the assigned address and the current Docker readiness log. A pending Docker reload fails verification. Test actual DNS and HTTP separately.

### Migration results on 2026-12-29

- **Caddy.** A separate loopback-only pilot on MS-01 passed 31 HTTP checks. An unrelated Docker bridge could not connect directly to its container port. The Mac could not reach the pilot port over LAN, tailnet or LAN IPv6. Before the LAN alias was retired, all 31 client checks passed twice, including the proxy names, LAN IPv6, monitor API, the old 404 handler and an unmatched host. A second Ansible run reported zero changes.
- **DNS cutover.** The Mac and MS-01 both reported the restricted `.ts` resolver at the sidecar IPv4. A packet count confirmed that a client split DNS query reached the replacement via the sidecar. The answer still pointed to Caddy on the host. The two endpoints passed direct UDP and TCP probes about 1.5 seconds after the container switch began. The complete Blocky playbook then reported zero changes.
- **Initial DNS results.** Two post-cutover passes each verified the original 34 records on both transports at the LAN IP and sidecar IP, plus 15 tailnet records on both transports at `100.100.100.100` (166 checks). A public lookup and a blocked domain matched the original behavior. Only the reserved LAN IPv4 publishes port 53. The sidecar publishes no host ports.
- **Offsite alias removal.** After removing the LAN CNAME and its Caddy 404 handler, all 33 remaining records passed over UDP and TCP at both Blocky endpoints. All 15 tailnet records passed over both transports at `100.100.100.100`. The retired name returned NXDOMAIN for A, AAAA and CNAME over both transports at both Blocky endpoints. All 31 HTTP checks passed. The sidecar kept its identity and the follow-up Ansible check reported zero changes.
- **Blocky recovery experiment.** A disposable network namespace simulated a missing second address. With `freeBind`, LAN queries succeeded before the address appeared and after both removals. Both listeners answered after each arrival, with zero restarts. Without `freeBind`, the same two-address setup exited with a bind error. A bridge-only instance answered over both transports at its container IP and a loopback-published port on two fresh starts.
- **Sidecar pilot.** The authenticated node forwarded all 34 configured record lookups over both transports. During its removal the pilot answered all 68 queries via a loopback-published port. The recreated sidecar recovered the same identity. Eight UDP queries timed out immediately after IP assignment. Three subsequent full direct passes succeeded without intervention. Use DNS replies to establish readiness.
- **Limits.** The read-only host verification passed. The Mac tested actual Tailscale addresses while on the home LAN. No production reboot, host VPN outage, off-LAN test or test from a denied tailnet identity was performed. An unrelated Docker bridge could not connect directly to the pilot's TCP 53. The sidecar refused HTTP. These checks do not establish the tailnet's effective grant policy.

### HTTP migration in an approved window

The following procedure records the transition from host mode. Check the live network mode before using it again.

1. Save the actual host-mode playbook, Caddyfile, image identity and container settings. Inspect `docker network ls`, Docker IPAM and host routes for overlaps. Confirm the proposed network name is unused or belongs to this service. Verify the existing paths below before changing anything.
2. Render and validate the proposed Caddyfile with the pinned image. Both service playbooks validate changed files through temporary containers with networking disabled. This assumes a local Docker Engine on MS-01. Check mode alone does not exercise validation.
3. Test a separate Caddy instance on the proposed network with independent config, data and runtime directories. Use a free, restricted test port and preserve the original Host header. Check the MS-01 monitor, published Share and Immich ports, FAEX1, local NAS and offsite NAS. Test allowed and denied sources and IPv6 before production. If any expected route fails, leave production untouched.
4. Review `ansible-playbook caddy.yaml --check --diff`. With approval, run `ansible-playbook caddy.yaml`. Expect brief HTTP interruption during recreation. Verify the bridge attachment, published ports and responses below. Repeat for idempotence. This change needs no DNS deployment, VPN change or host reboot.
5. On failure restore the saved host-mode Caddyfile and playbook, reconcile Caddy alone and repeat the same probes. Confirm both DNS endpoints still work. Remove only verified temporary resources and empty project networks. Never restore a reconstructed playbook over unrelated edits.

### Inspect the host

Run on MS-01:

```bash
cat /proc/net/bonding/bond0
cat /sys/class/net/bond0/bonding/ad_num_ports
ip -br -4 addr
nmcli -g ipv4.may-fail,ipv4.dhcp-timeout,ipv4.ignore-auto-dns,ipv6.ignore-auto-dns connection show netplan-bond0

systemctl show docker.service -p DropInPaths -p NeedDaemonReload -p ExecStartPre -p Restart -p ActiveState --no-pager
systemd-analyze critical-chain docker.service
journalctl -b -u NetworkManager -u NetworkManager-wait-online -u docker -o short-monotonic --no-pager

resolvectl dns
resolvectl domain
resolvectl query example.com
resolvectl query share.svc
docker ps -a
```

Expected:

- `bond0` has the reserved IPv4; either one or both LACP ports may be active.
- NetworkManager reports IPv4 may-fail as `no`, timeout `240`, and both ignore-auto-DNS settings as `yes`.
- Docker's current invocation contains the readiness success log before container restoration.
- `resolvectl dns` shows the independent global DNS servers and the LAN-link Blocky address; `resolvectl domain` shows a global `~.` and the intended LAN route-only domains. Tailscale may advertise its own restricted DNS routes when connected.
- Both public DNS and LAN service names resolve when the necessary networks/services are up; required containers are running.

If you need to check restored containers rather than just the daemon:

```bash
docker inspect local-content-share --format '{{.State.Status}} | {{.State.Error}}'
docker logs --tail 30 caddy
```

### Check both user-facing paths

Use a LAN client with the VPN off and an authorized remote client outside the LAN when available. Set `LAN_IP` and `TS_IP` to the MS-01 addresses from `common.yaml`. Use a working LAN IPv6 address for `LAN_V6`. Set `SIDECAR_IP` to the IPv4 reported by `docker exec blocky-tailscale tailscale ip -4` on MS-01. Keep addresses out of published evidence.

```bash
# LAN
dig +notcp +ignore @"${LAN_IP:?}" share.svc. A +time=3 +tries=1
dig +tcp @"$LAN_IP" share.svc. A +time=3 +tries=1
curl --noproxy '*' -fsS --max-time 10 http://share.svc/ | wc -c
curl --noproxy '*' -fsS --max-time 10 --resolve "share.svc:80:[${LAN_V6:?}]" http://share.svc/ | wc -c

# Tailnet
for resolver in "${SIDECAR_IP:?}" 100.100.100.100; do
  dig +notcp +ignore @"$resolver" share.svc.ts. A +time=3 +tries=1
  dig +tcp @"$resolver" share.svc.ts. A +time=3 +tries=1
done
curl --noproxy '*' -fsS --max-time 10 http://share.svc.ts/ | wc -c
curl --noproxy '*' -fsS --max-time 10 --resolve "share.svc.ts:80:$TS_IP" http://share.svc.ts/ | wc -c
```

Expect NOERROR, the correct CNAME and final proxy A record in each namespace. On macOS verify scoped DNS with `dscacheutil -q host -a name share.svc.ts`. Check GET content and application identity, including the monitor's `/api/live`. An empty 200 fails for a configured application.

Check that the retired LAN alias returns NXDOMAIN and that the three active names serve the expected applications.

```bash
for resolver in "${LAN_IP:?}" "${SIDECAR_IP:?}"; do
  for transport in +notcp +tcp; do
    for type in A AAAA CNAME; do
      dig "$transport" +ignore +time=3 +tries=1 +noall +comments +answer \
        "@$resolver" flashstor-offsite.glances.svc. "$type"
    done
  done
done
for name in flashstor.glances.svc flashstor-offsite.glances.svc.ts adm-offsite.svc.ts; do
  curl --noproxy '*' -fsS --max-time 10 "http://$name/"
done
```

Clients may cache the old CNAME for its five-minute TTL. A cached address or forced Host header for the retired name reaches Caddy's default response, observed as HTTP 200 with an empty body on both LAN IPv4 and IPv6. It serves no Glances content.

Record the boot ID, monotonic logs, current addresses, resolver routes, application results and container IDs, start times and restart counts. Compare before and after loss and return of the VPN.

```bash
cat /proc/sys/kernel/random/boot_id
docker inspect --format '{{.Name}} {{.Id}} {{.HostConfig.NetworkMode}} {{.State.StartedAt}} {{.RestartCount}}' blocky blocky-tailscale caddy local-content-share
docker port blocky
docker port caddy
sudo ss -lnut
```

## 8. Failure-injection test plan

Use a planned maintenance window and a console or independent LAN management connection. Do not disable the only working management path, stop Docker on an active service host, or change switch ports without a recovery plan. These are acceptance criteria. The [migration results](#migration-results-on-2026-12-29) identify which checks ran.

| Scenario | Expected | Evidence |
| --- | --- | --- |
| Normal cold boot | Docker starts after the LAN IPv4, all required workloads restore. | Current-invocation readiness log, container state, DNS and HTTP tests. |
| Delayed DHCP, including longer than 90 s | A missing address never releases Docker. It eventually starts once the expected IPv4 exists. | Wait/retry logs and address timestamp; no pre-address port-binding error. |
| Wrong/missing reserved IPv4 | Docker remains gated rather than trying to publish on an absent address. | Gate timeout logs and address state. Correct DHCP reservation and verify recovery. |
| One LACP member disconnected | If a working aggregate and LAN address remain, local services start or continue. | One active aggregate port, live LAN requests. |
| Tailscale not ready or stopped before Docker starts | Docker and LAN services start normally; The host HTTP path is unavailable until the host VPN connects. The DNS sidecar connects independently. | LAN DNS/HTTP succeeds; Docker ready without `tailscale0`. |
| Tailscale returns | The sidecar recovers DNS and the host VPN recovers HTTP independently, subject to grants and upstream health. | Tailscale DNS/HTTP succeeds; ingress containers were not recreated. |
| Docker stopped, LAN/WAN functional | Uncached public host DNS works; internal Blocky zones are unavailable until restored. | `resolvectl --cache=no query example.com`. |
| Backend unavailable | Caddy listener can still answer but the affected route fails; unrelated routes continue. | Caddy upstream error and backend state, rather than a global restart. |

Test Tailscale recovery by bringing it up after the LAN workloads, not only by testing a healthy tailnet after boot. For the DNS bootstrap test, stop both `docker.service` and `docker.socket` in the maintenance window to avoid unintended socket activation; restore them afterwards. A reliable acceptance test does not use cached DNS results, and records the post-recovery state of all containers expected to run.

For each VPN test, save original enablement and state, confirm whether `tailscale0` actually exists, and restore the prior state afterward. Distinguish the host VPN from the DNS sidecar. Check LAN DNS over both transports continuously. Compare IDs and start times across VPN changes within one boot. Repeat with an established LAN connection interrupted and restored. The guard does not supervise a running daemon. Require recovery of new requests, even if existing connections break.

### Blocky sidecar acceptance tests

Use these checks for the migration and future rebuilds. The host Tailscale daemon and `svc-blocky` have separate identities. Test them independently. Steps 4 and 5 describe the original host-to-bridge transition only.

1. **Keep production DNS available.** In an isolated test environment or on a spare LAN address, run a second Blocky with the same records and policy. Avoid competing for the production LAN socket. Start it without the sidecar and verify `share.svc` over UDP and TCP from a LAN client.
2. **Check the new endpoint directly.** Bring up `svc-blocky` with persistent state, the required TUN device, capabilities and IP forwarding. Use its tailnet IP for `SIDECAR_IP` in the [client probes](#check-both-user-facing-paths). Verify UDP and TCP replies, the return route, client addresses seen by Blocky, filtering and denied access. Until split DNS changes, a successful query via `100.100.100.100` can still come from the old resolver.
3. **Exercise recovery.** Stop and recreate the sidecar with its saved identity while querying the LAN continuously. Require the same tailnet IP and automatic DNS recovery without restarting Blocky. Repeat with the host VPN offline. Even if sidecar DNS works, HTTP to the host's tailnet IP needs the host VPN. Recreate the test Blocky separately and confirm forwarding recovers at its reserved bridge IP.
4. **Cut over only after approval.** Save the original resolver setting and host-mode configuration. Move the restricted `.ts` resolver to the tested sidecar while the old endpoint still works. Verify fresh answers through the client OS and confirm the new resolver received the queries. Transfer LAN port 53 in a maintenance window, then repeat both client paths. The two Blocky instances cannot own the same LAN socket simultaneously.
5. **Roll back on failure.** The original playbook, config and image details are in the private MS-01 directory `~/homelab/.blocky-rollback-20261229`. Verify `SHA256SUMS` and compare current records before restoring an older configuration. Release the replacement LAN socket and restore the original config and host network mode together. Never run the wildcard bridge configuration in host mode. Confirm both original endpoints answer over UDP and TCP before pointing `.ts` back to `ms01_tailscale_ip`. Verify split DNS and HTTP again before retiring the test resources.

## 9. Troubleshooting guide

![Isolate DNS, listener and backend failures](diagrams/diagnosis.svg)

Start with the failing hostname and follow the first unsuccessful check.

1. **Does the name resolve correctly?** If it fails, inspect the client's resolver and split DNS rules.
2. **Can the client connect to TCP 80?** If it cannot, check Caddy's listener, the route and firewall.
3. **What did HTTP return?** For 502–504, inspect Caddy's logs and the upstream container. For other unexpected responses, check the hostname route and application.

| Symptom | Investigation |
| --- | --- |
| LAN direct DNS query times out | Inspect Blocky state, logs, port listeners (`sudo ss -lntup`) and the LAN address. |
| Direct DNS works but hostname lookup fails | Inspect client resolver selection and split DNS rules. Use `curl --resolve` to isolate DNS. |
| Tailnet DNS fails but LAN DNS works | Check sidecar state, authentication, the restricted resolver IP, grants and both transports. A host VPN connection alone cannot restore the DNS sidecar. |
| Tailnet HTTP fails but DNS works | Inspect `tailscale status`, `tailscale ip -4`, client VPN state, split DNS configuration and ACLs. Do not restart all of Docker to repair the VPN. |
| Connection refused or timeout before Caddy answers | Inspect local listener, routing and firewall; differentiate TCP reachability from resolver correctness. |
| Caddy returns 502 with an upstream dial failure | Inspect the affected backend and its configured address/port; DNS and proxy ingress may already be functioning. |
| Docker is waiting for LAN address | Check `ip -br -4 addr`, bond and DHCP logs; verify the expected reservation. Do not remove the guard to hide the symptom. |
| Docker stopped retrying | Inspect unit logs, `StartLimitIntervalSec`, `StartLimitBurst`, `RestartSec` and pre-start exit codes. After resolving the cause, `sudo systemctl reset-failed docker.service` and `sudo systemctl start docker.service` if needed. |

If a container remained stopped from an earlier unguarded boot, inspect its error and confirm all its prerequisites before starting that individual container. Do not blindly start every exited container; some may have been deliberately stopped.

For rollback, use local/out-of-band access, restore the backed-up Netplan configuration and the previous systemd/resolved drop-ins (freshly introduced drop-ins may need to be removed), and reboot with the known-good configuration. Do not delete unrelated configuration files or blindly run `netplan apply` over a network connection that the change may disrupt.

## Scope and limits

This is a startup-readiness fix, not high availability: MS-01 remains a single host, and Blocky and Caddy remain single instances. A later network outage can break active connections; the Docker pre-start check does not monitor the address continuously or restart containers on every link transition. Dynamic link recovery, application retries and service-specific health checks remain necessary. The DNS change resolves the identified host bootstrap design issue only; the actual host routing and outage behavior require the acceptance tests above.

Keep the implementation small. Changes to host readiness belong in `network.yaml`; do not duplicate LAN-wait loops in application playbooks. Add new service-specific dependencies only where they are real, document how they degrade, and verify that they cannot prevent unrelated services from starting.
