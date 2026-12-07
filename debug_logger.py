import os, sys, time, datetime, threading, logging, platform

_LOCK = threading.Lock()
_LOG_PATH = ""
_INIT_DONE = False


def _pick_log_path(user_data_dir):
    candidates = [
        os.path.expanduser("~/storage/downloads"),
        "/sdcard/Download",
        "/storage/emulated/0/Download",
        os.path.expanduser("~/Downloads"),
    ]
    for d in candidates:
        try:
            if os.path.isdir(d) and os.access(d, os.W_OK):
                p = os.path.join(d, "retube_debug.log")
                with open(p, "a", encoding="utf-8"):
                    pass
                return p
        except Exception:
            continue
    fallback_dir = user_data_dir or os.path.dirname(os.path.abspath(__file__))
    os.makedirs(fallback_dir, exist_ok=True)
    return os.path.join(fallback_dir, "retube_debug.log")


class _DebugFileHandler(logging.Handler):
    def emit(self, record):
        try:
            msg = self.format(record)
            log(f"[PY:{record.name}:{record.levelname}] {msg}")
        except Exception:
            pass


def init(user_data_dir=""):
    global _LOG_PATH, _INIT_DONE
    with _LOCK:
        if _INIT_DONE:
            return _LOG_PATH
        _LOG_PATH = _pick_log_path(user_data_dir)
        _INIT_DONE = True
        try:
            ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            header = (
                f"================ ReTube Debug Log ================\n"
                f"Started: {ts}\n"
                f"Platform: {sys.platform} | Arch: {platform.machine()} | Python: {platform.python_version()}\n"
                f"Log file: {_LOG_PATH}\n"
                f"==================================================\n"
            )
            with open(_LOG_PATH, "w", encoding="utf-8") as f:
                f.write(header)
        except Exception:
            pass

    root = logging.getLogger()
    h = _DebugFileHandler()
    h.setLevel(logging.WARNING)
    h.setFormatter(logging.Formatter("%(message)s"))
    root.addHandler(h)
    print(f"[DEBUG_LOG] Writing live log to: {_LOG_PATH}", flush=True)
    return _LOG_PATH


def get_path():
    return _LOG_PATH


def log(msg):
    if not _LOG_PATH:
        return
    try:
        ts = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
        line = f"[{ts}] {str(msg).rstrip()}\n"
        with _LOCK:
            if os.path.exists(_LOG_PATH) and os.path.getsize(_LOG_PATH) > 768 * 1024:
                try:
                    with open(_LOG_PATH, "rb") as rf:
                        rf.seek(-300 * 1024, os.SEEK_END)
                        tail = rf.read()
                    with open(_LOG_PATH, "wb") as wf:
                        wf.write(b"--- [LOG ROTATED] ---\n" + tail)
                except Exception:
                    pass
            with open(_LOG_PATH, "a", encoding="utf-8", errors="replace") as f:
                f.write(line)
    except Exception:
        pass
