# kube-onboard-app Reference Templates

Copy-ready minimal templates derived from `kube-lvl47/government-tenders/` and `thinker/` (`Dockerfile` & `.forgejo/workflows/ci.yml`). Replace `<app>`, `<namespace>`, `<host>` (e.g., `gov` → `gov.butakov.su`), and `<host-slug>` (e.g., `gov-butakov-su`). Never commit real secrets or hand-edit SOPS-encrypted files.

## 1. Pre-Baked Wolfi Non-Root `Dockerfile` (`ci/wolfi-python314` + Harbor `ci/python-uv` Donor)

Never run live `apk update && apk upgrade` against `packages.wolfi.dev` (returns HTTP 403 from CI runner egress), and never pull unpinned external `ghcr.io/astral-sh/uv:latest`.

```dockerfile
# syntax=docker/dockerfile:1.7
# Pre-baked Wolfi CPython 3.14 foundation (ci-images/wolfi-python314 or ci/wolfi-runtime).
ARG WOLFI_PYTHON_IMAGE=docker.butakov.su/ci/wolfi-python314:py3.14-wolfi20261211@sha256:7241f9eaca001dcb18cfe9b3eae4ddf1ed4380bd7e81e75a979e9be6c6510106
# Harbor-hosted uv donor (builder stage only; only /usr/local/bin/uv is present, not /uvx).
ARG UV_DONOR_IMAGE=docker.butakov.su/ci/python-uv:py3.14.10-expat2.10.0-uv0.12.3-pg17-sid-20261218@sha256:dab4c8377336df9da4a0d5a401299e2ba72bd21fe589ac06d67917278b30a27a

FROM ${UV_DONOR_IMAGE} AS uv-donor

FROM ${WOLFI_PYTHON_IMAGE} AS builder
USER root
COPY --from=uv-donor /usr/local/bin/uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/bin/python3.14 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv,sharing=locked \
    uv sync --frozen --no-dev --no-install-project

COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv,sharing=locked \
    uv sync --frozen --no-dev --no-editable \
    && rm -rf /app/.venv/lib/python3.*/site-packages/pip* \
    && if find /app/.venv -path '*/pip/_vendor/vendor.txt' | grep -q .; then \
         echo "ERROR: pip survived inside /app/.venv" >&2; exit 1; \
       fi

FROM ${WOLFI_PYTHON_IMAGE} AS runtime
USER root
RUN adduser -D -u 1000 app
WORKDIR /app

COPY --from=builder --chown=app:app /app/.venv /app/.venv
ENV PATH="/app/.venv/bin:${PATH}"

RUN set -eux; \
    if find /usr /app -path '*/pip/_vendor/vendor.txt' 2>/dev/null | grep -q .; then \
      echo "ERROR: pip/_vendor/vendor.txt present in runtime image" >&2; exit 1; \
    fi; \
    /app/.venv/bin/python -c "import <app>.main, uvicorn"

# Keep APP_VERSION last to preserve Docker layer caching across releases.
ARG APP_VERSION=dev
ENV APP_VERSION=${APP_VERSION}

USER app
EXPOSE 8000
CMD ["/app/.venv/bin/uvicorn", "<app>.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
```

## 1b. Forgejo CI Snippets (`forgejo-runner v13.2.2+`) & `harbor-rotator` One-Shot Seed

Every job pulling `docker.butakov.su/ci/*` must set `container.credentials`. Never call `uvx` inside `ci/python-uv`, and never put literal `Authorization: Bearer <dev-placeholder>` strings in `README.md` `curl` examples (use `Bearer $TOKEN_VAR` to avoid `curl-auth-header` false positives).

