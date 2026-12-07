// ============================================================
// ReTube Musical Cloud API — Cloudflare Worker + Turso
// ============================================================
// Центральный бэкенд для аккаунтов, профилей и дружб.
// Решает проблемы:
//   1) Потеря аккаунта при сбое локального хранилища
//   2) Асимметрия друзей (A видит B, но B не видит A)
//   3) Зависимость от MQTT retained messages
// ============================================================

// Zero-dependency Turso HTTP API client (replaces @libsql/client/web)
function createClient({ url, authToken }) {
  const endpoint = url.replace(/^libsql:\/\//, "https://").replace(/\/$/, "") + "/v2/pipeline";
  const encodeArg = (v) => {
    if (v === null || v === undefined) return { type: "null" };
    if (typeof v === "number") {
      return Number.isInteger(v) ? { type: "integer", value: String(v) } : { type: "float", value: v };
    }
    if (typeof v === "boolean") return { type: "integer", value: v ? "1" : "0" };
    return { type: "text", value: String(v) };
  };
  return {
    async execute(input) {
      const sql = typeof input === "string" ? input : input.sql;
      const args = (typeof input === "string" ? [] : (input.args || [])).map(encodeArg);
      const res = await fetch(endpoint, {
        method: "POST",
        headers: {
          "Authorization": `Bearer ${authToken}`,
          "Content-Type": "application/json",
        },
        body: JSON.stringify({
          requests: [
            { type: "execute", stmt: { sql, args } },
            { type: "close" },
          ],
        }),
      });
      if (!res.ok) throw new Error(`Turso HTTP ${res.status}: ${await res.text()}`);
      const data = await res.json();
      const first = data.results && data.results[0];
      if (!first || first.type === "error") {
        throw new Error((first && first.error && first.error.message) || "Turso query error");
      }
      const r = first.response.result;
      const cols = (r.cols || []).map(c => c.name);
      const rows = (r.rows || []).map(row => {
        const obj = {};
        cols.forEach((name, i) => {
          const cell = row[i];
          if (!cell || cell.type === "null") obj[name] = null;
          else if (cell.type === "integer" || cell.type === "float") obj[name] = Number(cell.value);
          else obj[name] = cell.value;
        });
        return obj;
      });
      return { rows, rowsAffected: r.affected_row_count || 0 };
    },
  };
}

// ── Helpers ──────────────────────────────────────────────────

const CORS_HEADERS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers": "Content-Type, Authorization",
  "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
  "Access-Control-Max-Age": "86400",
};

function json(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json", ...CORS_HEADERS },
  });
}

