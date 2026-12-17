# Workstation cache maintenance

Stowed user units prune:
- unused `uv` cache weekly (`uv-cache-prune.timer`),
- unused dedicated DinD images created more than 168 hours ago weekly (`forgejo-dind-image-prune.timer`), and
- unused host Docker images and build cache daily (`docker-host-prune.timer`), defaulting to `168h` and tightening to `24h` plus `uv`/`npm` cache cleanup when free disk drops below `20 GiB`,

each with up to one hour random delay and persistent catch-up. The Docker jobs share the existing `forgejo-runner-space.lock` lock, skip unknown/running CI job containers and active builds, and never prune volumes. `docker-host-prune` skips Docker steps cleanly when the host Docker daemon is stopped or unavailable while still running pressure-triggered `uv`/`npm` cache cleanup when disk is low.

The existing pressure-maintenance timer remains separate: it only runs bounded cache cleanup under disk pressure and only considers dangling images.

To restow and enable the host Docker weekly timer:

```sh
stow -R --dir /home/linroot/dotfiles --target "$HOME" cache-maintenance
systemctl --user daemon-reload
systemctl --user enable --now docker-host-prune.timer
```

Root-level package cache retention and systemd journal cap helpers live in `../cache-maintenance-root/`.
