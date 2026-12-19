# sonarr-exe-remover

Stops a Sonarr grab when the torrent is a single `.exe`, or when one `.exe` is at least 75% of the torrent.

The program runs on the Sonarr machine, as the same user Sonarr runs as. Every 5 minutes it looks at the torrents in Sonarr's Deluge category and, when one is set, its post-import category. Once Deluge knows the file list, a torrent that is exactly one `.exe` file is paused, removed with its data, and blocklisted in Sonarr. The same removal is used when one `.exe` is at least 75% of the total file size. Sonarr is told not to search for a replacement. A match that has already moved to the post-import category is blocklisted without a search, removed from Deluge, and the episode file Sonarr imported from that download is deleted. A real episode is left alone. A single file that does not end in `.exe` is left alone. A torrent whose `.exe` is under 75% is left alone.

The blocklist entry is the queue item whose download id is that torrent, not the newest grab for the series. If the torrent is a single `.exe` but Sonarr's queue does not have it yet, the program pauses it and tries again next time. It does not delete the download until Sonarr can blocklist that exact one.

## Where settings come from

Nothing secret is stored in this repository. Each run reads Sonarr's data directory, `~/.config/Sonarr` for the user that starts the program. Override that with `--data-dir`.

- The API key comes from `config.xml`.
- The Deluge host, port, password, download category, and post-import category come from the enabled Deluge download client in `sonarr.db`. Reading that configuration opens the database read-only. Sonarr's API only returns a mask for the password. A match on the post-import category writes one blocklist row, because this Sonarr version cannot blocklist a finished download through the API without searching for a replacement.
- The ntfy server, topic, and priority come from Sonarr's existing ntfy notification. The message title is `Sonarr - Download Removed`. Its link is Sonarr's blocklist page, built by adding `/activity/blocklist` to the click URL Sonarr already has. If that click URL is empty, the message has no link.

Sonarr itself is called at `http://127.0.0.1:8989`, so the program has to run on the Sonarr machine.

## One run

`sonarr_exe_remover.py --once` does a single pass and exits.

1. Take the lock at `~/.config/sonarr-exe-remover/lock`. A second copy exits while the first still holds it.
2. Load the settings above and log in to Deluge.
3. List torrents in the download category and the post-import category. Other labels are ignored.
4. Classify each file list. An empty list waits. Exactly one name ending in `.exe` is removed (`file.mkv.exe` counts). Otherwise, one `.exe` whose size is at least 75% of the sum of the file sizes is removed. Sizes are the full file sizes, and exe sizes are not added together. Everything else is kept.
5. Match a removal to the Sonarr queue by torrent hash.
6. Pause it, remove that queue item with its files, blocklist it, and skip the replacement search. If Deluge still has the torrent, remove it there too, including its data. For a single `.exe`, a leftover file is deleted only when its name ends in `.exe`. For the 75% rule, a leftover folder that belongs only to that torrent is deleted. The shared download directory is not. When the torrent is on the post-import category and the queue item is already gone, write the blocklist row, delete the imported episode file, and remove the torrent with its data. No search is started.
7. Send the ntfy message.

`--dry-run` stops before any pause, delete, blocklist, or notification. `--version` prints `v1.2` and exits.

## Install with crontab

Put the checkout where the Sonarr user can run it. Check a pass before scheduling it:

```bash
python3 sonarr_exe_remover.py --once --dry-run
```

Then add one crontab entry for that same user. Replace the two paths. Do not commit the real ones.

```cron
*/5 * * * * /usr/bin/python3 /path/to/sonarr_exe_remover.py --once >> /path/to/sonarr-exe-remover.log 2>&1
```

Cron starts one pass every 5 minutes. Nothing stays running between passes, and the entry comes back after a reboot. Started with no arguments, the program instead stays running and waits 5 minutes between passes.
