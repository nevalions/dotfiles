---
name: kube-onboard-app
description: Use when deploying a new repo or service to the cluster; use kube-bump-and-deploy for routine chart/image bumps. Onboards a new application across ci-images, Harbor rotator/pull-secret, kube-lvl47 (Bay 64-listener IngressRoute, Authelia + M2M strip-remote-headers, NFS SQLite/Postgres, Xray sidecar SSOT, GitOps auto-deploy), and Ansible Gcore DNS.
---

# Onboard a new application to kube-lvl47

This skill is a checklist, not authorization. Follow active repository instructions, task scope, and operator approvals before mutating secrets, Forgejo variables, DNS, or cluster state. Never edit local `master` in `kube-lvl47`; work in an isolated task worktree from refreshed `origin/master` and ship via `kube-lvl47/scripts/ship.sh`.

Use `references/templates.md` for copy-ready snippets and `kube-lvl47/government-tenders/` (plus `thinker/Dockerfile` and `thinker/.forgejo/workflows/ci.yml`) as the live reference implementation.

## 1. Container & Forgejo CI Contract (App Repo + `~/code/ci-images`)

- **Wolfi Python `Dockerfile` (CI runner egress, see `references/templates.md`):**
  - `packages.wolfi.dev` returns **HTTP 403** from CI runner egress — **never** run live `apk update && apk upgrade` against `packages.wolfi.dev` in app Dockerfiles.
  - Build multi-stage from Harbor pre-baked `docker.butakov.su/ci/wolfi-python314` (or `ci/wolfi-runtime`) and copy `/usr/local/bin/uv` in a `builder` stage from a pinned Harbor `docker.butakov.su/ci/python-uv` digest (never unpinned external `ghcr.io/astral-sh/uv:latest`). Omit `uv` from the final runtime stage.
  - Install with `UV_PYTHON_DOWNLOADS=never`, `UV_PYTHON=/usr/bin/python3.14`, and `uv sync --frozen --no-dev --no-editable`, assert zero `pip/_vendor/vendor.txt` across `/usr` and `/app` so Trivy does not flag vendored `pip`, keep `ARG APP_VERSION=dev` / `ENV APP_VERSION` last for layer caching, and run as non-root `UID 1000`.
- **Mandatory `.forgejo/workflows/ci.yml` invariants (`forgejo-runner v13.2.2+`):**
  - Use the 3-tier runner fallback (`vars.HARBOR_JOB_IMAGE || vars.HARBOR_FALLBACK_IMAGE || 'catthehacker/ubuntu:act-24.04'`) **and** declare explicit `container.credentials` (`username: ${{ secrets.HARBOR_USERNAME }}`, `password: ${{ secrets.HARBOR_PASSWORD }}`) on **every** job pulling `docker.butakov.su/ci/*` (`forgejo-runner v13.2.2+` dropped implicit Docker auth for `container:` pulls).
  - Never invoke `uvx` in `ci/python-uv` (only `/usr/local/bin/uv` is installed, NOT `/uvx`). Pin exact `"ruff==X.Y.Z"` in `pyproject.toml` and run `uv tool install "ruff==..."` + `echo "$HOME/.local/bin" >> "$GITHUB_PATH"` (or `uv sync --frozen && uv run ...`).
  - `semgrep`: pin `docker.butakov.su/ci/ubuntu-ci@sha256:7bed1c708c896ef0706b1bb517fb98c04ab72cbf9f68b8a5b80427a0ea7bd496` (with `container.credentials`) and pass `--jobs 1` to stay within runner RAM.
  - `gitleaks`: run `gitleaks detect --source . --no-banner --redact --verbose` (`fetch-depth: 0`), and never put literal `Authorization: Bearer <dev-placeholder>` strings in `README.md` `curl` examples (use `$TOKEN_VAR` to avoid `curl-auth-header` false positives).
  - `publish` / `version` / `tag-release`: run `publish` on `runs-on: [ubuntu-latest, docker]` with `DOCKER_HOST: tcp://host.docker.internal:2376`; add `concurrency: { group: ..., cancel-in-progress: false }` on `version`, `publish`, and `tag-release`; add `permissions: { contents: write }` on `tag-release`; auto-tag `vX.Y.Z` pushing `docker.butakov.su/library/<app>` (zero cluster credentials in CI).
