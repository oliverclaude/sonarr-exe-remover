# sonarr-exe-remover

Stops a Sonarr grab when the torrent turns out to be a single `.exe`.

The program runs on the Sonarr machine. It watches the Deluge label Sonarr uses. Once Deluge knows the file list, a torrent that is exactly one `.exe` file is paused, removed with its data, and blocklisted in Sonarr. An ntfy message is sent on the same server and topic Sonarr already uses.

A real episode is left alone. A single file that does not end in `.exe` is left alone. A torrent that contains more than one file is left alone.

No application code is in this repository yet.
