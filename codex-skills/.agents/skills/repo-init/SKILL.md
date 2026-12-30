---
name: repo-init
description: Use when bootstrapping a new repo, adding Forgejo remote creation, wiring or auditing Beads sync hooks, or setting up per-clone bd sync. Initializes a new Git + Forgejo repository with Dolt-native 4-point Beads (bd) sync, standard CI/Wolfi conventions, and Factory Honcho peer provisioning.
---

# Initialize a Git + Forgejo repository (`repo-init`)

This skill is a checklist, not authorization. Confirm the user asked to create the repository, remote, or Beads wiring before running mutating flags (`--create-remote`, `--init-beads`). Never commit, push, or print API tokens without explicit authorization.

## Automated Factory Wrapper (`factory-ctl repo-init`)

Preferred end-to-end entrypoint across Factory lanes and local machines:

```bash
factory-ctl [--on <node>] repo-init <name> [--owner nevalions] [--repo-dir <path>] \
  [--private|--no-private] [--onboard|--no-onboard] [--fleet-sync|--no-fleet-sync] \
  [--proactive-register|--no-proactive-register] [--proactive-config <path>] \
  [--subdomain <label>] [--repo-init-config <path>] [--issue <id>] [--dry-run] [--json]

factory-ctl fleet clone-repo <name> [--owner nevalions] [--repo-dir <path>] \
  [--remote-url <url>] [--local|--remote-only] [--machine <node>] [--dry-run] [--json]

factory-ctl [--on <node>] repo-init-check <owner>/<name> [--owner nevalions] \
  [--api-base <url>] [--token-file <path>] [--repo-init-config <path>] \
  [--require-secret <NAME>] [--require-var <NAME>] [--timeout <s>] [--json]
```

- **Persistent onboarding config (`~/.config/factory/repo-init.json`):** runtime user config (not stowed inside `dotfiles`), defaulting to `auto_onboard: true`, `auto_fleet_sync: true`, `auto_register_proactive: true`, `new_repo_auto_factory: true`, `ci_required_secrets: ["HARBOR_USERNAME", "HARBOR_PASSWORD"]`, `ci_required_variables: ["HARBOR_JOB_IMAGE", "HARBOR_FALLBACK_IMAGE"]`, `default_domain: "butakov.su"`, `edge_target: "edge.<default_domain>."`, `onboard_targets: ["ci-images", "ansible", "kube-lvl47", "new-repo"]`, `skip_repos: ["dotfiles", "ansible", "ci-images", "kube-lvl47"]`, `labels: ["auto-factory", "onboarding", "repo-init"]`, and `subdomain_policy` (`overrides`, `strip_prefixes`, `strip_suffixes`). Overridable with `onboard_repos` (per-target path or `false`), env vars (`FACTORY_REPO_INIT_AUTO_FLEET_SYNC`, `FACTORY_REPO_INIT_AUTO_REGISTER_PROACTIVE`, `FACTORY_REPO_INIT_NEW_REPO_AUTO_FACTORY`), and CLI flags `--onboard` / `--no-onboard` / `--fleet-sync` / `--no-fleet-sync` / `--proactive-register` / `--no-proactive-register` / `--subdomain`.
- **Automatic fleet clone & bootstrap (`fleet clone-repo`):** after onboarding succeeds (unless `--no-fleet-sync` or `auto_fleet_sync: false`), `repo-init` calls `factory-ctl fleet clone-repo` across connected online `hc` fleet workers to clone missing repositories and run per-clone Dolt bootstrap (`bd bootstrap --yes`, `chmod 700 .beads`, `git config --local beads.role maintainer`, `git config --local core.hooksPath .githooks`). Offline/disconnected workers are skipped cleanly without failing localhost, existing/dirty clones are never deleted, and remote URLs/child envs strip credentials and secrets.
- **Automatic `proactive.json` registration:** when `auto_register_proactive` is enabled (unless `--no-proactive-register`), `repo-init` atomically appends the new repo to `~/.config/factory/proactive.json` `allow_repos` while preserving all existing keys, respecting `disabled_repos`, skipping missing configs, and leaving unrestricted `allow_repos: []` unchanged outside `auto_spawn` mode.
- **Automatic idempotent cross-repo onboarding beads & CI-readiness gating:** after `repo-init.py`, `honcho-provision`, initial commit, `git push`, and `bd dolt push` succeed, `factory-ctl repo-init` checks open Beads in each target repo (fail-closed if listing fails) and creates linked onboarding beads in dependency order (`ci-images` -> `ansible` -> `kube-lvl47` -> new repo), then pushes the new repo's Dolt ref when a new-repo bead was created. The `new-repo` CI bead always carries `ci-gated`, `Requires-CI-Readiness: <owner>/<name>`, and `Blocked-By-Repos:` metadata (omitting `auto-factory` when `new_repo_auto_factory: false`), wires real intra-repo `bd dep add ... -t blocks` edges when prerequisite targets share a repo path, and is blocked fail-closed (`ci_prerequisites_missing`) by `proactive`, `dispatcher`, and `factory-ctl spawn` until upstream `ci-images` + `kube-lvl47` beads close AND `factory-ctl repo-init-check <owner>/<name> --json` reports `ready: true`.
- **Persistent failure alerting (`repo_init_blocked`):** failures in `repo_init`, `honcho_provision`, `git_commit`, `git_push`, `bd_dolt_push`, cross-repo `onboard`, `fleet_sync`, or `proactive_register` raise a deduped persistent `source=repo_init_blocked` (`dedupe_key=repo-init:<owner>/<name>`, `sound=request`) Decisions alert with scrubbed errors; a subsequent clean retry auto-resolves it (`resolved_by=repo_init_ok`).

