import mimetypes
mimetypes.add_type("image/svg+xml", ".svg")
import os, sys, json, uuid, re, datetime, hashlib, time, threading, functools, logging
from flask import Flask, jsonify, request, Response, send_from_directory
from flask_cors import CORS
from ytmusicapi import YTMusic
import yt_dlp
import requests
import cloud_sync
import debug_logger
import auto_bypass

APP_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
app = Flask(__name__, static_folder=APP_DIR)
CORS(app)

@app.route("/favicon.ico")
def favicon():
    return send_from_directory(os.path.join(APP_DIR, "assets"), "app.ico")

@app.route("/api/stickers/resolve_url", methods=["POST"])
def api_resolve_sticker_url():
    body = request.json or {}
    raw_url = str(body.get("url") or "").strip()
    if not raw_url or not (raw_url.startswith("http://") or raw_url.startswith("https://")):
        return jsonify({"ok": False, "error": "Ссылка должна начинаться с http:// или https://"}), 400
    ua_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,image/avif,image/webp,image/*,*/*;q=0.8",
    }
    try:
        r = IMG_SESSION.get(raw_url, headers=ua_headers, timeout=12, allow_redirects=True, stream=True)
        final_url = r.url or raw_url
        ct = (r.headers.get("Content-Type") or "").lower()
        if ct.startswith("image/"):
            r.close()
            return jsonify({"ok": True, "url": final_url})
        html_bytes = r.raw.read(350000, decode_content=True) if r.raw else r.content[:350000]
        r.close()
        html_txt = html_bytes.decode("utf-8", errors="ignore")

        m_pin = re.search(r"https://i\.pinimg\.com/(?:originals|736x|564x)/[a-zA-Z0-9/_-]+\.(?:png|webp|gif|jpe?g)", html_txt)
        if m_pin:
            return jsonify({"ok": True, "url": m_pin.group(0)})
        for pat in (
            r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\'](https?://[^"\']+)["\']',
            r'<meta[^>]+content=["\'](https?://[^"\']+)["\'][^>]+property=["\']og:image["\']',
            r'<meta[^>]+name=["\']twitter:image["\'][^>]+content=["\'](https?://[^"\']+)["\']',
            r'<meta[^>]+content=["\'](https?://[^"\']+)["\'][^>]+name=["\']twitter:image["\']',
        ):
            m = re.search(pat, html_txt, re.I)
            if m:
                found = m.group(1).replace("&amp;", "&")
                return jsonify({"ok": True, "url": found})
        return jsonify({"ok": False, "error": "По этой ссылке не найдена картинка. Используй прямую ссылку на PNG/GIF/JPG или загрузи файл с телефона."}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": f"Не удалось открыть ссылку: {str(e)[:120]}"}), 502

@app.route("/api/stickers/upload", methods=["POST"])
def upload_custom_sticker():
    f = request.files.get("file")
    if not f:
        return jsonify({"ok": False, "error": "No file provided"}), 400
    raw = f.read()
    if not raw:
        return jsonify({"ok": False, "error": "Empty file"}), 400
    if len(raw) > 10 * 1024 * 1024:
        return jsonify({"ok": False, "error": "Max file size is 10 MB"}), 400
    det_ext, det_mime = _detect_image_ext_mime(f.filename, raw, f.mimetype or "")
    if not det_ext:
        return jsonify({"ok": False, "error": "Allowed formats: PNG, JPG, WEBP, GIF, BMP"}), 400
    fname = (os.path.splitext(os.path.basename(f.filename or "sticker"))[0] or "sticker") + det_ext
    url, host, err = _upload_image_to_public_host(fname, raw, det_mime)
    if not url:
        return jsonify({"ok": False, "error": f"Upload failed ({err})"}), 502
    return jsonify({"ok": True, "url": url, "host": host})

@app.route("/api/stickers/list")
def api_list_custom_stickers():
    folder = os.path.join(APP_DIR, "assets", "stickers")
    try:
        os.makedirs(folder, exist_ok=True)
    except Exception:
        pass
    exts = (".png", ".gif", ".webp", ".svg", ".jpg", ".jpeg", ".ico")
    items = []
    try:
        for fn in sorted(os.listdir(folder), key=lambda x: x.lower()):
            if fn.startswith(".") or not fn.lower().endswith(exts):
                continue
            full = os.path.join(folder, fn)
            if os.path.isfile(full) and os.path.getsize(full) > 0:
                label = os.path.splitext(fn)[0].replace("_", " ").replace("-", " ").strip()
                items.append({"name": label or fn, "url": f"/assets/stickers/{fn}"})
    except Exception:
        pass
    return jsonify({"stickers": items, "folder": folder})

@app.route("/assets/<path:subpath>")
def serve_assets(subpath):
    return send_from_directory(os.path.join(APP_DIR, "assets"), subpath)

@app.route("/assets/mqtt.min.js")
def mqtt_client_bundle():
    return send_from_directory(os.path.join(APP_DIR, "assets"), "mqtt.min.js")

APP_VERSION = "3.0.3"
APP_BUILD = 16
GITHUB_REPO = "qetryz-q/ReTube-Musical"

USER_DATA_DIR = os.environ.get("RETUBE_DATA_DIR") or os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "ReTubeMusical2007")
try:
    os.makedirs(USER_DATA_DIR, exist_ok=True)
except Exception:
    USER_DATA_DIR = os.path.join(os.path.expanduser("~"), "ReTubeMusical2007")
    try:
        os.makedirs(USER_DATA_DIR, exist_ok=True)
    except Exception:
        USER_DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "user_data")
        os.makedirs(USER_DATA_DIR, exist_ok=True)
BROWSER_FILENAME = "browser.json"
COOKIES_FILENAME = "cookies.txt"

# Авто-миграция файлов сессии и профиля из текущей папки в постоянную папку профиля (чтобы вход сохранялся после обновлений!)
import shutil
for _f in os.listdir(APP_DIR):
    if _f in (BROWSER_FILENAME, COOKIES_FILENAME, "oauth.json", "my_library.json", "my_library.json.tmp") or (_f.startswith("vault_cache_") and _f.endswith(".json")):
        _dst = os.path.join(USER_DATA_DIR, _f)
        if not os.path.exists(_dst):
            try:
                shutil.copy2(os.path.join(APP_DIR, _f), _dst)
            except Exception:
                pass

def data_path(filename):
    return os.path.join(USER_DATA_DIR, filename)

debug_logger.init(USER_DATA_DIR)
os.environ["NO_PROXY"] = "127.0.0.1,localhost"
os.environ["no_proxy"] = "127.0.0.1,localhost"


LIB_FILE = data_path("my_library.json")
BROWSER_FILE = data_path(BROWSER_FILENAME)
COOKIES_FILE = data_path(COOKIES_FILENAME)

# ── Управление папкой сохранения песен и миграция ───────────────
DEFAULT_DOWNLOAD_DIR = data_path("downloads")
DOWNLOAD_SETTINGS_FILE = data_path("download_settings.json")

