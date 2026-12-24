# Lidarrmix

Lidarr with automatic Deezer downloads, built as a single Docker image.
It is a Python rewrite of the `lidarr` scripts from
[RandomNinjaAtk/arr-scripts](https://github.com/RandomNinjaAtk/arr-scripts).

> [!IMPORTANT]
> **Disclaimer:** This project is for educational and personal-use purposes only.
> It does not support or condone piracy. Only download music you have the right to,
> for example with your own paid Deezer subscription, and follow Deezer's terms of
> service and the copyright laws of your country. You are responsible for how you use it.

What changed compared to arr-scripts:

* **Faster container start.** Everything is installed in the image, so nothing is downloaded or installed when the container starts.
* **No more loose cache files.** State is kept in one SQLite file, `/config/extended/lidarrmix.db`. It replaces the thousands of flag and cache files under `/config/extended/logs` and `/config/extended/cache`. Existing files are imported once and then deleted.
* **Readable logs.** Each service has one rotating log, `/config/logs/<Service>.txt`, with log levels and a summary line per run. Download-client output goes to `<Service>-clients.txt`. All of them can be opened in Lidarr under System → Logs → Files.
* **Removed:** Tidal, the Video and TidalVideoDownloader scripts, and SMA.

## Install

Use the image instead of `linuxserver/lidarr`. All linuxserver options (`PUID`, `PGID`, `TZ`, volumes) work the same.

```yaml
services:
  lidarr:
    image: ghcr.io/makario1337/lidarrmix:latest
    environment:
      - PUID=1000
      - PGID=1000
      - TZ=Europe/Berlin
    volumes:
      - /path/to/config:/config
      - /path/to/music:/music
    ports:
      - 8686:8686
```

1. Start the container. On the first start it creates `/config/extended.conf`.
2. Edit `/config/extended.conf`. Set at least `arlToken` for deemix; without it the less reliable freyr client is used.
3. Restart the container.

### Coming from arr-scripts

* Remove the `/custom-services.d` and `/custom-cont-init.d` volumes. Otherwise the old scripts keep running next to the new ones; the container log warns about this.
* Your existing `/config/extended.conf` keeps working. Leftover Tidal and Video options are ignored.
* On the first start the old not-found and downloaded history is imported into the database, keeping the original dates.
* AutoConfig switches the Lidarr Custom Script entries from the old `*.bash` scripts to the new ones.

## Services

| Service | Setting | What it does |
|---|---|---|
| Audio | `enableAudio` | Searches Deezer for Lidarr's missing and cutoff albums, downloads, tags (beets, ReplayGain), optionally converts, and hands them to Lidarr for import |
| AutoConfig | `enableAutoConfig` | Applies recommended Lidarr settings and adds the custom scripts |
| AutoArtistAdder | `addDeezerTop*`, `addRelatedArtists` | Adds artists from the Deezer charts or related artists |
| QueueCleaner | `enableQueueCleaner` | Removes and blocklists failed, stalled or warning queue items |
| UnmappedFilesCleaner | `enableUnmappedFilesCleaner` | Deletes folders of unmapped files (never a root or artist folder) |
| ARLChecker | `arlUpdateInterval` | Checks the ARL token and notifies via Telegram, Pushover, ntfy or Apprise when it expires |

Lidarr custom scripts (Settings > Connect), added automatically by AutoConfig, all in `/opt/lidarrmix/bin`:

* `lidarrmix-mediaservernotify` tells **Plex, Jellyfin, Emby and Navidrome** about each import. Every server whose URL and credentials are set in `extended.conf` is notified. Plex, Jellyfin and Emby scan only the artist folder; Navidrome starts its incremental scan. If a media server sees the music under a different path, set `mediaServerPathMap="/music:/data/music"`.
* `lidarrmix-lyricextractor` writes embedded lyrics to `.lrc` files.
* `lidarrmix-artworkextractor` saves the embedded cover as `folder.jpg`.
* `lidarrmix-beetstagger` re-tags imported FLAC albums with beets.

### Choosing which artists are searched

Audio can use two Lidarr tags. Both are created in Lidarr automatically, so you only need to assign them to artists (Artist → Edit → Tags):

* `audioPriorityTag="lidarrmix-priority"`: missing albums of these artists are searched first, then everything else.
* `audioOnlyTag="lidarrmix-only"` (empty by default): if set, **only** artists with this tag are searched and all other artists are ignored. Their missing albums are read directly from Lidarr, so the whole wanted list is not loaded, and the `[missing n/total]` counter in the log counts only these albums.

Singles and EPs may differ from MusicBrainz by `singleTrackTolerance` tracks (default `0` = exact), because stores often add or drop a B-side. Albums always need a matching track count. **Note:** Lidarr never imports a release with a different track count automatically ("Has missing tracks" / "Has unmatched tracks"), so with a value above 0 these downloads stay in the import folder and must be imported manually in Lidarr.

Failed Deezer downloads are tried again after `retryFailedDownloads` days (default 180, `0` = never). Albums that were not found are retried after `retryNotFound` days.

An album that was downloaded and handed to Lidarr is not downloaded again, even if Lidarr did not import it (for example because the files were not an upgrade). It is searched again after `retryNotFound` days. The run summary counts these as `skipped_not_imported`; check Activity → Queue in Lidarr or the import folder to see why the import failed.

## Is it working?

```sh
docker logs -f lidarr                       # all services
tail -f /config/logs/Audio.txt              # one service
```

Every run ends with a summary like:

```
Audio | Run ok: finished in 14m02s: 812 wanted, 759 skipped notfound, 53 searched, 9 imported, 3 failed, 41 not found
```

Search without downloading anything:

```sh
docker exec -it lidarr s6-setuidgid abc lidarrmix-audio --once --dry-run --log-level DEBUG
```

A dry run leaves downloads, history and Lidarr untouched, so it is safe while the service is running. Its log is `/config/logs/Audio-dryrun.txt`.

The run history is in the database:

```sh
sqlite3 /config/extended/lidarrmix.db "select service, datetime(started,'unixepoch'), status, stats from runs order by id desc limit 10"
```

The file `/config/logs/deezer-artist-id-not-found.txt` lists artists whose MusicBrainz page has no Deezer link. Adding the link makes the more precise artist search possible.

## Development

```sh
pip install -e ".[test]"
pytest
docker build -t lidarrmix:dev .
```

## Credits

[arr-scripts](https://github.com/RandomNinjaAtk/arr-scripts) by RandomNinjaAtk, [LinuxServer.io](https://github.com/linuxserver/docker-lidarr), [Lidarr](https://lidarr.audio/), [Beets](https://beets.io/), [deemix](https://deemix.app/), [freyr](https://github.com/miraclx/freyr-js), [r128gain](https://github.com/desbma/r128gain), [ffmpeg](https://ffmpeg.org/)
