# sonarr-exe-remover

Stops a Sonarr grab when the torrent turns out to be a single `.exe`.

The program runs on the Sonarr machine, as the same user Sonarr runs as. It watches the Deluge label Sonarr uses. Once Deluge knows the file list, a torrent that is exactly one `.exe` file is paused, removed with its data, and blocklisted in Sonarr. Sonarr is told not to search for a replacement. An ntfy message is sent on the same server and topic Sonarr already uses, titled `Sonarr - Download Removed`.

A real episode is left alone. A single file that does not end in `.exe` is left alone. A torrent that contains more than one file is left alone. The blocklist entry is the queue item whose download id is that torrent, not the newest grab for the series.

Settings come from Sonarr's own data directory: the API key, the Deluge password, and the ntfy connection. Nothing secret is stored in this repository.

```bash
python3 sonarr_exe_remover.py --once --dry-run
python3 sonarr_exe_remover.py --once
```

Run `--once` every 5 minutes. `deploy/install_service.py` installs a systemd timer for that schedule. It writes the interpreter, the script path, and, on a system install, the account and group into the unit on that machine. Do not commit the installed unit.

```bash
python3 deploy/install_service.py --dry-run
python3 deploy/install_service.py
sudo python3 deploy/install_service.py
```

Without root, the timer is a user unit. It is enabled only when that account lingers, so it still starts at boot. Otherwise an existing crontab entry is left as the timer. Started with no arguments, the program stays running and waits 5 minutes between passes.

The program reads Sonarr's data directory from the home directory of whichever user starts it (`~/.config/Sonarr`). Override that with `--data-dir`. A second copy refuses to start while the first still holds its lock.