def load_download_settings():
    try:
        if os.path.exists(DOWNLOAD_SETTINGS_FILE):
            with open(DOWNLOAD_SETTINGS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
    except Exception:
        pass
    return {"is_custom": False, "custom_path": ""}

def save_download_settings(settings):
    try:
        with open(DOWNLOAD_SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=2)
    except Exception as e:
        logging.warning("Could not save download settings: %s", e)

def get_download_dir():
    cfg = load_download_settings()
    if cfg.get("is_custom") and cfg.get("custom_path"):
        path = os.path.abspath(cfg["custom_path"])
        try:
            os.makedirs(path, exist_ok=True)
            return path
        except Exception:
            pass
    try:
        os.makedirs(DEFAULT_DOWNLOAD_DIR, exist_ok=True)
    except Exception:
        pass
    return DEFAULT_DOWNLOAD_DIR

DOWNLOAD_DIR = get_download_dir()

def migrate_downloaded_tracks(src_dir, dst_dir):
    """Переносит все скачанные треки из src_dir в dst_dir."""
    if not src_dir or not dst_dir or os.path.abspath(src_dir) == os.path.abspath(dst_dir):
        return 0
    if not os.path.exists(src_dir):
        return 0
    try:
        os.makedirs(dst_dir, exist_ok=True)
    except Exception:
        return 0
    moved_count = 0
    audio_exts = (".m4a", ".webm", ".opus", ".mp3", ".mp4", ".ogg")
    for fname in os.listdir(src_dir):
        if fname.startswith(("_cache_", "_part_")):
            continue
        if any(fname.lower().endswith(ext) for ext in audio_exts):
            src_file = os.path.join(src_dir, fname)
            dst_file = os.path.join(dst_dir, fname)
            try:
                if os.path.exists(dst_file):
                    os.remove(dst_file)
                shutil.move(src_file, dst_file)
                moved_count += 1
            except Exception as e:
                logging.warning("Could not move %s to %s: %s", src_file, dst_file, e)
    return moved_count

LIB_LOCK = threading.RLock()
LIB_BACKUP_FILE = LIB_FILE + ".bak"

def _read_json_object(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            value = json.load(f)
        return value if isinstance(value, dict) else None
    except Exception:
        return None

def _account_snapshot_path(uid):
    safe_uid = re.sub(r"[^A-Za-z0-9_-]", "", str(uid or ""))[:80]
    return data_path(f"account_state_{safe_uid}.json") if safe_uid else None

def _write_json_atomic(path, value):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)

def load_local_lib():
    with LIB_LOCK:
        default_data = {
            "liked": [], "playlists": {"Favorites": []}, "plays_count": 0,
            "history": [], "offline": [], "cloud_profile": {}, "friends": []
        }
        saved = _read_json_object(LIB_FILE)
        if saved is None:
            saved = _read_json_object(LIB_BACKUP_FILE)
            recovered_from = LIB_BACKUP_FILE if saved is not None else None
            if saved is None:
                try:
                    uid = compute_google_uid(yt)
                except Exception:
                    uid = None
                account_backup = _account_snapshot_path(uid)
                saved = _read_json_object(account_backup) if account_backup else None
                if saved is not None:
                    recovered_from = account_backup
                elif uid:
                    account_backup = data_path(f"vault_cache_{uid}.json")
                    saved = _read_json_object(account_backup)
                    if saved is not None:
                        recovered_from = account_backup
            if saved is not None:
                logging.warning("Recovered ReTube library from backup: %s", os.path.basename(recovered_from))
                try:
                    _write_json_atomic(LIB_FILE, saved)
                except Exception as e:
                    logging.error("Could not restore ReTube library backup: %s", e)
            elif os.path.exists(LIB_FILE) or os.path.exists(LIB_BACKUP_FILE):
                logging.error("Local ReTube library and its backup are unreadable; keeping defaults in memory")
                return default_data
        if saved is not None:
            default_data.update(saved)
        return default_data

def save_local_lib(data, push_cloud=True):
    if not isinstance(data, dict):
        raise TypeError("Local ReTube library must be a JSON object")
    with LIB_LOCK:
        if os.path.exists(LIB_FILE) and _read_json_object(LIB_FILE) is not None:
            backup_tmp = LIB_BACKUP_FILE + ".tmp"
            try:
                import shutil
                shutil.copyfile(LIB_FILE, backup_tmp)
                os.replace(backup_tmp, LIB_BACKUP_FILE)
            except Exception as e:
                logging.warning("Could not update ReTube library backup: %s", e)
        last_error = None
        for attempt in range(5):
            try:
                _write_json_atomic(LIB_FILE, data)
                last_error = None
                break
            except Exception as e:
                last_error = e
                time.sleep(0.05 * (attempt + 1))
        if last_error is not None:
            raise OSError(f"Could not safely save the ReTube library: {last_error}")
        cp = data.get("cloud_profile") or {}
        uid_for_cache = cp.get("google_locked_uid") or cp.get("uid")
        snapshot_path = _account_snapshot_path(uid_for_cache)
        if snapshot_path:
            try:
                _write_json_atomic(snapshot_path, data)
            except Exception as e:
                logging.warning("Could not update Google-linked ReTube account snapshot: %s", e)
        if cp.get("uid"):
            try:
                _write_json_atomic(data_path(f"vault_cache_{cp['uid']}.json"), data)
            except Exception:
                pass
        # ── Асинхронный пуш в облако ──
        if push_cloud and cloud_sync.is_ready():
            import copy as _copy
            snap = _copy.deepcopy(data)
            threading.Thread(
                target=cloud_sync.push_full_state,
                args=(snap,),
                daemon=True,
                name="cloud-push"
            ).start()

class _TimeoutSession(requests.Session):
    def request(self, method, url, **kwargs):
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = (8, 14)
        return super().request(method, url, **kwargs)

def get_yt():
    px = auto_bypass.get_proxies_dict()
    sess = _TimeoutSession()
    if os.path.exists(BROWSER_FILE):
        return YTMusic(BROWSER_FILE, proxies=px, requests_session=sess)
    return YTMusic(proxies=px, requests_session=sess)

class _LazyYTMusic:
    def __init__(self):
        self._inst = None
        self._last_px = None
        self._lock = threading.RLock()
    def _ensure(self):
        cur_px = auto_bypass.get_proxies_dict()
        with self._lock:
            if self._inst is None or cur_px != self._last_px:
                self._inst = get_yt()
                self._last_px = dict(cur_px) if isinstance(cur_px, dict) else cur_px
            return self._inst
    def __getattr__(self, name):
        return getattr(self._ensure(), name)

yt = _LazyYTMusic()

def compute_google_uid(yt_client):
    try:
        info = yt_client.get_account_info()
        ident = (info.get("accountName") or "") + "|" + (info.get("channelHandle") or "")
        if ident.strip("|"):
            return "rtm_" + hashlib.sha256(ident.encode("utf-8")).hexdigest()[:12]
    except Exception:
        pass
    return None

def get_google_channel_handle(yt_client):
    try:
        info = yt_client.get_account_info() or {}
        return str(info.get("channelHandle") or "").strip().lower()
    except Exception:
        return ""

def resolve_google_uid(yt_client, cloud_profile):
    computed_uid = compute_google_uid(yt_client)
    current_handle = get_google_channel_handle(yt_client)
    locked_uid = (cloud_profile or {}).get("google_locked_uid")
    saved_handle = (cloud_profile or {}).get("google_account_handle", "")
    # Keep the established Retube identity if the same YouTube channel only
    # changed its display name. The handle is the stable identity signal
    # exposed by ytmusicapi's account info API.
    if locked_uid and (not current_handle or not saved_handle or current_handle == saved_handle):
        return locked_uid, current_handle or saved_handle
    return computed_uid or locked_uid, current_handle or saved_handle

def sync_ytdlp_cookies_from_browser_json():
    if not os.path.exists(BROWSER_FILE):
        return
    try:
        data = json.load(open(BROWSER_FILE, encoding="utf-8"))
        cookie_str = data.get("cookie") or data.get("Cookie") or ""
        if not cookie_str:
            return
        lines = ["# Netscape HTTP Cookie File\n"]
        exp = int(datetime.datetime.now().timestamp()) + 86400 * 365
        for part in cookie_str.split(";"):
            part = part.strip()
            if "=" in part:
                k, v = part.split("=", 1)
                lines.append(f".youtube.com\tTRUE\t/\tTRUE\t{exp}\t{k.strip()}\t{v.strip()}\n")
        with open(COOKIES_FILE, "w", encoding="utf-8") as f:
            f.writelines(lines)
    except Exception:
        pass

sync_ytdlp_cookies_from_browser_json()

# ── Инициализация облачной синхронизации ──────────────────────
cloud_sync.init(USER_DATA_DIR)

def _cloud_login_if_ready():
    """Попытаться войти в облако если есть Google-авторизация (не зависит от доступности music.youtube.com)."""
    if not os.path.exists(BROWSER_FILE):
        return
    try:
        lib = load_local_lib()
        cp = lib.setdefault("cloud_profile", {})
        g_uid, handle = resolve_google_uid(yt, cp)
        info = {}
        try:
            info = yt.get_account_info() or {}
        except Exception:
            info = {}

        if not g_uid:
            g_uid = cp.get("google_locked_uid") or cp.get("uid") or ""
        if not g_uid:
            # Детерминированный UID из cookies/browser.json, если music.youtube.com недоступен
            try:
                bdata = json.load(open(BROWSER_FILE, encoding="utf-8"))
                cstr = str(bdata.get("cookie") or bdata.get("Cookie") or "")
                m_sid = re.search(r"(?:__Secure-3PAPISID|SAPISID|SID)=([^;\s]+)", cstr)
                seed = m_sid.group(1) if m_sid else cstr[:128]
                if seed:
                    g_uid = "rtm_" + hashlib.sha256(("cookie|" + seed).encode("utf-8")).hexdigest()[:12]
            except Exception:
                pass
        if not g_uid:
            g_uid = "rtm_" + uuid.uuid4().hex[:12]

        if not cp.get("uid"):
            cp["uid"] = g_uid
            cp["code"] = "RTM:" + g_uid
            save_local_lib(lib, push_cloud=False)

        name = cp.get("custom_name") or info.get("accountName") or "Guest"
        avatar = (cp.get("custom_avatar") or "").strip() or info.get("accountPhotoUrl", "")
        result = cloud_sync.login_or_register(g_uid, handle or "", name, avatar)
        if result:
            lib = load_local_lib()
            local_cp = lib.get("cloud_profile") or {}
            local_tag = (local_cp.get("tag") or "").strip()
            cloud_tag = ((result.get("profile") or {}).get("tag") or "").strip()
            lib = cloud_sync.merge_cloud_into_local(result, lib)
            if local_tag and not cloud_tag:
                # Допушиваем локальный #Tag, если пользователь успел задать его оффлайн
                lib.setdefault("cloud_profile", {})["tag"] = local_tag
                try:
                    cloud_sync.push_profile({"tag": local_tag, "custom_name": local_cp.get("custom_name") or name})
                except Exception:
                    pass
            save_local_lib(lib, push_cloud=False)
            debug_logger.log(f"[CLOUD] login OK uid={result.get('uid')} friends={len(result.get('friends', []))}")
        else:
            debug_logger.log(f"[CLOUD] login_or_register returned None for uid={g_uid}")
    except Exception as e:
        debug_logger.log(f"[CLOUD] login exception: {e}")


def _cloud_login_watchdog():
    """Автоматически повторяет вход в облако, пока не подключится (если сеть/YouTube моргнули при старте)."""
    while True:
        if not cloud_sync.is_ready() and os.path.exists(BROWSER_FILE):
            _cloud_login_if_ready()
        time.sleep(20 if not cloud_sync.is_ready() else 120)

# Запускаем облачный логин и авто-переподключение в фоне
threading.Thread(target=_cloud_login_watchdog, daemon=True, name="cloud-init").start()

# Фоновая синхронизация — пушит изменения в облако каждые 60 сек
cloud_sync.start_background_sync(load_local_lib)

@app.route("/")
def index():
    resp = send_from_directory(APP_DIR, "index.html")
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    return resp

@app.route("/api/tag/check")
def api_check_tag():
    tag = (request.args.get("tag") or "").lstrip("#").strip()
    if not re.match(r"^[a-zA-Z0-9_]{3,20}$", tag):
        return jsonify({"ok": True, "available": False, "reason": "3-20 chars: A-Z, 0-9, _"})
    if cloud_sync.is_ready():
        res = cloud_sync.check_tag(tag)
        if res is not None:
            return jsonify(res)
    return jsonify({"ok": True, "available": True, "offline": True})

@app.route("/api/cloud/status")
def cloud_status():
    return jsonify(cloud_sync.get_cloud_status())

@app.route("/api/cloud/set_url", methods=["POST"])
def cloud_set_url():
    url = ((request.json or {}).get("url") or "").strip()
    if not url:
        return jsonify({"error": "URL required"}), 400
    ok = cloud_sync.set_cloud_url(url)
    if ok:
        threading.Thread(target=_cloud_login_if_ready, daemon=True, name="cloud-init").start()
    return jsonify({"ok": ok, "status": cloud_sync.get_cloud_status()})

@app.route("/api/status")
def status():
    is_auth = os.path.exists(BROWSER_FILE)
    acc = {"accountName": "Guest", "channelHandle": "@local", "accountPhotoUrl": ""}
    if is_auth:
        try:
            info = yt.get_account_info()
            if info:
                acc = info
        except Exception:
            pass
    lib = load_local_lib()
    return jsonify({
        "authenticated": is_auth,
        "account": acc,
        "plays_count": lib.get("plays_count", 0),
        "offline_count": len(lib.get("offline", [])),
        "history": lib.get("history", [])[:30],
        "cloud": cloud_sync.get_cloud_status()
    })

def build_profile_payload(lib, custom_status=None, custom_theme=None, now_playing=None, custom_frame=None, custom_banner=None, custom_bio=None, custom_mood=None, custom_stickers=None):
    acc = {"accountName": "Guest", "channelHandle": "@local", "accountPhotoUrl": ""}
    if os.path.exists(BROWSER_FILE):
        try:
            info = yt.get_account_info()
            if info:
                acc = info
        except Exception:
            pass
    cp = lib.get("cloud_profile") or {}
    status_txt = custom_status if custom_status is not None else cp.get("status", "Listening on ReTube Musical 2007!")
    theme_id = custom_theme if custom_theme is not None else cp.get("theme", 0)
    frame_id = custom_frame if custom_frame is not None else cp.get("frame", "aero")
    banner_id = custom_banner if custom_banner is not None else cp.get("banner", "aero")
    bio_txt = custom_bio if custom_bio is not None else cp.get("bio", "Music is life // ReTube 2007")
    mood_txt = custom_mood if custom_mood is not None else cp.get("mood", "Frutiger Aero")
    stickers_list = custom_stickers if isinstance(custom_stickers, list) else cp.get("stickers", [])
    clean_stickers = []
    for st in stickers_list[:20]:
        if isinstance(st, dict) and st.get("src"):
            clean_stickers.append({
                "id": str(st.get("id", ""))[:24],
                "src": str(st.get("src", ""))[:300],
                "x": round(float(st.get("x", 50)), 1),
                "y": round(float(st.get("y", 50)), 1),
                "size": int(st.get("size", 48)),
                "rot": int(st.get("rot", 0)),
                "z": int(st.get("z", 1))
            })
    raw_np = now_playing if now_playing is not None else cp.get("now_playing", None)
    if isinstance(raw_np, dict) and raw_np.get("videoId"):
        np_track = {
            "videoId": raw_np["videoId"],
            "title": (raw_np.get("title") or "")[:80],
            "artists": [{"name": (a.get("name") or "")[:40]} for a in (raw_np.get("artists") or [])[:2]],
            "thumbnails": [{"url": f"https://i.ytimg.com/vi/{raw_np['videoId']}/default.jpg"}]
        }
    else:
        np_track = None
    hist = lib.get("history", [])
    top5 = sorted(hist, key=lambda x: x.get("play_hits", 1), reverse=True)[:5]
    clean_top5 = [{
        "videoId": t.get("videoId"),
        "title": t.get("title"),
        "artists": t.get("artists", []),
        "thumbnails": t.get("thumbnails", [])[:1]
    } for t in top5 if t.get("videoId")]

    custom_name = (cp.get("custom_name") or "").strip()
    custom_avatar = (cp.get("custom_avatar") or "").strip()
    user_tag = (cp.get("tag") or "").lstrip("#").strip()
    return {
        "app": "ReTubeMusical2007",
        "name": custom_name or acc.get("accountName") or "Guest",
        "google_name": acc.get("accountName") or "Guest",
        "custom_name": custom_name,
        "custom_avatar": custom_avatar,
        "tag": user_tag,
        "handle": ("#" + user_tag) if user_tag else (acc.get("channelHandle") or "@local"),
        "avatar": custom_avatar or acc.get("accountPhotoUrl") or "",
        "status": status_txt,
        "theme": theme_id,
        "frame": frame_id,
        "banner": banner_id,
        "bio": bio_txt,
        "mood": mood_txt,
        "stickers": clean_stickers,
        "plays_count": lib.get("plays_count", 0),
        "now_playing": np_track,
        "top5": clean_top5,
        "updated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    }

@app.route("/api/profile/sync", methods=["POST"])
def sync_cloud_profile():
    body = request.json or {}
    lib = load_local_lib()
    cp = lib.get("cloud_profile") or {}
    if os.path.exists(BROWSER_FILE):
        g_uid, account_handle = resolve_google_uid(yt, cp)
        if g_uid:
            cp["google_locked_uid"] = g_uid
            cp["google_account_handle"] = account_handle
            cp["uid"] = g_uid
            cp["code"] = "RTM:" + g_uid
    if not cp.get("uid"):
        cp["uid"] = "rtm_" + uuid.uuid4().hex[:12]
        cp["code"] = "RTM:" + cp["uid"]

    payload = build_profile_payload(
        lib,
        custom_status=body.get("status"),
        custom_theme=body.get("theme"),
        now_playing=body.get("now_playing"),
        custom_frame=body.get("frame"),
        custom_banner=body.get("banner"),
        custom_bio=body.get("bio"),
        custom_mood=body.get("mood"),
        custom_stickers=body.get("stickers")
    )
    payload["uid"] = cp["uid"]
    cp["status"] = payload["status"]
    cp["theme"] = payload["theme"]
    cp["frame"] = payload["frame"]
    cp["banner"] = payload["banner"]
    cp["bio"] = payload["bio"]
    cp["mood"] = payload["mood"]
    if isinstance(payload.get("stickers"), list):
        for _st in payload["stickers"]:
            if isinstance(_st, dict) and isinstance(_st.get("url"), str):
                _su = _st["url"].strip()
                if _su.startswith(("http://", "https://")) and not _looks_like_direct_image(_su):
                    _st["url"] = resolve_any_image_url(_su)
    cp["stickers"] = payload["stickers"]
    if "custom_name" in body:
        cp["custom_name"] = str(body.get("custom_name") or "").strip()[:40]
        payload["custom_name"] = cp["custom_name"]
        payload["name"] = cp["custom_name"] or payload.get("google_name") or "Guest"
    if "tag" in body:
        new_tag = str(body.get("tag") or "").lstrip("#").strip()
        if new_tag and not re.match(r"^[a-zA-Z0-9_]{3,20}$", new_tag):
            return jsonify({"ok": False, "error": "Tag must be 3-20 chars (A-Z, 0-9, _)"}), 400
        if new_tag and cloud_sync.is_ready():
            chk = cloud_sync.check_tag(new_tag)
            if chk and not chk.get("available"):
                return jsonify({"ok": False, "error": f"#{new_tag} is already taken"}), 409
        cp["tag"] = new_tag
        payload["tag"] = new_tag
        if new_tag:
            payload["handle"] = "#" + new_tag
    if "custom_avatar" in body:
        new_av = str(body.get("custom_avatar") or "").strip()[:1000]
        if new_av and not (new_av.startswith("http://") or new_av.startswith("https://")):
            return jsonify({"ok": False, "error": "Avatar URL must start with http:// or https://"}), 400
        if new_av and not _looks_like_direct_image(new_av):
            new_av = resolve_any_image_url(new_av)[:1000]
        cp["custom_avatar"] = new_av
        payload["custom_avatar"] = new_av
        if new_av:
            payload["avatar"] = new_av
        else:
            try:
                acc_info = yt.get_account_info() or {}
            except Exception:
                acc_info = {}
            payload["avatar"] = acc_info.get("accountPhotoUrl") or ""
        pass  # avatar_url is pushed below in the unified profile payload
    if body.get("now_playing") is not None:
        cp["now_playing"] = body.get("now_playing")
    cp["updated_ts"] = max(int(time.time_ns() // 1000), int(cp.get("updated_ts", 0) or 0) + 1)
    cp["last_payload"] = payload

    lib["cloud_profile"] = cp
    save_local_lib(lib, push_cloud=False)
    if cloud_sync.is_ready():
        cloud_profile = {
            "status": payload["status"],
            "theme": payload["theme"],
            "frame": payload["frame"],
            "banner": payload["banner"],
            "bio": payload["bio"],
            "mood": payload["mood"],
            "stickers": payload["stickers"],
            "plays_count": payload["plays_count"],
            "top5": payload["top5"],
            "now_playing": payload["now_playing"],
            "custom_name": cp.get("custom_name", ""),
            "tag": cp.get("tag", ""),
        }
        if "custom_avatar" in body or cp.get("custom_avatar"):
            cloud_profile["avatar_url"] = payload.get("avatar", "")
        cloud_sync.push_profile_async(cloud_profile)
    return jsonify({"ok": True, "code": cp["code"], "uid": cp["uid"], "profile": payload})


def _detect_image_ext_mime(filename, raw_bytes, fallback_mime=""):
    ext = os.path.splitext(filename or "")[1].lower()
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png", "image/png"
    if raw_bytes.startswith(b"\xff\xd8\xff"):
        return ".jpg", "image/jpeg"
    if raw_bytes.startswith((b"GIF87a", b"GIF89a")):
        return ".gif", "image/gif"
    if len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP":
        return ".webp", "image/webp"
    if raw_bytes.startswith(b"BM"):
        return ".bmp", "image/bmp"
    ext_map = {
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".jfif": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp"
    }
    if ext in ext_map:
        return (".jpg" if ext in (".jpeg", ".jfif") else ext), ext_map[ext]
    fm = (fallback_mime or "").lower()
    for k, m in ((".png", "image/png"), (".jpg", "image/jpeg"), (".gif", "image/gif"), (".webp", "image/webp"), (".bmp", "image/bmp")):
        if m in fm:
            return k, m
    return "", ""

def _verify_uploaded_image_url(url: str, proxies=None) -> bool:
    hdrs = {"User-Agent": _IMG_BROWSER_UA, "Accept": "image/*,*/*;q=0.8"}
    for prx in ([proxies, None] if proxies else [None]):
        try:
            r = requests.get(url, headers=hdrs, proxies=prx, timeout=6, allow_redirects=True, stream=True)
            ok = r.status_code == 200
            ct = (r.headers.get("Content-Type") or "").lower()
            r.close()
            if ok and ("text/html" not in ct):
                return True
        except Exception:
            pass
    return False

def _upload_image_to_public_host(filename, raw_bytes, mime_type):
    det_ext, det_mime = _detect_image_ext_mime(filename, raw_bytes, mime_type)
    if det_ext:
        base = os.path.splitext(os.path.basename(filename or "image"))[0] or "image"
        base = re.sub(r"[^a-zA-Z0-9_-]", "_", base)[:32] or "image"
        filename = base + det_ext
        mime_type = det_mime

    ua = {"User-Agent": _IMG_BROWSER_UA}
    bp = None
    try:
        bp = auto_bypass.get_proxy_url()
    except Exception:
        bp = None
    proxies = {"http": bp, "https": bp} if bp else None

    def _post(url, **kw):
        kw.setdefault("headers", ua)
        kw.setdefault("timeout", 15)
        if proxies:
            try:
                return requests.post(url, proxies=proxies, **kw)
            except Exception:
                pass
        return requests.post(url, **kw)

    hosts = [
        ("catbox.moe", lambda: _post(
            "https://catbox.moe/user/api.php",
            data={"reqtype": "fileupload"},
            files={"fileToUpload": (filename, raw_bytes, mime_type)},
        )),
        ("qu.ax", lambda: _post(
            "https://qu.ax/upload.php",
            files={"files[]": (filename, raw_bytes, mime_type)},
        )),
        ("freeimage.host", lambda: _post(
            "https://freeimage.host/api/1/upload",
            data={"key": "6d207e02198a847aa98d0a2a901485a5", "action": "upload", "format": "json"},
            files={"source": (filename, raw_bytes, mime_type)},
        )),
        ("uguu.se", lambda: _post(
            "https://uguu.se/upload",
            files={"files[]": (filename, raw_bytes, mime_type)},
        )),
        ("pixhost.to", lambda: _post(
            "https://api.pixhost.to/images",
            data={"content_type": "0", "max_th_size": "420"},
            files={"img": (filename, raw_bytes, mime_type)},
        )),
    ]
    errs = []
    for name, fn in hosts:
        try:
            r = fn()
            if r.status_code in (200, 201):
                u = ""
                if name == "freeimage.host":
                    j = r.json()
                    img_obj = j.get("image") or {}
                    u = (img_obj.get("url") or (img_obj.get("image") or {}).get("url") or "").strip()
                elif name in ("qu.ax", "uguu.se"):
                    j = r.json()
                    arr = j.get("files") or []
                    if arr and isinstance(arr[0], dict):
                        u = (arr[0].get("url") or "").strip()
                elif name == "pixhost.to":
                    j = r.json()
                    show_u = (j.get("show_url") or "").strip()
                    if show_u:
                        u = resolve_any_image_url(show_u)
                else:
                    txt = (r.text or "").strip()
                    if txt.startswith("http://") or txt.startswith("https://"):
                        u = txt.splitlines()[0].strip()
                if u.startswith("http"):
                    if _verify_uploaded_image_url(u, proxies=proxies):
                        return u, name, None
                    errs.append(f"{name}: dead URL")
                    continue
            errs.append(f"{name}: HTTP {r.status_code}")
        except Exception as e:
            errs.append(f"{name}: {type(e).__name__}")
    return None, None, "; ".join(errs) or "All hosts failed"

@app.route("/api/profile/upload_avatar", methods=["POST"])
def upload_custom_avatar():
    f = request.files.get("file")
    if not f:
        return jsonify({"ok": False, "error": "No file provided"}), 400
    raw = f.read()
    if not raw:
        return jsonify({"ok": False, "error": "Empty file"}), 400
    if len(raw) > 10 * 1024 * 1024:
        return jsonify({"ok": False, "error": "Max file size is 10 MB"}), 400
    det_ext, det_mime = _detect_image_ext_mime(f.filename, raw, f.mimetype or "")
    if not det_ext:
        return jsonify({"ok": False, "error": "Allowed formats: PNG, JPG, WEBP, GIF, BMP"}), 400
    fname = (os.path.splitext(os.path.basename(f.filename or "avatar"))[0] or "avatar") + det_ext
    url, host, err = _upload_image_to_public_host(fname, raw, det_mime)
    if not url:
        return jsonify({"ok": False, "error": f"Upload failed ({err}). Try pasting an image link instead."}), 502

    lib = load_local_lib()
    cp = lib.setdefault("cloud_profile", {})
    cp["custom_avatar"] = url
    cp["updated_ts"] = max(int(time.time_ns() // 1000), int(cp.get("updated_ts", 0) or 0) + 1)
    payload = build_profile_payload(lib)
    payload["uid"] = cp.get("uid", "")
    cp["last_payload"] = payload
    save_local_lib(lib, push_cloud=False)
    if cloud_sync.is_ready():
        cloud_sync.push_profile_async({"avatar_url": url})
    return jsonify({"ok": True, "url": url, "host": host, "profile": payload})

@app.route("/api/profile/me")
def get_my_cloud_profile():
    lib = load_local_lib()
    cp = lib.get("cloud_profile") or {}
    if os.path.exists(BROWSER_FILE):
        g_uid, account_handle = resolve_google_uid(yt, cp)
        if g_uid:
            changed = (cp.get("uid") != g_uid or cp.get("google_locked_uid") != g_uid or cp.get("google_account_handle") != account_handle)
            cp["google_locked_uid"] = g_uid
            cp["google_account_handle"] = account_handle
            cp["uid"] = g_uid
            cp["code"] = "RTM:" + g_uid
            if changed:
                lib["cloud_profile"] = cp
                save_local_lib(lib)
    if not cp.get("uid"):
        cp["uid"] = "rtm_" + uuid.uuid4().hex[:12]
        cp["code"] = "RTM:" + cp["uid"]
        lib["cloud_profile"] = cp
        save_local_lib(lib)
    cache_path = data_path(f"vault_cache_{cp['uid']}.json")
    cached_lib = _read_json_object(cache_path)
    if cached_lib:
        try:
            state_changed = False
            local_friends = {f.get("id"): f for f in lib.get("friends", []) if isinstance(f, dict) and f.get("id")}
            for cached_friend in cached_lib.get("friends", []):
                if not isinstance(cached_friend, dict) or not cached_friend.get("id"):
                    continue
                existing = local_friends.get(cached_friend["id"])
                if existing is None:
                    lib.setdefault("friends", []).append(cached_friend)
                    local_friends[cached_friend["id"]] = cached_friend
                    state_changed = True
                else:
                    cached_data = cached_friend.get("cached") or {}
                    local_data = existing.get("cached") or {}
                    merged_data = {**cached_data, **local_data}
                    if merged_data != local_data:
                        existing["cached"] = merged_data
                        state_changed = True
            cached_cp = cached_lib.get("cloud_profile", {})
            cached_ts = int(cached_cp.get("updated_ts", 0) or 0) if isinstance(cached_cp, dict) else 0
            local_ts = int(cp.get("updated_ts", 0) or 0)
            if isinstance(cached_cp, dict) and cached_cp and ((local_ts == 0 and cached_ts > 0) or (cached_ts > local_ts)):
                for k in ("status", "theme", "frame", "banner", "bio", "mood", "stickers", "custom_avatar", "custom_name", "tag", "updated_ts", "last_payload"):
                    if k in cached_cp and cached_cp[k] is not None:
                        cp[k] = cached_cp[k]
                        state_changed = True
            if cached_lib.get("plays_count", 0) > lib.get("plays_count", 0):
                lib["plays_count"] = cached_lib["plays_count"]
                state_changed = True
            if cached_lib.get("history") and not lib.get("history"):
                lib["history"] = cached_lib["history"]
                state_changed = True
            cached_playlists = cached_lib.get("playlists") or {}
            for playlist_name, tracks in cached_playlists.items():
                if playlist_name not in lib.get("playlists", {}) or (not lib["playlists"].get(playlist_name) and tracks):
                    lib.setdefault("playlists", {})[playlist_name] = tracks
                    state_changed = True
            lib["cloud_profile"] = cp
            if state_changed:
                save_local_lib(lib)
                logging.warning("Recovered missing ReTube profile data from %s", os.path.basename(cache_path))
        except Exception as e:
            logging.warning("Could not merge ReTube account cache: %s", e)
    # Если у какого-то друга статус Pending, но на диске есть его vault_cache_<fid>.json — подтягиваем его декор сразу!
    for fr in lib.get("friends", []):
        cached_profile = fr.get("cached") or {}
        if cached_profile.get("updated_at") == "Pending" and "pending" not in fr:
            # Upgrade pending entries created by earlier versions into the
            # retry queue so a missed first handshake can recover after update.
            fr["pending"] = True
        fid = fr.get("id")
        f_cache = data_path(f"vault_cache_{fid}.json")
        if fid and os.path.exists(f_cache) and (fr.get("cached", {}).get("updated_at") == "Pending" or not fr.get("cached", {}).get("avatar")):
            try:
                fc_data = json.load(open(f_cache, encoding="utf-8")).get("cloud_profile", {}).get("last_payload")
                if isinstance(fc_data, dict) and fc_data.get("name"):
                    fc_data["now_playing"] = None
                    fr["cached"] = fc_data
            except Exception:
                pass
    payload = build_profile_payload(lib)
    payload["uid"] = cp["uid"]
    # Keep a complete profile in the retained vault even before the user edits
    # their account page. Friends can then hydrate a profile after a handshake.
    cp["last_payload"] = payload
    lib["cloud_profile"] = cp
    save_local_lib(lib, push_cloud=False)
    return jsonify({
        "code": cp["code"],
        "uid": cp["uid"],
        "plays_count": lib.get("plays_count", 0),
        "status": cp.get("status", "Listening on ReTube Musical 2007!"),
        "frame": cp.get("frame", "aero"),
        "banner": cp.get("banner", "aero"),
        "bio": cp.get("bio", "Music is life // ReTube 2007"),
        "mood": cp.get("mood", "Frutiger Aero"),
        "tag": cp.get("tag", ""),
        "custom_name": cp.get("custom_name", ""),
        "custom_avatar": cp.get("custom_avatar", ""),
        "stickers": cp.get("stickers", []),
        "profile": payload,
        "friends": lib.get("friends", [])
    })

@app.route("/api/friends/add", methods=["POST"])
def add_friend():
    body = request.json or {}
    raw_code = (body.get("code") or "").strip()
    if not raw_code:
        return jsonify({"error": "Empty handshake code"}), 400
    is_tag = raw_code.startswith("#") or not raw_code.replace("RTM:", "").strip().startswith("rtm_")
    if is_tag:
        if not cloud_sync.is_ready():
            if not os.path.exists(BROWSER_FILE):
                return jsonify({"error": "Sign in to Google in Account tab first to add friends by #Tag"}), 503
            _cloud_login_if_ready()
        if not cloud_sync.is_ready():
            return jsonify({"error": "Cloud sync is offline — check internet/VPN and try again"}), 503
        cloud_result = cloud_sync.add_friend(raw_code)
        if cloud_result and cloud_result.get("ok"):
            lib = load_local_lib()
            cloud_friends = cloud_sync.list_friends()
            if cloud_friends is not None:
                lib["friends"] = cloud_friends
                save_local_lib(lib)
            return jsonify({"ok": True, "id": cloud_result.get("id"), "status": cloud_result.get("status", "pending"), "friends": cloud_friends or [], "cloud": True})
        return jsonify({"error": (cloud_result or {}).get("error") or "User not found by #Tag"}), (cloud_result or {}).get("_status") or 404
    uid = raw_code.replace("RTM:", "").strip()
    lib = load_local_lib()
    my_uid = (lib.get("cloud_profile") or {}).get("uid")
    if uid == my_uid:
        return jsonify({"error": "You cannot add your own profile"}), 400

    # ── Облачное добавление друга (центральная БД) ──
    cloud_result = None
    if cloud_sync.is_ready():
        cloud_result = cloud_sync.add_friend(raw_code)
        if cloud_result and cloud_result.get("ok"):
            # Обновляем локальный список друзей из облака
            cloud_friends = cloud_sync.list_friends()
            if cloud_friends is not None:
                lib["friends"] = cloud_friends
                save_local_lib(lib)
                return jsonify({"ok": True, "id": uid, "status": cloud_result.get("status", "pending"), "friends": cloud_friends or [], "cloud": True})

    # Фолбэк: локальное добавление (если облако недоступно)
    friends = [f for f in lib.get("friends", []) if f.get("id") != uid]
    friends.insert(0, {
        "id": uid,
        "code": "RTM:" + uid,
        "pending": bool(body.get("pending", False)),
        "cached": {
            "uid": uid,
            "name": "User " + uid[-4:],
            "handle": "@" + uid,
            "status": "Waiting for live stream...",
            "theme": 0,
            "frame": "aero",
            "banner": "aero",
            "mood": "Frutiger Aero",
            "bio": "",
            "plays_count": 0,
            "top5": [],
            "updated_at": "Pending"
        }
    })
    f_cache = data_path(f"vault_cache_{uid}.json")
    if os.path.exists(f_cache):
        try:
            fc_data = json.load(open(f_cache, encoding="utf-8")).get("cloud_profile", {}).get("last_payload")
            if isinstance(fc_data, dict) and fc_data.get("name"):
                fc_data["now_playing"] = None
                friends[0]["cached"] = fc_data
        except Exception:
            pass
    lib["friends"] = friends
    save_local_lib(lib)
    my_uid = lib.get("cloud_profile", {}).get("uid")
    if my_uid:
        try:
            _write_json_atomic(data_path(f"vault_cache_{my_uid}.json"), lib)
        except Exception:
            pass
    return jsonify({"ok": True, "id": uid})

@app.route("/api/friends/ack", methods=["POST"])
def acknowledge_friend():
    uid = ((request.json or {}).get("id") or "").strip()
    if not uid:
        return jsonify({"ok": False, "error": "Missing friend ID"}), 400
    if cloud_sync.is_ready():
        try:
            cloud_sync.accept_friend(uid)
        except Exception:
            pass
    lib = load_local_lib()
    found = False
    for friend in lib.get("friends", []):
        if friend.get("id") == uid:
            friend["pending"] = False
            found = True
    if found:
        save_local_lib(lib)
    return jsonify({"ok": found})

@app.route("/api/friends/update_cache", methods=["POST"])
def update_friend_cache():
    prof = request.json or {}
    uid = prof.get("uid")
    if not uid:
        return jsonify({"ok": False})
    lib = load_local_lib()
    for f in lib.get("friends", []):
        if f.get("id") == uid:
            f["cached"] = prof
    save_local_lib(lib)
    return jsonify({"ok": True})

@app.route("/api/friends/refresh")
def refresh_friends():
    lib = load_local_lib()
    if cloud_sync.is_ready():
        try:
            cf = cloud_sync.list_friends()
            if cf is not None:
                lib["friends"] = cf
                save_local_lib(lib)
                return jsonify(cf)
        except Exception as e:
            logging.warning("Cloud list_friends error: %s", e)
    return jsonify(lib.get("friends", []))

@app.route("/api/friends/remove", methods=["POST"])
def remove_friend():
    fid = (request.json or {}).get("id")
    if cloud_sync.is_ready() and fid:
        try:
            cloud_sync.remove_friend(fid)
        except Exception as e:
            logging.warning("Cloud remove_friend error: %s", e)
    lib = load_local_lib()
    lib["friends"] = [f for f in lib.get("friends", []) if f.get("id") != fid]
    save_local_lib(lib)
    return jsonify({"ok": True})

@app.route("/api/history/add", methods=["POST"])
def add_history():
    track = (request.json or {}).get("track") or {}
    vid = track.get("videoId")
    if not vid:
        return jsonify({"ok": False})
    lib = load_local_lib()
    prev = next((t for t in lib.get("history", []) if t.get("videoId") == vid), {})
    hist = [t for t in lib.get("history", []) if t.get("videoId") != vid]
    track["play_hits"] = prev.get("play_hits", 0) + 1
    hist.insert(0, track)
    lib["history"] = hist[:60]
    save_local_lib(lib)
    return jsonify({"ok": True})

def find_offline_file(video_id):
    if not video_id:
        return None
    global DOWNLOAD_DIR
    DOWNLOAD_DIR = get_download_dir()
    for ext in ("m4a", "webm", "mp3", "opus", "mp4", "ogg"):
        fname = f"{video_id}.{ext}"
        p = os.path.join(DOWNLOAD_DIR, fname)
        if os.path.exists(p) and os.path.getsize(p) > 10000:
            return fname
    if DOWNLOAD_DIR != DEFAULT_DOWNLOAD_DIR and os.path.exists(DEFAULT_DOWNLOAD_DIR):
        for ext in ("m4a", "webm", "mp3", "opus", "mp4", "ogg"):
            fname = f"{video_id}.{ext}"
            p = os.path.join(DEFAULT_DOWNLOAD_DIR, fname)
            if os.path.exists(p) and os.path.getsize(p) > 10000:
                return fname
    return None

@app.route("/api/download_dir/info")
def get_download_dir_info():
    global DOWNLOAD_DIR
    DOWNLOAD_DIR = get_download_dir()
    cfg = load_download_settings()
    count = 0
    if os.path.exists(DOWNLOAD_DIR):
        audio_exts = (".m4a", ".webm", ".opus", ".mp3", ".mp4", ".ogg")
        count = sum(1 for f in os.listdir(DOWNLOAD_DIR) if not f.startswith(("_cache_", "_part_")) and any(f.lower().endswith(ext) for ext in audio_exts))
    return jsonify({
        "current_dir": DOWNLOAD_DIR,
        "download_dir": DOWNLOAD_DIR,
        "default_dir": DEFAULT_DOWNLOAD_DIR,
        "is_custom": bool(cfg.get("is_custom")),
        "track_count": count
    })

@app.route("/api/download_dir/set", methods=["POST"])
def set_custom_download_dir():
    global DOWNLOAD_DIR
    target_path = ((request.json or {}).get("path") or "").strip()
    if not target_path:
        return jsonify({"error": "Path required"}), 400
    target_path = os.path.abspath(target_path)
    old_dir = get_download_dir()
    try:
        os.makedirs(target_path, exist_ok=True)
    except Exception as e:
        return jsonify({"error": f"Cannot create directory: {e}"}), 400

    moved = migrate_downloaded_tracks(old_dir, target_path)
    save_download_settings({"is_custom": True, "custom_path": target_path})
    DOWNLOAD_DIR = target_path
    logging.info("Download folder switched to: %s (moved %d tracks)", target_path, moved)
    return jsonify({"ok": True, "current_dir": DOWNLOAD_DIR, "moved_count": moved, "is_custom": True})

@app.route("/api/download_dir/reset", methods=["POST"])
def reset_to_default_download_dir():
    global DOWNLOAD_DIR
    old_dir = get_download_dir()
    moved = migrate_downloaded_tracks(old_dir, DEFAULT_DOWNLOAD_DIR)
    save_download_settings({"is_custom": False, "custom_path": ""})
    DOWNLOAD_DIR = DEFAULT_DOWNLOAD_DIR
    logging.info("Download folder reset to default: %s (moved %d tracks)", DEFAULT_DOWNLOAD_DIR, moved)
    return jsonify({"ok": True, "current_dir": DOWNLOAD_DIR, "moved_count": moved, "is_custom": False})

@app.route("/api/offline/list")
def list_offline():
    lib = load_local_lib()
    return jsonify([t for t in lib.get("offline", []) if find_offline_file(t.get("videoId"))])

@app.route("/api/offline/save", methods=["POST"])
def save_offline():
    track = (request.json or {}).get("track") or {}
    vid = track.get("videoId")
    if not vid:
        return jsonify({"error": "No videoId"}), 400

    saved_name = find_offline_file(vid)
    if not saved_name:
        cached_name = find_cached_file(vid)
        if cached_name:
            ext = cached_name.split(".")[-1]
            src = os.path.join(DOWNLOAD_DIR, cached_name)
            dst = os.path.join(DOWNLOAD_DIR, f"{vid}.{ext}")
            try:
                shutil.copy2(src, dst)
                saved_name = f"{vid}.{ext}"
            except Exception:
                pass

    if not saved_name:
        audio_url, ydl_headers, mime_type = resolve_audio_stream(vid)
        if audio_url:
            ext = "webm" if mime_type == "audio/webm" else "m4a"
            tmp_dst = os.path.join(DOWNLOAD_DIR, f"_dl_{vid}.{ext}")
            dst = os.path.join(DOWNLOAD_DIR, f"{vid}.{ext}")
            try:
                with HTTP_SESSION.get(audio_url, headers=ydl_headers, stream=True, timeout=30) as r:
                    if r.ok:
                        with open(tmp_dst, "wb") as f:
                            for chunk in r.iter_content(chunk_size=65536):
                                if chunk:
                                    f.write(chunk)
                        if os.path.exists(tmp_dst) and os.path.getsize(tmp_dst) > 10000:
                            os.replace(tmp_dst, dst)
                            saved_name = f"{vid}.{ext}"
            except Exception:
                if os.path.exists(tmp_dst):
                    try:
                        os.remove(tmp_dst)
                    except Exception:
                        pass

    if not saved_name:
        out_tpl = os.path.join(DOWNLOAD_DIR, f"{vid}.%(ext)s")
        attempts = [
            {"url": f"https://www.youtube.com/watch?v={vid}", "use_cookies": False},
            {"url": f"https://www.youtube.com/watch?v={vid}", "use_cookies": True},
        ]
        last_err = None
        for att in attempts:
            ydl_opts = {
                "format": "bestaudio/best",
                "outtmpl": out_tpl,
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
                "nocheckcertificate": True,
                "cachedir": os.path.join(USER_DATA_DIR, "ytdlp_cache"),
            }
            if att["use_cookies"] and os.path.exists(COOKIES_FILE):
                ydl_opts["cookiefile"] = COOKIES_FILE
            try:
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    ydl.download([att["url"]])
                saved_name = find_offline_file(vid)
                if saved_name:
                    last_err = None
                    break
            except Exception as e:
                last_err = e

        if not saved_name and last_err:
            return jsonify({"error": str(last_err)}), 500

    with LIB_LOCK:
        lib = load_local_lib()
        off = [t for t in lib.get("offline", []) if t.get("videoId") != vid]
        off.insert(0, track)
        lib["offline"] = off
        save_local_lib(lib)
    return jsonify({"ok": True})

@app.route("/api/offline/delete", methods=["POST"])
def delete_offline():
    vid = ((request.json or {}).get("videoId") or "").strip()
    if not vid:
        return jsonify({"error": "videoId required"}), 400
    target_name = find_offline_file(vid)
    deleted_file = False
    if target_name:
        for candidate_dir in [DOWNLOAD_DIR, DEFAULT_DOWNLOAD_DIR]:
            p = os.path.join(candidate_dir, target_name)
            if os.path.exists(p):
                try:
                    os.remove(p)
                    deleted_file = True
                except Exception as e:
                    logger.warning("Failed to delete %s: %s", p, e)
    with LIB_LOCK:
        lib = load_local_lib()
        lib["offline"] = [t for t in lib.get("offline", []) if t.get("videoId") != vid]
        save_local_lib(lib)
    return jsonify({"ok": True, "deleted": deleted_file})

@app.route("/api/backup/export")
def export_backup():
    return jsonify(load_local_lib())

@app.route("/api/backup/import", methods=["POST"])
def import_backup():
    data = request.json
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid backup JSON"}), 400
    lib = load_local_lib()
    lib.update(data)
    save_local_lib(lib)
    return jsonify({"ok": True})

@app.route("/api/save_cookie_string", methods=["POST"])
def save_cookie_string():
    global yt
    raw_cookie = ((request.json or {}).get("cookie") or "").strip()
    if "SAPISID" not in raw_cookie and "__Secure-3PAPISID" not in raw_cookie:
        return jsonify({"error": "No SAPISID found. Make sure you are logged into YouTube Music."}), 400
    try:
        sapisid = ""
        for p in raw_cookie.split(";"):
            p = p.strip()
            if p.startswith("__Secure-3PAPISID=") or p.startswith("SAPISID="):
                sapisid = p.split("=", 1)[1]
        ts = str(int(time.time()))
        sha = hashlib.sha1(f"{ts} {sapisid} https://music.youtube.com".encode()).hexdigest()
        auth_header = f"SAPISIDHASH {ts}_{sha}"
        browser_data = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept": "*/*",
            "Accept-Language": "en-US,en;q=0.9",
            "Content-Type": "application/json",
            "X-Goog-AuthUser": "0",
            "x-origin": "https://music.youtube.com",
            "Authorization": auth_header,
            "Cookie": raw_cookie
        }
        with open(BROWSER_FILE, "w", encoding="utf-8") as f:
            json.dump(browser_data, f, indent=2)
        sync_ytdlp_cookies_from_browser_json()
        yt = YTMusic(BROWSER_FILE)
        g_uid, account_handle = resolve_google_uid(yt, load_local_lib().get("cloud_profile", {}))
        if g_uid:
            lib = load_local_lib()
            cp = lib.setdefault("cloud_profile", {})
            cp["uid"] = g_uid
            cp["code"] = "RTM:" + g_uid
            cp["google_locked_uid"] = g_uid
            cp["google_account_handle"] = account_handle
            save_local_lib(lib)
            # ── Облачный логин после Google-входа ──
            try:
                info = yt.get_account_info() or {}
                cloud_result = cloud_sync.login_or_register(
                    g_uid, account_handle,
                    info.get("accountName", "Guest"),
                    (load_local_lib().get("cloud_profile", {}).get("custom_avatar") or "").strip()
                )
                if cloud_result:
                    lib = load_local_lib()
                    lib = cloud_sync.merge_cloud_into_local(cloud_result, lib)
                    save_local_lib(lib)
            except Exception as ce:
                logging.warning("Cloud login after Google sign-in failed: %s", ce)
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 400

@app.route("/api/cloud_vault/export")
def cloud_vault_export():
    lib = load_local_lib()
    uid = lib.get("cloud_profile", {}).get("uid")
    if uid:
        try:
            _write_json_atomic(data_path(f"vault_cache_{uid}.json"), lib)
        except Exception:
            pass
    return jsonify({
        "app": "ReTubeVault2007",
        "uid": uid,
        "plays_count": lib.get("plays_count", 0),
        "history": lib.get("history", [])[:60],
        "playlists": lib.get("playlists", {}),
        "liked": lib.get("liked", [])[:100],
        "friends": lib.get("friends", []),
        "cloud_profile": lib.get("cloud_profile", {})
    })

@app.route("/api/cloud_vault/import", methods=["POST"])
def cloud_vault_import():
    vault = request.json or {}
    if vault.get("app") != "ReTubeVault2007":
        return jsonify({"ok": False})
    lib = load_local_lib()
    expected_uid = (lib.get("cloud_profile") or {}).get("uid")
    if not expected_uid or vault.get("uid") != expected_uid:
        return jsonify({"ok": False, "error": "Account backup UID mismatch"}), 403
    if vault.get("plays_count", 0) > lib.get("plays_count", 0):
        lib["plays_count"] = vault["plays_count"]
    if vault.get("history"):
        lib["history"] = vault["history"]
    if vault.get("playlists"):
        lib["playlists"].update(vault["playlists"])
    if isinstance(vault.get("friends"), list):
        friends_by_id = {f.get("id"): f for f in lib.get("friends", []) if f.get("id")}
        for remote_friend in vault["friends"]:
            friend_id = remote_friend.get("id") if isinstance(remote_friend, dict) else None
            if not friend_id:
                continue
            local_friend = friends_by_id.get(friend_id)
            if local_friend is None:
                local_friend = dict(remote_friend)
                lib["friends"].append(local_friend)
                friends_by_id[friend_id] = local_friend
            else:
                local_cached = local_friend.get("cached") or {}
                remote_cached = remote_friend.get("cached") or {}
                local_friend.update({k: v for k, v in remote_friend.items() if k != "cached"})
                local_friend["cached"] = {**remote_cached, **local_cached}
                local_friend["pending"] = bool(local_friend.get("pending")) and bool(remote_friend.get("pending"))
    if vault.get("cloud_profile"):
        local_cp = lib.get("cloud_profile", {})
        remote_cp = vault["cloud_profile"]
        local_ts = int(local_cp.get("updated_ts", 0) or 0)
        remote_ts = int(remote_cp.get("updated_ts", 0) or 0)
        if (local_ts == 0 and remote_ts > 0) or (remote_ts > local_ts):
            identity_fields = {"uid", "code", "google_locked_uid", "google_account_handle"}
            lib["cloud_profile"].update({k: v for k, v in remote_cp.items() if k not in identity_fields})
    save_local_lib(lib, push_cloud=False)
    return jsonify({"ok": True})

@app.route("/api/save_headers", methods=["POST"])
def save_headers():
    global yt
    raw = (request.json or {}).get("headers", "").strip()
    if not raw:
        return jsonify({"error": "Empty headers"}), 400
    try:
        from ytmusicapi.auth.browser import setup_browser
        setup_browser(BROWSER_FILE, raw)
        sync_ytdlp_cookies_from_browser_json()
        yt = YTMusic(BROWSER_FILE)
        g_uid, account_handle = resolve_google_uid(yt, load_local_lib().get("cloud_profile", {}))
        if g_uid:
            lib = load_local_lib()
            cp = lib.setdefault("cloud_profile", {})
            cp["uid"] = g_uid
            cp["code"] = "RTM:" + g_uid
            cp["google_locked_uid"] = g_uid
            cp["google_account_handle"] = account_handle
            save_local_lib(lib)
            # ── Облачный логин после Google-входа ──
            try:
                info = yt.get_account_info() or {}
                cloud_result = cloud_sync.login_or_register(
                    g_uid, account_handle,
                    info.get("accountName", "Guest"),
                    (load_local_lib().get("cloud_profile", {}).get("custom_avatar") or "").strip()
                )
                if cloud_result:
                    lib = load_local_lib()
                    lib = cloud_sync.merge_cloud_into_local(cloud_result, lib)
                    save_local_lib(lib)
            except Exception as ce:
                logging.warning("Cloud login after Google sign-in failed: %s", ce)
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 400

@app.route("/api/logout", methods=["POST"])
def logout():
    global yt
    # Sign out of YouTube without erasing this device's local library and friends.
    for fname in (BROWSER_FILE, COOKIES_FILE):
        if os.path.exists(fname):
            try:
                os.remove(fname)
            except Exception:
                pass
    STREAM_CACHE.clear()
    yt = _LazyYTMusic()
    return jsonify({"ok": True})

_HOME_RAM_CACHE = {"ts": 0.0, "data": None}
@app.route("/api/home")
def get_home():
    if request.args.get("fresh") != "1" and _HOME_RAM_CACHE["data"] is not None and (time.time() - _HOME_RAM_CACHE["ts"]) < 240:
        return jsonify(_HOME_RAM_CACHE["data"])
    try:
        res = yt.get_home(limit=8)
        out = res if isinstance(res, list) else []
        if out:
            _HOME_RAM_CACHE["ts"] = time.time()
            _HOME_RAM_CACHE["data"] = out
        return jsonify(out)
    except Exception as e:
        if _HOME_RAM_CACHE["data"] is not None: return jsonify(_HOME_RAM_CACHE["data"])
        logging.warning("[YTM] /api/home error: %s", e)
        return jsonify({"error": str(e)}), 500

@app.route("/api/lyrics/<video_id>")
def get_lyrics(video_id):
    title = request.args.get("title", "").strip()
    artist = request.args.get("artist", "").strip()
    try:
        watch = yt.get_watch_playlist(videoId=video_id, limit=5)
        lyrics_id = watch.get("lyrics")
        if lyrics_id:
            try:
                data = yt.get_lyrics(lyrics_id, timestamps=True)
            except Exception:
                data = yt.get_lyrics(lyrics_id)
            raw_lyrics = data.get("lyrics", "")
            has_ts = bool(data.get("hasTimestamps"))
            lines = []
            if has_ts and isinstance(raw_lyrics, list):
                for item in raw_lyrics:
                    lines.append({
                        "text": getattr(item, "text", item.get("text", "") if isinstance(item, dict) else str(item)),
                        "start": getattr(item, "start_time", item.get("start_time", 0) if isinstance(item, dict) else 0),
                        "end": getattr(item, "end_time", item.get("end_time", 0) if isinstance(item, dict) else 0)
                    })
                plain_text = "\n".join(x["text"] for x in lines)
            else:
                plain_text = raw_lyrics if isinstance(raw_lyrics, str) else str(raw_lyrics)
            if plain_text:
                return jsonify({"lyrics": plain_text, "lines": lines, "hasTimestamps": has_ts, "source": data.get("source", "YouTube Music")})
    except Exception:
        pass

    if title:
        try:
            r = requests.get("https://lrclib.net/api/search", params={"track_name": title, "artist_name": artist}, timeout=6)
            items = r.json() if r.ok else []
            if items:
                best = next((x for x in items if x.get("syncedLyrics")), items[0])
                synced = best.get("syncedLyrics") or ""
                if synced:
                    lines = []
                    for ln in synced.splitlines():
                        m = re.match(r"\[(\d+):(\d+(?:\.\d+)?)\]\s*(.*)", ln)
                        if m:
                            ms = int((int(m.group(1)) * 60 + float(m.group(2))) * 1000)
                            lines.append({"text": m.group(3) or "♪", "start": ms, "end": ms + 4000})
                    if lines:
                        return jsonify({"lyrics": "\n".join(x["text"] for x in lines), "lines": lines, "hasTimestamps": True, "source": "LRCLIB Synced"})
                if best.get("plainLyrics"):
                    return jsonify({"lyrics": best["plainLyrics"], "lines": [], "hasTimestamps": False, "source": "LRCLIB"})
        except Exception:
            pass
    return jsonify({"lyrics": "Lyrics not available for this track.", "lines": [], "hasTimestamps": False, "source": ""})


# === MY WAVE (SMART PERSONALIZED MUSIC RADIO) ===
_WAVE_MOOD_KEYWORDS = {
    "energetic": ["phonk", "rock", "metal", "remix", "club", "dance", "workout", "trap", "drum", "bass", "hard", "hyperpop", "edm", "fast", "mix"],
    "chill": ["chill", "lofi", "lo-fi", "acoustic", "ambient", "slowed", "soft", "relax", "night", "vibe", "indie", "jazz", "bossa"],
    "sad": ["sad", "slowed", "reverb", "cry", "alone", "heartbreak", "melancholy", "piano"],
    "focus": ["instrumental", "lofi", "ambient", "synthwave", "soundtrack", "ost", "study", "focus", "classical", "piano", "beats"],
}
_WAVE_MOOD_QUERIES = {
    "energetic": ["energetic workout music", "upbeat electronic rock"],
    "chill": ["chill lofi indie vibes", "relaxing night music"],
    "sad": ["melancholic indie sad songs", "slowed emotional music"],
    "focus": ["instrumental focus synthwave lofi", "ambient study beats"],
}

def _wave_norm_track(t):
    vid = (t or {}).get("videoId")
    if not vid:
        return None
    artists = t.get("artists") or []
    if not artists and t.get("artist"):
        artists = [{"name": str(t.get("artist"))}]
    return {
        "videoId": vid,
        "title": t.get("title") or "Unknown",
        "artists": artists,
        "thumbnails": t.get("thumbnails") or t.get("thumbnail") or [],
        "duration": t.get("duration") or t.get("length") or "",
    }

def _wave_primary_artist(t):
    arts = (t or {}).get("artists") or []
    if arts and isinstance(arts[0], dict):
        return str(arts[0].get("name") or "").strip().lower()
    if arts and isinstance(arts[0], str):
        return arts[0].strip().lower()
    return ""

@app.route("/api/wave/feedback", methods=["POST"])
def api_wave_feedback():
    body = request.json or {}
    action = str(body.get("action") or "").strip().lower()
    track = body.get("track") or {}
    vid = str(track.get("videoId") or body.get("videoId") or "").strip()
    if not vid or action not in ("skip", "finish", "like", "dislike"):
        return jsonify({"ok": False}), 400
    lib = load_local_lib()
    wp = lib.setdefault("wave_profile", {})
    scores = wp.setdefault("artist_scores", {})
    disliked = wp.setdefault("disliked_ids", [])
    boosted = wp.setdefault("boosted_ids", [])
    artist = _wave_primary_artist(track)

    if action == "dislike":
        if vid not in disliked:
            disliked.insert(0, vid)
        if artist:
            scores[artist] = round(max(-10.0, float(scores.get(artist, 0.0)) - 3.5), 2)
    elif action == "skip":
        if artist:
            scores[artist] = round(max(-10.0, float(scores.get(artist, 0.0)) - 1.5), 2)
    elif action in ("finish", "like"):
        delta = 2.5 if action == "like" else 1.2
        if artist:
            scores[artist] = round(min(25.0, float(scores.get(artist, 0.0)) + delta), 2)
        if vid in disliked:
            disliked.remove(vid)
        if vid not in boosted:
            boosted.insert(0, vid)

    wp["disliked_ids"] = disliked[:200]
    wp["boosted_ids"] = boosted[:80]
    if len(scores) > 300:
        top_items = sorted(scores.items(), key=lambda kv: abs(kv[1]), reverse=True)[:250]
        wp["artist_scores"] = dict(top_items)
    save_local_lib(lib)
    return jsonify({"ok": True})

@app.route("/api/wave/next", methods=["POST"])
def api_wave_next():
    import random
    from concurrent.futures import ThreadPoolExecutor, as_completed

    body = request.json or {}
    character = str(body.get("character") or "mix").strip().lower()
    mood = str(body.get("mood") or "any").strip().lower()
    exclude_ids = set(str(x) for x in (body.get("exclude") or []) if x)
    limit = max(8, min(25, int(body.get("limit") or 16)))

    lib = load_local_lib()
    liked = lib.get("liked") or []
    history = lib.get("history") or []
    playlists = lib.get("playlists") or {}
    wp = lib.get("wave_profile") or {}
    artist_scores = dict(wp.get("artist_scores") or {})
    disliked_ids = set(wp.get("disliked_ids") or [])
    boosted_ids = set(wp.get("boosted_ids") or [])

    known_ids = set()
    seed_pool = []

    def _add_seed(tr, w):
        nt = _wave_norm_track(tr)
        if not nt or nt["videoId"] in disliked_ids:
            return
        known_ids.add(nt["videoId"])
        a = _wave_primary_artist(nt)
        if a:
            artist_scores[a] = artist_scores.get(a, 0.0) + w
        seed_pool.append((nt, w + max(0.0, float(artist_scores.get(a, 0.0)) * 0.2)))

    for i, t in enumerate(liked[:80]):
        _add_seed(t, 3.2 if i < 20 else 2.2)
    for i, t in enumerate(history[:50]):
        _add_seed(t, 2.6 if i < 12 else 1.5)
    for pl_tracks in playlists.values():
        if isinstance(pl_tracks, list):
            for t in pl_tracks[:30]:
                _add_seed(t, 1.3)

    seen_s = {}
    for nt, w in seed_pool:
        vid = nt["videoId"]
        bonus = 2.0 if vid in boosted_ids else 0.0
        if vid not in seen_s or seen_s[vid][1] < w + bonus:
            seen_s[vid] = (nt, w + bonus)
    unique_seeds = list(seen_s.values())

    chosen_seeds = []
    if unique_seeds:
        pool_copy = list(unique_seeds)
        used_seed_artists = set()
        for _ in range(min(4, len(pool_copy))):
            weights = []
            for nt, w in pool_copy:
                a = _wave_primary_artist(nt)
                pen = 0.25 if (a and a in used_seed_artists) else 1.0
                weights.append(max(0.1, w * pen))
            pick = random.choices(pool_copy, weights=weights, k=1)[0]
            chosen_seeds.append(pick[0])
            pa = _wave_primary_artist(pick[0])
            if pa:
                used_seed_artists.add(pa)
            pool_copy.remove(pick)

    candidates = []
    seed_artists_display = []
    for s in chosen_seeds:
        arts = s.get("artists") or []
        if arts and isinstance(arts[0], dict) and arts[0].get("name"):
            nm = arts[0]["name"]
            if nm not in seed_artists_display:
                seed_artists_display.append(nm)

    def _fetch_radio_seed(vid):
        try:
            w = yt.get_watch_playlist(videoId=vid, radio=True, limit=20)
            return [_wave_norm_track(x) for x in (w.get("tracks") or []) if x]
        except Exception:
            return []

    def _fetch_search_query(q):
        try:
            res = yt.search(q, filter="songs", limit=15)
            return [_wave_norm_track(x) for x in (res or []) if x]
        except Exception:
            return []

    tasks = []
    with ThreadPoolExecutor(max_workers=5) as ex:
        for s in chosen_seeds[:3]:
            tasks.append(ex.submit(_fetch_radio_seed, s["videoId"]))
        if mood in _WAVE_MOOD_QUERIES:
            mq = random.choice(_WAVE_MOOD_QUERIES[mood])
            if seed_artists_display and random.random() < 0.6:
                mq = f"{seed_artists_display[0]} {mq.split()[0]}"
            tasks.append(ex.submit(_fetch_search_query, mq))
        elif character == "popular" or not chosen_seeds:
            tasks.append(ex.submit(_fetch_search_query, "top hits 2025 2026"))
            if not chosen_seeds:
                tasks.append(ex.submit(_fetch_search_query, "popular music mix"))
        for fut in as_completed(tasks):
            try:
                for tr in (fut.result() or []):
                    if tr:
                        candidates.append(tr)
            except Exception:
                pass

    if character == "favorite":
        fav_pool = [_wave_norm_track(t) for t in (liked[:50] + history[:30])]
        random.shuffle(fav_pool)
        candidates.extend([t for t in fav_pool if t][:20])

    mood_kws = _WAVE_MOOD_KEYWORDS.get(mood, [])
    scored = []
    seen_vid = set()
    seen_sig = set()
    for tr in candidates:
        vid = tr["videoId"]
        if vid in seen_vid or vid in exclude_ids or vid in disliked_ids:
            continue
        a = _wave_primary_artist(tr)
        sig = (re.sub(r"\W+", "", tr["title"].lower())[:24], re.sub(r"\W+", "", a)[:18])
        if sig in seen_sig:
            continue
        seen_vid.add(vid)
        seen_sig.add(sig)

        is_known = vid in known_ids
        if character == "discovery" and is_known:
            continue

        a_score = float(artist_scores.get(a, 0.0))
        if a_score <= -4.0:
            continue

        sc = random.uniform(0.0, 2.2)
        if character == "favorite":
            sc += (4.0 if is_known else 0.0) + min(5.0, a_score * 0.7)
        elif character == "discovery":
            sc += (2.5 if a_score == 0.0 else min(2.0, a_score * 0.25))
        elif character == "popular":
            sc += (1.0 if not is_known else 1.5) + min(2.5, a_score * 0.3)
        else:
            sc += (1.2 if is_known else 1.8) + min(4.0, a_score * 0.45)

        if mood_kws:
            hay = (tr["title"] + " " + a).lower()
            if any(k in hay for k in mood_kws):
                sc += 2.6

        scored.append((sc, tr))

    scored.sort(key=lambda x: x[0], reverse=True)

    final_tracks = []
    artist_counts = {}
    last_artist = ""
    leftovers = []
    for _, tr in scored:
        if len(final_tracks) >= limit:
            break
        a = _wave_primary_artist(tr)
        if a and (a == last_artist or artist_counts.get(a, 0) >= 2):
            leftovers.append(tr)
            continue
        final_tracks.append(tr)
        if a:
            artist_counts[a] = artist_counts.get(a, 0) + 1
            last_artist = a
    for tr in leftovers:
        if len(final_tracks) >= limit:
            break
        final_tracks.append(tr)

    seed_label = (", ".join(seed_artists_display[:3])) if seed_artists_display else "Trending & Fresh Picks"
    return jsonify({
        "tracks": final_tracks,
        "seed_label": seed_label,
        "character": character,
        "mood": mood,
    })

@app.route("/api/radio/<video_id>")
def get_radio(video_id):
    try:
        watch = yt.get_watch_playlist(videoId=video_id, radio=True, limit=25)
        norm = []
        for t in watch.get("tracks", []):
            if t.get("videoId"):
                norm.append({
                    "videoId": t["videoId"],
                    "title": t.get("title", "Unknown"),
                    "artists": t.get("artists", []),
                    "thumbnails": t.get("thumbnail", t.get("thumbnails", [])),
                    "duration": t.get("length", t.get("duration", ""))
                })
        return jsonify(norm)
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/like", methods=["POST"])
def toggle_like():
    data = request.json or {}
    track = data.get("track") or data
    vid = track.get("videoId")
    if not vid:
        return jsonify({"error": "Invalid track"}), 400
    lib = load_local_lib()
    currently_liked = any(t.get("videoId") == vid for t in lib["liked"])
    target_state = not currently_liked
    if os.path.exists(BROWSER_FILE):
        try:
            yt.rate_song(vid, "LIKE" if target_state else "INDIFFERENT")
        except Exception as e:
            return jsonify({"error": "YTM Sync failed: " + str(e)}), 500
    if target_state:
        lib["liked"].insert(0, track)
    else:
        lib["liked"] = [t for t in lib["liked"] if t.get("videoId") != vid]
    save_local_lib(lib)
    return jsonify({"liked": target_state})

@app.route("/api/playlists")
def get_playlists():
    if os.path.exists(BROWSER_FILE):
        try:
            return jsonify(yt.get_library_playlists(limit=40))
        except Exception as e:
            return jsonify({"error": str(e)}), 500
    lib = load_local_lib()
    return jsonify([{"playlistId": "local_" + k, "title": k, "count": len(v)} for k, v in lib["playlists"].items()])

@app.route("/api/playlists/create", methods=["POST"])
def create_playlist():
    title = ((request.json or {}).get("title") or "").strip()
    if not title:
        return jsonify({"error": "Title required"}), 400
    if os.path.exists(BROWSER_FILE):
        try:
            pid = yt.create_playlist(title, "Created via ReTube Musical 2007")
            return jsonify({"ok": True, "playlistId": pid})
        except Exception as e:
            return jsonify({"error": str(e)}), 500
    lib = load_local_lib()
    lib["playlists"][title] = []
    save_local_lib(lib)
    return jsonify({"ok": True, "playlistId": "local_" + title})

@app.route("/api/playlists/add_track", methods=["POST"])
def add_track_to_playlist():
    data = request.json or {}
    pid, track = data.get("playlistId"), data.get("track") or {}
    vid = track.get("videoId")
    if not pid or not vid:
        return jsonify({"error": "Missing data"}), 400
    if os.path.exists(BROWSER_FILE) and not pid.startswith("local_"):
        try:
            yt.add_playlist_items(pid, [vid])
            return jsonify({"ok": True})
        except Exception as e:
            return jsonify({"error": str(e)}), 500
    lib = load_local_lib()
    lib["playlists"].setdefault(pid.replace("local_", "", 1), []).append(track)
    save_local_lib(lib)
    return jsonify({"ok": True})

@app.route("/api/playlists/remove_track", methods=["POST"])
def remove_track_from_playlist():
    data = request.json or {}
    pid, vid, set_vid = data.get("playlistId"), data.get("videoId"), data.get("setVideoId")
    if not pid or not vid:
        return jsonify({"error": "Missing data"}), 400
    if os.path.exists(BROWSER_FILE) and not pid.startswith("local_"):
        try:
            if set_vid:
                yt.remove_playlist_items(pid, [{"videoId": vid, "setVideoId": set_vid}])
            else:
                pl = yt.get_playlist(pid, limit=100)
                match = [t for t in pl.get("tracks", []) if t.get("videoId") == vid and t.get("setVideoId")]
                if match:
                    yt.remove_playlist_items(pid, [{"videoId": vid, "setVideoId": match[0]["setVideoId"]}])
            return jsonify({"ok": True})
        except Exception as e:
            return jsonify({"error": str(e)}), 500
    lib = load_local_lib()
    name = pid.replace("local_", "", 1)
    lib["playlists"][name] = [t for t in lib["playlists"].get(name, []) if t.get("videoId") != vid]
    save_local_lib(lib)
    return jsonify({"ok": True})

@app.route("/api/liked")
def get_liked():
    if os.path.exists(BROWSER_FILE):
        try:
            liked = yt.get_liked_songs(limit=80)
            tracks = liked.get("tracks", [])
            lib = load_local_lib()
            lib["liked"] = tracks
            save_local_lib(lib)
            return jsonify(tracks)
        except Exception as e:
            return jsonify({"error": str(e)}), 500
    return jsonify(load_local_lib()["liked"])

@app.route("/api/playlist/<playlist_id>")
def get_playlist_tracks(playlist_id):
    if playlist_id.startswith("local_"):
        name = playlist_id.replace("local_", "", 1)
        return jsonify({"title": name, "tracks": load_local_lib()["playlists"].get(name, [])})
    try:
        if playlist_id.startswith("MPRE") or playlist_id.startswith("OLAK"):
            alb = yt.get_album(playlist_id)
            return jsonify({"title": alb.get("title", "Album"), "description": ", ".join(a["name"] for a in alb.get("artists", [])), "thumbnails": alb.get("thumbnails", []), "tracks": alb.get("tracks", [])})
        return jsonify(yt.get_playlist(playlist_id, limit=100))
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/artist/<browse_id>")
def get_artist_page(browse_id):
    try:
        art = yt.get_artist(browse_id)
        return jsonify({"name": art.get("name", "Artist"), "description": art.get("description", ""), "thumbnails": art.get("thumbnails", []), "tracks": (art.get("songs") or {}).get("results", [])})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/search")
def search():
    q, f = request.args.get("q", ""), request.args.get("filter", "songs")
    if not q:
        return jsonify([])
    try:
        res = yt.search(q, filter=f, limit=25)
        return jsonify(res if isinstance(res, list) else [])
    except Exception as e:
        logging.warning("[YTM] /api/search error: %s", e)
        return jsonify({"error": str(e)}), 500

STREAM_CACHE = {}       # {video_id: (audio_url, headers, mime_type, expires_at)}
STREAM_ALT_CACHE = {}   # {video_id: [(url, hdrs, mime), ...]}
STREAM_FAIL_CACHE = {}  # {video_id: expires_at}
AUDIO_PREFIX_RAM = {}   # {video_id: (bytes, clen, mime, ts)}
DOWNLOADING_CACHE = set()
PREFETCH_SEM = threading.Semaphore(1)
AUDIO_FG_LOCK = threading.Lock()
AUDIO_BG_LOCK = threading.Lock()
ACTIVE_AUDIO_FG = 0

HTTP_SESSION = requests.Session()
_http_adp = requests.adapters.HTTPAdapter(pool_connections=32, pool_maxsize=32)
HTTP_SESSION.mount("http://", _http_adp)
HTTP_SESSION.mount("https://", _http_adp)
_orig_http_send = HTTP_SESSION.send
def _watched_http_send(prep, **kwargs):
    try:
        return _orig_http_send(prep, **kwargs)
    except Exception as _he:
        u = str(getattr(prep, "url", "") or "")
        if "workers.dev" not in u and "127.0.0.1" not in u and "localhost" not in u:
            _h = _urlparse.urlsplit(u).hostname or ""
            auto_bypass.report_failure(type(_he).__name__, host=_h)
        raise
HTTP_SESSION.send = _watched_http_send

def find_cached_file(video_id):
    for ext in ("m4a", "webm", "mp4", "mp3", "opus"):
        p = os.path.join(DOWNLOAD_DIR, f"_cache_{video_id}.{ext}")
        if os.path.exists(p) and os.path.getsize(p) > 10000:
            return f"_cache_{video_id}.{ext}"
    return None

def _gv_range_url(url, start, end):
    try:
        if "googlevideo.com/videoplayback" in (url or ""):
            u = _urlparse.urlsplit(url)
            q = _urlparse.parse_qs(u.query, keep_blank_values=True)
            q["range"] = [f"{start}-{end}"]
            q.setdefault("rbuf", ["0"])
            new_q = _urlparse.urlencode(q, doseq=True)
            return _urlparse.urlunsplit((u.scheme, u.netloc, u.path, new_q, u.fragment)), True
    except Exception:
        pass
    return url, False

def _gv_clen(url):
    try:
        m = re.search(r"[?&]clen=(\d+)", str(url or ""))
        if m:
            return int(m.group(1))
    except Exception:
        pass
    return 0

def _pick_audio_candidates_from_info(info):
    fmts = (info or {}).get("formats") or []
    base_headers = dict(info.get("http_headers") or {"User-Agent": "Mozilla/5.0"})
    audio_only = []
    combined = []
    for f in fmts:
        u = f.get("url")
        proto = str(f.get("protocol") or "")
        if not u or ".m3u8" in u or "m3u8" in proto or "sabr" in proto:
            continue
        acodec = f.get("acodec")
        if not acodec or acodec == "none":
            continue
        vcodec = f.get("vcodec")
        ext = str(f.get("ext") or "m4a").lower()
        mime = "audio/webm" if ext in ("webm", "opus") else "audio/mp4"
        hdrs = dict(f.get("http_headers") or base_headers)
        abr = float(f.get("abr") or f.get("tbr") or 0)
        is_m4a = 1 if ext == "m4a" else 0
        if vcodec == "none":
            audio_only.append((is_m4a, abr, u, hdrs, mime))
        else:
            combined.append((is_m4a, abr, u, hdrs, mime))

    audio_only.sort(key=lambda x: (x[0], x[1]), reverse=True)
    combined.sort(key=lambda x: (x[0], x[1]), reverse=True)
    picked = []
    seen_mime = set()
    for item in audio_only:
        if item[4] not in seen_mime:
            seen_mime.add(item[4])
            picked.append((item[2], item[3], item[4]))
        if len(picked) >= 2:
            break
    if combined:
        c = combined[0]
        picked.append((c[2], c[3], c[4]))
    return picked

def resolve_audio_stream(video_id, allow_fail_cache=True, is_bg=False, skip_nocookies=False):
    now = time.time()
    cached = STREAM_CACHE.get(video_id)
    if cached and cached[3] > now:
        return cached[0], cached[1], cached[2]
    if allow_fail_cache and STREAM_FAIL_CACHE.get(video_id, 0) > now:
        return None, None, None
    if is_bg and ACTIVE_AUDIO_FG > 0:
        return None, None, None

    if not skip_nocookies and _is_port_open(3000):
        try:
            _tf = time.time()
            _rf = requests.get(f"http://127.0.0.1:3000/api/audio_fast/{video_id}", proxies={"http": None, "https": None}, timeout=2.5)
            if _rf.ok:
                _jf = _rf.json()
                _fu = _jf.get("url")
                if _fu and _fu.startswith("http"):
                    _fh = _jf.get("headers") or {"User-Agent": "Mozilla/5.0"}
                    _fm = _jf.get("mime") or "audio/mp4"
                    _h = _urlparse.urlsplit(_fu).hostname or ""
                    if _h.endswith(".googlevideo.com"): auto_bypass.set_last_gv_host(_h)
                    STREAM_CACHE[video_id] = (_fu, _fh, _fm, time.time() + 10800)
                    STREAM_FAIL_CACHE.pop(video_id, None)
                    debug_logger.log(f"[AUDIO] fast-node {video_id} ({_jf.get('source','node')}, {_fm}) in {time.time() - _tf:.2f}s")
                    return _fu, _fh, _fm
        except Exception:
            pass

    yt_url = f"https://www.youtube.com/watch?v={video_id}"
    ytm_url = f"https://music.youtube.com/watch?v={video_id}"
    attempts = [] if skip_nocookies else [("default_nocookies", yt_url), ("android_vr", yt_url)]
    if os.path.exists(COOKIES_FILE):
        attempts.append(("cookies", yt_url))
        attempts.append(("cookies_tv", yt_url))
        if not is_bg:
            attempts.append(("cookies_tv", ytm_url))

    unavailable = False
    lock = AUDIO_BG_LOCK if is_bg else AUDIO_FG_LOCK
    slot = "audio_bg" if is_bg else "audio_fg"
    t0 = time.time()
    with lock:
        cached = STREAM_CACHE.get(video_id)
        if cached and cached[3] > time.time():
            return cached[0], cached[1], cached[2]
        if is_bg and ACTIVE_AUDIO_FG > 0:
            return None, None, None

        for mode, url in attempts:
            if is_bg and ACTIVE_AUDIO_FG > 0:
                return None, None, None
            try:
                ydl = _get_ydl_instance(mode, slot=slot)
                info = ydl.extract_info(url, download=False)
                if not info:
                    continue
                cands = _pick_audio_candidates_from_info(info)
                if cands:
                    cand_url, cand_hdrs, cand_mime = cands[0]
                    h = _urlparse.urlsplit(cand_url).hostname or ""
                    if h.endswith(".googlevideo.com"):
                        auto_bypass.set_last_gv_host(h)
                    STREAM_CACHE[video_id] = (cand_url, cand_hdrs, cand_mime, time.time() + 10800)
                    STREAM_ALT_CACHE[video_id] = list(cands[1:])
                    STREAM_FAIL_CACHE.pop(video_id, None)
                    debug_logger.log(f"[AUDIO] resolved {video_id} ({slot}/{mode}, {cand_mime}) in {time.time() - t0:.2f}s")
                    return cand_url, cand_hdrs, cand_mime
                raw_fmts = info.get("formats") or []
                protos = sorted(set(str(f.get("protocol") or "") for f in raw_fmts))[:5]
                debug_logger.log(f"[AUDIO] {video_id} {mode}: 0 usable audio (total_fmts={len(raw_fmts)}, protos={protos})")
            except Exception as e:
                err_txt = str(e)
                print(f"[AUDIO] {video_id} {mode} failed: {err_txt[:140]}", flush=True)
                debug_logger.log(f"[AUDIO] {video_id} {mode} failed: {err_txt[:140]}")
                if "Video unavailable" in err_txt or "Private video" in err_txt:
                    unavailable = True
                    if mode == "cookies" or not os.path.exists(COOKIES_FILE):
                        break

    if not unavailable and not is_bg and _is_port_open(3000):
        try:
            r = requests.get(f"http://127.0.0.1:3000/api/video/{video_id}?q=360", proxies={"http": None, "https": None}, timeout=10)
            if r.ok:
                j = r.json()
                a_rel = j.get("audioUrl")
                if a_rel and a_rel.startswith("/api/stream/"):
                    local_u = f"http://127.0.0.1:3000{a_rel}"
                    STREAM_CACHE[video_id] = (local_u, {}, "audio/mp4", time.time() + 1800)
                    return local_u, {}, "audio/mp4"
        except Exception:
            pass

    STREAM_FAIL_CACHE[video_id] = time.time() + (90 if unavailable else 15)
    return None, None, None

def download_to_disk_cache(video_id):
    """Лёгкий фоновый прогрев: резолвит URL и кладёт первые 256KB в RAM, не забивая 4G-канал!"""
    if find_offline_file(video_id) or find_cached_file(video_id) or video_id in DOWNLOADING_CACHE:
        return
    hit = AUDIO_PREFIX_RAM.get(video_id)
    if hit and (time.time() - hit[3]) < 600:
        return
    if STREAM_FAIL_CACHE.get(video_id, 0) > time.time() or ACTIVE_AUDIO_FG > 0:
        return

    DOWNLOADING_CACHE.add(video_id)
    try:
        with PREFETCH_SEM:
            if ACTIVE_AUDIO_FG > 0 or find_offline_file(video_id) or find_cached_file(video_id):
                return
            audio_url, ydl_headers, mime_type = resolve_audio_stream(video_id, is_bg=True)
            if not audio_url or ACTIVE_AUDIO_FG > 0:
                return
            clen = _gv_clen(audio_url)
            if clen > 0 and "googlevideo.com/videoplayback" in audio_url:
                end = min(262143, clen - 1)
                hdrs = dict(ydl_headers or {})
                hdrs.pop("Range", None)
                fetch_url, _ = _gv_range_url(audio_url, 0, end)
                try:
                    r = HTTP_SESSION.get(fetch_url, headers=hdrs, timeout=8)
                    if r.ok and len(r.content) > 4096:
                        if len(AUDIO_PREFIX_RAM) >= 16:
                            AUDIO_PREFIX_RAM.pop(next(iter(AUDIO_PREFIX_RAM)), None)
                        AUDIO_PREFIX_RAM[video_id] = (r.content, clen, r.headers.get("Content-Type", mime_type), time.time())
                except Exception:
                    pass
    finally:
        DOWNLOADING_CACHE.discard(video_id)

@app.route("/api/prefetch/<video_id>", methods=["POST", "GET"])
def prefetch_audio(video_id):
    if not video_id:
        return jsonify({"ok": False})
    if find_offline_file(video_id) or find_cached_file(video_id) or video_id in AUDIO_PREFIX_RAM:
        return jsonify({"ok": True, "status": "cached"})
    if STREAM_FAIL_CACHE.get(video_id, 0) > time.time():
        return jsonify({"ok": False, "status": "unavailable"})

    threading.Thread(target=download_to_disk_cache, args=(video_id,), daemon=True).start()
    return jsonify({"ok": True, "status": "warming"})

@app.route("/api/stream/<video_id>")
def stream_audio(video_id):
    global ACTIVE_AUDIO_FG
    if "Range" not in request.headers or request.headers.get("Range") == "bytes=0-":
        with LIB_LOCK:
            lib = load_local_lib()
            lib["plays_count"] = lib.get("plays_count", 0) + 1
            save_local_lib(lib)

    saved_name = find_offline_file(video_id)
    if saved_name:
        dir_to_send = DOWNLOAD_DIR if os.path.exists(os.path.join(DOWNLOAD_DIR, saved_name)) else DEFAULT_DOWNLOAD_DIR
        return send_from_directory(dir_to_send, saved_name, conditional=True)

    cached_name = find_cached_file(video_id)
    if cached_name:
        return send_from_directory(DOWNLOAD_DIR, cached_name, conditional=True)

    rng_hdr = request.headers.get("Range")
    start, req_end = 0, None
    if rng_hdr:
        rm = re.match(r"bytes=(\d+)-(\d*)", rng_hdr)
        if rm:
            start = int(rm.group(1))
            if rm.group(2):
                req_end = int(rm.group(2))

    # Мгновенная отдача первых 256KB из RAM-прогрева (0ms!)
    if start == 0:
        pre = AUDIO_PREFIX_RAM.get(video_id)
        if pre and (time.time() - pre[3]) < 600:
            buf, clen, mime, _ = pre
            if req_end is not None and req_end < len(buf):
                sl = buf[:req_end + 1]
            else:
                sl = buf
            return Response(
                sl,
                status=206,
                headers={
                    "Accept-Ranges": "bytes",
                    "Content-Type": mime,
                    "Content-Length": str(len(sl)),
                    "Content-Range": f"bytes 0-{len(sl) - 1}/{clen}",
                    "Cache-Control": "public, max-age=86400",
                }
            )

    ACTIVE_AUDIO_FG += 1
    try:
        force_skip_nc = False
        for attempt in range(4):
            audio_url, ydl_headers, mime_type = resolve_audio_stream(
                video_id,
                allow_fail_cache=(attempt == 0),
                is_bg=False,
                skip_nocookies=force_skip_nc
            )
            if not audio_url:
                break
            try:
                req_headers = dict(ydl_headers or {})
                req_headers.pop("Range", None)
                is_local_node = audio_url.startswith("http://127.0.0.1:3000")
                req_kw = {"stream": True, "timeout": (6, 15)}
                if is_local_node:
                    req_kw["proxies"] = {"http": None, "https": None}
                clen = _gv_clen(audio_url)

                if "googlevideo.com/videoplayback" in audio_url and clen > 0:
                    max_end = clen - 1
                    chunk_sz = 262144 if start == 0 else 2097152
                    end = min(req_end, max_end) if req_end is not None else min(start + chunk_sz - 1, max_end)
                    end = max(start, end)
                    fetch_url, _ = _gv_range_url(audio_url, start, end)
                    req = HTTP_SESSION.get(fetch_url, headers=req_headers, **req_kw)
                    if req.status_code == 403:
                        req.close()
                        hdr2 = dict(req_headers)
                        hdr2["Range"] = f"bytes={start}-{end}"
                        req = HTTP_SESSION.get(audio_url, headers=hdr2, **req_kw)
                    if req.status_code < 400:
                        chunk_len = int(req.headers.get("Content-Length") or (end - start + 1))
                        actual_end = start + chunk_len - 1
                        resp_headers = {
                            "Accept-Ranges": "bytes",
                            "Content-Type": req.headers.get("Content-Type", mime_type),
                            "Content-Length": str(chunk_len),
                            "Content-Range": f"bytes {start}-{actual_end}/{clen}",
                            "Cache-Control": "public, max-age=86400"
                        }
                        return Response(req.iter_content(chunk_size=65536), status=206, headers=resp_headers)
                    print(f"[AUDIO] {video_id} CDN HTTP {req.status_code} (attempt={attempt})", flush=True)
                    debug_logger.log(f"[AUDIO] {video_id} CDN HTTP {req.status_code} (attempt={attempt})")
                    req.close()
                else:
                    if rng_hdr:
                        req_headers["Range"] = rng_hdr
                    req = HTTP_SESSION.get(audio_url, headers=req_headers, **req_kw)
                    if req.status_code < 400:
                        resp_headers = {
                            "Accept-Ranges": "bytes",
                            "Content-Type": req.headers.get("Content-Type", mime_type),
                            "Cache-Control": "public, max-age=86400"
                        }
                        if "Content-Length" in req.headers:
                            resp_headers["Content-Length"] = req.headers["Content-Length"]
                        if "Content-Range" in req.headers:
                            resp_headers["Content-Range"] = req.headers["Content-Range"]
                        return Response(req.iter_content(chunk_size=65536), status=req.status_code, headers=resp_headers)
                    print(f"[AUDIO] {video_id} stream HTTP {req.status_code} (attempt={attempt})", flush=True)
                    debug_logger.log(f"[AUDIO] {video_id} stream HTTP {req.status_code} (attempt={attempt})")
                    req.close()
            except Exception as _se:
                debug_logger.log(f"[AUDIO] stream_audio err {video_id}: {type(_se).__name__}: {str(_se)[:100]}")

            # Переключаемся на запасной формат (webm/combined) без повторного yt-dlp, если он есть
            alts = STREAM_ALT_CACHE.get(video_id) or []
            if alts:
                nxt = alts.pop(0)
                STREAM_CACHE[video_id] = (nxt[0], nxt[1], nxt[2], time.time() + 3600)
            else:
                STREAM_CACHE.pop(video_id, None)
                force_skip_nc = True
    finally:
        ACTIVE_AUDIO_FG = max(0, ACTIVE_AUDIO_FG - 1)

    print(f"[AUDIO] stream_audio 500 for {video_id}", flush=True)
    debug_logger.log(f"[AUDIO] stream_audio 500 for {video_id}")
    return jsonify({"error": "Stream unavailable"}), 500

def parse_ver_tuple(v_str):
    nums = [int(x) for x in re.findall(r"\d+", str(v_str or "0"))]
    return tuple(nums + [0] * max(0, 3 - len(nums)))

@app.route("/api/check_update")
def check_github_update():
    is_mock = request.args.get("mock") == "1"
    if is_mock:
        return jsonify({
            "update_available": True,
            "mandatory": False,
            "is_test": True,
            "current_version": f"{APP_VERSION} (b{APP_BUILD})" if APP_BUILD > 1 else APP_VERSION,
            "latest_version": f"{APP_VERSION}-test",
            "release_name": f"ReTube Musical v{APP_VERSION} (Test Preview)",
            "notes": "• Theme-aware Update Window (adapts to every skin)\n• Build-level hotfix updates without bumping GitHub tag\n• MyTube HD 1080p60 & instant Home feed",
            "download_url": f"https://github.com/{GITHUB_REPO}/releases"
        })
    try:
        r = requests.get(
            f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest",
            headers={"Accept": "application/vnd.github+json", "User-Agent": "ReTubeMusical2007"},
            timeout=5
        )
        if r.ok:
            rel = r.json()
            tag = (rel.get("tag_name") or "").lstrip("vV")
            raw_body = rel.get("body") or ""

            is_android = bool(os.environ.get("ANDROID_ARGUMENT") or os.environ.get("ANDROID_PRIVATE") or os.path.exists("/data/data"))
            plat_key = "android" if is_android else "windows"

            m_all = re.search(r"<!--\s*build\s*:\s*(\d+)\s*-->", raw_body, re.IGNORECASE)
            m_plat = re.search(rf"<!--\s*build-{plat_key}\s*:\s*(\d+)\s*-->", raw_body, re.IGNORECASE)
            remote_build = max(
                int(m_all.group(1)) if m_all else 0,
                int(m_plat.group(1)) if m_plat else 0,
            )
            clean_notes = re.sub(r"<!--\s*build(?:-[a-z]+)?\s*:\s*\d+\s*-->", "", raw_body, flags=re.IGNORECASE).strip()

            tag_t = parse_ver_tuple(tag) if tag else (0, 0, 0)
            cur_t = parse_ver_tuple(APP_VERSION)
            is_newer = bool(tag) and (
                tag_t > cur_t or (tag_t == cur_t and remote_build > APP_BUILD)
            )

            if is_newer:
                dl_url = rel.get("html_url") or f"https://github.com/{GITHUB_REPO}/releases/latest"
                assets = rel.get("assets") or []
                want_ext = ".apk" if is_android else ".exe"
                for a in assets:
                    name = (a.get("name") or "").lower()
                    if name.endswith(want_ext) and a.get("browser_download_url"):
                        dl_url = a["browser_download_url"]
                        break

                latest_label = f"{tag} (build {remote_build})" if (tag_t == cur_t and remote_build > 1) else tag
                cur_label = f"{APP_VERSION} (build {APP_BUILD})" if (tag_t == cur_t and remote_build > 1) else APP_VERSION
                return jsonify({
                    "update_available": True,
                    "mandatory": True,
                    "is_test": False,
                    "current_version": cur_label,
                    "latest_version": latest_label,
                    "release_name": rel.get("name") or f"ReTube Musical v{tag}",
                    "notes": (clean_notes or "Bug fixes and stability improvements.")[:600],
                    "download_url": dl_url
                })
    except Exception:
        pass
    return jsonify({
        "update_available": False,
        "current_version": APP_VERSION,
        "latest_version": APP_VERSION
    })


def _serialize_library_endpoint(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        with LIB_LOCK:
            return view(*args, **kwargs)
    return wrapped

# These routes perform read-modify-write operations on the shared JSON library.
# Serialize them so two simultaneous browser requests cannot overwrite each other.
for _endpoint in (
    "sync_cloud_profile", "get_my_cloud_profile", "add_friend", "acknowledge_friend",
    "update_friend_cache", "remove_friend", "add_history", "import_backup",
    "save_cookie_string", "cloud_vault_export", "cloud_vault_import", "save_headers",
    "toggle_like", "create_playlist", "add_track_to_playlist", "remove_track_from_playlist",
    "get_liked"
):
    if _endpoint in app.view_functions:
        app.view_functions[_endpoint] = _serialize_library_endpoint(app.view_functions[_endpoint])


# ── Таймкод-реакции на треки ─────────────────────────────────
@app.route("/api/reactions/<video_id>", methods=["GET"])
def api_get_reactions(video_id):
    return jsonify({"ok": True, "reactions": cloud_sync.list_reactions(video_id)})


@app.route("/api/reactions", methods=["POST"])
def api_create_reaction():
    data = request.get_json(silent=True) or {}
    res = cloud_sync.create_reaction(
        data.get("video_id", ""),
        int(data.get("time_sec", 0) or 0),
        data.get("text", ""),
    )
    if res and res.get("ok"):
        return jsonify(res)
    return jsonify({"error": (res or {}).get("error") or "Failed to save note"}), (res or {}).get("_status") or 400


@app.route("/api/reactions/<int:reaction_id>", methods=["DELETE"])
def api_delete_reaction(reaction_id):
    res = cloud_sync.delete_reaction(reaction_id)
    if res and res.get("ok"):
        return jsonify(res)
    return jsonify({"error": (res or {}).get("error") or "Failed to delete note"}), (res or {}).get("_status") or 400


# ── Автозапуск видео-движка MyTube (Node.js :3000) ───────────
import subprocess, atexit, socket

_MYTUBE_PROC = None

def _is_port_open(port, host="127.0.0.1"):
    try:
        with socket.create_connection((host, port), timeout=0.4):
            return True
    except OSError:
        return False

def _apply_bypass_to_python_and_node(st=None):
    st = st or auto_bypass.get_status()
    purl = st.get("proxy_url") or ""
    if purl:
        os.environ["HTTPS_PROXY"] = purl
        os.environ["HTTP_PROXY"] = purl
        os.environ["RETUBE_BYPASS_PROXY"] = purl
    else:
        os.environ.pop("RETUBE_BYPASS_PROXY", None)
        for ek in ("HTTPS_PROXY", "HTTP_PROXY"):
            if str(os.environ.get(ek) or "").startswith("http://127.0.0.1:"):
                os.environ.pop(ek, None)
    for sess_name in ("HTTP_SESSION", "IMG_SESSION"):
        sess = globals().get(sess_name)
        if sess is not None:
            try:
                sess.proxies.clear()
                if purl:
                    sess.proxies.update({"http": purl, "https": purl})
            except Exception:
                pass
    try:
        inst = getattr(yt, "_inst", None)
        if inst is not None and getattr(inst, "_session", None) is not None:
            inst._session.proxies.clear()
            if purl:
                inst._session.proxies.update({"http": purl, "https": purl})
    except Exception:
        pass
    try:
        STREAM_FAIL_CACHE.clear()
    except Exception:
        pass
    try:
        if _is_port_open(3000):
            requests.post(
                "http://127.0.0.1:3000/api/internal/proxy",
                json={
                    "proxyUrl": purl,
                    "routes": st.get("routes") or {},
                    "ciadpiPorts": st.get("ciadpi_ports") or {},
                },
                proxies={"http": None, "https": None},
                timeout=1.5
            )
    except Exception as e:
        debug_logger.log(f"[BYPASS] Failed to push proxy to Node: {e}")

auto_bypass.init(APP_DIR, USER_DATA_DIR, on_change=_apply_bypass_to_python_and_node)

@app.route("/api/bypass/status")
def api_bypass_status():
    return jsonify(auto_bypass.get_status())

@app.route("/api/bypass/config", methods=["POST"])
def api_bypass_config():
    body = request.get_json(silent=True) or {}
    st = auto_bypass.set_config(mode=body.get("mode"), preferred_strategy=body.get("strategy"), custom_proxy_url=body.get("custom_proxy_url"))
    _apply_bypass_to_python_and_node(st)
    return jsonify(st)

@app.route("/api/bypass/probe", methods=["POST"])
def api_bypass_probe():
    st = auto_bypass.probe_now()
    _apply_bypass_to_python_and_node(st)
    return jsonify(st)

@app.route("/api/bypass/report_error", methods=["POST"])
def api_bypass_report_error():
    body = request.get_json(silent=True) or {}
    auto_bypass.report_failure(str(body.get("reason") or "node_error"), host=str(body.get("host") or ""))
    return jsonify({"ok": True})



import urllib.parse as _urlparse

_IMG_PROXY_HOST_RE = re.compile(r"^https?://[^/]+\.(ytimg\.com|ggpht\.com|googleusercontent\.com)/", re.I)
_IMG_REWRITE_PREFIXES = (
    "/api/home", "/api/search", "/api/playlists", "/api/liked",
    "/api/playlist/", "/api/artist/", "/api/radio/", "/api/status",
    "/api/profile/", "/api/offline/list"
)

def _rewrite_img_urls_in_obj(obj):
    if isinstance(obj, dict):
        return {k: _rewrite_img_urls_in_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_rewrite_img_urls_in_obj(v) for v in obj]
    if isinstance(obj, str) and _IMG_PROXY_HOST_RE.match(obj):
        return "/api/img_proxy?url=" + _urlparse.quote(obj, safe="")
    return obj

IMG_RAM_CACHE = {}  # {url: (bytes, content_type, ts)}
IMG_RAM_LOCK = threading.Lock()
IMG_SESSION = requests.Session()
_img_adp = requests.adapters.HTTPAdapter(pool_connections=32, pool_maxsize=32)
IMG_SESSION.mount("http://", _img_adp)
IMG_SESSION.mount("https://", _img_adp)
if auto_bypass.get_proxy_url():
    IMG_SESSION.proxies.update({"http": auto_bypass.get_proxy_url(), "https": auto_bypass.get_proxy_url()})


# ── Универсальный резолвер картинок/GIF из любых веб-ссылок (pin.it, PicMix, Tenor, Giphy, Imgur и др.) ──
import html as _html_mod
import ipaddress as _ipaddr
from urllib.parse import urljoin as _urljoin, urlparse as _uparse

_RESOLVED_IMG_CACHE = {}
_IMG_BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

def _is_safe_public_url(url: str) -> bool:
    try:
        p = _uparse(url)
        if p.scheme not in ("http", "https") or not p.hostname:
            return False
        host = p.hostname.lower().strip("[]")
        if host in ("localhost", "0.0.0.0") or host.endswith(".local"):
            return False
        try:
            ip = _ipaddr.ip_address(host)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False
        except ValueError:
            pass
        return True
    except Exception:
        return False

def _looks_like_direct_image(url: str) -> bool:
    try:
        path = (_uparse(url).path or "").lower()
        return any(path.endswith(ext) for ext in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".bmp"))
    except Exception:
        return False

def resolve_any_image_url(raw_url: str) -> str:
    url = (raw_url or "").strip()
    if not url or not _is_safe_public_url(url):
        return url
    now = time.time()
    hit = _RESOLVED_IMG_CACHE.get(url)
    if hit and (now - hit[1]) < 3600:
        return hit[0]

    resolved = url
    try:
        headers = {
            "User-Agent": _IMG_BROWSER_UA,
            "Accept": "text/html,application/xhtml+xml,image/avif,image/webp,image/*,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9,ru;q=0.8",
        }
        r = requests.get(url, headers=headers, timeout=8, allow_redirects=True, stream=True)
        final_url = r.url or url
        ct = (r.headers.get("Content-Type") or "").lower()

        if ct.startswith("image/"):
            r.close()
            resolved = final_url
        elif "text/html" in ct or "application/xhtml" in ct or not ct:
            chunks = []
            total = 0
            for ch in r.iter_content(chunk_size=16384):
                if not ch:
                    break
                chunks.append(ch)
                total += len(ch)
                if total >= 262144:
                    break
            r.close()
            page = b"".join(chunks).decode("utf-8", errors="ignore")
            host = (_uparse(final_url).hostname or "").lower()
            cand = ""

            # 1) Приоритет прямых GIF/WebP на гиф-площадках (PicMix, Tenor, Giphy)
            if any(d in host for d in ("picmix.com", "tenor.com", "giphy.com")):
                for pat in (
                    r'https?://[^"\'\s<>]+?picmix\.com/output/pic/[^"\'\s<>]+?\.(?:gif|webp|png|jpg)',
                    r'https?://media\.tenor\.com/[^"\'\s<>]+?\.gif',
                    r'https?://media\d*\.giphy\.com/media/[^"\'\s<>]+?\.gif',
                    r'https?://i\.giphy\.com/[^"\'\s<>]+?\.gif',
                ):
                    m = re.search(pat, page, re.IGNORECASE)
                    if m:
                        cand = m.group(0)
                        break

            # 2) Pinterest (pin.it -> pinterest.com): берём originals или 736x
            if not cand and ("pinterest." in host or "pinimg.com" in host):
                for pat in (
                    r'https?://i\.pinimg\.com/originals/[^"\'\s<>]+?\.(?:gif|png|jpg|jpeg|webp)',
                    r'https?://i\.pinimg\.com/736x/[^"\'\s<>]+?\.(?:gif|png|jpg|jpeg|webp)',
                    r'https?://i\.pinimg\.com/564x/[^"\'\s<>]+?\.(?:gif|png|jpg|jpeg|webp)',
                ):
                    m = re.search(pat, page, re.IGNORECASE)
                    if m:
                        cand = m.group(0)
                        break

            # 3) Универсальные meta-теги (og:image, twitter:image, image_src)
            if not cand:
                meta_patterns = (
                    r'<meta[^>]+(?:property|name)=["\']og:image:secure_url["\'][^>]+content=["\']([^"\']+)["\']',
                    r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']og:image:secure_url["\']',
                    r'<meta[^>]+(?:property|name)=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
                    r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']og:image["\']',
                    r'<meta[^>]+(?:property|name)=["\']twitter:image(?::src)?["\'][^>]+content=["\']([^"\']+)["\']',
                    r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']twitter:image(?::src)?["\']',
                    r'<link[^>]+rel=["\']image_src["\'][^>]+href=["\']([^"\']+)["\']',
                )
                for pat in meta_patterns:
                    m = re.search(pat, page, re.IGNORECASE)
                    if m and m.group(1).strip():
                        cand = m.group(1).strip()
                        break

            # 4) JSON-LD contentUrl / image
            if not cand:
                m = re.search(r'"(?:contentUrl|image|thumbnailUrl)"\s*:\s*"(https?://[^"]+\.(?:gif|png|jpe?g|webp)[^"]*)"', page, re.IGNORECASE)
                if m:
                    cand = m.group(1).replace("\\/", "/")

            # 5) Первый осмысленный <img src="..."> (пропуская иконки/логотипы/трекеры)
            if not cand:
                for m in re.finditer(r'<img[^>]+src=["\']([^"\']+)["\']', page, re.IGNORECASE):
                    u = m.group(1).strip()
                    low = u.lower()
                    if not u or low.startswith("data:") or any(bad in low for bad in ("favicon", "logo", "icon", "avatar_default", "pixel", "1x1", "spacer", ".svg")):
                        continue
                    cand = u
                    break

            if cand:
                cand = _html_mod.unescape(cand).replace("\\u002F", "/").replace("\\/", "/").strip()
                cand = _urljoin(final_url, cand)
                if _is_safe_public_url(cand):
                    resolved = cand
        else:
            r.close()
    except Exception:
        pass

    if len(_RESOLVED_IMG_CACHE) > 200:
        _RESOLVED_IMG_CACHE.pop(next(iter(_RESOLVED_IMG_CACHE)), None)
    _RESOLVED_IMG_CACHE[url] = (resolved, now)
    return resolved

@app.route("/api/resolve_image_url", methods=["POST"])
def api_resolve_image_url():
    body = request.get_json(silent=True) or {}
    raw = str(body.get("url") or "").strip()
    if not raw or not _is_safe_public_url(raw):
        return jsonify({"ok": False, "error": "Invalid URL"}), 400
    resolved = resolve_any_image_url(raw)
    return jsonify({"ok": True, "url": resolved})

@app.route("/api/img_proxy")
def api_img_proxy():
    raw = (request.args.get("url") or "").strip()
    if not raw or not _is_safe_public_url(raw):
        return Response(status=403)
    now = time.time()
    with IMG_RAM_LOCK:
        hit = IMG_RAM_CACHE.get(raw)
        if hit and (now - hit[2]) < 1800:
            return Response(hit[0], status=200, headers={"Content-Type": hit[1], "Cache-Control": "public, max-age=86400"})
    try:
        target = raw
        if not _looks_like_direct_image(target):
            target = resolve_any_image_url(target)
        parsed_t = _uparse(target)
        hdrs = {
            "User-Agent": _IMG_BROWSER_UA,
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
            "Referer": f"{parsed_t.scheme}://{parsed_t.netloc}/",
        }
        r = IMG_SESSION.get(target, headers=hdrs, timeout=8, allow_redirects=True)
        ct = (r.headers.get("Content-Type") or "").lower()
        if r.ok and ("text/html" in ct or "application/xhtml" in ct):
            target2 = resolve_any_image_url(target)
            if target2 and target2 != target:
                r = IMG_SESSION.get(target2, headers=hdrs, timeout=8, allow_redirects=True)
        if not r.ok:
            return Response(status=r.status_code)
        data = r.content
        out_ct = r.headers.get("Content-Type", "image/jpeg")
        if 0 < len(data) <= 2000000:
            with IMG_RAM_LOCK:
                if len(IMG_RAM_CACHE) >= 250:
                    IMG_RAM_CACHE.pop(next(iter(IMG_RAM_CACHE)), None)
                IMG_RAM_CACHE[raw] = (data, out_ct, now)
        return Response(data, status=200, headers={"Content-Type": out_ct, "Cache-Control": "public, max-age=86400"})
    except Exception:
        return Response(status=502)

@app.after_request
def _log_flask_errors(resp):
    try:
        if resp.status_code >= 400 and not request.path.startswith("/favicon"):
            debug_logger.log(f"[FLASK {resp.status_code}] {request.method} {request.full_path.rstrip('?')}")
        elif resp.status_code == 200 and resp.mimetype == "application/json" and auto_bypass.get_proxy_url():
            if any(request.path.startswith(p) for p in _IMG_REWRITE_PREFIXES):
                data = resp.get_json(silent=True)
                if data is not None:
                    rewritten = _rewrite_img_urls_in_obj(data)
                    resp.set_data(json.dumps(rewritten, ensure_ascii=False))
    except Exception:
        pass
    return resp

@app.route("/api/debug/log")
def api_debug_log():
    p = debug_logger.get_path()
    if not p or not os.path.exists(p):
        return Response("Log file not created yet.", mimetype="text/plain")
    with open(p, "r", encoding="utf-8", errors="replace") as f:
        txt = f.read()
    node_log = os.path.join(USER_DATA_DIR, "mytube_node.log")
    if os.path.exists(node_log):
        try:
            with open(node_log, "r", encoding="utf-8", errors="replace") as nf:
                txt += "\n\n=== MYTUBE NODE LOG ===\n" + nf.read()[-20000:]
        except Exception:
            pass
    headers = {"Cache-Control": "no-store"}
    if request.args.get("download") == "1":
        headers["Content-Disposition"] = 'attachment; filename="retube_debug.log"'
    return Response(txt, mimetype="text/plain; charset=utf-8", headers=headers)

@app.route("/api/debug/client_log", methods=["POST"])
def api_debug_client_log():
    b = request.get_json(silent=True) or {}
    debug_logger.log(f"[CLIENT] {str(b.get('msg') or '')[:300]}")
    return jsonify({"ok": True})

@app.route("/api/bypass/install_byedpi", methods=["POST"])
def api_bypass_install_byedpi():
    try:
        st = auto_bypass.install_byedpi()
        _apply_bypass_to_python_and_node(st)
        return jsonify({"ok": True, "status": st})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


def start_mytube_server():
    global _MYTUBE_PROC
    mytube_dir = os.path.join(APP_DIR, "mytube")
    entry = os.path.join(mytube_dir, "server.mjs")
    if not os.path.exists(entry):
        return False
    if _is_port_open(3000):
        return True
    try:
        env = os.environ.copy()
        env["RETUBE_COOKIES_FILE"] = COOKIES_FILE
        env["RETUBE_DOWNLOAD_DIR"] = get_download_dir()
        _bp = auto_bypass.get_proxy_url()
        if _bp:
            env["RETUBE_BYPASS_PROXY"] = _bp
            env["HTTPS_PROXY"] = _bp
            env["HTTP_PROXY"] = _bp
            env["NODE_USE_ENV_PROXY"] = "1"
        try:
            import urllib.request
            sys_proxies = urllib.request.getproxies()
            hp = sys_proxies.get("https") or sys_proxies.get("http")
            if hp:
                if "://" not in hp:
                    hp = "http://" + hp
                env.setdefault("HTTPS_PROXY", hp)
                env.setdefault("HTTP_PROXY", sys_proxies.get("http") or hp)
                env["NODE_USE_ENV_PROXY"] = "1"
                logging.info("MyTube using system proxy: %s", hp)
        except Exception as _pe:
            logging.warning("Proxy detect skipped: %s", _pe)
        popen_kw = {"cwd": mytube_dir, "env": env}
        if sys.platform == "win32":
            popen_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        popen_kw.update({"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT, "text": True, "encoding": "utf-8", "errors": "replace"})
        bundled_node = os.path.join(APP_DIR, "node.exe" if sys.platform == "win32" else "node")
        node_bin = bundled_node if os.path.exists(bundled_node) else "node"
        _MYTUBE_PROC = subprocess.Popen(
            [node_bin, "--dns-result-order=ipv4first", "--no-network-family-autoselection", "server.mjs"],
            **popen_kw
        )
        def _pipe_mytube_logs(proc):
            try:
                for ln in proc.stdout:
                    ln = ln.rstrip()
                    if ln:
                        print(f"[MYTUBE] {ln}", flush=True)
                    debug_logger.log(f"[MYTUBE] {ln}")
            except Exception:
                pass
        threading.Thread(target=_pipe_mytube_logs, args=(_MYTUBE_PROC,), daemon=True).start()
        return True
    except Exception as e:
        logging.warning("Could not start MyTube server: %s", e)
        return False

def _stop_mytube_server():
    global _MYTUBE_PROC
    if _MYTUBE_PROC and _MYTUBE_PROC.poll() is None:
        try:
            _MYTUBE_PROC.terminate()
        except Exception:
            pass

atexit.register(_stop_mytube_server)


_YDL_INSTS = {}
_YDL_FG_LOCK = threading.Lock()
_YDL_BG_LOCK = threading.Lock()

def _get_ydl_instance(mode, slot="fg"):
    has_cookies = os.path.exists(COOKIES_FILE)
    use_cookies = mode in ("cookies", "cookies_tv") and has_cookies
    mtime = os.path.getmtime(COOKIES_FILE) if use_cookies else None
    bp_url = auto_bypass.get_proxy_url()
    key = f"{slot}:{mode}:{bp_url}"
    cached = _YDL_INSTS.get(key)
    if cached and cached["mtime"] == mtime:
        return cached["inst"]

    yt_args = {"skip": ["translated_subs", "hls"] if slot.startswith("audio") else ["translated_subs"]}
    if mode == "android_vr":
        yt_args["player_client"] = ["android_vr", "tv"]
    elif mode == "cookies":
        yt_args["player_client"] = ["tv", "web_safari", "mweb", "web"]
    elif mode == "cookies_tv":
        yt_args["player_client"] = ["web_creator", "tv", "ios"]

    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "nocheckcertificate": True,
        "skip_download": True,
        "socket_timeout": 8,
        "retries": 1,
        "ignore_no_formats_error": True,
        "cachedir": os.path.join(USER_DATA_DIR, "ytdlp_cache"),
        "extractor_args": {"youtube": yt_args},
    }
    if use_cookies:
        opts["cookiefile"] = COOKIES_FILE
    if bp_url:
        opts["proxy"] = bp_url

    inst = yt_dlp.YoutubeDL(opts)
    _YDL_INSTS[key] = {"inst": inst, "mtime": mtime}
    return inst

def _has_adaptive_hd_formats(info):
    fmts = (info or {}).get("formats") or []
    has_v = any(
        f.get("url") and f.get("protocol") != "m3u8_native"
        and f.get("vcodec") not in (None, "none")
        and f.get("acodec") == "none"
        and (f.get("height") or 0) >= 480
        for f in fmts
    )
    has_a = any(
        f.get("url") and f.get("protocol") != "m3u8_native"
        and f.get("vcodec") == "none"
        and f.get("acodec") not in (None, "none")
        for f in fmts
    )
    return has_v and has_a

def _max_video_height(info):
    fmts = (info or {}).get("formats") or []
    return max(((f.get("height") or 0) for f in fmts if f.get("url") and f.get("protocol") != "m3u8_native" and f.get("vcodec") not in (None, "none")), default=0)

@app.route("/api/ytdlp_info/<video_id>")
def api_ytdlp_info(video_id):
    vid = re.sub(r"[^a-zA-Z0-9_-]", "", str(video_id or ""))
    if len(vid) != 11:
        return jsonify({"error": "Invalid video ID"}), 400
    is_bg = request.args.get("bg") == "1"
    slot = "bg" if is_bg else "fg"
    lock = _YDL_BG_LOCK if is_bg else _YDL_FG_LOCK
    url = f"https://www.youtube.com/watch?v={vid}"
    t0 = time.time()

    modes = ["android_vr"]
    if os.path.exists(COOKIES_FILE):
        modes.extend(["cookies", "cookies_tv"])
    modes.append("default_nocookies")

    best_fallback = None
    last_err = None
    with lock:
        for mode in modes:
            t_try = time.time()
            try:
                ydl = _get_ydl_instance(mode, slot=slot)
                info = ydl.extract_info(url, download=False)
                if info and info.get("formats"):
                    san = ydl.sanitize_info(info)
                    if _has_adaptive_hd_formats(san):
                        mh = _max_video_height(san)
                        print(f"[PERF] ytdlp_info {vid} ({slot}/{mode}, max={mh}p) in {time.time() - t0:.2f}s", flush=True)
                        return jsonify(san)
                    if best_fallback is None:
                        best_fallback = san
            except Exception as e:
                last_err = e
                print(f"[PERF] ytdlp_info {vid} ({slot}/{mode}) failed ({time.time() - t_try:.2f}s): {str(e)[:120]}", flush=True)
                debug_logger.log(f"[YTDLP] {vid} ({slot}/{mode}) failed: {str(e)[:140]}")

    if best_fallback is not None:
        mh = _max_video_height(best_fallback)
        print(f"[PERF] ytdlp_info {vid} ({slot}/fallback, max={mh}p) in {time.time() - t0:.2f}s", flush=True)
        return jsonify(best_fallback)
    debug_logger.log(f"[YTDLP] {vid} ({slot}) 500: {str(last_err or 'yt-dlp returned no formats')[:160]}")
    return jsonify({"error": str(last_err or "yt-dlp returned no formats")}), 500

@app.route("/api/yt_rate", methods=["POST"])
def api_yt_rate():
    body = request.json or {}
    vid = str(body.get("videoId") or "").strip()
    rating = str(body.get("rating") or "INDIFFERENT").upper()
    if not vid or rating not in ("LIKE", "DISLIKE", "INDIFFERENT"):
        return jsonify({"error": "Invalid params"}), 400
    if not os.path.exists(BROWSER_FILE):
        return jsonify({"error": "Not authenticated in ReTube"}), 401
    try:
        yt.rate_song(vid, rating)
        return jsonify({"ok": True, "rating": rating})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── Встроенный Python-движок ReTube Video (для APK и Windows EXE без Node.js) ──
_PY_VIDEO_CACHE = {}
_PY_VIDEO_LOCK = threading.Lock()

@app.route("/api/video/search")
def api_py_video_search():
    q = (request.args.get("q") or "").strip()
    query_str = f"ytsearch18:{q}" if q else "ytsearch18:music video official 2026"
    bp_url = auto_bypass.get_proxy_url()
    opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "skip_download": True,
        "socket_timeout": 10,
        "nocheckcertificate": True,
    }
    if bp_url:
        opts["proxy"] = bp_url
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            res = ydl.extract_info(query_str, download=False) or {}
        items = []
        for e in (res.get("entries") or []):
            vid = e.get("id") or ""
            if not vid or len(vid) != 11:
                continue
            thumbs = e.get("thumbnails") or []
            thumb = thumbs[-1].get("url") if thumbs else f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
            dur = int(e.get("duration") or 0)
            dur_txt = f"{dur // 60}:{dur % 60:02d}" if dur > 0 else ""
            items.append({
                "id": vid,
                "title": e.get("title") or vid,
                "author": e.get("channel") or e.get("uploader") or "",
                "views": e.get("view_count") or 0,
                "duration": dur_txt,
                "thumb": thumb,
            })
        return jsonify({"ok": True, "items": items})
    except Exception as e:
        debug_logger.log(f"[PYVIDEO] search err: {str(e)[:140]}")
        return jsonify({"ok": False, "error": str(e)[:180], "items": []}), 500

@app.route("/api/video/watch/<video_id>")
def api_py_video_watch(video_id):
    vid = re.sub(r"[^a-zA-Z0-9_-]", "", str(video_id or ""))
    if len(vid) != 11:
        return jsonify({"ok": False, "error": "Invalid video ID"}), 400
    now_t = time.time()
    cached = _PY_VIDEO_CACHE.get(vid)
    if cached and cached["exp"] > now_t:
        return jsonify(cached["public"])

    url = f"https://www.youtube.com/watch?v={vid}"
    modes = ["android_vr", "default_nocookies"]
    if os.path.exists(COOKIES_FILE):
        modes.extend(["cookies", "cookies_tv"])

    info = None
    last_err = None
    with _YDL_FG_LOCK:
        for mode in modes:
            try:
                ydl = _get_ydl_instance(mode, slot="fg")
                cand = ydl.extract_info(url, download=False)
                if cand and cand.get("formats"):
                    prog = [
                        f for f in cand["formats"]
                        if f.get("url")
                        and "m3u8" not in str(f.get("protocol") or "")
                        and "sabr" not in str(f.get("protocol") or "")
                        and f.get("vcodec") not in (None, "none")
                        and f.get("acodec") not in (None, "none")
                    ]
                    if prog:
                        info = cand
                        break
                    if info is None:
                        info = cand
            except Exception as e:
                last_err = e
                debug_logger.log(f"[PYVIDEO] watch {vid} ({mode}) failed: {str(e)[:120]}")

    if not info:
        return jsonify({"ok": False, "error": str(last_err or "Video unavailable")[:200]}), 500

    base_hdrs = dict(info.get("http_headers") or {"User-Agent": "Mozilla/5.0"})
    prog_fmts = []
    for f in (info.get("formats") or []):
        u = f.get("url")
        proto = str(f.get("protocol") or "")
        if not u or "m3u8" in proto or "sabr" in proto or ".m3u8" in u:
            continue
        if f.get("vcodec") not in (None, "none") and f.get("acodec") not in (None, "none"):
            h = int(f.get("height") or 360)
            ext = str(f.get("ext") or "mp4").lower()
            mime = "video/webm" if ext == "webm" else "video/mp4"
            prog_fmts.append((h, 1 if ext == "mp4" else 0, u, dict(f.get("http_headers") or base_hdrs), mime))

    prog_fmts.sort(key=lambda x: (x[0], x[1]), reverse=True)
    by_h = {}
    qualities = []
    for h, _, u, hdrs, mime in prog_fmts:
        if h not in by_h:
            by_h[h] = (u, hdrs, mime)
            qualities.append({"height": h, "label": f"{h}p", "url": f"/api/video/stream/{vid}?h={h}"})

    if not qualities:
        return jsonify({"ok": False, "error": "No direct playable video formats found"}), 500

    pub = {
        "ok": True,
        "id": vid,
        "title": info.get("title") or vid,
        "author": info.get("channel") or info.get("uploader") or "",
        "views": info.get("view_count") or 0,
        "description": (info.get("description") or "")[:1200],
        "thumb": info.get("thumbnail") or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
        "qualities": qualities,
    }
    with _PY_VIDEO_LOCK:
        if len(_PY_VIDEO_CACHE) > 24:
            _PY_VIDEO_CACHE.pop(next(iter(_PY_VIDEO_CACHE)), None)
        _PY_VIDEO_CACHE[vid] = {"exp": now_t + 3600, "streams": by_h, "public": pub}
    return jsonify(pub)

@app.route("/api/video/stream/<video_id>")
def api_py_video_stream(video_id):
    vid = re.sub(r"[^a-zA-Z0-9_-]", "", str(video_id or ""))
    h = int(request.args.get("h") or 0)
    entry = _PY_VIDEO_CACHE.get(vid)
    if not entry or entry["exp"] <= time.time():
        resp = api_py_video_watch(vid)
        entry = _PY_VIDEO_CACHE.get(vid)
        if not entry:
            return resp
    streams = entry["streams"]
    picked = streams.get(h) or next(iter(streams.values()), None)
    if not picked:
        return Response("No stream", status=404)
    target_url, hdrs, mime = picked
    req_hdrs = dict(hdrs or {})
    rng = request.headers.get("Range")
    if rng:
        req_hdrs["Range"] = rng
    try:
        r = HTTP_SESSION.get(target_url, headers=req_hdrs, stream=True, timeout=(8, 25))
        resp_hdrs = {
            "Accept-Ranges": "bytes",
            "Content-Type": r.headers.get("Content-Type", mime),
            "Cache-Control": "no-store",
        }
        for k in ("Content-Length", "Content-Range"):
            if k in r.headers:
                resp_hdrs[k] = r.headers[k]
        return Response(r.iter_content(chunk_size=131072), status=r.status_code, headers=resp_hdrs)
    except Exception as e:
        debug_logger.log(f"[PYVIDEO] stream {vid} err: {str(e)[:120]}")
        return Response("Stream error", status=502)

_PY_VIDEO_HTML = """<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>ReTube Video</title>
<style>
  :root {
    --bg-page:#0d1420; --bg-box:#162030; --bg-alt:#1e2b40; --border-main:#4b79b8;
    --border-box:#365078; --text-main:#ffffff; --text-link:#7ce8ff; --text-sub:#b0c4de;
    --font-main:"Segoe UI",Tahoma,Arial,sans-serif;
  }
  * { box-sizing:border-box; }
  body { margin:0; padding:10px; background:var(--bg-page); color:var(--text-main); font-family:var(--font-main); font-size:13px; }
  .bar { display:flex; gap:6px; margin-bottom:10px; position:sticky; top:0; z-index:5; background:var(--bg-page); padding:4px 0; }
  input { flex:1; padding:8px 10px; background:var(--bg-box); color:var(--text-main); border:1.5px solid var(--border-main); border-radius:4px; font-size:13px; }
  button { padding:8px 12px; background:var(--bg-alt); color:var(--text-main); border:1.5px solid var(--border-main); border-radius:4px; font-weight:bold; cursor:pointer; }
  .grid { display:grid; grid-template-columns:repeat(auto-fill, minmax(165px, 1fr)); gap:10px; }
  .card { background:var(--bg-box); border:1px solid var(--border-box); border-radius:6px; overflow:hidden; cursor:pointer; display:flex; flex-direction:column; }
  .thumb-wrap { position:relative; aspect-ratio:16/9; background:#000; }
  .thumb-wrap img { width:100%; height:100%; object-fit:cover; display:block; }
  .dur { position:absolute; right:4px; bottom:4px; background:rgba(0,0,0,0.82); color:#fff; font-size:10px; padding:1px 4px; border-radius:3px; }
  .meta { padding:7px; }
  .ttl { font-weight:bold; font-size:12px; line-height:1.25; display:-webkit-box; -webkit-line-clamp:2; -webkit-box-orient:vertical; overflow:hidden; color:var(--text-link); }
  .sub { font-size:10.5px; color:var(--text-sub); margin-top:4px; }
  #playerBox { display:none; margin-bottom:14px; background:var(--bg-box); border:1.5px solid var(--border-main); border-radius:8px; padding:8px; }
  video { width:100%; max-height:62vh; background:#000; border-radius:6px; display:block; }
  .p-head { display:flex; justify-content:space-between; align-items:center; gap:6px; margin-top:8px; flex-wrap:wrap; }
  .q-btns { display:flex; gap:5px; flex-wrap:wrap; }
  .q-btns button.active { background:var(--border-main); color:#fff; }
  .desc { margin-top:8px; font-size:11.5px; color:var(--text-sub); white-space:pre-wrap; max-height:120px; overflow-y:auto; padding:6px; background:var(--bg-alt); border-radius:4px; }
  .msg { text-align:center; padding:24px 10px; color:var(--text-sub); }
</style>
</head>
<body>
  <div class="bar">
    <input id="q" type="text" placeholder="Поиск видео на YouTube..." onkeydown="if(event.key==='Enter') doSearch()">
    <button onclick="doSearch()">Найти</button>
  </div>
  <div id="playerBox">
    <video id="vidEl" controls playsinline autoplay></video>
    <div class="p-head">
      <div>
        <div id="pTitle" style="font-weight:bold; font-size:14px;"></div>
        <div id="pAuthor" style="font-size:11px; color:var(--text-sub);"></div>
      </div>
      <div style="display:flex; gap:6px; align-items:center;">
        <div class="q-btns" id="qBtns"></div>
        <button onclick="closePlayer()">✕ Закрыть</button>
      </div>
    </div>
    <div class="desc" id="pDesc"></div>
  </div>
  <div id="results" class="grid"></div>
<script>
  window.addEventListener('message', (ev) => {
    const d = ev.data || {};
    if (d.type === 'retube:theme' && d.vars) {
      for (const [k, v] of Object.entries(d.vars)) {
        if (v) document.documentElement.style.setProperty(k, v);
      }
    }
  });
  function esc(s){ return String(s||'').replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m])); }
  async function doSearch(initial) {
    const q = initial ? '' : document.getElementById('q').value.trim();
    const resEl = document.getElementById('results');
    resEl.innerHTML = '<div class="msg" style="grid-column:1/-1;">Загрузка видео...</div>';
    try {
      const r = await fetch('/api/video/search?q=' + encodeURIComponent(q));
      const data = await r.json();
      const items = data.items || [];
      if (!items.length) {
        resEl.innerHTML = '<div class="msg" style="grid-column:1/-1;">Ничего не найдено. Попробуй другой запрос.</div>';
        return;
      }
      resEl.innerHTML = items.map(it => {
        const th = '/api/img_proxy?url=' + encodeURIComponent(it.thumb || '');
        return `<div class="card" onclick="openVideo('${it.id}')">
          <div class="thumb-wrap"><img src="${th}" loading="lazy" alt="">${it.duration ? `<span class="dur">${esc(it.duration)}</span>` : ''}</div>
          <div class="meta"><div class="ttl">${esc(it.title)}</div><div class="sub">${esc(it.author)}</div></div>
        </div>`;
      }).join('');
    } catch (e) {
      resEl.innerHTML = '<div class="msg" style="grid-column:1/-1;">Ошибка поиска: ' + esc(e.message || e) + '</div>';
    }
  }
  async function openVideo(id) {
    const box = document.getElementById('playerBox');
    const v = document.getElementById('vidEl');
    box.style.display = 'block';
    document.getElementById('pTitle').textContent = 'Загрузка потока...';
    document.getElementById('pAuthor').textContent = '';
    document.getElementById('pDesc').textContent = '';
    document.getElementById('qBtns').innerHTML = '';
    v.removeAttribute('src'); v.load();
    window.scrollTo({ top: 0, behavior: 'smooth' });
    try {
      const r = await fetch('/api/video/watch/' + encodeURIComponent(id));
      const d = await r.json();
      if (!r.ok || !d.ok) {
        document.getElementById('pTitle').textContent = 'Ошибка: ' + (d.error || 'Не удалось загрузить видео');
        return;
      }
      document.getElementById('pTitle').textContent = d.title || id;
      document.getElementById('pAuthor').textContent = d.author || '';
      document.getElementById('pDesc').textContent = d.description || '';
      const qs = d.qualities || [];
      const qb = document.getElementById('qBtns');
      qb.innerHTML = qs.map((q, idx) => `<button class="${idx===0?'active':''}" onclick="switchQ('${q.url}', this)">${esc(q.label)}</button>`).join('');
      if (qs[0]) { v.src = qs[0].url; v.play().catch(()=>{}); }
    } catch (e) {
      document.getElementById('pTitle').textContent = 'Ошибка загрузки: ' + (e.message || e);
    }
  }
  function switchQ(url, btn) {
    const v = document.getElementById('vidEl');
    const t = v.currentTime || 0;
    document.querySelectorAll('#qBtns button').forEach(b => b.classList.remove('active'));
    if (btn) btn.classList.add('active');
    v.src = url;
    v.addEventListener('loadedmetadata', () => { try { v.currentTime = t; } catch {} v.play().catch(()=>{}); }, { once: true });
  }
  function closePlayer() {
    const v = document.getElementById('vidEl');
    v.pause(); v.removeAttribute('src'); v.load();
    document.getElementById('playerBox').style.display = 'none';
  }
  doSearch(true);
</script>
</body>
</html>"""

@app.route("/video")
def py_video_page():
    return Response(_PY_VIDEO_HTML, mimetype="text/html; charset=utf-8")

@app.route("/api/mytube/status")
def api_mytube_status():
    return jsonify({"ok": True, "running": _is_port_open(3000), "port": 3000})

if __name__ == "__main__":
    start_mytube_server()
    app.run(host="0.0.0.0", port=5000, threaded=True)
