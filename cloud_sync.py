"""
cloud_sync.py — Модуль облачной синхронизации ReTube Musical.

Подключает десктопное приложение к Cloudflare Worker + Turso.
Решает проблему потери аккаунта: даже если все локальные файлы
будут удалены, после повторного входа в Google аккаунт все данные
(профиль, друзья, оформление, библиотека) восстанавливаются из облака.
"""

import os, json, logging, threading, time, requests as _requests

logger = logging.getLogger("cloud_sync")

# ── Конфигурация ──────────────────────────────────────────────

# URL Cloudflare Worker.
_DEFAULT_CLOUD_URL = "https://retube-musical-cloud-api.savostam11.workers.dev"
CLOUD_API_URL = os.environ.get("RETUBE_CLOUD_URL", _DEFAULT_CLOUD_URL)

_CONFIG_FILENAME = "cloud_config.json"
# Файл с токеном авторизации в папке профиля пользователя
_TOKEN_FILENAME = "cloud_token.json"
_SYNC_TIMEOUT = 12  # секунд на HTTP-запросы к облаку
_SYNC_INTERVAL = 60  # секунд между фоновыми пушами

# ── Состояние ─────────────────────────────────────────────────

_cloud_token = None
_cloud_uid = None
_cloud_ready = False
_sync_lock = threading.Lock()
_profile_q_lock = threading.Lock()
_pending_profile = None
_profile_worker_running = False
_last_push_ts = 0
_data_dir = None
_cloud_fail_streak = 0
_cloud_cooldown_until = 0.0


def is_configured():
    """Проверяет, задан ли реальный рабочий URL Worker'а."""
    return bool(CLOUD_API_URL and "<" not in CLOUD_API_URL and CLOUD_API_URL.startswith("http"))


def get_cloud_status():
    """Статус подключения к облаку."""
    return {
        "configured": is_configured(),
        "url": CLOUD_API_URL if is_configured() else "",
        "ready": is_ready(),
        "uid": _cloud_uid,
    }


def set_cloud_url(url: str):
    """Установить и сохранить URL Cloudflare Worker."""
    global CLOUD_API_URL
    url = (url or "").strip().rstrip("/")
    if not url:
        return False
    CLOUD_API_URL = url
    if _data_dir:
        try:
            cfg_path = os.path.join(_data_dir, _CONFIG_FILENAME)
            tmp = cfg_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"url": CLOUD_API_URL}, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, cfg_path)
            logger.info("Saved cloud worker URL: %s", CLOUD_API_URL)
            return True
        except Exception as e:
            logger.warning("Could not save cloud config: %s", e)
    return False