```yaml
jobs:
  gitleaks:
    runs-on: ubuntu-latest
    container:
      image: ${{ vars.HARBOR_JOB_IMAGE || vars.HARBOR_FALLBACK_IMAGE || 'catthehacker/ubuntu:act-24.04' }}
      credentials:
        username: ${{ secrets.HARBOR_USERNAME }}
        password: ${{ secrets.HARBOR_PASSWORD }}
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - run: gitleaks detect --source . --no-banner --redact --verbose

  semgrep:
    runs-on: ubuntu-latest
    container:
      image: docker.butakov.su/ci/ubuntu-ci@sha256:7bed1c708c896ef0706b1bb517fb98c04ab72cbf9f68b8a5b80427a0ea7bd496
      credentials:
        username: ${{ secrets.HARBOR_USERNAME }}
        password: ${{ secrets.HARBOR_PASSWORD }}
    steps:
      - uses: actions/checkout@v4
      - run: semgrep scan --config .semgrep/rules.yml --error --jobs 1 --metrics=off src

  lint:
    runs-on: ubuntu-latest
    container:
      image: ${{ vars.HARBOR_JOB_IMAGE || vars.HARBOR_FALLBACK_IMAGE || 'catthehacker/ubuntu:act-24.04' }}
      credentials:
        username: ${{ secrets.HARBOR_USERNAME }}
        password: ${{ secrets.HARBOR_PASSWORD }}
    steps:
      - uses: actions/checkout@v4
      - run: |
          set -euo pipefail
          RUFF_SPEC="$(grep -oE 'ruff==[0-9]+\.[0-9]+\.[0-9]+' pyproject.toml | head -n 1)"
          uv tool install "${RUFF_SPEC}"
          echo "$HOME/.local/bin" >> "$GITHUB_PATH"
      - run: ruff check .
      - run: ruff format --check .

  publish:
    runs-on:
      - ubuntu-latest
      - docker
    concurrency:
      group: publish-${{ github.ref }}
      cancel-in-progress: false
    container:
      image: ${{ vars.HARBOR_JOB_IMAGE || vars.HARBOR_FALLBACK_IMAGE || 'catthehacker/ubuntu:act-24.04' }}
      credentials:
        username: ${{ secrets.HARBOR_USERNAME }}
        password: ${{ secrets.HARBOR_PASSWORD }}
    env:
      DOCKER_HOST: tcp://host.docker.internal:2376
      DOCKER_BUILDKIT: "1"

  tag-release:
    runs-on: ubuntu-latest
    concurrency:
      group: tag-release-${{ github.ref }}
      cancel-in-progress: false
    permissions:
      contents: write
    container:
      image: ${{ vars.HARBOR_JOB_IMAGE || vars.HARBOR_FALLBACK_IMAGE || 'catthehacker/ubuntu:act-24.04' }}
      credentials:
        username: ${{ secrets.HARBOR_USERNAME }}
        password: ${{ secrets.HARBOR_PASSWORD }}
```

One-shot `SYNC_MODE=secrets-only` Job after `harbor-extras` reconciles `cm/harbor-rotator-repos` (seeds `HARBOR_HOST`/`HARBOR_USERNAME`/`HARBOR_PASSWORD` + `HARBOR_TRIVY_IMAGE`/`HARBOR_TRIVY_DB_REPOSITORY` without rotating Harbor robots):

```bash
JOB="secrets-only-<app>-$(date +%s)"
kubectl --context bay -n harbor create job --from=cronjob/harbor-rotator "$JOB" --dry-run=client -o yaml \
  | python3 -c "import sys,yaml; d=yaml.safe_load(sys.stdin); d['spec']['template']['spec']['containers'][0].setdefault('env', []).append({'name':'SYNC_MODE','value':'secrets-only'}); print(yaml.safe_dump(d))" \
  | kubectl --context bay -n harbor create -f -
kubectl --context bay -n harbor wait --for=condition=complete "job/$JOB" --timeout=120s
kubectl --context bay -n harbor logs "job/$JOB"
```

## 2. `httproute.yaml` (HTTP → HTTPS 301 on shared `web` listener)

```yaml
# HTTP only: port-80 redirect on the shared `web` listener.
# HTTPS uses Traefik IngressRoute (bay Gateway is at 64/64 listeners).
apiVersion: gateway.networking.k8s.io/v1
kind: HTTPRoute
metadata:
  name: <app>-redirect
  labels:
    app: <app>
spec:
  parentRefs:
    - name: traefik-gateway
      namespace: traefik
      sectionName: web
  hostnames:
    - <host>.butakov.su
  rules:
    - filters:
        - type: RequestRedirect
          requestRedirect:
            scheme: https
            statusCode: 301
```

## 3. `ingressroute.yaml` (HTTPS with M2M Bypass + Authelia)

```yaml
# IngressRoute avoids adding a 65th listener to bay's traefik-gateway.
# TLS Secret is read directly from this namespace: no ReferenceGrant needed.
apiVersion: traefik.io/v1alpha1
kind: IngressRoute
metadata:
  name: <app>
  labels:
    app: <app>
spec:
  entryPoints:
    - websecure
  routes:
    # Remove this rule if the app has no Bearer M2M endpoints.
    - kind: Rule
      match: Host(`<host>.butakov.su`) && (PathPrefix(`/api/factory/`) || PathPrefix(`/api/collector/`))
      priority: 2000
      middlewares:
        - name: strip-remote-headers
      services:
        - name: <app>
          port: 80
    - kind: Rule
      match: Host(`<host>.butakov.su`)
      priority: 1000
      middlewares:
        - name: authelia-forwardauth
      services:
        - name: <app>
          port: 80
  tls:
    secretName: <host-slug>-tls
```

