# Security Audit — Vulnerabilities and Patch Levels
**Date:** 2026-12-11
**Scope:** Python dependencies (both lock files), front-end libraries and CSP, the container image, the pi4 host (read-only), a focused code review of the attack surface, GitHub security settings and the CI workflow.
**Fixes landed on the audit branch:** dependency bumps and CI action pinning (`build: bump vulnerable pins, pin CI actions to SHAs`), three small code fixes with tests (`fix: env-file line-break injection, secret_key perms, CSP gaps`), and `apt-get upgrade` in the image's runtime stage. Everything else below is a recommendation. Nothing reaches the Pi until the branch is merged to `main`, CI publishes the image, and the Pi is redeployed.

Tools: `pip-audit 2.10.1` (OSV/PyPI advisory DB) on `requirements.lock.txt` and `requirements-dev.lock.txt`; `bandit` on `app/ src/ cron/ launch.py`; Trivy (via podman) on `ghcr.io/e2kd7n/ride-optimizer:latest`; a scripted scan of every `innerHTML` / `insertAdjacentHTML` template literal in `static/js/`; `gh api` for repository security settings; read-only ssh to pi4.

Out of scope, on purpose: cache encryption. Cached GPS data is protected by 0o600 file permissions, a deliberate decision (GHSA-ffw6-3927-gq93). This audit only checks that the permissions hold.

---

## Summary by severity

