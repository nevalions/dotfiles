# `factory-alert-reader` Kubeconfig & `kube-watch` Cutover Runbook

This runbook documents how `factory-ctl kube-watch` separates read-only Alertmanager polling from cluster-admin `bay`/`vas` kubeconfig contexts using short-lived `TokenRequest` kubeconfigs for the `factory-alert-reader` ServiceAccount.

## Upstream RBAC Contract (`kube-lvl47` `kube-69jd`)

Deployed via Flux `monitoring-extras` on both `bay` and `vas` (namespace `monitoring`):

- **ServiceAccount:** `monitoring/factory-alert-reader` (`automountServiceAccountToken: false`, no static token Secret).
- **Role / RoleBinding:** `monitoring/factory-alert-reader` granting `get` on `services/proxy` with `resourceNames: ["http:kube-prometheus-stack-alertmanager:9093"]` (matching Kubernetes v1.36.5 `kube-apiserver` `RequestInfo.Name` authorization).

## Privilege-Separation Boundary

- `factory-alert-reader-kubeconfig` (`factory/.local/bin/factory-alert-reader-kubeconfig`) is a standalone operator/timer helper and is **not** allowlisted in `factory/.config/factory/permissions.json`. Factory lanes and CEO cannot invoke `kubectl create token` or mint tokens.
- `kube-watch` uses `alertmanager_clusters` **only** for Alertmanager `kubectl get --raw` reads (`fetch_alertmanager_alerts` in `kube-watch tick` and `kube-watch verify`).
- `inspect_kube_workload()` in `kube-watch verify`, `cve-triage.py`, `releases.py`, and `forgejo_logs.py` remain on their existing logical cluster contexts (`--context <cluster>`).

## `alertmanager_clusters` Schema in `~/.config/factory/kube-watch.json`

```json
{
  "clusters": ["bay", "vas"],
  "alertmanager_clusters": {
    "bay": {
      "kubeconfig": "/home/linroot/.config/factory/kubeconfigs/bay-alert-reader.kubeconfig",
      "context": "bay-alert-reader"
    },
    "vas": {
      "kubeconfig": "/home/linroot/.config/factory/kubeconfigs/vas-alert-reader.kubeconfig",
      "context": "vas-alert-reader"
    }
  }
}
```

- When `alertmanager_clusters` is omitted, `kube-watch` preserves backward-compatible `--context <cluster>` behavior.
- Logical cluster identities (`bay`, `vas`) are preserved in `cfg.clusters`, alert fingerprints (`kube-alert:<cluster>:...`), titles (`[kube/<cluster>] ...`), and `factory-ctl kube-watch verify --cluster <cluster>`.

## Fail-Closed Guarantees

When a cluster has an entry in `alertmanager_clusters`:

1. **Zero fallback:** `fetch_alertmanager_alerts` runs `kubectl` exclusively with `--kubeconfig <path> --context <context>` and `KUBECONFIG=<path>`. It never falls back to `~/.kube/config` or drops `--kubeconfig`.
2. **Pre-flight token check:** Missing, unreadable, empty, malformed, or expired-JWT kubeconfigs fail closed before invoking `kubectl`.
3. **Never false-healthy:** Failed or expired Alertmanager polls return `(None, error)`. `collect_alertmanager_signals` omits the failing cluster from `ok_clusters`, `KubeWatcher.tick()` does not resolve or auto-close open alerts/beads for that cluster, and `verify_kube_alert` returns `status="error"`, `verified=False`, `firing=None`, `auto_closed=False`.

## Operator Cutover Procedure (Post-Merge)

1. Restow `factory` so the new binary, library, and systemd user units are linked:

   ```bash
   stow -R --no-folding factory
   ```

2. Verify `factory-alert-reader` RBAC has reconciled on `bay` and `vas`, then mint 24h `TokenRequest` kubeconfigs, verify Alertmanager access + negative `secrets` RBAC, and atomically update `~/.config/factory/kube-watch.json`:

   ```bash
   factory-alert-reader-kubeconfig renew \
     --cluster bay --cluster vas \
     --duration 24h \
     --verify \
     --update-config
   ```

3. Inspect kubeconfig permissions (`0600`) and JWT expiry (tokens are never printed):

   ```bash
   factory-alert-reader-kubeconfig status --from-config
   factory-ctl kube-watch status | jq '.alertmanager_auth_status'
   ```

4. Optionally configure or clear per-cluster overrides directly via `factory-ctl kube-watch init`:

   ```bash
   factory-ctl kube-watch init \
     --alertmanager-kubeconfig bay=~/.config/factory/kubeconfigs/bay-alert-reader.kubeconfig \
     --alertmanager-context bay=bay-alert-reader

   factory-ctl kube-watch init --clear-alertmanager-auth bay
   ```

5. Optionally enable the user systemd timer for 12-hourly 24h token renewal:

   ```bash
   systemctl --user daemon-reload
   systemctl --user enable --now factory-alert-reader-renew.timer
   systemctl --user list-timers factory-alert-reader-renew.timer
   ```
