-- ============================================================
-- ReTube Musical Cloud — Turso Database Schema
-- ============================================================
-- Центральная БД для аккаунтов, профилей и дружб.
-- Все данные персистентны и не зависят от локального хранилища.
-- ============================================================

-- Пользователи: профиль + библиотека в одной таблице.
-- При 9GB лимите и ~20KB на пользователя = ~450 000 аккаунтов.
CREATE TABLE IF NOT EXISTS users (
  uid             TEXT PRIMARY KEY,                                    -- rtm_xxxxxxxxxxxx
  google_uid      TEXT UNIQUE,                                         -- SHA-256 хеш Google аккаунта
  google_handle   TEXT    DEFAULT '',                                   -- @channel_handle
  auth_token      TEXT    NOT NULL,                                     -- 64-hex секретный токен
  name            TEXT    NOT NULL DEFAULT 'Guest',
  avatar_url      TEXT    DEFAULT '',
  status          TEXT    DEFAULT 'Listening on ReTube Musical 2007!',
  bio             TEXT    DEFAULT 'Music is life // ReTube 2007',
  mood            TEXT    DEFAULT 'Frutiger Aero',
  theme           INTEGER DEFAULT 0,
  frame           TEXT    DEFAULT 'aero',
  banner          TEXT    DEFAULT 'aero',
  stickers        TEXT    DEFAULT '[]',                                 -- JSON array
  plays_count     INTEGER DEFAULT 0,
  top5            TEXT    DEFAULT '[]',                                 -- JSON array (top 5 tracks)
  now_playing     TEXT    DEFAULT NULL,                                 -- JSON object or null
  liked           TEXT    DEFAULT '[]',                                 -- JSON array (liked songs)
  playlists       TEXT    DEFAULT '{}',                                 -- JSON object (playlists)
  history         TEXT    DEFAULT '[]',                                 -- JSON array (play history)
  created_at      TEXT    NOT NULL,
  updated_at      TEXT    NOT NULL
);

-- Дружбы: ЦЕНТРАЛЬНАЯ таблица, решающая проблему асимметрии.
-- Если A добавляет B → запись (A, B, pending).
-- Если B тоже добавляет A → статус становится accepted.
-- Удаление с любой стороны → удаляет для обоих.
CREATE TABLE IF NOT EXISTS friendships (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  requester_uid   TEXT    NOT NULL,                                     -- кто отправил запрос
  target_uid      TEXT    NOT NULL,                                     -- кому отправлен
  status          TEXT    NOT NULL DEFAULT 'pending',                   -- pending | accepted
  created_at      TEXT    NOT NULL,
  updated_at      TEXT    NOT NULL,
  UNIQUE(requester_uid, target_uid),
  FOREIGN KEY (requester_uid) REFERENCES users(uid) ON DELETE CASCADE,
  FOREIGN KEY (target_uid) REFERENCES users(uid) ON DELETE CASCADE
);

-- Индексы для быстрых выборок
CREATE INDEX IF NOT EXISTS idx_users_google      ON users(google_uid);
CREATE INDEX IF NOT EXISTS idx_users_token       ON users(auth_token);
CREATE INDEX IF NOT EXISTS idx_friends_target    ON friendships(target_uid, status);
CREATE INDEX IF NOT EXISTS idx_friends_requester ON friendships(requester_uid, status);

CREATE UNIQUE INDEX IF NOT EXISTS idx_users_tag ON users(LOWER(tag)) WHERE tag != '';


CREATE TABLE IF NOT EXISTS track_reactions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  video_id TEXT NOT NULL,
  author_uid TEXT NOT NULL,
  time_sec INTEGER NOT NULL,
  text TEXT NOT NULL,
  created_at TEXT NOT NULL,
  FOREIGN KEY (author_uid) REFERENCES users(uid) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_reactions_video ON track_reactions(video_id, author_uid);