| # | Severity | Finding | Status |
|---|---|---|---|
| H1 | High | The app has no authentication; anyone who can reach `https://ride.local` can read all ride/GPS data, change settings and credentials, run Garmin delete/rename jobs and spend Anthropic API credit | **Open: needs a decision** (see R1) |
| M1 | Medium | Vulnerable pinned dependencies: certifi (compromised emSign intermediates), urllib3 (3 advisories), werkzeug, geopy, cryptography, opentelemetry | **Fixed**; opentelemetry and oauthlib followed on 2026-12-12 (see below) |
| M2 | Medium | pi4: unattended-upgrades only covers Debian origins, so the Raspberry Pi repo (kernel, Chromium, rpi-connect) never updates automatically; 19 packages are pending, including a kernel and a Chromium security update, and a reboot is pending | **Open: Pi host** (R2) |
| M3 | Medium | GitHub: Dependabot alerts and security updates are off and CodeQL is not set up on a public repository; `main` has no branch protection | **Fixed** 2026-12-11: Dependabot alerts + security updates and CodeQL default setup on; `.github/dependabot.yml` keeps action pins current. Branch protection left off (direct commits to `main` are the workflow) |
| M4 | Medium | CI: third-party actions were referenced by mutable tags, in a job holding `packages: write` for GHCR (the image the Pi auto-pulls) | **Fixed** (pinned to SHAs) |
| L1 | Low | `write_env()` stripped only `\n`/`\r`, but the file is read back with `str.splitlines()`; a value with U+2028 etc. could inject extra keys into `config/runtime_overrides.env` | **Fixed** with a test |
| L2 | Low | Deployed `config/secret_key` (Flask session/CSRF signing key) is mode 0644; it predates the 0600 create | **Fixed** (tightened on load) |
| L3 | Low | CSP had no `base-uri`, `form-action` or `object-src` | **Fixed** |
| L4 | Low | `.flaskenv` sets `FLASK_DEBUG=1` and `HOST=0.0.0.0`; a bare `flask run` would expose the Werkzeug debugger (code execution) to the LAN | **Fixed** 2026-12-11 (debug off, loopback, dummy key dropped) |
| L5 | Low | `POST /api/setup/credentials` overwrites the Strava client ID/secret even after setup is complete | Open (part of R1) |
| L6 | Low | `SESSION_COOKIE_SECURE=False` although production is HTTPS-only behind Caddy | **Fixed** 2026-12-11: Secure on every HTTPS request (not a blanket flag, which would break the cron jobs' http://127.0.0.1 CSRF session), with tests |
| L7 | Low | Container image: 51 OS-package CVEs with a Debian fix not in the base image (glibc, zlib, PAM, util-linux, zstd); about 430 more unfixed in bookworm, none reachable here; Bookworm is now Debian oldstable | **Partly fixed** (`apt-get upgrade` in the runtime stage); base move open (R7) |
| L8 | Low | `flask-cors` is a dependency but is imported nowhere | **Fixed** 2026-12-11 (removed, locks regenerated) |
| L9 | Low | `data/cache/trainerroad_workouts.json` is 0664 on the Pi (workout names/dates, no GPS) | **Fixed** 2026-12-11: the writer already goes through `JSONStorage` (0600); the file was last written in June, before that. It and four other pre-policy leftovers in `data/` were set to 0600 on the Pi |
| I | Info | Front-end CDN libraries are current enough and every CDN tag has SRI; XSS escaping is consistent; SSRF, path traversal, deserialization and subprocess use are clean | No action |

No critical findings.

---

## 1. Python dependencies

`pip-audit` on the lock files before the fix: 14 advisories in 7 runtime packages, plus soupsieve in the dev lock.

| Package | Was | Now | Advisory | Exploitable here? |
|---|---|---|---|---|
| certifi | 2026.6.17 | 2026.11.20 | GHSA-6q48-6c7w-9gw2 (emSign ECC Root CA - G3; 8 intermediates with leaked keys) | **Yes, plausibly.** Every outbound HTTPS call (Strava, Garmin, ORS, Open-Meteo, Nominatim, Overpass, Anthropic) trusts the bundle; an on-path attacker with a leaked key could MITM them. |
| urllib3 | 2.7.0 | 2.8.0 | GHSA-vxq7-64xx-v4gw, GHSA-gh4c-6fx4-qh6g (streaming decompression / chunked memory), GHSA-8988-9cw3-xx77 (HTTPS-proxy TLS settings mixed up) | Low. The app streams little and uses no HTTPS proxy; a malicious upstream could cause memory spikes. |
| werkzeug | 3.1.8 | 3.1.9 | GHSA-g6x2-hccm-hh4m (`safe_join` lets `NUL:`-style device names through on Windows) | Not on the Pi (Linux). Only a local Windows dev run with the catch-all static route. |
| geopy | 2.4.1 | 2.5.0 | GHSA-mhvh-fq92-pfmr (`Point.from_string` ReDoS) | Unlikely. Geocoding uses forward search, not `Point` string parsing. |
| cryptography | 49.0.0 | 51.0.1 | GHSA-g6cj-pr64-35w5 (PKCS#7 decrypt oracle) | No. Only `Fernet` is used. Bumped because it's free. |
| opentelemetry-api (+sdk, exporters, instrumentation) | 1.42.1 | 1.44.0 | GHSA-xcq7-p3pf-p88h (fixed 1.45.1), GHSA-mf5v-w3w3-f6cg (fixed 1.45.2): ReDoS parsing inbound `tracestate`/`traceparent` | **No.** They come in through garth → logfire; the app never extracts trace context from inbound requests. **Fixed 2026-12-12:** `opentelemetry-api>=1.45.2` floor in `requirements.txt` → 1.46.1. logfire 4.x caps OpenTelemetry below 1.45, so this resolves logfire to 3.5.1 (garth allows ≥2.11; its telemetry is off in `garmin_client.py`), plus `importlib-metadata`, which logfire 3.5 imports without declaring. |
| oauthlib | 3.3.1 | 3.3.1 | GHSA-xpv3-w29h-x7cv (PKCE timing), GHSA-3jp2-3mrg-2vxc (device-code grant bypass) | **No.** Both are OAuth *server* bugs; oauthlib is only used client-side by garth (via requests-oauthlib). **Fixed 2026-12-12:** `oauthlib>=4.0.1` floor in `requirements.txt` (also clears GHSA-7984-qgvg-3j9c and GHSA-hj66-6f7g-4r5v). garth's OAuth1 headers for the ticket exchange and the OAuth2 exchange are byte-identical to 3.3.1 with a fixed nonce and timestamp. |
| soupsieve (dev only) | 2.8.4 | 4.1.4 (2.10 below Python 3.11.5) | 6 ReDoS/recursion advisories | No. Test-only, run on our own HTML. |

Lock files were regenerated with the same `uv pip compile ... --universal --python-version 3.11` command CI checks, using `--upgrade-package` for just these packages; re-running the plain CI command afterwards leaves them unchanged. Full suite (`pytest -m "not slow"`) on the upgraded set: 1925 passed, 13 skipped, 5 failed. The 5 failures are the POSIX-permission tests that also fail on Windows on `main`.

`bandit -ll`: two hits, both false positives. `yaml.load` uses `_UniqueKeyLoader`, a `SafeLoader` subclass; SHA-1 is a cache-key hash. Low-severity hits are `try/except/pass` and list-argument `subprocess` calls with no shell, so no injection.

## 2. Front end

- **Libraries (all from CDN, none vendored):** Bootstrap 5.3.0 + Bootstrap Icons 1.10.0 (jsDelivr), Leaflet 1.9.4 (unpkg), Chart.js 4.4.0 (jsDelivr, route detail only). None has a published CVE affecting these versions; the Bootstrap XSS CVE-2024-6531 is 4.x only. Bootstrap 5.3.0 is several patch releases behind (5.3.x); bump it when convenient, not for security.
- **SRI:** every external `<script>`/`<link>` in `templates/` and `static/*.html` carries `integrity=` and `crossorigin`. No script is loaded dynamically from a third-party host (no `importScripts`, no injected `<script>`).
- **CSP** (`app/factory.py::_register_after_request`): `script-src` and `style-src` without `'unsafe-inline'`, with the CDN allowlist only; `style-src-attr 'unsafe-inline'` is a documented trade-off for Leaflet/Bootstrap; `frame-ancestors 'none'`, `connect-src 'self'`. **Fixed:** added `base-uri 'self'`, `form-action 'self'` and `object-src 'none'`, which `default-src` doesn't cover. Residual: `https://cdn.jsdelivr.net` / `https://unpkg.com` are whole-CDN allowlists, so any package on those CDNs is script-loadable if an HTML injection is ever found. Self-hosting the four libraries (R10) would remove that and the third-party dependency at page load.
- **XSS:** a scripted pass over every `innerHTML`/`insertAdjacentHTML` template literal (about 250 sites) found user, Strava, Garmin and Nominatim strings consistently wrapped in `escapeHtml`. The remaining interpolations are constants, numbers or already-escaped HTML. The chat reply renderer escapes before its minimal markdown pass. Server-built Leaflet popups (`maps_api.py`, `commute_service.py`) use `html.escape`. Nothing to fix.

## 3. Container image

- `ghcr.io/e2kd7n/ride-optimizer:latest`, digest `sha256:60232279…ac790`, built 2026-12-11 04:15 UTC; the same digest is running on the Pi (container recreated 9 h before the audit).
- Base `python:3.11-slim-bookworm` (Debian 12.15, Python 3.11.18). Python 3.11 is in security-only support until 2027-10. Debian 12 is now **oldstable**; regular Debian security support ended in mid-2026 and it is now covered by Debian LTS until mid-2028, which covers arm64.
- Multi-stage build: there's no compiler in the runtime image, it runs as non-root `rideopt` (uid 1000), and the healthcheck uses `/healthz`. The base is referenced by tag, not digest. That's a reasonable trade-off: each CI build picks up the rebuilt base. Until this audit the Dockerfile ran no `apt-get upgrade`, and the buildx GHA layer cache can reuse an old apt layer.
- **Trivy (`aquasec/trivy:latest`, image saved with `podman save`):**
  - **OS packages (Debian 12.15):** 485 findings (2 critical, 96 high, 182 medium, 181 low, 24 unknown), but only **51 have a Debian fix available**, in 16 packages: `libc6`/`libc-bin` (deb12u15, AT_SECURE privilege escalation), `zlib1g` (deb12u1, gz_vacate heap overflow), `libpam*` (CVE-2025-6020), the `util-linux` family (`mount`, `libblkid1`, `libmount1`, `libuuid1`, `libsmartcols1`, `bsdutils`), and `libzstd1`. The base image lags the Debian archive. **Fixed:** the runtime stage now runs `apt-get upgrade`, so the next CI build ships them.
  - The other ~430, including both criticals (zlib CVE-2023-45853 in minizip, not built into Debian's zlib1g; sqlite CVE-2025-7458) and the curl/krb5/ncurses/systemd highs, are "no fix" in bookworm: either Debian rated them no-DSA/minor or no patch exists yet. In this container they aren't reachable from the network: no KDC/kadmind runs, sqlite FTS5/sessions aren't used, `curl` is only the local healthcheck, and there's no mount/PAM/setuid path for a non-root app user. They will mostly disappear with a trixie base (R7).
  - **Python, in `/opt/venv`:** the same packages pip-audit found (certifi, cryptography, urllib3, werkzeug, geopy, oauthlib, opentelemetry); fixed by the lock bump except oauthlib and opentelemetry (Trivy also lists oauthlib CVE-2026-118669 and CVE-2026-49264, both server-side as well).
  - **Python, in the base interpreter's `/usr/local/lib/python3.11/site-packages`:** `pip 24.0`, `setuptools 79.0.1` (with vendored `wheel 0.45.1` and `jaraco.context 5.3.0`) and a `setuptools 70.3.0` bundled wheel. These are install-time tools nothing uses at runtime (the app runs from `/opt/venv`), so they're not exploitable. They could be removed from the runtime stage to quiet scanners (R7).

## 4. pi4 host (read-only)

- **OS / kernel:** Raspberry Pi OS (Debian 12 bookworm), kernel `6.12.115+rpt-rpi-v8`; 30 days uptime; `/var/run/reboot-required` is present (dbus).
- **Pending updates (`apt list --upgradable`, 19):** `linux-image-rpi-v8` 6.12.115 → 6.12.119, `chromium*` 156.0.8078.79 → .129 (Chromium point releases are security releases), glibc locale data (`+deb12u15`), `lightdm`, `rpi-connect` 2.15 → 2.16, `wayvnc`, `libpam-chksshpwd`, Pi desktop tools.
- **unattended-upgrades:** installed, enabled, runs daily (last run today 06:40: "No packages found that can be upgraded unattended"). The `Origins-Pattern` only lists the Debian and Debian-Security origins, so **everything from archive.raspberrypi.com (kernel, Chromium, firmware, rpi-connect, wayvnc) is never auto-installed**. Those packages are exactly what's pending. No automatic reboot is configured.
- **podman** 4.3.1 (Debian's bookworm package, old but security-patched by Debian; known limitation recorded in memory). **Caddy** front door: `caddy:2-alpine` image created 2026-09-17, Caddy v2.11.4. The image is about 3 months old and Alpine packages inside have likely moved on; re-pull periodically.
- **Other containers:** `postgres:16-alpine`, `redis:7-alpine`, `nginx:alpine` (meals stack, 2 weeks old), couponclipper. Not audited further.
- **Listening TCP:** `*:22`, `*:80`, `*:443`, `*:8083` (front door); everything else is loopback or the podman bridge only (`127.0.0.1:18083` ride-optimizer, `127.0.0.1:2019` Caddy admin, `127.0.0.1:3000/8080/8090`, `172.19.181.254:5432/6379/61208` postgres/redis/glances). UDP: mDNS 5353, DHCP 68, QUIC 443, two ephemeral ports.
- **Firewall:** `pi-firewall.service` (table `inet pi_hardening`, from pi-scripts) is active; the stock nftables/ufw/firewalld units are inactive. Rules weren't read (needs sudo).
- **sshd:** OpenSSH 9.2p1-2+deb12u10; `PasswordAuthentication no`, `KbdInteractiveAuthentication no`, `PermitRootLogin no` (`sshd_config.d/00-hardening.conf`).
- **Front door → ride-optimizer:** the `https://ride.local` site block is a bare `reverse_proxy 127.0.0.1:18083` with `tls internal`; there is no `basic_auth`, `forward_auth` or `remote_ip` restriction (see H1).
- **File permissions:** `.env` 0600 (admin); in `config/`, `credentials.json`, the intervals/TrainerRoad credential files, both `.…_encryption_key` files and `runtime_overrides.env` are 0600. `secret_key` was **0644** (L2, fixed on next start). The `data/cache/*.json` GPS caches are all 0600, except `trainerroad_workouts.json` at 0664 (L9). The `data/` and `cache/` directories are 0775. admin is the only human account on the host, so these are defence in depth.

## 5. Code review — attack surface

- **Authentication (H1):** there is no login. CSRF (Flask-WTF, enforced on every POST/PUT/DELETE; `/api/csrf-token` hands a token to any client) stops cross-site attacks from a browser, but it isn't access control. Anything on the LAN (a guest phone, an IoT device, a compromised laptop) can read every activity and GPS track (`/api/activities`, `/api/routes`, `/api/maps/*`), save home/work location, replace the Strava client credentials (`/api/setup/credentials`, L5) and the ORS/TrainerRoad/Garmin/intervals credentials, start Garmin delete/rename runs (`/api/cleanup/run`, which has an undo log for renames only), and spend Anthropic credit through `/api/chat` (10/min per IP). `DELETE /api/user/data` is already off by default behind `ALLOW_USER_DATA_DELETION`, which is good. This is a design decision for a single-user home app, not a bug, but it's the biggest residual risk and is listed for a decision.
- **Rate limits:** Flask-Limiter with in-memory storage (fine for the single gunicorn worker). `ProxyFix(x_for=1)` makes the limits per client behind Caddy. Credential, sync, cleanup and chat endpoints are limited; most read endpoints and several heavy POSTs (`/api/exploration/route` etc.) have explicit limits in `planner_bp.py`. There's no global default limit.
- **Path traversal:** the catch-all `/<path:path>` uses `send_from_directory('../static', path)` (Werkzeug `safe_join`); `maps_api` and the plan/route IDs are validated or used only as dictionary keys. No issue on Linux. The Windows `NUL:` variant is fixed by werkzeug 3.1.9.
- **SSRF:** the only user-supplied URL is the TrainerRoad ICS feed. It is scheme- and host-checked, resolved once and **connection-pinned to the validated IP** with redirects off (DNS-rebinding safe; GHSA-835w/GHSA-rvxv, closed). All other outbound hosts are fixed (Strava, Garmin via garth, ORS, Open-Meteo, Nominatim, Overpass, ntfy from server config, Anthropic). The chat tools read only local repository data.
- **Injection:** front end as in section 2. On the back end, no SQL and no shell. **Fixed:** `.env`-style line injection through Unicode line separators (L1). `Strava` OAuth uses a `state` that is checked and popped from the session, and the callback's error value is URL-encoded.
- **Secrets:** Strava tokens are Fernet-encrypted (`src/auth_secure.py`). The TrainerRoad feed URL and intervals key are Fernet-encrypted with per-integration keys (0600). The Flask `SECRET_KEY` comes from the env or `config/secret_key` (L2 fixed). Runtime credential writes go to `config/runtime_overrides.env`, created 0600 by `mkstemp`. `.flaskenv` has a placeholder `SECRET_KEY` that nothing reads (the app reads `FLASK_SECRET_KEY`); it's harmless but misleading.
- **Logging/PII:** `SecureLogger` + `src/pii_sanitizer.py` cover the app (GHSA-pwgc/GHSA-xh73 closed); no regressions found in the routes reviewed.
- **Deserialization / subprocess:** no `pickle`/`marshal`/`eval`; YAML is `SafeLoader`-based; `subprocess` calls use fixed argument lists (`ionice`, the analysis child process).
- **Cookies:** `HttpOnly`, `SameSite=Lax`; `Secure` is off (L6). HSTS is sent when `request.is_secure`, which is correct now that ProxyFix trusts `X-Forwarded-Proto`.

## 6. GitHub

- Public repository `e2kd7n/ride-optimizer`.
- **Dependabot alerts: disabled** ("Dependabot alerts are disabled for this repository"); Dependabot security updates disabled; there's no `.github/dependabot.yml`.
- **Code scanning:** CodeQL default setup `not-configured`; no analyses.
- **Secret scanning:** enabled, with push protection; no open alerts. Validity checks and non-provider patterns are off.
- **Repository security advisories:** 9, all closed (the 2026 hardening round).
- **Actions:** default `GITHUB_TOKEN` permissions are `read`; all actions allowed; SHA pinning not required. `main` has no branch protection; direct commits are the agreed norm, so this is noted only because the GHCR image the Pi runs is built from whatever lands on `main`.
- **Workflow (fixed):** all 7 third-party actions (`actions/checkout`, `actions/setup-python`, `docker/setup-qemu-action`, `docker/setup-buildx-action`, `docker/login-action`, `docker/metadata-action`, `docker/build-push-action`) are now pinned to commit SHAs with the version in a comment. A top-level `permissions: contents: read` was added (`build-and-push` keeps its own `packages: write`), and checkout uses `persist-credentials: false`. `pull_request` (not `pull_request_target`) is used, so fork PRs get no secrets and no push.

---

## Recommendations needing the owner

- **R1 (H1, L5) — put an access gate in front of the app.** Options, in rising effort: (a) in pi-scripts, restrict the `ride.local` site block with a `remote_ip` matcher to the household devices or subnet; (b) add Caddy `basic_auth` on `ride.local` (bcrypt hash in the Caddyfile; the cron jobs are unaffected because they use 127.0.0.1:18083 inside the container); (c) app-level single-user login. Also consider having `/api/setup/credentials` refuse to overwrite existing credentials unless an explicit "replace" flag is sent from Settings.
- **R2 (M2) — Pi updates.** Run `sudo apt full-upgrade` and reboot (kernel 6.12.119, Chromium, glibc locales, pending dbus restart). Then either add `"origin=Raspberry Pi Foundation,codename=${distro_codename},label=Raspberry Pi Foundation";` to `Unattended-Upgrade::Origins-Pattern` (and decide on `Automatic-Reboot` at a quiet hour outside 01:00–03:00), or set a monthly manual-upgrade reminder. If Chromium and the desktop aren't used on this headless server, purge them (`chromium*`, `lightdm`, `wayvnc`, `piwiz`) to shrink the patch surface. Plan the Debian 13 (trixie) move before Bookworm LTS ends (mid-2028).
- **R3 (M3) — GitHub settings:** enable Dependabot alerts and security updates (Settings → Code security). Enable CodeQL default setup (Python, JS, Actions). Optionally add `.github/dependabot.yml` for `pip` (lock files) and `github-actions` (keeps the new SHA pins current). Optionally turn on "Require actions to be pinned to a full-length commit SHA", now that the workflow complies.
- **R4 — opentelemetry/oauthlib:** done 2026-12-12 with floors in `requirements.txt`. Drop the floors (and `importlib-metadata`) when garth is replaced (#636/#682).
- **R5 (L4):** change `.flaskenv` to `FLASK_DEBUG=0` / `HOST=127.0.0.1` (or delete it; `launch.py` doesn't use it) and drop its dummy `SECRET_KEY`.
- **R6 (L6):** set `SESSION_COOKIE_SECURE` from an env var (true in `docker-compose.yml`, false for local http dev).
- **R7 (L7) — image:** the `apt-get upgrade` is in, but the GHA layer cache keeps an upgraded layer until the base digest changes, so consider a weekly scheduled rebuild (`workflow_dispatch` + `schedule`, `no-cache: true`) — **done 2026-12-11** (Mondays 09:00 UTC). Consider moving to `python:3.11-slim-trixie` (current Debian stable) after testing on the Pi; most of the unfixed bookworm CVEs go away with it. Optionally `pip uninstall -y pip setuptools` from the base interpreter in the runtime stage to quiet scanners. After this branch deploys, redeploy the Pi as usual (GHCR pull), because that's what actually ships the OS and Python fixes.
- **R8 (L8):** remove the unused `flask-cors` from `requirements.txt` and regenerate the locks.
- **R9 (L9):** make the TrainerRoad workouts cache writer call `secure_chmod` (or go through `JSONStorage`) like the other caches.
- **R10 — optional:** self-host Bootstrap, Bootstrap Icons, Leaflet and Chart.js under `static/vendor/` and drop the CDN hosts from the CSP. Bump Bootstrap to the latest 5.3.x at the same time.
- **R11 — Caddy image:** re-pull `caddy:2-alpine` periodically (pi-scripts), since the running image is 3 months old.
