# Workstation cache maintenance

Stowed user units prune:
- unused `uv` cache monthly (`uv-cache-prune.timer`),
- unused dedicated DinD images created more than 168 hours ago weekly (`forgejo-dind-image-prune.timer`), and
- unused host Docker images and build cache older than 168 hours weekly (`docker-host-prune.timer`),

each with up to one hour random delay and persistent catch-up. The Docker jobs share the existing `forgejo-runner-space.lock` lock, skip unknown/running CI job containers and active builds, and never prune volumes. `docker-host-prune` exits cleanly when the host Docker daemon is stopped or unavailable.

The existing pressure-maintenance timer remains separate: it only runs bounded cache cleanup under disk pressure and only considers dangling images.

To restow and enable the host Docker weekly timer:

```sh
stow -R --dir /home/linroot/dotfiles --target "$HOME" cache-maintenance
systemctl --user daemon-reload
systemctl --user enable --now docker-host-prune.timer
```

Root-level package cache retention and systemd journal cap helpers live in `../cache-maintenance-root/`.
