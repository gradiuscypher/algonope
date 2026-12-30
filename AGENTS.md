# Algonope

Private family YouTube library. Start with [README.md](README.md) for user-facing steps and configuration. Use the labels from the running interface. Separate what the code supports, what this installation has enabled, and what you've actually verified. A question about a feature isn't authorization to change a deployment.

## Identify the installation first

- **Compose:** check `docker compose ps` and `docker compose config --quiet` from the deployed checkout. See [installation](README.md#install-with-docker-compose) for bootstrap, network binding, and updates. `setup.sh` installs system packages and starts services; it isn't a diagnostic. Inspect only the specific settings or mount destinations needed, not complete environment dumps.
- **Native:** identify how web and worker were launched, their working directories, and the effective data and download roots. Relative paths depend on the working directory. On the development host, check `systemctl --user is-active algonope-web algonope-lan algonope-worker` for the local preview. These user units are not part of the Compose installation. Don't assume a past preview URL is live.
- **Configuration:** use [the settings table](README.md#configuration). Prefer Admin → Settings for live concurrency and cooldown changes. The saved cooldown overrides `WORKER_INTERVAL_SECONDS`; changing `.env` alone won't override a saved value or recreate containers. Keep web and worker on the same database and download root. Run one worker per database. Check for active downloads before an authorized restart.

## Answer from the right evidence

| Question | Where to look |
| --- | --- |
| Why can't a viewer see a video? | `auth.py`, `channels.py`, `library.py`. Check assignment for that user, even an admin, then ready state and Library filters. Channel access, not role, grants viewing. |
| Did this channel sync or index? | `worker.py` handles recent RSS uploads. `catalog_index.py`, `youtube_catalog.py`, and `discovery.py` handle the searchable catalog and manual requests. Sync, index, and media download are separate jobs. A count of indexed titles isn't a count of files. |
| Is the queue stuck? | Start with [queue states](README.md#manage-downloads), then `settings.py` (`/api/queue`), `worker.py`, and worker logs. Check slot availability, cooling deadlines, free space, assigned work, and attempts. Zero attempts means no consumed attempt, not a failed extraction. A generic extractor exit doesn't prove a size limit, IP block, or bad video. |
| How do I retry? | `schema.sql` projects pending rows with prior attempts as `retrying` in `download_states`. `MAX_RETRIES` excludes the first attempt. Failed is terminal until an explicit retry in Storage or Discover. Sync doesn't reset attempts. Use supported controls, not SQL updates. |
| Does casting work? | [Casting requirements](README.md#cast-to-a-tv), `static/cast.js` (`startGoogle`, native picker), `static/library.js`, and `library.py` (`cast`, `cast_stream`). Google Cast uses an in-player Web Sender and Google's default receiver, not tab mirroring. AirPlay/Remote Playback use native pickers. Distinguish sender discovery from receiver access to the signed stream. A working local player or API test isn't proof of TV playback. |
| Where are files and metadata? | [Download location](README.md#choose-a-download-location), [Jellyfin](README.md#connect-jellyfin), `db.py`, `jellyfin.py`, `artwork.py`. Check the actual mount, matching MP4/NFO and artwork, then the Jellyfin scan. Episode numbers are stored per channel and season. Export success doesn't prove Jellyfin imported a video. Watch state and permissions are independent. |

## Diagnose safely

1. Check `/health` for web availability and the worker separately. For Compose use `docker compose logs --since=15m web worker`. For native user units, filter the journal by `_SYSTEMD_USER_UNIT` and `_UID` if `journalctl --user` is empty. Match request IDs or worker events within a narrow UTC window. On managed hosts follow the local logging instructions; distinguish journal evidence from confirmed forwarding.
2. Prefer the UI or authorized APIs. If queue state is ambiguous, open the actual `app.db` read-only, not via app startup (which runs migrations). For example: `SELECT display_status, attempts, COUNT(*) FROM download_states GROUP BY display_status, attempts;`. This includes unassigned channels; the Admin queue excludes them. Don't expose usernames, viewing history, titles, cookies, `.secret-key`, signed media URLs, or raw logs in reports.
3. Before moving files, follow the stopped-service backup and migration procedure in the README. Preserve hardlinks. Changing `DOWNLOAD_DIR` doesn't move existing files. Only share the `jellyfin/` subtree read-only. `python jellyfin.py` writes metadata and can rename exports; don't run it merely to inspect them. Never discard the volume to repair a queue.

## Verify changes

- Use Python 3.12 and `requirements.txt`. For targeted checks run, for example, `python -m unittest tests.test_worker tests.test_concurrency tests.test_settings` for scheduling, `tests.test_discovery tests.test_catalog_index` for indexing, or `tests.test_jellyfin tests.test_app` for publication and playback. Include affected callers. Use temporary data and download directories for manual tests, never the family library.
- Check changed browser modules with `node --check` and exercise the real flow by keyboard at phone, desktop, and wide widths in both themes. For casting, report the receiver/browser actually tested and whether handoff, seeking, and resume worked. If no device was available, say so.
- Validate both Compose configurations for mount changes. An authorized rollout is complete when web responds, the worker is active, and the affected operation works against the intended storage. Report any unverified external dependency separately.
