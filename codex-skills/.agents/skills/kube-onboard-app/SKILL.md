---
name: kube-onboard-app
description: Onboard a new application across ci-images, Harbor rotator/pull-secret, kube-lvl47 (Bay 64-listener IngressRoute, Authelia + M2M strip-remote-headers, NFS SQLite/Postgres, Xray sidecar SSOT, GitOps auto-deploy), and Ansible Gcore DNS. Use when deploying a new repo or service to the cluster; use kube-bump-and-deploy for routine chart/image bumps.
---

# Onboard a new application to kube-lvl47

This skill is a checklist, not authorization. Follow active repository instructions, task scope, and operator approvals before mutating secrets, Forgejo variables, DNS, or cluster state. Never edit local `master` in `kube-lvl47`; work in an isolated task worktree from refreshed `origin/master` and ship via `kube-lvl47/scripts/ship.sh`.

Use `references/templates.md` for copy-ready snippets and `kube-lvl47/government-tenders/` (plus `scenario-writer/Dockerfile`) as the live reference implementation.

## 1. Container & Forgejo CI Contract (App Repo + `~/code/ci-images`)

- Build from `docker.butakov.su/ci/wolfi-base` (see `references/templates.md`):
  - Interpolate `ARG APK_PATCH_EPOCH` inside the `RUN` step (so BuildKit invalidates the layer), strip `=version` pins in `/etc/apk/world` (`sed -i 's/=.*//' /etc/apk/world`), and run `apk upgrade --no-cache`.
  - Purge `/opt/uv-python/*/lib/python3.*/site-packages/pip` and `pip-*.dist-info` (asserting both before and after) so Trivy does not flag `pip/_vendor`, and run as non-root `UID 1000`.
- In `.forgejo/workflows/ci.yml`:
  - Use the 3-tier runner fallback: `vars.HARBOR_JOB_IMAGE || vars.HARBOR_FALLBACK_IMAGE || 'catthehacker/ubuntu:act-24.04'`.
  - Pin exact `"ruff==X.Y.Z"` in `pyproject.toml`, run `gitleaks`, `semgrep`, `mypy`, `pytest`, and auto-tag `vX.Y.Z` pushing `docker.butakov.su/library/<app>` (zero cluster credentials in CI).
- Register the repo in `~/code/ci-images/init/repos.conf` (6 columns: `repo|image_type|fallback_type|display_name|image_tag|node_base_image`), then run:
  - `./init/render-repo-variables.sh`
  - `./init/env-setup.sh repo-variables --dry-run` (apply only when authorized).

## 2. Harbor Pull Secret & Rotator (`~/code/kube-lvl47/harbor/`)

- Append `<namespace>` via `sops set` (never hand-edit; SOPS MAC covers metadata!) to both:
  - `reflector.v1.k8s.emberstack.com/reflection-allowed-namespaces`
  - `reflector.v1.k8s.emberstack.com/reflection-auto-namespaces`
  in `harbor/secrets/harbor-pull-secret.enc.yaml`.
- Append `<namespace>` in the **exact same order** to `PULL_ALLOWED_NAMESPACES` in `harbor/rotator/manifests/01-configmap.yaml`, and add `nevalions/<repo>` to `forgejo-repos.txt` in both `harbor/rotator/manifests/01-configmap.yaml` and `harbor/init/forgejo-repos.txt`.
- Gate: `python3 -m unittest -v scripts/tests/pullsecret-refs-test.py`.
- After merge and `harbor-extras` reconcile, seed Forgejo Harbor secrets via a one-shot `SYNC_MODE=secrets-only` Job created from `cronjob/harbor-rotator` (when operator-authorized).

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
  - Regenerate with `python3 scripts/sync-xray-sidecars.py`, add the target to `scripts/tests/xray-sidecar-log-test.py`, and run `python3 scripts/tests/xray-fallback-test.py`.

## 6. Flux App Registration, Auto-Deploy & Validation

- Add `clusters/bay/apps/<app>.yaml` (`interval: 10m`, `retryInterval: 10m`, `dependsOn: [{name: authelia}]`, `wait: true`, `timeout: 5m`, `sops-age`) and list it in `clusters/bay/apps/kustomization.yaml`.
- Keep the image pin tag-only (`newTag:`, no `digest:`). Register it in `deploy/auto-deploy.yaml` (`hold: true` until the first `v*` tag exists in Harbor; `track: describe` or `release`).
- Add `{kind: Kustomization, name: <app>}` to **both** `auto-deploy-applied` and `auto-deploy-failed` in `flux-notifications/alerts.yaml`.
- Add `docker.butakov.su/library/<app>` to `monitoring/main/checks/version-checker-coverage.yaml` (`exclusions.txt`).
- Gates: `python3 validate.py` and `python3 scripts/tests/auto-deploy-allowlist-test.py`, then ship via `bash scripts/ship.sh`.

## 7. Gcore Authoritative DNS (`~/ansible`)

- Add `<host>` CNAME → `edge.butakov.su.` in `~/ansible/dns/zones.yml` (`butakov.su` mail TXT/DKIM records live separately on reg.ru).
- Preview: `python3 scripts/gcore_dns.py apply --zone butakov.su --dry-run`.
- Apply when operator-authorized and verify: `python3 scripts/gcore_dns.py verify --server ns1.gcorelabs.net`.

## Verification Gates Summary

- `python3 -m unittest -v scripts/tests/pullsecret-refs-test.py` (Harbor pull-secret parity)
- `python3 scripts/sync-xray-sidecars.py --check` and `python3 scripts/tests/xray-fallback-test.py` (if Xray added)
- `python3 validate.py` and `python3 scripts/tests/auto-deploy-allowlist-test.py` (Flux/auto-deploy/schema)
- `python3 scripts/gcore_dns.py verify --server ns1.gcorelabs.net` (authoritative DNS after apply)

Live reference: `kube-lvl47/government-tenders/` (IngressRoute, Authelia + M2M `strip-remote-headers`, `nfs-csi` SQLite, Xray sidecar SSOT) and `scenario-writer/Dockerfile` (Wolfi + `uv` `pip` purge). For routine chart or image bumps after onboarding, use `kube-bump-and-deploy`.
