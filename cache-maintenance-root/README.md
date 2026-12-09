# Root cache maintenance

## Pamac weekly schedule

Apply the staged Pamac weekly schedule with:

```sh
sudo /home/linroot/dotfiles/cache-maintenance-root/install-pamac-weekly
```

The existing `KeepNumPackages = 3` setting is retained.

## Pacman cache retention + journald size cap

To bound `/var/cache/pacman/pkg` (keep 1 cached version of installed packages and remove uninstalled cached packages via `paccache.timer`) and cap `/var/log/journal` at `500M`, run:

```sh
sudo /home/linroot/dotfiles/cache-maintenance-root/install-root-maintenance
```