- **Forgejo vars & secrets are strictly repo-level (zero org-level) via 2 SSOTs — SSOT #1 (`~/code/ci-images`):**
  - Register the repo in `~/code/ci-images/init/repos.conf` (6 columns: `repo|image_type|fallback_type|display_name|image_tag|node_base_image`; note `ci/python-uv` already bundles `uv`, Python 3.14, `node`, `gitleaks`, `docker`, and `trivy` — only `/usr/local/bin/uv`, NOT `/uvx`), run `./init/render-repo-variables.sh`, commit and push, then apply (only when authorized) via:
    - `./init/env-setup.sh repo-variables --dry-run`
    - `./init/env-setup.sh repo-variables`
    - `./init/env-setup.sh repo-variables --verify` (`HARBOR_JOB_IMAGE`, `HARBOR_FALLBACK_IMAGE`).

## 2. Harbor Pull Secret & Rotator — Forgejo SSOT #2 (`~/code/kube-lvl47/harbor/`)

- Append `<namespace>` via `sops set` (never hand-edit; SOPS MAC covers metadata!) to both:
  - `reflector.v1.k8s.emberstack.com/reflection-allowed-namespaces`
  - `reflector.v1.k8s.emberstack.com/reflection-auto-namespaces`
  in `harbor/secrets/harbor-pull-secret.enc.yaml` (skip only if onboarding CI before a Kubernetes namespace exists).
- Append `<namespace>` in the **exact same order** to `PULL_ALLOWED_NAMESPACES` in `harbor/rotator/manifests/01-configmap.yaml`, and add `nevalions/<repo>` to **both** `harbor/rotator/manifests/01-configmap.yaml` (`harbor-rotator-repos` `forgejo-repos.txt`) AND `harbor/init/forgejo-repos.txt`.
- Gate: `python3 -m unittest -v kube-lvl47/scripts/tests/pullsecret-refs-test.py`, then ship via `kube-lvl47/scripts/ship.sh`.
- After merge, reconcile Flux `harbor-extras` (`flux --context bay reconcile kustomization harbor-extras --with-source`) and run a one-shot `SYNC_MODE=secrets-only` Job created from `cronjob/harbor-rotator` (when operator-authorized): this seeds `HARBOR_HOST`/`HARBOR_USERNAME`/`HARBOR_PASSWORD` + `HARBOR_TRIVY_IMAGE`/`HARBOR_TRIVY_DB_REPOSITORY` without rotating Harbor robot credentials.

## 3. Ingress & Bay 64/64 Gateway Listener Cap (`~/code/kube-lvl47/<app>/`)

- `gateway/bay/gateway.yaml` (`traefik-gateway`) is at **64/64 listeners** (hard CRD `maxItems` limit; adding a 65th breaks the entire Gateway).
- Use Gateway API `HTTPRoute` on shared `sectionName: web` **only** for the `301` HTTP → HTTPS redirect.
- Use Traefik `IngressRoute` on `entryPoints: [websecure]` referencing `tls.secretName: <host>-tls` in `<namespace>` backed by a `cert-manager.io/v1` `Certificate` (`issuerRef: letsencrypt-prod`, `privateKey.rotationPolicy: Never`; no `ReferenceGrant` required).

## 4. Authelia & Scoped M2M Bypass (`~/code/kube-lvl47/authelia/`)

- Attach `authelia-forwardauth` Middleware (`http://authelia.authelia.svc.cluster.local:9091/api/authz/forward-auth`, forwarding `Remote-User`, `Remote-Groups`, `Remote-Name`, `Remote-Email`) on the interactive route (`priority: 1000`).
- For Bearer M2M endpoints (e.g., `/api/factory/*`, `/api/collector/*`), attach a higher-priority rule (`priority: 2000`) with `strip-remote-headers` Middleware blanking all four `Remote-*` headers to `""` so external callers cannot spoof identity. When mixing public and gated browser paths on one host, attach `authelia-forwardauth` + SOPS `X-Gateway-Secret` on every route (see `agent-school`).
- Add an explicit `domain: <host>.butakov.su` rule (`policy: two_factor`, `subject: [...]`) to `authelia/base/configmap.yaml` (`default_policy: deny`).

