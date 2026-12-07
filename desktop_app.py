import os, sys, webbrowser, logging, traceback
import threading, time, json, urllib.request, webview
from datetime import datetime
from tkinter import Tk, filedialog
from server import app, start_mytube_server, _is_port_open

# Задаём уникальный AppUserModelID, чтобы Windows показывала app.ico на панели задач вместо питона
if sys.platform == "win32":
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("ReTube.Musical.2007")
    except Exception:
        pass

_log_lock = threading.Lock()
_log_lines = []

def _write_log(level, message):
    line = f"{datetime.now().astimezone().isoformat(timespec='seconds')} [{level}] {message}"
    with _log_lock:
        _log_lines.append(line)
        if len(_log_lines) > 5000:
            del _log_lines[:1000]

class AppLogHandler(logging.Handler):
    def emit(self, record):
        try:
            _write_log(record.levelname, self.format(record))
        except Exception:
            pass

logging.basicConfig(level=logging.INFO, format='%(name)s: %(message)s')
logging.getLogger().addHandler(AppLogHandler())
_write_log('INFO', f'Application starting; Python {sys.version.split()[0]}; platform {sys.platform}')

class DesktopBridge:
    def export_logs(self, frontend_lines=None):
        root = None
        try:
            root = Tk()
            root.withdraw()
            root.attributes('-topmost', True)
            path = filedialog.asksaveasfilename(
                parent=root,
                title='Export ReTube diagnostic log',
                initialfile='ReTube-logs.txt',
                defaultextension='.txt',
                filetypes=[('Text files', '*.txt'), ('All files', '*.*')]
            )
        finally:
            if root is not None:
                root.destroy()
        if not path:
            return {"ok": False, "cancelled": True}
        with _log_lock:
            lines = list(_log_lines)
        if isinstance(frontend_lines, list):
            lines.extend(str(x).replace("\r", " ").replace("\n", " ")[:1000] for x in frontend_lines[-2000:])
        with open(path, 'w', encoding='utf-8-sig') as log_file:
            log_file.write('ReTube diagnostic log\n')
            log_file.write('Sensitive account credentials and handshake codes are not intentionally logged.\n\n')
            log_file.write('\n'.join(lines))
            log_file.write('\n')
        _write_log('INFO', 'Diagnostic log exported')
        return {"ok": True, "path": path}

    def open_external_url(self, url):
        if url and str(url).startswith(("http://", "https://")):
            webbrowser.open(str(url))
        return {"ok": True}

    def select_folder(self, initial_dir=""):
        try:
            if webview.windows:
                res = webview.windows[0].create_file_dialog(
                    webview.FOLDER_DIALOG,
                    directory=str(initial_dir or "")
                )
                if res and len(res) > 0:
                    return {"ok": True, "path": res[0]}
                elif res is not None:
                    return {"ok": False, "cancelled": True}
        except Exception:
            pass
        root = None
        try:
            root = Tk()
            root.withdraw()
            root.attributes('-topmost', True)
            selected = filedialog.askdirectory(parent=root, title='Select folder for saved songs', initialdir=initial_dir or None)
            if selected:
                return {"ok": True, "path": selected}
        finally:
            if root is not None:
                root.destroy()
        return {"ok": False, "cancelled": True}

    def open_google_login(self):
        login_win = webview.create_window(
            "Войди в YouTube Music, выбери свой канал и ЗАКРОЙ это окно",
            "https://accounts.google.com/Logout?continue=https://music.youtube.com",
            width=540,
            height=720
        )
        last_cookies = {"pairs": [], "has_sapisid": False}

        def watcher():
            while True:
                time.sleep(1.0)
                try:
                    cookies = login_win.get_cookies()
                    pairs = []
                    has_sap = False
                    for c in cookies:
                        for k, morsel in c.items():
                            val = morsel.value if hasattr(morsel, "value") else str(morsel)
                            pairs.append(f"{k}={val}")
                            if k in ("SAPISID", "__Secure-3PAPISID"):
                                has_sap = True
                    if has_sap:
                        last_cookies["pairs"] = pairs
                        last_cookies["has_sapisid"] = True
                except Exception:
                    # Окно закрыто пользователем — сохраняем финальные куки выбранного канала
                    if last_cookies["has_sapisid"]:
                        try:
                            req = urllib.request.Request(
                                "http://127.0.0.1:5000/api/save_cookie_string",
                                data=json.dumps({"cookie": "; ".join(last_cookies["pairs"])}).encode("utf-8"),
                                headers={"Content-Type": "application/json"},
                                method="POST"
                            )
                            urllib.request.urlopen(req, timeout=5)
                            webview.windows[0].evaluate_js("location.reload()")
                        except Exception:
                            pass
                    break

        threading.Thread(target=watcher, daemon=True).start()
        return {"ok": True}

def run_flask():
    app.run(host="127.0.0.1", port=5000, use_reloader=False, threaded=True)

if __name__ == "__main__":
    _write_log('INFO', 'Starting MyTube video engine on 127.0.0.1:3000')
    start_mytube_server()
    _write_log('INFO', 'Starting local web server on 127.0.0.1:5000')
    threading.Thread(target=run_flask, daemon=True).start()
    for _ in range(25):
        if _is_port_open(5000) and _is_port_open(3000):
            break
        time.sleep(0.2)
    bridge = DesktopBridge()
    webview.create_window(
        "ReTube — Classic Desktop Media (2007)",
        "http://127.0.0.1:5000",
        width=1040,
        height=740,
        min_size=(420, 560),
        maximized=False,
        frameless=False,
        resizable=True,
        js_api=bridge
    )
    webview.start(private_mode=False, icon=os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))), "assets", "app.ico"))
