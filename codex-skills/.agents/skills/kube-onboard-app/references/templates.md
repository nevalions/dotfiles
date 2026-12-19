# kube-onboard-app Reference Templates

Copy-ready minimal templates derived from `kube-lvl47/government-tenders/` and `scenario-writer/Dockerfile`. Replace `<app>`, `<namespace>`, `<host>` (e.g., `gov` → `gov.butakov.su`), and `<host-slug>` (e.g., `gov-butakov-su`). Never commit real secrets or hand-edit SOPS-encrypted files.

## 1. Wolfi Non-Root `Dockerfile` (`uv` + Python)

```dockerfile
# syntax=docker/dockerfile:1.7
ARG WOLFI_BASE=docker.butakov.su/ci/wolfi-base:<date>@sha256:<digest>

FROM ${WOLFI_BASE} AS base
RUN echo "https://packages.wolfi.dev/os" > /etc/apk/repositories \
    && apk update
# Strip "=version" pins in /etc/apk/world so apk upgrade actually moves packages.
# Interpolate APK_PATCH_EPOCH inside RUN so BuildKit invalidates this layer.
ARG APK_PATCH_EPOCH=2026-09-09
RUN echo "apk patch epoch: ${APK_PATCH_EPOCH}" \
    && sed -i 's/=.*//' /etc/apk/world \
    && apk upgrade --no-cache
# Optional if SQLAlchemy async / greenlet is used:
RUN apk add --no-cache libstdc++
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/
ENV UV_PYTHON_INSTALL_DIR=/opt/uv-python \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1
RUN adduser -D -u 1000 app
WORKDIR /app

FROM base AS backend
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv,sharing=locked \
    uv python install 3.13 && uv sync --frozen --no-dev

# Remove pip from the managed interpreter so Trivy does not flag pip/_vendor.
# Assert both before and after so a silent glob miss fails the build.
RUN set -eux; \
    found="$(find /opt/uv-python -maxdepth 6 -type d -path '*/site-packages/pip' | wc -l)"; \
    [ "$found" -gt 0 ] || { echo "ERROR: no pip under /opt/uv-python; purge is a no-op" >&2; exit 1; }; \
    rm -rf /opt/uv-python/*/lib/python3.*/site-packages/pip \
           /opt/uv-python/*/lib/python3.*/site-packages/pip-*.dist-info; \
    if find /opt/uv-python -path '*/pip/_vendor/vendor.txt' | grep -q .; then \
      echo "ERROR: pip survived the purge" >&2; exit 1; \
    fi; \
    uv run --no-sync python -V

COPY app ./app
RUN chown -R app:app /app /opt/uv-python
ARG APP_VERSION=dev
ENV APP_VERSION=${APP_VERSION}
USER app
EXPOSE 8000
CMD ["uv", "run", "--no-sync", "uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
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
