import os
import threading

_started = False
_lock = threading.Lock()


def start_server(data_dir):
    global _started
    with _lock:
        if _started:
            return True
        _started = True

    os.makedirs(data_dir, exist_ok=True)
    os.environ["RETUBE_DATA_DIR"] = data_dir
    os.environ["HOME"] = data_dir
    os.environ["RETUBE_ANDROID_APK"] = "1"

    def _run():
        import server
        server.app.run(host="127.0.0.1", port=5000, threaded=True, use_reloader=False)

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    return True
