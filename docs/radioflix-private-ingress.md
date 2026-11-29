# RadioFlix: Cloudflare Tunnel private ingress

## Purpose

Close the direct host entry points `3001:3000` (frontend) and `8001:8000`
(backend) while retaining `https://radioflix.kool-fox.com` behind Cloudflare
Access. This change is separate from enabling rfriends3 or Timefree writes.

## Pre-deployment observations (2026-11-29)

- Cloudflare's published application service URL was changed from a host-LAN
  address to `http://radioflix-frontend:3000`.
- A Docker bridge network named `radioflix-tunnel` was created with
  `--internal`, and the running `cloudflared` and `radioflix-frontend`
  containers were joined to it with a lower gateway priority. A frontend HTTP
  probe on the network returned 200. The user then loaded RadioFlix's home and
  reservations pages after changing the published application route.
- The host-published ports remain configured. The intended restriction of
  direct LAN access has not yet been applied or verified; external reachability
  must be assessed independently.
- The currently running frontend is attached to both `radioflix_default` and
  `radioflix-tunnel`; `cloudflared` belongs to `cloudflared_default`,
  `kool-ai-edge`, and `radioflix-tunnel`. The latter connection is currently a
  runtime Docker attachment, not yet part of either permanent Compose file.
- The NAS checkout has pre-existing tracked and untracked files. Creation-time
  Compose labels reference missing ephemeral overlays. Do not reset the
  checkout, delete the files, or recreate services using only the currently
  available Compose files.
- Backend and Timefree worker have nontrivial read-only and writable mounts;
  the running images and their Compose image references are not all identical.
  Gateway and Timefree use a read-only root filesystem. Protect these settings.
- Recording write gates are 0 and the Timefree worker's boot mode is disabled.
  These settings must not change as part of the ingress work.

## Proposed durable Compose layout

The new `docker-compose.private-ingress.yml` removes the frontend and backend
host `ports` with Compose's `!reset []`, and adds the frontend to the external
`radioflix-tunnel` network while retaining the project `default` network.
The backend stays on its existing private project and adapter networks. The
gateway and Timefree worker are not changed by this overlay.

The separately managed **cloudflared** Compose file must also be made durable
before any recreation. Add its `cloudflared` service to the external
`radioflix-tunnel` network, preserving its existing `default` and
`kool-ai-edge` networks. Do not recreate that container until the resulting
configuration has been inspected and a rollback route is ready; other apps
share the same tunnel.

## Safety gates before production application

1. Confirm the public site, reservations, and the Cloudflare Access sign-in
   challenge continue to work through the new service URL. An authenticated
   browser page alone does not prove unauthenticated clients are denied.
2. Persist the network declaration in both Compose projects and validate their
   fully merged models with `docker compose config --format json`. Verify that
   the final frontend and backend `ports` are empty, and that all required
   networks are present.
3. Pin each service to its inspected running image or a separately validated
   release digest, with a tested rollback. Never let Compose unexpectedly
   rebuild the frontend from the older, dirty NAS checkout.
4. Reconcile missing `/tmp` overrides against actual runtime container config,
   especially the backend's mounts, user, permission options and environment.
   Confirm matching mounts and zero write gates without printing secrets.
5. Back up the SQLite DB and rfriends3 ownership data together; separately
   verify the active `at` queue before any reservation-aware recovery.
6. Recreate only the approved service at a time, with explicit `--no-deps`,
   `--no-build` and appropriate image-pull policy. Do not perform a broad
   `docker compose up` or `down` on this NAS.
7. After changing the host port bindings, verify the authenticated public UI
   works, while direct LAN and external checks for both host ports fail to
   connect. Check IPv4 and IPv6 bindings as applicable. Separate exposure of
   the underlying recording service is out of scope and needs its own review.

## Read-only candidate validation

On a host with the actual NAS Compose files, use the following file order:

```bash
cd /home/kool-fox/Share/Radio/radioflix
docker compose \
  -f docker-compose.yml \
  -f docker-compose.rfriends.yml \
  -f docker-compose.timefree-disabled.yml \
  -f docker-compose.private-ingress.yml \
  config --format json
```

The JSON contains expanded environment variables, so **do not paste it into a
chat or log**. Pipe it to a narrow parser that prints only service names,
ports, and network names. The user previously verified the identical `!reset`
and network fragment through a read-only stdin overlay on Compose v2.40.3;
this file has **not** been independently validated by a local Docker CLI.

## Rollback boundary

Before changing the service URL again, record the current and previous URLs:

- Current: `http://radioflix-frontend:3000`
- Previous: the NAS LAN address with host port 3001 (works only while that port
  remains published)

Once host port 3001 is unpublished, reverting the Cloudflare route to the
previous LAN URL will no longer restore access. The rollback must first
restore the old frontend image and its previous published-port configuration,
then verify readiness. Keep the current `radioflix-tunnel` route if it remains
healthy, even when backend recovery is required.

No production action, Docker recreation, firewall change, recording job, or
write-gate change is authorized by this document alone.