## 5. Storage & Xray Egress Sidecar SSOT

- **Storage:** Multi-replica or lock-heavy apps → external PostgreSQL (`db-prod`). Single-instance SQLite apps → `nfs-csi` RWO PVC with `replicas: 1`, `strategy: Recreate`, `init-data-dir` (`busybox:1.37.0`, UID 0, `chmod 0777 /data` for TrueNAS `root_squash`), non-root `UID 1000`, and `readOnlyRootFilesystem: true`. **Never** place SQLite on `seaweedfs-csi`.
- **Xray egress** (only if calling Telegram or region-gated AI APIs: Gemini, TypeSafe Jev, OpenAI, OpenCode, Anthropic, OpenRouter):
  - Add `xray-mirror.yaml` reflecting `n8n/n8n-xray-secrets` and update `n8n/overlays/prod/secrets/xray.enc.yaml` via `sops set` (reflection annotations).
  - Declare the sidecar in SSOT `xray/sidecars.yaml`: `us-balancer` for `domain:generativelanguage.googleapis.com`; `proxy-balancer` for `full:api.typesafe.ai`, other AI domains, and `tg-in` (`127.0.0.1:8443` `dokodemo-door`). Point only AI clients at `AI_PROXY_URL=http://127.0.0.1:10809` — never global `HTTP_PROXY`.
  - Regenerate with `python3 kube-lvl47/scripts/sync-xray-sidecars.py`, add the target to `kube-lvl47/scripts/tests/xray-sidecar-log-test.py`, and run `python3 kube-lvl47/scripts/tests/xray-fallback-test.py`.

## 6. Flux App Registration, Auto-Deploy & Validation

- Add `clusters/bay/apps/<app>.yaml` (`interval: 10m`, `retryInterval: 10m`, `dependsOn: [{name: authelia}]`, `wait: true`, `timeout: 5m`, `sops-age`) and list it in `clusters/bay/apps/kustomization.yaml`.
- Keep the image pin tag-only (`newTag:`, no `digest:`). Register it in `deploy/auto-deploy.yaml` (`hold: true` until the first `v*` tag exists in Harbor; `track: describe` or `release`).
- Add `{kind: Kustomization, name: <app>}` to **both** `auto-deploy-applied` and `auto-deploy-failed` in `flux-notifications/alerts.yaml`.
- Add `docker.butakov.su/library/<app>` to `monitoring/main/checks/version-checker-coverage.yaml` (`exclusions.txt`).
- Gates: `python3 kube-lvl47/validate.py` and `python3 kube-lvl47/scripts/tests/auto-deploy-allowlist-test.py`, then ship via `bash kube-lvl47/scripts/ship.sh`.

## 7. Gcore Authoritative DNS (`~/ansible`)

- Add `<host>` CNAME → `edge.butakov.su.` in `~/ansible/dns/zones.yml` (`butakov.su` mail TXT/DKIM records live separately on reg.ru).
- Preview: `python3 ansible/scripts/gcore_dns.py apply --zone butakov.su --dry-run`.
- Apply when operator-authorized and verify: `python3 ansible/scripts/gcore_dns.py verify --server ns1.gcorelabs.net`.

## Verification Gates Summary

- `python3 -m unittest -v kube-lvl47/scripts/tests/pullsecret-refs-test.py` (Harbor pull-secret parity)
- `python3 kube-lvl47/scripts/sync-xray-sidecars.py --check` and `python3 kube-lvl47/scripts/tests/xray-fallback-test.py` (if Xray added)
- `python3 kube-lvl47/validate.py` and `python3 kube-lvl47/scripts/tests/auto-deploy-allowlist-test.py` (Flux/auto-deploy/schema)
- `python3 ansible/scripts/gcore_dns.py verify --server ns1.gcorelabs.net` (authoritative DNS after apply)

Live reference: `kube-lvl47/government-tenders/` (IngressRoute, Authelia + M2M `strip-remote-headers`, `nfs-csi` SQLite, Xray sidecar SSOT) and `thinker/` (`Dockerfile` pre-baked `ci/wolfi-python314` + Harbor `ci/python-uv` donor; `.forgejo/workflows/ci.yml` `forgejo-runner v13.2.2+` contract). For routine chart or image bumps after onboarding, use `kube-bump-and-deploy`.