## Manual / Script Workflow

1. **Dry-run first.** Preview exact local and remote actions without touching disk, Git config, or Forgejo:
   ```bash
   python3 ~/.agents/skills/repo-init/scripts/repo-init.py <repo_dir> \
     --name <repo> --owner nevalions \
     --create-remote --init-beads --dry-run --json
   ```
   Defaults: `--ssh-base ssh://git@git.butakov.su:2222`, `--api-base https://git.butakov.su/api/v1`, `--default-branch main`, `--private`, `--token-file ~/.config/forgejo/token`. Pass `--no-private` only when requested.

2. **Bootstrap repo + 4-point Beads Dolt sync.** Run the deterministic script (idempotent; preserves any existing `.githooks/*` that already invokes `./scripts/beads-sync.sh` and leaves unrelated `.beads/config.yaml`, `.claude/settings.json`, and `CLAUDE.md` content intact):
   ```bash
   python3 ~/.agents/skills/repo-init/scripts/repo-init.py <repo_dir> \
     --name <repo> --owner nevalions \
     --create-remote --init-beads
   ```
   What `--init-beads` configures:
   - `bd init` (when `.beads/` is missing)
   - `.beads/config.yaml`: `export.auto: false` and `sync.remote: "git+ssh://..."`
   - `.beads/.gitignore`: `issues.jsonl`
   - `.gitignore`: `.dolt/`, `*.db`, `.beads-credential-key`, `.beads/proxieddb/`, `*.gate.lock*`
   - `./scripts/beads-sync.sh` (`0755`, byte-identical across fleet repos)
   - `.githooks/{pre-push,post-merge,post-rewrite}` (`0755`)
   - `.claude/settings.json` `SessionStart` -> `./scripts/beads-sync.sh pull --quiet`
   - `CLAUDE.md` `## Beads sync` section strictly outside `BEGIN/END BEADS INTEGRATION` markers
   - Local git config: `core.hooksPath=.githooks`, `beads.role=maintainer`, and removes legacy `merge.beads.driver`

3. **Verify wiring read-only.** Confirm zero errors and inspect any orphaned hook warnings (`.beads/hooks`, `.husky`, `*.old`, `*.bak`):
   ```bash
   python3 ~/.agents/skills/repo-init/scripts/repo-init.py <repo_dir> --check --json
   ```

4. **Initial commit and tracker push.** Review `git status`, commit scoped bootstrap files, push the default branch to `origin`, and publish the Dolt ref (`bd dolt push`, never `--force`):
   ```bash
   git add .gitignore .beads/.gitignore .beads/config.yaml .claude/settings.json .githooks scripts/beads-sync.sh CLAUDE.md
   git commit -m "chore: initialize repository with beads dolt sync"
   git push -u origin main
   bd dolt push
   ```

5. **Per-clone setup (for every other machine or worktree clone).**
   ```bash
   bd bootstrap --yes
   chmod 700 .beads
   git config beads.role maintainer
   git config core.hooksPath .githooks
   ```

6. **Provision Factory Honcho peer.** When the repository should be tracked by Factory memory/agents:
   ```bash
   factory-ctl honcho-provision <repo>
   ```

