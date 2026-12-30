# Algonope

Algonope is a private YouTube library for families. Adults choose channels and assign them to viewers. Everyone, including adults, can watch downloaded videos, resume playback, and request older uploads from their own channels. There's no general YouTube search or recommendation feed.

**New installation?** Start with [Docker Compose](#install-with-docker-compose) or [local development](#run-locally-without-docker). **Already running?** [Set up your family](#set-up-your-family) · [Watch videos](#watch-and-find-videos) · [Manage downloads](#manage-downloads) · [Connect Jellyfin](#connect-jellyfin) · [Troubleshoot](#troubleshooting)

![Algonope Library in dark mode with channel and title filters and four videos ready to resume](screenshots/library.png)

## Set up your family

1. Open the private address of your server. On a new installation, choose **Create admin account**. Create this account before sharing the address: the first visitor can claim it.
2. In **Admin → Accounts**, create an account for each viewer. Choose **Kid** for viewing and requesting videos, or **Adult / admin** for viewing and managing the whole service. Usernames are 1–40 characters; passwords are 8–128 characters. Adults can reset passwords here.
3. In **Admin → Channels**, enter a YouTube `@handle`, channel URL, or `UC…` channel ID. Select at least one viewer and choose **Add channel**. Select yourself too if you want it in your Library. Admin access alone doesn't subscribe you.
4. Check **Saved channels**. **Sync status** tracks the recent-upload feed. **Indexing** tracks how many videos you can browse in Discover, not how many files are on disk. Select a column heading to sort; select it again to reverse the order.
5. Open **Library** when the first download finishes. Use **Edit access** to change viewers later. Saving with no viewers pauses new downloads for the channel without deleting existing files.

**A channel is the permission boundary.** Anyone assigned to it can request older videos, including kids. A request downloads one shared copy for everyone assigned to that channel. Only download and store videos you have permission to use, and follow the service's terms.

![Admin Channels showing viewer assignments, sync status, and indexed video counts](screenshots/channels.png)

## Watch and find videos

- **Library** contains videos ready to play. Filter by channel or part of a title. Sort **Continue watching** and **Latest videos** independently by last watched, upload date, or title. Latest videos also filters by watched, unwatched, or in progress.
- **Player** resumes from your account's saved position. **Speed** ranges from 0.25× to 2× and is remembered for you per channel.
- **Theater mode** enlarges the player without entering fullscreen. Use **Close player**, Escape, or click outside the player to return.

<img src="screenshots/kid.png" width="320" alt="A kid’s mobile Library showing two videos with saved playback positions">

### Browse older uploads

- **Discover** shows the Videos tab of your assigned channels, not Shorts, Live tabs, playlists, or recommendations. Pick a channel beside **Uploads** to switch immediately. Each page shows up to 24 uploads. Use **Previous**, **Next**, or **Go to page**. Across channels, results alternate by upload order because YouTube often omits dates.
- Choose **Download** to queue a video. You can browse partial results while indexing continues. Opening Discover queues missing indexes and refreshes ones older than 24 hours. **Retry failed channels** retries indexing, not video downloads.

![Discover showing which uploads are already in the Library and which are available to download](screenshots/discover.png)

### Cast to a TV

Open a downloaded video and choose **Cast** or **AirPlay** when offered. For native playback, choose **Prepare remote playback** first, then open the device picker. This keeps local playback uninterrupted until you choose to switch. Availability depends on the browser, receiver, and local device discovery.

- **Google Cast:** the player uses Google's Web Sender SDK and Default Media Receiver. It hands off the current position and play/pause state, then samples receiver progress while connected. The TV streams the MP4 directly from Algonope. You don't need to mirror the browser tab or install a custom TV app.
- **AirPlay and other remote playback:** the player uses the browser's native device picker. Algonope doesn't scan the network for TVs from the server.

For Chrome's Google Cast sender, use HTTPS with a certificate trusted by the browser and receiver. Both must resolve and reach the same hostname. The receiver fetches a temporary signed media URL directly; a browser-only SSH tunnel, `localhost`, or a private network the TV can't reach won't work. This also applies to receivers using Safari/AirPlay.

If you use a reverse proxy, preserve the full signed URL, byte ranges, and CORS headers. Don't put an extra login in front of receiver requests, cache their responses, or log signed paths or tokens. Never serve the raw media directory publicly.

## Manage downloads

The server runs two processes: **web** serves the interface and **worker** checks feeds, indexes channels, downloads videos, and publishes Jellyfin files. Both must be running. The first feed check queues up to three recent uploads. After that it queues newer uploads, not the full archive. **Sync now** requests a feed check; it doesn't reset failed downloads.

The **Download queue** at the top of Admin shows assigned work. **Waiting (total)** includes retries. The countdown tells you when a slot can start another attempt, not how long the current video will take. An idle worker checks for changes every 15 seconds.

| Status | What to do |
| --- | --- |
| Pending | Wait for a free slot. New requests have priority over retries. |
| Downloading | An attempt is running. Lowering concurrency won't interrupt it. |
| Retrying | An attempt failed but retries remain. The last error may still be visible. |
| Failed | Automatic attempts are exhausted. Choose **Retry download** in **Admin → Storage** or **Discover** to start a new retry budget. |
| Low disk space | Free space on the download filesystem. Disk and busy-extractor deferrals don't spend a retry. |

In **Admin → Settings**, set **Simultaneous downloads** (1–4, default 1) and **Cooldown (seconds)** (0–86,400). Changes apply without a restart, including to cooling slots. The default 900 seconds spaces attempts about 15 minutes apart per slot to limit requests to YouTube. It's a precaution, not a YouTube requirement. Zero disables the cooldown. The limit doesn't apply to channel lookups, feed checks, or indexing.

In **Admin → Storage**, choose videos individually or enter a count and choose **Preview oldest** to select by publish date. Review the selection and size before **Delete selected**. Deletion affects everyone, removes the Jellyfin export, and prevents the video being downloaded again. Removing a viewer is a better choice if you only want to change access.

## Install with Docker Compose

Run commands from this checkout. For a private Ubuntu server or DigitalOcean Droplet, use a supported Ubuntu release such as 24.04 LTS. Allow at least 4 GiB free for the first download with default settings, plus space for the library.

1. If using a separate disk or Jellyfin share, [configure the download location](#choose-a-download-location) **before** the first start. Otherwise the named Docker volume holds everything.
2. On Ubuntu, run `./setup.sh`. It uses `sudo` when needed, installs Docker Engine and the Compose plugin from Docker's Ubuntu repository if Compose is missing, enables Docker, and builds and starts both services. If Docker Compose is already installed, you can instead run `sudo docker compose up -d --build` directly.
3. Verify the installation on the server:

   ```sh
   sudo docker compose ps
   curl -fsS http://127.0.0.1:8080/health
   ```

   Expect both `web` and `worker` running and `{"ok":true}` from the web endpoint. The health check alone doesn't check the worker or YouTube.
4. Open <http://127.0.0.1:8080> on the server. For a remote server, run this on your own computer, substituting your SSH destination, then open the same URL locally:

   ```sh
   ssh -N -L 8080:127.0.0.1:8080 ubuntu@your-droplet
   ```

5. [Create the first admin](#set-up-your-family) before allowing other devices to connect.

### Private network access

The default listener is loopback only. Setup does **not** configure Tailscale, a firewall, DNS, HTTPS, or a reverse proxy. For direct private access, set `ALGONOPE_BIND` in the checkout's `.env` to an address already on the server, such as its LAN or Tailscale IP. Restrict access to trusted devices. Avoid binding to a public interface. HTTP doesn't encrypt passwords or video traffic.

For an HTTPS reverse proxy on the same server, keep the loopback bind and set `SECURE_COOKIE=1` once the HTTPS URL works. Use that URL to sign in; secure cookies won't work over ordinary LAN HTTP. For a separate proxy, bind to a private address it can reach. Apply `.env` changes with `sudo docker compose up -d --build`.

### Run locally without Docker

Install Python 3.12, FFmpeg with `ffprobe`, and Node.js 22 or newer. Node runs YouTube player JavaScript for yt-dlp; the frontend needs no build. Use two terminals in the checkout:

```sh
# Terminal 1: install dependencies and start the local web server
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python -m flask --app 'app:create_app()' run --port 8080
```

```sh
# Terminal 2: start the worker
. .venv/bin/activate
python worker.py
```

Open <http://127.0.0.1:8080>. Keep Flask's development server local. Native processes read exported environment variables, not Compose configuration. Use the same checkout, environment, and storage paths in both terminals and for `python jellyfin.py`.

## Configuration

Compose reads `.env` beside `compose.yaml`. Native installs use shell exports. Keep one worker per database. Use Admin for live changes to download concurrency and cooldown; the saved cooldown takes precedence over the environment default.

| Setting | Default | Scope and meaning |
| --- | --- | --- |
| `ALGONOPE_BIND` | `127.0.0.1` | Compose host address |
| `ALGONOPE_PORT` | `8080` | Compose host port |
| `SECURE_COOKIE` | `0` | Web: `1` for HTTPS-only session cookies |
| `DATA_DIR` | `./data` native, `/data` container | Database, session secret, locks, and default download root. Compose mounts a named volume here. |
| `DOWNLOAD_DIR` | Same as `DATA_DIR` | Shared download root. Compose requires the override below. |
| `WORKER_INTERVAL_SECONDS` | `900` | Initial cooldown per download slot, 0–86,400 seconds; set for both processes |
| `MAX_RETRIES` | `3` | Worker: extra attempts after the first failure; 3 means 4 total attempts, 0 means one attempt |
| `FEED_INTERVAL_SECONDS` | `3600` | Worker: seconds between automatic feed checks per channel |
| `MIN_FREE_BYTES` | `2147483648` | Worker: free-space reserve, plus 2 GiB staging headroom for each concurrent download |

### Choose a download location

Use a dedicated parent directory on a filesystem that supports hardlinks. Algonope writes private MP4s and temporary downloads under `media/` and a separate Shows library under `jellyfin/`. Both directories must be on the same filesystem. Share only `jellyfin/` with Jellyfin. The database and login secret stay in `DATA_DIR`.

**Native:** export `DOWNLOAD_DIR=/srv/algonope` for both processes and the export command. The app needs write access. Give Jellyfin read and directory traversal access to the export.

**Compose:** containers run as UID/GID `10001:10001`. Create the dedicated host directory first:

```sh
sudo install -d -o 10001 -g 10001 -m 0750 /srv/algonope
```

Add both lines to `.env` on the Linux host:

```dotenv
COMPOSE_FILE=compose.yaml:compose.downloads.yaml
DOWNLOAD_DIR=/srv/algonope
```

Compose mounts that directory at `/downloads` in both services, retaining `/data` for private state. Check the configuration with `sudo docker compose config --quiet` before starting.

**Moving an existing library:** changing the setting doesn't move files. Back up first and stop both processes. Copy `media/` and `jellyfin/` together, preserving ownership and hardlinks, for example `sudo rsync -aH /old/root/media /old/root/jellyfin /srv/algonope/`. To locate an old Docker volume, [find its name](#use-the-default-docker-volume), then run `sudo docker volume inspect --format '{{.Mountpoint}}' VOLUME_NAME` on the Docker host. Apply the new configuration, restart both services, verify playback and rescan Jellyfin before removing the old copy.

## Connect Jellyfin

Jellyfin is optional. Each channel becomes a show, with a season per UTC upload year (0 for unknown dates). Episode numbers are reserved before export and may have gaps. Later backfills and deletions don't renumber other episodes. The export includes locked NFO metadata, hardlinked MP4s, and thumbnails, posters, and fanart when available. Hardlinks don't double the video storage.

**Access is separate.** Jellyfin sees all exported channels regardless of Algonope assignments. Restrict access in Jellyfin. Watch history, playback speed, and users don't sync between the two services.

1. After the first download, expose the `jellyfin/` directory read-only. With the custom path above, mount `/srv/algonope/jellyfin:/media/algonope:ro` in Jellyfin. For a native server, point directly at `/srv/algonope/jellyfin`. For the default named volume, use the instructions below.
2. In Jellyfin, add a **Shows** library pointing to `/media/algonope` or your chosen path. Use local NFOs and artwork. Disable online metadata downloaders for this library to avoid unrelated TV matches, and leave writing metadata and artwork to media folders disabled.
3. Run **Scan All Libraries**. Enable real-time monitoring if supported or schedule scans. Delete videos through Algonope, not by removing files on disk.

New downloads export automatically. To repair existing exports or upgrade old date-only filenames, run `sudo docker compose exec worker python jellyfin.py` (native: `python jellyfin.py`), then rescan. The first upgrade changes paths, so Jellyfin may treat old entries as new. Algonope watch progress is unaffected.

### Use the default Docker volume

On the same Docker host, find the actual volume name from the Algonope checkout with the web container created:

```sh
sudo docker inspect --format '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Name}}{{end}}{{end}}' \
  "$(sudo docker compose ps -aq web)"
```

Set `ALGONOPE_DATA_VOLUME` in the **Jellyfin** checkout's `.env` to the returned name. With Docker Engine and Compose versions that support volume subpaths, merge this into Jellyfin's Compose file, keeping its other mounts:

```yaml
services:
  jellyfin:
    volumes:
      - type: volume
        source: algonope-export
        target: /media/algonope
        read_only: true
        volume:
          subpath: jellyfin

volumes:
  algonope-export:
    external: true
    name: "${ALGONOPE_DATA_VOLUME:?Set this to the Algonope Docker volume name}"
```

For a different host, share only the export subtree through a private, read-only filesystem share. Never expose the whole `/data` volume.

## Updates and backups

- **Update:** back up, update the checkout, then rerun `./setup.sh` or `sudo docker compose up -d --build`. Confirm both services are running and a saved video plays.
- **Back up:** stop both processes (`sudo docker compose stop`), then back up the entire data volume and any separate download root, preserving hardlinks. Protect the database, session secret, and `.env`. Restart with `sudo docker compose up -d`. **`docker compose down -v` deletes the named volume**, including accounts and watch history.
- **Restore:** with both services stopped, restore the matching data and download directories and ownership. Start both services, check playback and the queue, and repair Jellyfin exports if needed.

## Troubleshooting

| Symptom | Check first |
| --- | --- |
| Library empty | Confirm your own account is assigned, then check **Sync status** and the queue. Discover can have many indexed entries while no downloads are ready. |
| Queue looks stuck | Look at the countdown, active slots and disk warning. Check `sudo docker compose ps` and the worker log. A successful `/health` response only proves web availability. |
| “YouTube is busy” | Another lookup or recovery operation may hold a local lock. Wait briefly and retry. This message alone doesn't establish a YouTube rate limit. |
| A video repeatedly fails | Check the saved error and worker diagnostics. YouTube can reject datacenter IPs, restrict videos, or change its player. The downloader requests compatible H.264/AAC MP4 up to 720p with a 512 MiB per-stream limit. A long upload may exceed it; an exit code alone doesn't establish the cause. |
| Jellyfin misses a video | Verify it's ready in Algonope, check the read-only mount and hardlink support, repair exports, then rescan. |
| Cast is unavailable | Check [receiver reachability and HTTPS](#cast-to-a-tv), not just whether the video plays on your phone. |

Use `sudo docker compose logs --tail=100 web worker` or the native process logs. For web errors, match the request ID from the browser console or `X-Request-ID` response header with the server log. For worker failures, look for the operation, stage, cause, and attempt count. Redact private details, cookies, and signed URLs before sharing diagnostics.

Algonope doesn't use Google login or cookies. Don't add personal cookies. If a player change breaks extraction, check the yt-dlp pin in `requirements.txt` and rebuild after updating it. Updating yt-dlp won't necessarily fix an IP block.
