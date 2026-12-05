Apply the staged Pamac weekly schedule with:

```sh
sudo /home/linroot/dotfiles/cache-maintenance-root/install-pamac-weekly
```

The existing KeepNumPackages = 3 setting is retained. The installed Pamac cleaner is reused; paccache remains disabled. The script only installs the timer drop-in and reloads/restarts that timer.