## 4. `middleware-authelia-forwardauth.yaml` & `middleware-strip-remote-headers.yaml`

```yaml
apiVersion: traefik.io/v1alpha1
kind: Middleware
metadata:
  name: authelia-forwardauth
  labels:
    app: <app>
spec:
  forwardAuth:
    address: http://authelia.authelia.svc.cluster.local:9091/api/authz/forward-auth
    trustForwardHeader: true
    authResponseHeaders:
      - Remote-User
      - Remote-Groups
      - Remote-Name
      - Remote-Email
```

```yaml
# Scoped M2M routes bypass Authelia forwardAuth, so blank identity headers
# that external callers could otherwise spoof.
apiVersion: traefik.io/v1alpha1
kind: Middleware
metadata:
  name: strip-remote-headers
  labels:
    app: <app>
spec:
  headers:
    customRequestHeaders:
      Remote-User: ""
      Remote-Groups: ""
      Remote-Name: ""
      Remote-Email: ""
```

## 5. `certificate.yaml` (`overlays/prod/`)

```yaml
apiVersion: cert-manager.io/v1
kind: Certificate
metadata:
  name: <host-slug>-tls
  labels:
    app: <app>
spec:
  secretName: <host-slug>-tls
  privateKey:
    rotationPolicy: Never
  issuerRef:
    name: letsencrypt-prod
    kind: ClusterIssuer
  commonName: <host>.butakov.su
  dnsNames:
    - <host>.butakov.su
```

## 6. `clusters/bay/apps/<app>.yaml` (Flux `Kustomization`)

```yaml
apiVersion: kustomize.toolkit.fluxcd.io/v1
kind: Kustomization
metadata:
  name: <app>
  namespace: flux-system
spec:
  interval: 10m
  retryInterval: 10m
  dependsOn:
    - name: authelia
  sourceRef:
    kind: GitRepository
    name: flux-system
  path: ./<app>/overlays/prod
  prune: true
  wait: true
  timeout: 5m
  decryption:
    provider: sops
    secretRef:
      name: sops-age
```

## 7. `xray/sidecars.yaml` Entry & `xray-mirror.yaml`

Add this entry under `sidecars:` in `xray/sidecars.yaml`, then run `python3 scripts/sync-xray-sidecars.py`. Point only AI SDK clients at `AI_PROXY_URL=http://127.0.0.1:10809` (never global `HTTP_PROXY`). Include `tg-in` (`127.0.0.1:8443`) + `hostAliases` for `api.telegram.org -> 127.0.0.1` when Telegram Bot API egress is needed.

```yaml
  - path: <app>/base/xray-telegram.yaml
    notes:
      - "Egress sidecar for <app>: tg-in (127.0.0.1:8443) for Telegram and"
      - "http-in (127.0.0.1:10809, AI_PROXY_URL) for region-gated AI APIs."
    metadata:
      name: <app>-xray-config-template
      labels:
        app: <app>
    inbounds:
      - tag: tg-in
        listen: "127.0.0.1"
        port: 8443
        protocol: dokodemo-door
        settings:
          address: api.telegram.org
          port: 443
          network: tcp
      - tag: http-in
        listen: "127.0.0.1"
        port: 10809
        protocol: http
        settings:
          allowTransparent: false
    probeUrl: "https://api.telegram.org/"
    probeInterval: "60s"
    domainStrategy: IPIfNonMatch
    has_direct: true
    rules:
      - type: field
        inboundTag:
          - tg-in
        balancerTag: proxy-balancer
      - type: field
        balancerTag: us-balancer
        domain:
          - "domain:generativelanguage.googleapis.com"
      - type: field
        balancerTag: proxy-balancer
        domain:
          - "full:api.typesafe.ai"
          - "domain:typesafe.ai"
          - "domain:openai.com"
          - "domain:opencode.ai"
          - "domain:oaistatic.com"
          - "domain:oaiusercontent.com"
          - "domain:openrouter.ai"
          - "domain:anthropic.com"
      - type: field
        outboundTag: direct
        network: "tcp,udp"
```

```yaml
# Reflector-target Secret mirrored from n8n/n8n-xray-secrets (after adding
# <namespace> to n8n/overlays/prod/secrets/xray.enc.yaml via `sops set`).
# Omit data/stringData so Flux SSA never overwrites Reflector-managed keys.
apiVersion: v1
kind: Secret
metadata:
  name: <app>-xray-secrets
  labels:
    app: <app>
  annotations:
    reflector.v1.k8s.emberstack.com/reflects: "n8n/n8n-xray-secrets"
type: Opaque
```