def init(data_dir: str):
    """Инициализировать модуль. Вызывается при старте приложения."""
    global _data_dir, CLOUD_API_URL
    _data_dir = data_dir
    # 1. Проверяем cloud_config.json в профиле
    cfg_path = os.path.join(data_dir, _CONFIG_FILENAME)
    if os.path.exists(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                saved_url = json.load(f).get("url")
                if saved_url and saved_url.startswith("http"):
                    CLOUD_API_URL = saved_url.rstrip("/")
                    logger.info("Loaded Cloud API URL from config: %s", CLOUD_API_URL)
        except Exception as e:
            logger.warning("Could not read cloud config: %s", e)
    # 2. Загружаем сохранённый токен
    _load_saved_token()


def _token_path():
    return os.path.join(_data_dir, _TOKEN_FILENAME) if _data_dir else None


def _load_saved_token():
    """Загрузить сохранённый токен из файла."""
    global _cloud_token, _cloud_uid, _cloud_ready
    path = _token_path()
    if not path or not os.path.exists(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        _cloud_token = data.get("token")
        _cloud_uid = data.get("uid")
        if _cloud_token and is_configured():
            _cloud_ready = True
            logger.info("Cloud token loaded for uid=%s", _cloud_uid)
    except Exception as e:
        logger.warning("Could not load cloud token: %s", e)


def _save_token(token: str, uid: str):
    """Сохранить токен на диск для переиспользования."""
    global _cloud_token, _cloud_uid, _cloud_ready
    _cloud_token = token
    _cloud_uid = uid
    _cloud_ready = True
    path = _token_path()
    if not path:
        return
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"token": token, "uid": uid}, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception as e:
        logger.warning("Could not save cloud token: %s", e)


def _headers():
    """HTTP-заголовки с авторизацией."""
    h = {"Content-Type": "application/json"}
    if _cloud_token:
        h["Authorization"] = "Bearer " + _cloud_token
    return h


def _api(method, path, body=None, return_error=False, bypass_cooldown=False):
    """Вызов API облака. Возвращает dict или None при ошибке."""
    global _cloud_fail_streak, _cloud_cooldown_until
    if not is_configured():
        return None
    if not bypass_cooldown and time.time() < _cloud_cooldown_until:
        return (None, "Cloud sync paused (network cooldown)") if return_error else None
    url = CLOUD_API_URL.rstrip("/") + path
    attempts = 2 if (method == "PUT" and path == "/profile") else 1
    last_exc = None
    for attempt in range(attempts):
        try:
            if method == "GET":
                r = _requests.get(url, headers=_headers(), timeout=_SYNC_TIMEOUT)
            elif method == "PUT":
                r = _requests.put(url, headers=_headers(), json=body, timeout=_SYNC_TIMEOUT)
            elif method == "POST":
                r = _requests.post(url, headers=_headers(), json=body, timeout=_SYNC_TIMEOUT)
            elif method == "DELETE":
                r = _requests.delete(url, headers=_headers(), timeout=_SYNC_TIMEOUT)
            else:
                return None
            _cloud_fail_streak = 0
            _cloud_cooldown_until = 0.0
            if r.ok:
                return r.json()
            else:
                logger.warning("Cloud API %s %s returned %d: %s", method, path, r.status_code, r.text[:200])
                if return_error:
                    try:
                        err = r.json()
                        if isinstance(err, dict):
                            err["_status"] = r.status_code
                            return err
                    except Exception:
                        pass
                    return {"error": f"Cloud error {r.status_code}", "_status": r.status_code}
                return None
        except Exception as e:
            last_exc = e
            if attempt + 1 < attempts:
                time.sleep(0.6)
                continue
    _cloud_fail_streak += 1
    if _cloud_fail_streak >= 3:
        _cloud_cooldown_until = time.time() + 20.0
    logger.warning("Cloud API %s %s failed: %s", method, path, last_exc)
    return None


# ── Публичный API ─────────────────────────────────────────────

def is_ready():
    """Есть ли облачное подключение."""
    return _cloud_ready and _cloud_token is not None


def get_cloud_uid():
    """UID текущего пользователя в облаке."""
    return _cloud_uid


def login_or_register(google_uid: str, google_handle: str = "",
                      name: str = "Guest", avatar_url: str = ""):
    """
    Главная точка входа: вход / регистрация по google_uid.
    
    Возвращает dict с полным состоянием аккаунта из облака:
    {
      "ok": True,
      "uid": "rtm_...",
      "token": "...",
      "code": "RTM:rtm_...",
      "profile": { ... },
      "library": { liked, playlists, history, plays_count },
      "friends": [ { id, cached: { ... }, friendship_status, ... } ]
    }
    
    Или None при ошибке (облако недоступно).
    """
    global _cloud_ready
    result = _api("POST", "/auth/sync", {
        "google_uid": google_uid,
        "google_handle": google_handle,
        "name": name,
        "avatar_url": avatar_url,
    })
    if result and result.get("ok"):
        _save_token(result["token"], result["uid"])
        _cloud_ready = True
        logger.info("Cloud login OK — uid=%s, friends=%d",
                     result["uid"], len(result.get("friends", [])))
        return result
    _cloud_ready = False
    return None


def pull_full_state():
    """
    Загрузить полное состояние из облака (профиль + библиотека + друзья).
    Используется при старте приложения для восстановления данных.
    """
    result = _api("GET", "/me/full")
    if result and result.get("ok"):
        return result
    return None


def push_profile(profile_data: dict):
    """Отправить обновление профиля в облако (сериализованно через _sync_lock)."""
    if not is_ready() or not isinstance(profile_data, dict):
        return None
    with _sync_lock:
        return _api("PUT", "/profile", dict(profile_data), bypass_cooldown=True)


def push_profile_async(profile_data: dict):
    """Очередь latest-wins для декораций профиля: последний снапшот всегда побеждает."""
    global _pending_profile, _profile_worker_running
    if not is_ready() or not isinstance(profile_data, dict):
        return
    with _profile_q_lock:
        if isinstance(_pending_profile, dict):
            _pending_profile.update(profile_data)
        else:
            _pending_profile = dict(profile_data)
        if _profile_worker_running:
            return
        _profile_worker_running = True

    def _worker():
        global _pending_profile, _profile_worker_running
        while True:
            with _profile_q_lock:
                batch = _pending_profile
                _pending_profile = None
                if not batch:
                    _profile_worker_running = False
                    return
            try:
                push_profile(batch)
            except Exception as e:
                logger.warning("Cloud async profile push failed: %s", e)

    threading.Thread(target=_worker, daemon=True, name="cloud-profile-queue").start()


def push_library(library_data: dict):
    """
    Отправить обновление библиотеки в облако.
    
    library_data может содержать:
    liked, playlists, history, plays_count
    """
    return _api("PUT", "/me/library", library_data)


def check_tag(tag: str):
    """Проверить, свободен ли уникальный #тег."""
    clean = (tag or "").lstrip("#").strip()
    return _api("GET", f"/tag/check?tag={clean}")


def get_public_profile(uid: str):
    """Получить публичный профиль пользователя (для просмотра друга)."""
    return _api("GET", f"/profile/{uid}")


def add_friend(code_or_uid: str):
    """
    Добавить друга по RTM-коду или uid.
    Если встречный запрос уже есть — автоматически принимается.
    
    Возвращает: { ok, id, status: "pending" | "accepted" | "already_friends" }
    """
    return _api("POST", "/friends/add", {"code": code_or_uid}, return_error=True)


def accept_friend(uid: str):
    """Принять входящий запрос дружбы."""
    return _api("POST", "/friends/accept", {"uid": uid})


def remove_friend(uid: str):
    """Удалить друга. Удаляется с обеих сторон."""
    return _api("DELETE", f"/friends/{uid}")


def list_friends():
    """Получить список друзей с профилями."""
    result = _api("GET", "/friends")
    if result and result.get("ok"):
        return result.get("friends", [])
    return None


# ── Фоновая синхронизация ─────────────────────────────────────

def push_full_state(lib_data: dict, profile_extra: dict = None, include_profile: bool = True):
    """
    Полный пуш состояния: профиль + библиотека.
    Вызывается после изменений в save_local_lib().
    
    lib_data — содержимое my_library.json
    profile_extra — дополнительные поля профиля для обновления
    """
    global _last_push_ts
    if not is_ready():
        return

    with _sync_lock:
        try:
            # Пушим библиотеку
            _api("PUT", "/me/library", {
                "liked": lib_data.get("liked", []),
                "playlists": lib_data.get("playlists", {}),
                "history": lib_data.get("history", [])[:60],
                "plays_count": lib_data.get("plays_count", 0),
            })

            if not include_profile:
                _last_push_ts = time.time()
                return

            # Пушим профиль (только если профиль реально инициализирован/редактировался)
            cp = lib_data.get("cloud_profile", {})
            if not cp.get("updated_ts") and not profile_extra:
                _last_push_ts = time.time()
                return
            hist = lib_data.get("history", [])
            top5 = sorted(hist, key=lambda x: x.get("play_hits", 1), reverse=True)[:5]
            clean_top5 = [{
                "videoId": t.get("videoId"),
                "title": t.get("title"),
                "artists": t.get("artists", []),
                "thumbnails": t.get("thumbnails", [])[:1]
            } for t in top5 if t.get("videoId")]

            profile = {
                "status": cp.get("status", "Listening on ReTube Musical 2007!"),
                "bio": cp.get("bio", "Music is life // ReTube 2007"),
                "mood": cp.get("mood", "Frutiger Aero"),
                "theme": cp.get("theme", 0),
                "frame": cp.get("frame", "aero"),
                "banner": cp.get("banner", "aero"),
                "stickers": cp.get("stickers", []),
                "tag": cp.get("tag", ""),
                "custom_name": cp.get("custom_name", ""),
                **({"avatar_url": cp["custom_avatar"]} if cp.get("custom_avatar") else {}),
                "plays_count": lib_data.get("plays_count", 0),
                "top5": clean_top5,
            }
            if profile_extra:
                profile.update(profile_extra)

            _api("PUT", "/profile", profile)
            _last_push_ts = time.time()

        except Exception as e:
            logger.warning("Cloud full push failed: %s", e)


def start_background_sync(get_lib_fn):
    """
    Запустить фоновый поток, который периодически пушит данные в облако.
    get_lib_fn — функция, возвращающая текущую библиотеку (load_local_lib).
    """
    def worker():
        while True:
            time.sleep(_SYNC_INTERVAL)
            if not is_ready():
                continue
            try:
                lib = get_lib_fn()
                push_full_state(lib, include_profile=False)
            except Exception as e:
                logger.warning("Background cloud sync error: %s", e)

    t = threading.Thread(target=worker, daemon=True, name="cloud-sync")
    t.start()
    logger.info("Background cloud sync started (interval=%ds)", _SYNC_INTERVAL)


def merge_cloud_into_local(cloud_data: dict, local_lib: dict):
    """
    Объединить данные из облака с локальной библиотекой.
    Облако побеждает для: профиль, друзья.
    Мержится для: история, плейлисты, лайки (не теряем ни одну сторону).
    
    Возвращает обновлённый local_lib.
    """
    if not cloud_data:
        return local_lib

    cloud_lib = cloud_data.get("library", {})
    cloud_friends = cloud_data.get("friends", [])
    cloud_profile = cloud_data.get("profile", {})

    # Профиль — облако побеждает, если локальный профиль не новее
    cp = local_lib.setdefault("cloud_profile", {})
    if cloud_profile:
        cloud_ts_us = 0
        raw_upd = cloud_profile.get("updated_at") or ""
        if isinstance(raw_upd, str) and raw_upd:
            try:
                import datetime as _dt
                dt = _dt.datetime.fromisoformat(raw_upd.replace("Z", "+00:00"))
                cloud_ts_us = int(dt.timestamp() * 1_000_000)
            except Exception:
                cloud_ts_us = 0
        local_ts_us = int(cp.get("updated_ts", 0) or 0)
        if local_ts_us == 0 or cloud_ts_us == 0 or cloud_ts_us >= local_ts_us:
            for key in ("status", "bio", "mood", "theme", "frame", "banner", "stickers", "tag", "custom_name", "custom_avatar"):
                if cloud_profile.get(key) is not None:
                    cp[key] = cloud_profile[key]
            if cloud_profile.get("custom_avatar") is None:
                cloud_av = (cloud_profile.get("avatar") or "").strip()
                if cloud_av and "googleusercontent.com" not in cloud_av:
                    cp["custom_avatar"] = cloud_av
            cp["updated_ts"] = max(cloud_ts_us, local_ts_us, int(time.time_ns() // 1000))
    cp["uid"] = cloud_data.get("uid", cp.get("uid"))
    cp["code"] = "RTM:" + cp["uid"] if cp.get("uid") else cp.get("code")

    # Друзья — облако побеждает (центральная БД — источник правды)
    # Друзья — мержим (облачные имеют приоритет, но локальных не теряем)
    merged_friends = {f.get("id"): f for f in local_lib.get("friends", []) if isinstance(f, dict) and f.get("id")}
    for f in cloud_friends:
        if isinstance(f, dict) and f.get("id"):
            merged_friends[f["id"]] = f
    local_lib["friends"] = list(merged_friends.values())

    # Лайки — мержим (не теряем ни облачные, ни локальные)
    cloud_liked_ids = {t.get("videoId") for t in cloud_lib.get("liked", []) if t.get("videoId")}
    local_liked_ids = {t.get("videoId") for t in local_lib.get("liked", []) if t.get("videoId")}
    merged_liked = list(cloud_lib.get("liked", []))
    for t in local_lib.get("liked", []):
        if t.get("videoId") and t["videoId"] not in cloud_liked_ids:
            merged_liked.append(t)
    local_lib["liked"] = merged_liked

    # Плейлисты — мержим
    cloud_pls = cloud_lib.get("playlists", {})
    local_pls = local_lib.get("playlists", {})
    for name, tracks in cloud_pls.items():
        if name not in local_pls or (not local_pls[name] and tracks):
            local_pls[name] = tracks
    local_lib["playlists"] = local_pls

    # История — облако побеждает если длиннее
    cloud_hist = cloud_lib.get("history", [])
    local_hist = local_lib.get("history", [])
    if len(cloud_hist) >= len(local_hist):
        local_lib["history"] = cloud_hist
    else:
        # Мержим: облачные записи, которых нет локально
        local_vids = {t.get("videoId") for t in local_hist}
        for t in cloud_hist:
            if t.get("videoId") and t["videoId"] not in local_vids:
                local_hist.append(t)
        local_lib["history"] = local_hist[:60]

    # plays_count — берём максимум
    local_lib["plays_count"] = max(
        local_lib.get("plays_count", 0),
        cloud_lib.get("plays_count", 0)
    )

    return local_lib


# ── Таймкод-реакции на треки ─────────────────────────────────
def list_reactions(video_id: str):
    if not _cloud_ready or not video_id:
        return []
    res = _api("GET", f"/reactions/{video_id}")
    if res and res.get("ok"):
        return res.get("reactions", [])
    return []


def create_reaction(video_id: str, time_sec: int, text: str):
    if not _cloud_ready:
        return {"error": "Cloud sync is offline", "_status": 503}
    return _api("POST", "/reactions", {
        "video_id": video_id,
        "time_sec": int(time_sec),
        "text": text,
    }, return_error=True)


def delete_reaction(reaction_id: int):
    if not _cloud_ready:
        return {"error": "Cloud sync is offline", "_status": 503}
    return _api("DELETE", f"/reactions/{int(reaction_id)}", return_error=True)
