# Workstation cache maintenance

Stowed user units prune unused uv cache monthly and unused dedicated DinD images created more than 168 hours ago weekly, each with up to one hour random delay and persistent catch-up. The image job shares the existing pressure-maintenance lock, skips unknown/running job containers, and checks both resident BuildKit history and the default builder for active builds. Unknown or unavailable checks prevent cleanup. Docker protects images referenced by containers. Volumes are never pruned. CI can start between an idle check and image pruning; this is a best-effort gate.

The existing pressure-maintenance timer remains separate: it only runs bounded cache cleanup under disk pressure and only considers dangling images.

Installed links currently point to this task worktree. Keep it until these changes are integrated and links moved. The weekly Pamac timer override and privileged install script are in `../cache-maintenance-root/`. DinD daemon GC configuration is local to `~/.local/share/forgejo-runner-local-ci-dind/daemon.json`, mounted read-only by that directory's Compose file; its 8 GB setting is a GC target for the default Docker builder, not a disk quota or a policy for the two standalone BuildKit builders.
