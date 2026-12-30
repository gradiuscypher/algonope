CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('admin', 'kid')),
    version INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS channels (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    youtube_id TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    last_sync INTEGER NOT NULL DEFAULT 0,
    error TEXT
);

CREATE TABLE IF NOT EXISTS access (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
    PRIMARY KEY (user_id, channel_id)
);

CREATE INDEX IF NOT EXISTS access_channel ON access(channel_id);

CREATE TABLE IF NOT EXISTS channel_preferences (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
    playback_rate REAL NOT NULL CHECK (playback_rate BETWEEN 0.25 AND 2),
    PRIMARY KEY (user_id, channel_id)
);

CREATE INDEX IF NOT EXISTS channel_preferences_channel ON channel_preferences(channel_id);

CREATE TABLE IF NOT EXISTS videos (
    id TEXT PRIMARY KEY NOT NULL,
    channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    published INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'ready', 'failed', 'deleted', 'downloading')),
    bytes INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    attempts INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS videos_channel_status ON videos(channel_id, status, published DESC);

CREATE TABLE IF NOT EXISTS jellyfin_episodes (
    video_id TEXT PRIMARY KEY REFERENCES videos(id) ON DELETE CASCADE,
    channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
    season INTEGER NOT NULL,
    episode INTEGER NOT NULL,
    UNIQUE(channel_id, season, episode)
);

CREATE TABLE IF NOT EXISTS manual_uploads (
    video_id TEXT PRIMARY KEY NOT NULL REFERENCES videos(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS catalog_jobs (
    channel_id INTEGER PRIMARY KEY REFERENCES channels(id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'ready', 'failed')),
    updated INTEGER NOT NULL,
    error TEXT
);

CREATE TABLE IF NOT EXISTS catalog (
    channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
    video_id TEXT NOT NULL,
    title TEXT NOT NULL,
    published INTEGER NOT NULL,
    position INTEGER NOT NULL,
    PRIMARY KEY (channel_id, video_id)
);

CREATE TABLE IF NOT EXISTS progress (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    video_id TEXT NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
    position REAL NOT NULL DEFAULT 0,
    duration REAL NOT NULL DEFAULT 0,
    watched INTEGER NOT NULL DEFAULT 0 CHECK (watched IN (0, 1)),
    updated INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, video_id)
);

CREATE INDEX IF NOT EXISTS progress_video ON progress(video_id);

CREATE TABLE IF NOT EXISTS login_limits (
    address TEXT PRIMARY KEY NOT NULL,
    expires INTEGER NOT NULL,
    attempts INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS login_limits_expiry ON login_limits(expires);

CREATE TABLE IF NOT EXISTS settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    max_downloads INTEGER NOT NULL CHECK (
        typeof(max_downloads) = 'integer' AND max_downloads BETWEEN 1 AND 4
    ),
    cooldown_seconds INTEGER CHECK (cooldown_seconds BETWEEN 0 AND 86400)
);

INSERT INTO settings (id, max_downloads) VALUES (1, 1) ON CONFLICT(id) DO NOTHING;

CREATE TABLE IF NOT EXISTS download_slots (
    slot INTEGER PRIMARY KEY,
    finished_at REAL NOT NULL,
    busy INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS download_active (
    slot INTEGER PRIMARY KEY,
    video_id TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS download_blocked (
    id INTEGER PRIMARY KEY CHECK (id = 1)
);

CREATE VIEW IF NOT EXISTS download_states AS
SELECT *, CASE WHEN status = 'pending' AND attempts > 0 THEN 'retrying'
               ELSE status END AS display_status
FROM videos;