7. **Forgejo CI bootstrap & container contract.** Forgejo Actions variables and secrets are **strictly repo-level (zero org-level)** and provisioned via 2 SSOTs (never ad-hoc UI edits):
   - **SSOT 1 — `~/code/ci-images`** (`HARBOR_JOB_IMAGE`, `HARBOR_FALLBACK_IMAGE`): add the repo to `init/repos.conf`, run `./init/render-repo-variables.sh`, commit and push, then apply (when authorized) via `./init/env-setup.sh repo-variables --dry-run`, `./init/env-setup.sh repo-variables`, and `./init/env-setup.sh repo-variables --verify`. Note: `ci/python-uv` already bundles `uv`, Python 3.14, `node`, `gitleaks`, `docker`, and `trivy`, but installs **only `/usr/local/bin/uv` (NOT `/uvx`)**.
   - **SSOT 2 — `~/code/kube-lvl47` `harbor-rotator`** (`HARBOR_HOST`, `HARBOR_USERNAME`, `HARBOR_PASSWORD`, plus `HARBOR_TRIVY_IMAGE`, `HARBOR_TRIVY_DB_REPOSITORY`): add `nevalions/<repo>` to **both** `harbor/rotator/manifests/01-configmap.yaml` (`harbor-rotator-repos`) and `harbor/init/forgejo-repos.txt`, validate `python3 -m unittest -v kube-lvl47/scripts/tests/pullsecret-refs-test.py`, ship via `kube-lvl47/scripts/ship.sh`, reconcile Flux `harbor-extras`, and run a one-shot `SYNC_MODE=secrets-only` Job from `cronjob/harbor-rotator` (seeds secrets and shared Trivy vars without rotating Harbor robots).
   - **Mandatory pre-push CI-readiness gate:** NEVER push `.forgejo/workflows/ci.yml` before Forgejo secrets+vars readiness passes (`factory-ctl repo-init-check <owner>/<name> --json` exits `0` with `ready: true`; name/existence check only — never reads or prints secret/variable values). Fail closed on missing secrets/variables, missing token, or HTTP errors.
   - **Mandatory `.forgejo/workflows/ci.yml` invariants (`forgejo-runner v13.2.2+`):**
     - Declare explicit `container.credentials` (`username: ${{ secrets.HARBOR_USERNAME }}`, `password: ${{ secrets.HARBOR_PASSWORD }}`) on **every** job pulling `docker.butakov.su/ci/*`.
     - Never invoke `uvx` in `ci/python-uv` — use `uv tool install "ruff==X.Y.Z"` + `echo "$HOME/.local/bin" >> "$GITHUB_PATH"` (or `uv sync --frozen && uv run ...`).
     - `semgrep`: pin `docker.butakov.su/ci/ubuntu-ci@sha256:7bed1c708c896ef0706b1bb517fb98c04ab72cbf9f68b8a5b80427a0ea7bd496` (with `container.credentials`) and pass `--jobs 1`.
     - `publish` / `version` / `tag-release`: set `runs-on: [ubuntu-latest, docker]` with `DOCKER_HOST: tcp://host.docker.internal:2376` on `publish`; set `concurrency: { group: ..., cancel-in-progress: false }` on `version`, `publish`, and `tag-release`; set `permissions: { contents: write }` on `tag-release`.
     - `gitleaks`: run `gitleaks detect --source . --no-banner --redact --verbose` (`fetch-depth: 0`), and never put literal `Authorization: Bearer <dev-placeholder>` strings in `README.md` `curl` examples (use `$TOKEN_VAR` to avoid `curl-auth-header` false positives).
   - **Wolfi Python `Dockerfile` invariants (CI runner egress):** `packages.wolfi.dev` returns **HTTP 403** from CI runner egress — **never** run live `apk update && apk upgrade` against `packages.wolfi.dev`. Build multi-stage from Harbor pre-baked `docker.butakov.su/ci/wolfi-python314` (or `ci/wolfi-runtime`), copy `/usr/local/bin/uv` in a `builder` stage from a pinned Harbor `docker.butakov.su/ci/python-uv` digest (never unpinned external `ghcr.io/astral-sh/uv:latest`), assert zero `pip/_vendor/vendor.txt`, and run as non-root `UID 1000`.

8. **Cluster deployment handoff.** When onboarding the app onto Kubernetes (`kube-lvl47`, Harbor/zot pull-secret reflection, IngressRoute, Authelia, Flux HelmRelease/Kustomization, Gcore DNS) or grabbing copy-ready Dockerfile/CI templates, switch to the `kube-onboard-app` skill.
