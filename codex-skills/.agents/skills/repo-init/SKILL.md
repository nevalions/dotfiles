---
name: repo-init
description: Initialize a new Git + Forgejo repository with Dolt-native 4-point Beads (bd) sync, standard CI/Wolfi conventions, and Factory Honcho peer provisioning. Use when bootstrapping a new repo, adding Forgejo remote creation, wiring or auditing beads-sync.sh hooks, or setting up per-clone bd sync.
---

# Initialize a Git + Forgejo repository (`repo-init`)

This skill is a checklist, not authorization. Confirm the user asked to create the repository, remote, or Beads wiring before running mutating flags (`--create-remote`, `--init-beads`). Never commit, push, or print API tokens without explicit authorization.

## Workflow

1. **Dry-run first.** Preview exact local and remote actions without touching disk, Git config, or Forgejo:
   ```bash
   python3 ~/.agents/skills/repo-init/scripts/repo-init.py <repo_dir> \
     --name <repo> --owner nevalions \
     --create-remote --init-beads --dry-run --json
   ```
   Defaults: `--ssh-base ssh://git@git.butakov.su:2222`, `--api-base https://git.butakov.su/api/v1`, `--default-branch main`, `--private`, `--token-file ~/.config/forgejo/token`. Pass `--no-private` only when requested.

2. **Bootstrap repo + 4-point Beads Dolt sync.** Run the deterministic script (idempotent; preserves any existing `.githooks/*` that already invokes `scripts/beads-sync.sh` and leaves unrelated `.beads/config.yaml`, `.claude/settings.json`, and `CLAUDE.md` content intact):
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
   - `scripts/beads-sync.sh` (`0755`, byte-identical across fleet repos)
   - `.githooks/{pre-push,post-merge,post-rewrite}` (`0755`)
   - `.claude/settings.json` `SessionStart` -> `scripts/beads-sync.sh pull --quiet`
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
   git config beads.role maintainer
   git config core.hooksPath .githooks
   ```

6. **Provision Factory Honcho peer.** When the repository should be tracked by Factory memory/agents:
   ```bash
   factory-ctl honcho-provision <repo>
   ```

7. **Cluster deployment & CI handoff.** For Forgejo CI, prefer Wolfi/pinned base images and explicit check gates. When onboarding the app onto Kubernetes (`kube-lvl47`, Harbor/zot, Flux HelmRelease), switch to the `kube-onboard-app` skill.