function generateToken() {
  const bytes = new Uint8Array(32);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

function generateUid() {
  return "rtm_" + generateToken().slice(0, 12);
}

function now() {
  return new Date().toISOString();
}

/** Извлечь пользователя из Bearer-токена */
async function authenticate(db, request) {
  const h = request.headers.get("Authorization");
  if (!h || !h.startsWith("Bearer ")) return null;
  const token = h.slice(7).trim();
  if (!token || token.length < 16) return null;
  const result = await db.execute({
    sql: "SELECT * FROM users WHERE auth_token = ?",
    args: [token],
  });
  return result.rows[0] || null;
}

/** Безопасно спарсить JSON-строку из SQLite-поля */
function safeJson(val, fallback) {
  if (val == null || val === "") return fallback;
  try {
    return JSON.parse(val);
  } catch {
    return fallback;
  }
}

/** Формат публичного профиля (то, что видят друзья) */
function formatPublicProfile(row) {
  return {
    uid: row.uid,
    name: row.custom_name || row.name,
    google_name: row.name,
    custom_name: row.custom_name || "",
    tag: row.tag || "",
    handle: row.tag ? "#" + row.tag : (row.google_handle || "@" + row.uid),
    avatar: row.avatar_url || "",
    status: row.status,
    bio: row.bio,
    mood: row.mood,
    theme: row.theme,
    frame: row.frame,
    banner: row.banner,
    stickers: safeJson(row.stickers, []),
    plays_count: row.plays_count || 0,
    top5: safeJson(row.top5, []),
    now_playing: safeJson(row.now_playing, null),
    updated_at: row.updated_at,
  };
}

// ── Route matcher ────────────────────────────────────────────

function matchRoute(method, path, pattern) {
  if (method !== pattern.method) return null;
  const patParts = pattern.path.split("/");
  const urlParts = path.split("/");
  if (patParts.length !== urlParts.length) return null;
  const params = {};
  for (let i = 0; i < patParts.length; i++) {
    if (patParts[i].startsWith(":")) {
      params[patParts[i].slice(1)] = decodeURIComponent(urlParts[i]);
    } else if (patParts[i] !== urlParts[i]) {
      return null;
    }
  }
  return params;
}

// ── API Handlers ─────────────────────────────────────────────

/**
 * POST /auth/sync
 * Единый вход: регистрация или логин по google_uid.
 * Если аккаунт существует — возвращает всё (профиль, библиотеку, друзей).
 * Если нет — создаёт и возвращает.
 * Также принимает необязательные поля для обновления (name, avatar).
 */
async function authSync(db, request) {
  const body = await request.json().catch(() => ({}));
  const { google_uid, google_handle, name, avatar_url } = body;

  if (!google_uid || typeof google_uid !== "string" || google_uid.length < 8) {
    return json({ error: "Valid google_uid is required" }, 400);
  }

  const ts = now();

  // Ищем существующего пользователя
  let result = await db.execute({
    sql: "SELECT * FROM users WHERE google_uid = ?",
    args: [google_uid],
  });
  let user = result.rows[0];

  if (user) {
    // Обновляем имя / аватар если пришли новые данные
    const updates = [];
    const args = [];
    if (name && name !== user.name) {
      updates.push("name = ?");
      args.push(name);
    }
    const existingIsCustom = Boolean(user.avatar_url && !user.avatar_url.includes("googleusercontent.com"));
    const incomingIsGoogle = Boolean(avatar_url && avatar_url.includes("googleusercontent.com"));
    if (avatar_url && avatar_url !== user.avatar_url && !(existingIsCustom && incomingIsGoogle)) {
      updates.push("avatar_url = ?");
      args.push(avatar_url);
    }
    if (google_handle && google_handle !== user.google_handle) {
      updates.push("google_handle = ?");
      args.push(google_handle);
    }
    if (updates.length) {
      updates.push("updated_at = ?");
      args.push(ts);
      args.push(user.uid);
      await db.execute({
        sql: `UPDATE users SET ${updates.join(", ")} WHERE uid = ?`,
        args,
      });
      result = await db.execute({
        sql: "SELECT * FROM users WHERE uid = ?",
        args: [user.uid],
      });
      user = result.rows[0];
    }
  } else {
    // Новый пользователь
    const uid = generateUid();
    const token = generateToken();
    await db.execute({
      sql: `INSERT INTO users (uid, google_uid, google_handle, auth_token, name, avatar_url, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)`,
      args: [
        uid,
        google_uid,
        google_handle || "",
        token,
        name || "Guest",
        avatar_url || "",
        ts,
        ts,
      ],
    });
    result = await db.execute({
      sql: "SELECT * FROM users WHERE uid = ?",
      args: [uid],
    });
    user = result.rows[0];
  }

  // Получаем друзей
  const friends = await getFriendsWithProfiles(db, user.uid);

  return json({
    ok: true,
    uid: user.uid,
    token: user.auth_token,
    code: "RTM:" + user.uid,
    profile: formatPublicProfile(user),
    library: {
      liked: safeJson(user.liked, []),
      playlists: safeJson(user.playlists, {}),
      history: safeJson(user.history, []),
      plays_count: user.plays_count || 0,
    },
    friends,
  });
}

/**
 * GET /profile/:uid
 * Публичный профиль пользователя (для просмотра друзьями).
 */
async function getProfile(db, _request, params) {
  const { uid } = params;
  const result = await db.execute({
    sql: "SELECT * FROM users WHERE uid = ?",
    args: [uid],
  });
  const user = result.rows[0];
  if (!user) return json({ error: "User not found" }, 404);
  return json({ ok: true, profile: formatPublicProfile(user) });
}

/**
 * PUT /profile
 * Обновить собственный профиль (декорации, статус, био и т.д.)
 */
async function updateProfile(db, request) {
  const user = await authenticate(db, request);
  if (!user) return json({ error: "Unauthorized" }, 401);

  const body = await request.json().catch(() => ({}));
  const allowedFields = [
    "status", "bio", "mood", "theme", "frame", "banner",
    "stickers", "plays_count", "top5", "now_playing",
    "name", "custom_name", "tag", "avatar_url",
  ];
  if (body.tag !== undefined) {
    const cleanTag = String(body.tag || "").replace(/^#/, "").trim();
    if (cleanTag) {
      if (!/^[a-zA-Z0-9_]{3,20}$/.test(cleanTag)) {
        return json({ error: "Tag must be 3-20 chars (letters, numbers, _)" }, 400);
      }
      const taken = await db.execute({
        sql: "SELECT uid FROM users WHERE LOWER(tag) = LOWER(?) AND uid != ?",
        args: [cleanTag, user.uid],
      });
      if (taken.rows.length) {
        return json({ error: "Tag #" + cleanTag + " is already taken" }, 409);
      }
    }
    body.tag = cleanTag;
  }

  const updates = [];
  const args = [];

  for (const field of allowedFields) {
    if (body[field] !== undefined) {
      updates.push(`${field} = ?`);
      const val = body[field];
      // JSON-поля сериализуем
      if (["stickers", "top5", "now_playing"].includes(field) && typeof val !== "string") {
        args.push(JSON.stringify(val));
      } else {
        args.push(val);
      }
    }
  }

  if (!updates.length) {
    return json({ ok: true, profile: formatPublicProfile(user) });
  }

  updates.push("updated_at = ?");
  args.push(now());
  args.push(user.uid);

  await db.execute({
    sql: `UPDATE users SET ${updates.join(", ")} WHERE uid = ?`,
    args,
  });

  const result = await db.execute({
    sql: "SELECT * FROM users WHERE uid = ?",
    args: [user.uid],
  });
  return json({ ok: true, profile: formatPublicProfile(result.rows[0]) });
}

/**
 * GET /me/library
 * Получить собственную библиотеку (liked, playlists, history).
 */
async function getLibrary(db, request) {
  const user = await authenticate(db, request);
  if (!user) return json({ error: "Unauthorized" }, 401);

  return json({
    ok: true,
    library: {
      liked: safeJson(user.liked, []),
      playlists: safeJson(user.playlists, {}),
      history: safeJson(user.history, []),
      plays_count: user.plays_count || 0,
    },
  });
}

/**
 * PUT /me/library
 * Обновить библиотеку. Поддерживает частичное обновление.
 */
async function updateLibrary(db, request) {
  const user = await authenticate(db, request);
  if (!user) return json({ error: "Unauthorized" }, 401);

  const body = await request.json().catch(() => ({}));
  const updates = [];
  const args = [];

  if (body.liked !== undefined) {
    updates.push("liked = ?");
    args.push(JSON.stringify(body.liked));
  }
  if (body.playlists !== undefined) {
    updates.push("playlists = ?");
    args.push(JSON.stringify(body.playlists));
  }
  if (body.history !== undefined) {
    updates.push("history = ?");
    args.push(JSON.stringify(body.history));
  }
  if (body.plays_count !== undefined) {
    updates.push("plays_count = MAX(plays_count, ?)");
    args.push(body.plays_count);
  }

  if (!updates.length) return json({ ok: true });

  updates.push("updated_at = ?");
  args.push(now());
  args.push(user.uid);

  await db.execute({
    sql: `UPDATE users SET ${updates.join(", ")} WHERE uid = ?`,
    args,
  });
  return json({ ok: true });
}

/**
 * GET /me/full
 * Получить всё: профиль + библиотеку + друзей.
 * Используется при старте приложения для полного восстановления.
 */
async function getFullState(db, request) {
  const user = await authenticate(db, request);
  if (!user) return json({ error: "Unauthorized" }, 401);

  const friends = await getFriendsWithProfiles(db, user.uid);

  return json({
    ok: true,
    uid: user.uid,
    code: "RTM:" + user.uid,
    profile: formatPublicProfile(user),
    library: {
      liked: safeJson(user.liked, []),
      playlists: safeJson(user.playlists, {}),
      history: safeJson(user.history, []),
      plays_count: user.plays_count || 0,
    },
    friends,
  });
}

// ── Friends ──────────────────────────────────────────────────

/**
 * Получить друзей с профилями.
 * Возвращает единый список: accepted друзья + pending запросы.
 */
async function getFriendsWithProfiles(db, uid) {
  // Все дружбы, где мы участвуем
  const result = await db.execute({
    sql: `SELECT f.id AS friendship_id, f.requester_uid, f.target_uid, f.status AS friendship_status,
            u.uid AS friend_uid, u.name, u.custom_name, u.tag, u.google_handle, u.avatar_url,
            u.status AS user_status, u.bio, u.mood, u.theme, u.frame, u.banner,
            u.stickers, u.plays_count, u.top5, u.now_playing, u.updated_at AS user_updated_at
          FROM friendships f
          JOIN users u ON u.uid = CASE 
            WHEN f.requester_uid = ? THEN f.target_uid 
            ELSE f.requester_uid 
          END
          WHERE (f.requester_uid = ? OR f.target_uid = ?)
          ORDER BY f.status ASC, f.updated_at DESC`,
    args: [uid, uid, uid],
  });

  return result.rows.map((row) => ({
    id: row.friend_uid,
    code: "RTM:" + row.friend_uid,
    pending: row.friendship_status === "pending",
    friendship_status: row.friendship_status,
    // pending_incoming — кто-то добавил нас, а мы ещё не приняли
    pending_incoming: row.friendship_status === "pending" && row.target_uid === uid,
    // pending_outgoing — мы добавили кого-то, он ещё не принял
    pending_outgoing: row.friendship_status === "pending" && row.requester_uid === uid,
    cached: {
      uid: row.friend_uid,
      name: row.custom_name || row.name,
      tag: row.tag || "",
      handle: row.tag ? "#" + row.tag : (row.google_handle || "@" + row.friend_uid),
      avatar: row.avatar_url || "",
      status: row.user_status || "",
      bio: row.bio,
      mood: row.mood,
      theme: row.theme,
      frame: row.frame,
      banner: row.banner,
      stickers: safeJson(row.stickers, []),
      plays_count: row.plays_count || 0,
      top5: safeJson(row.top5, []),
      now_playing: safeJson(row.now_playing, null),
      updated_at: row.user_updated_at,
    },
  }));
}

/**
 * POST /friends/add
 * Добавить друга по uid или RTM-коду.
 * Если уже есть встречный pending-запрос — автоматически принять.
 */
async function addFriend(db, request) {
  const user = await authenticate(db, request);
  if (!user) return json({ error: "Unauthorized" }, 401);

  const body = await request.json().catch(() => ({}));
  let rawInput = (body.uid || body.code || body.tag || "").trim();
  let targetUid = rawInput.replace(/^RTM:/i, "").trim();

  if (rawInput.startsWith("#") || !targetUid.startsWith("rtm_")) {
    const cleanTag = rawInput.replace(/^#/, "").trim();
    if (!cleanTag) return json({ error: "Enter a #Tag or RTM code" }, 400);
    const byTag = await db.execute({
      sql: "SELECT uid FROM users WHERE LOWER(tag) = LOWER(?)",
      args: [cleanTag],
    });
    if (!byTag.rows.length) {
      return json({ error: "User #" + cleanTag + " not found" }, 404);
    }
    targetUid = byTag.rows[0].uid;
  }
  if (targetUid === user.uid) {
    return json({ error: "Cannot add yourself" }, 400);
  }

  // Проверяем что целевой пользователь существует
  const targetResult = await db.execute({
    sql: "SELECT uid FROM users WHERE uid = ?",
    args: [targetUid],
  });
  if (!targetResult.rows.length) {
    return json({ error: "User not found. They need to open the app first." }, 404);
  }

  const ts = now();

  // Проверяем существующую дружбу
  const existing = await db.execute({
    sql: `SELECT * FROM friendships 
          WHERE (requester_uid = ? AND target_uid = ?) 
             OR (requester_uid = ? AND target_uid = ?)`,
    args: [user.uid, targetUid, targetUid, user.uid],
  });

  if (existing.rows.length) {
    const row = existing.rows[0];
    if (row.status === "accepted") {
      return json({ ok: true, id: targetUid, status: "already_friends" });
    }
    // Есть pending запрос
    if (row.requester_uid === targetUid && row.status === "pending") {
      // Встречный запрос — автоматически принимаем!
      await db.execute({
        sql: "UPDATE friendships SET status = 'accepted', updated_at = ? WHERE id = ?",
        args: [ts, row.id],
      });
      return json({ ok: true, id: targetUid, status: "accepted" });
    }
    // Мы уже отправляли запрос
    return json({ ok: true, id: targetUid, status: "pending" });
  }

  // Создаём новый запрос дружбы
  await db.execute({
    sql: `INSERT INTO friendships (requester_uid, target_uid, status, created_at, updated_at)
          VALUES (?, ?, 'pending', ?, ?)`,
    args: [user.uid, targetUid, ts, ts],
  });

  return json({ ok: true, id: targetUid, status: "pending" });
}

/**
 * POST /friends/accept
 * Принять входящий запрос дружбы.
 */
async function acceptFriend(db, request) {
  const user = await authenticate(db, request);
  if (!user) return json({ error: "Unauthorized" }, 401);

  const body = await request.json().catch(() => ({}));
  const requesterUid = (body.uid || "").trim();
  if (!requesterUid) return json({ error: "uid required" }, 400);

  const result = await db.execute({
    sql: `UPDATE friendships SET status = 'accepted', updated_at = ?
          WHERE requester_uid = ? AND target_uid = ? AND status = 'pending'`,
    args: [now(), requesterUid, user.uid],
  });

  if (result.rowsAffected === 0) {
    return json({ error: "No pending request from this user" }, 404);
  }

  return json({ ok: true });
}

/**
 * DELETE /friends/:uid
 * Удалить друга. Удаляется для обоих сторон.
 */
async function removeFriend(db, request, params) {
  const user = await authenticate(db, request);
  if (!user) return json({ error: "Unauthorized" }, 401);

  const friendUid = params.uid;
  await db.execute({
    sql: `DELETE FROM friendships 
          WHERE (requester_uid = ? AND target_uid = ?)
             OR (requester_uid = ? AND target_uid = ?)`,
    args: [user.uid, friendUid, friendUid, user.uid],
  });

  return json({ ok: true });
}

/**
 * GET /friends
 * Список друзей с полными профилями.
 */
async function listFriends(db, request) {
  const user = await authenticate(db, request);
  if (!user) return json({ error: "Unauthorized" }, 401);

  const friends = await getFriendsWithProfiles(db, user.uid);
  return json({ ok: true, friends });
}


async function checkTag(db, request) {
  const url = new URL(request.url);
  const raw = (url.searchParams.get("tag") || "").replace(/^#/, "").trim();
  if (!/^[a-zA-Z0-9_]{3,20}$/.test(raw)) {
    return json({ ok: true, available: false, reason: "Use 3-20 letters, numbers or _" });
  }
  const me = await authenticate(db, request);
  const res = await db.execute({
    sql: "SELECT uid FROM users WHERE LOWER(tag) = LOWER(?)",
    args: [raw],
  });
  const takenByOther = res.rows.length > 0 && (!me || res.rows[0].uid !== me.uid);
  return json({ ok: true, tag: raw, available: !takenByOther });
}

// ── Track Timecode Reactions ─────────────────────────────────

let _reactionsTableReady = false;
async function ensureReactionsTable(db) {
  if (_reactionsTableReady) return;
  await db.execute(`
    CREATE TABLE IF NOT EXISTS track_reactions (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      video_id TEXT NOT NULL,
      author_uid TEXT NOT NULL,
      time_sec INTEGER NOT NULL,
      text TEXT NOT NULL,
      created_at TEXT NOT NULL,
      FOREIGN KEY (author_uid) REFERENCES users(uid) ON DELETE CASCADE
    )
  `);
  await db.execute(
    "CREATE INDEX IF NOT EXISTS idx_reactions_video ON track_reactions(video_id, author_uid)"
  );
  _reactionsTableReady = true;
}

function countReactionChars(text) {
  // Кастомный эмодзи :code: считается за 1 символ
  return text.replace(/:[a-z0-9_]{2,24}:/gi, "X").length;
}

/** GET /reactions/:video_id — реакции пользователя и его друзей на трек */
async function listReactions(db, request, params) {
  const user = await authenticate(db, request);
  if (!user) return json({ error: "Unauthorized" }, 401);
  await ensureReactionsTable(db);

  const videoId = (params.video_id || "").trim();
  if (!videoId) return json({ error: "video_id required" }, 400);

  const res = await db.execute({
    sql: `SELECT r.id, r.video_id, r.author_uid, r.time_sec, r.text, r.created_at,
                 u.name, u.custom_name, u.tag, u.avatar_url
          FROM track_reactions r
          JOIN users u ON u.uid = r.author_uid
          WHERE r.video_id = ?
            AND (
              r.author_uid = ?
              OR r.author_uid IN (
                SELECT CASE WHEN requester_uid = ? THEN target_uid ELSE requester_uid END
                FROM friendships
                WHERE status = 'accepted' AND (requester_uid = ? OR target_uid = ?)
              )
            )
          ORDER BY r.time_sec ASC, r.created_at ASC
          LIMIT 200`,
    args: [videoId, user.uid, user.uid, user.uid, user.uid],
  });

  const reactions = res.rows.map((r) => ({
    id: r.id,
    video_id: r.video_id,
    author_uid: r.author_uid,
    author_name: r.custom_name || r.name || "User",
    author_tag: r.tag ? "#" + r.tag : "",
    author_avatar: r.avatar_url || "",
    is_mine: r.author_uid === user.uid,
    time_sec: r.time_sec,
    text: r.text,
    created_at: r.created_at,
  }));

  return json({ ok: true, reactions });
}

/** POST /reactions — добавить таймкод-реакцию */
async function createReaction(db, request) {
  const user = await authenticate(db, request);
  if (!user) return json({ error: "Unauthorized" }, 401);
  await ensureReactionsTable(db);

  const body = await request.json().catch(() => ({}));
  const videoId = String(body.video_id || "").trim();
  const timeSec = Math.max(0, Math.floor(Number(body.time_sec) || 0));
  const text = String(body.text || "").trim();

  if (!videoId || videoId.length > 32) {
    return json({ error: "Valid video_id is required" }, 400);
  }
  const effLen = countReactionChars(text);
  if (effLen < 1 || effLen > 120 || text.length > 600) {
    return json({ error: "Note must be 1-120 characters (emojis count as 1)" }, 400);
  }

  // Антифлуд: 1 заметка раз в 5 секунд
  const recent = await db.execute({
    sql: "SELECT created_at FROM track_reactions WHERE author_uid = ? ORDER BY id DESC LIMIT 1",
    args: [user.uid],
  });
  if (recent.rows[0]?.created_at) {
    const diffMs = Date.now() - Date.parse(recent.rows[0].created_at);
    if (diffMs >= 0 && diffMs < 5000) {
      return json({ error: "Wait a few seconds before posting another note" }, 429);
    }
  }

  // Лимит 5 заметок на один трек
  const cnt = await db.execute({
    sql: "SELECT COUNT(*) AS c FROM track_reactions WHERE video_id = ? AND author_uid = ?",
    args: [videoId, user.uid],
  });
  if ((cnt.rows[0]?.c || 0) >= 5) {
    return json({ error: "Max 5 notes per track" }, 429);
  }

  const ts = now();
  await db.execute({
    sql: `INSERT INTO track_reactions (video_id, author_uid, time_sec, text, created_at)
          VALUES (?, ?, ?, ?, ?)`,
    args: [videoId, user.uid, timeSec, text, ts],
  });

  // Авто-удаление самых старых заметок сверх лимита 500 на аккаунт
  await db.execute({
    sql: `DELETE FROM track_reactions
          WHERE author_uid = ?
            AND id NOT IN (
              SELECT id FROM track_reactions
              WHERE author_uid = ?
              ORDER BY id DESC
              LIMIT 500
            )`,
    args: [user.uid, user.uid],
  });

  const last = await db.execute({
    sql: `SELECT id FROM track_reactions
          WHERE video_id = ? AND author_uid = ?
          ORDER BY id DESC LIMIT 1`,
    args: [videoId, user.uid],
  });

  return json({
    ok: true,
    reaction: {
      id: last.rows[0]?.id || 0,
      video_id: videoId,
      author_uid: user.uid,
      author_name: user.custom_name || user.name || "User",
      author_tag: user.tag ? "#" + user.tag : "",
      author_avatar: user.avatar_url || "",
      is_mine: true,
      time_sec: timeSec,
      text,
      created_at: ts,
    },
  });
}

/** DELETE /reactions/:id — удалить свою реакцию */
async function deleteReaction(db, request, params) {
  const user = await authenticate(db, request);
  if (!user) return json({ error: "Unauthorized" }, 401);
  await ensureReactionsTable(db);

  const id = Number(params.id);
  if (!Number.isInteger(id) || id <= 0) {
    return json({ error: "Invalid reaction id" }, 400);
  }

  await db.execute({
    sql: "DELETE FROM track_reactions WHERE id = ? AND author_uid = ?",
    args: [id, user.uid],
  });
  return json({ ok: true });
}

// ── Routing ──────────────────────────────────────────────────

const routes = [
  { method: "POST", path: "/auth/sync", handler: authSync },
  { method: "GET", path: "/profile/:uid", handler: getProfile },
  { method: "PUT", path: "/profile", handler: updateProfile },
  { method: "GET", path: "/me/library", handler: getLibrary },
  { method: "PUT", path: "/me/library", handler: updateLibrary },
  { method: "GET", path: "/me/full", handler: getFullState },
  { method: "POST", path: "/friends/add", handler: addFriend },
  { method: "POST", path: "/friends/accept", handler: acceptFriend },
  { method: "DELETE", path: "/friends/:uid", handler: removeFriend },
  { method: "GET", path: "/friends", handler: listFriends },
  { method: "GET", path: "/tag/check", handler: checkTag },
  { method: "GET", path: "/reactions/:video_id", handler: listReactions },
  { method: "POST", path: "/reactions", handler: createReaction },
  { method: "DELETE", path: "/reactions/:id", handler: deleteReaction },
];

// ── Worker Entry Point ───────────────────────────────────────

export default {
  async fetch(request, env) {
    // CORS preflight
    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: CORS_HEADERS });
    }

    // Health check
    const url = new URL(request.url);
    if (url.pathname === "/" || url.pathname === "/health") {
      return json({
        app: "ReTube Musical Cloud API",
        version: "1.0.0",
        status: "ok",
      });
    }

    // Init Turso client
    const db = createClient({
      url: env.TURSO_URL,
      authToken: env.TURSO_AUTH_TOKEN,
    });

    try {
      // Match route
      for (const route of routes) {
        const params = matchRoute(request.method, url.pathname, route);
        if (params !== null) {
          return await route.handler(db, request, params);
        }
      }

      return json({ error: "Not found" }, 404);
    } catch (err) {
      console.error("API Error:", err);
      return json({ error: "Internal server error", details: err.message }, 500);
    }
  },
};
