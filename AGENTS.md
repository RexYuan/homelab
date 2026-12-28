# Homelab operating guide

The repository was renamed from `Sigrid` to [RexYuan/homelab](https://github.com/RexYuan/homelab).
The local checkout is `~/Projects/homelab`. Older handoff patches use the
previous name for the Caddy bridge. Use `homelab-caddy` now.

Start with `git status -sb`. Inspect relevant files, history and live state.
Preserve unrelated edits and untracked work. Keep this guide and docs current.
Distinguish Git HEAD, working drafts, deployed state and proposals.

## Authority and safety

- Read-only SSH diagnostics on managed hosts, local checks and upstream
  research are allowed. Use verified SSH host keys. Inspect selected fields
  instead of dumping container environments, credentials or raw logs.
- Require explicit approval for deployments, restarts, reboots, live network,
  DNS, routing, firewall, authentication or remote access changes, destructive
  storage/database actions, commits and pushes. Establish recovery access
  and rollback before disruptive work. Never expose private services publicly.
- Run Ansible from the root. `ansible.cfg` loads `inventory` and disables host
  key checking. Verify target identity independently. Review `--list-hosts`
  and scope runs with `--limit`. Even `--check` uses SSH and some tasks set
  `check_mode: false`. Keep ignored `secret.yaml` private, preserve `no_log`
  and avoid sensitive diffs. Samba, Immich and Open WebUI use this file.

## Deployment map

Use standalone root playbooks, `community.docker` for containers and
`community.general` for pipx. Check `inventory` for SSH and Python settings
and `services/` for deployed files. Exclude shared network variables
(`common.yaml`) and `secret.yaml` from playbook lists.

- **ms01** runs Blocky, Caddy, Local Content Share, Immich with PostgreSQL,
  Valkey and NVIDIA ML, SkyFactory sharing its Tailscale sidecar's network,
  and the systemd web monitor. Immich imports reflinks from `~/Pictures`
  before a manual scan. Preserve originals and `~/homelab/immich/imported.jsonl`.
  Local btrbk snapshots of `@` and `@home` alone cannot cover disk loss.
- **faex1** runs Open WebUI on port 3000 backed by LM Studio on loopback
  port 1234. Check the Optane mount at `/mnt/p5800x` before downloads. Keep
  `hf.yaml`, `llmster.yaml` and `open_webui.yaml` model settings aligned.
- Both Ubuntu servers run Samba. All four hosts have Glances and interactive
  `temps`. The [web monitor](services/homelab-monitor/README.md) samples MS-01
  locally and uses MS-01's SSH aliases for FAEX1 and local Flashstor.
- **flashstor** (FS6712X-251D) pushes Rex offsite at 13:00. **flashstor-offsite**
  (FS6712X-87BC) pushes YingTing back at 01:00. Preserve the hostname, UID,
  direction and source checks in `flashstor_sync.yaml` and `rsync-push`.
  Only `flashstor` is on the home LAN. Reach `flashstor-offsite` over Tailscale
  using the inventory address. Keep offsite ADM and Glances under `.svc.ts`
  only. The Mac's SSH alias points at a different
  private address. Verify its route before using it.
  Both NAS mirroring and the separate macOS external-disk `hdd/pull.sh` can
  delete destination files. Use explicit `--dry-run` for authorized previews.
  The HDD script currently overwrites `DRY_RUN=1`.

## MS-01 networking

Use [NETWORKING.md](NETWORKING.md) and `network.yaml`. The historical
`lacp.yaml` applies Netplan live. Inspect running containers before assuming
a migration happened. On 2026-12-29 Caddy moved to `homelab-caddy`.
Blocky and `blocky-tailscale` run independently on `homelab-blocky`. Publish
DNS on the LAN IP only. The restricted `.ts` resolver is `svc-blocky`, while
the HTTP destination is still MS-01. Preserve the root-only sidecar state in
`~/homelab/blocky/tailscale` and verify both DNS transports after changes.

- Preserve single-member LACP operation. Docker checks the reserved IPv4 on
  `bond0` before starting because wait-online once completed before DHCPv4.
  Keep public host DNS independent of Docker and LAN startup independent of
  Tailscale. Keep application-specific dependencies out of the daemon guard.
- Verify the tailnet split resolver before changing Blocky's published ports.
  Preserve dual-stack HTTP on port 80. Trace `.svc` and `.svc.ts` through Caddy
  to the backend. Check IPv4, IPv6, firewall and tailnet access separately.
- Stage network changes for an approved reboot with console access and backups
  of Netplan and systemd/resolved drop-ins. Preserve working DNS until UDP and
  TCP answer on both paths. Verify the current boot journal, address, listeners,
  DNS answers and HTTP response content. Restore known-good files from console
  if needed. Never assume a successful boot covers delayed DHCP or link loss.

## Engineering and checks

Find the root cause, check upstream docs and prefer simple native fixes.
Use short built-in module names, existing YAML conventions and shared variables.
Validate configs before activation. Use handlers and check idempotence.
Preserve diagram layout and styling, and visually verify targeted SVG edits.

Run relevant local checks from the root, substituting the affected playbooks.

```sh
export ANSIBLE_LOCAL_TEMP="${TMPDIR:-/tmp}"
ansible-inventory --graph
ansible-playbook --syntax-check blocky.yaml caddy.yaml
python3 -B -m unittest discover -s services/homelab-monitor/tests -v
sh -n services/homelab-monitor/collect_flashstor.sh
node --check services/homelab-monitor/static/app.js
git diff --check
```

Preview with `python3 services/homelab-monitor/server.py --demo` to avoid live
SSH polling. Use `bash -n` for Bash and `ash -n` for NAS scripts. Review final
diffs and new files. Report findings by severity, preferred fixes and tradeoffs,
separating offline validation, live observations and untested recovery cases.
