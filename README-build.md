# ReTube Musical — отдельная копия для сборки

Эта папка создана из исходного проекта. Локальные куки, файлы входа, библиотека и загрузки из основной папки сюда не копировались.

## Сборка Windows EXE

1. Установите Python 3.11 или новее.
2. Откройте PowerShell в этой папке.
3. Выполните:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean --windowed --onedir --name ReTubeMusical --icon "assets\app.ico" --add-data "index.html;." --add-data "assets\app.ico;assets" --add-data "assets\mqtt.min.js;assets" --add-data "assets\MQTT-LICENSE.md;assets" --collect-data ytmusicapi desktop_app.py
```

Готовое приложение появится в `dist\ReTubeMusical\ReTubeMusical.exe`. Рядом с EXE сохраняйте папку `_internal`.

Сборка `--onedir` выбрана потому, что WebView-приложению нужен файл интерфейса рядом с упакованными файлами. Данные пользователя приложение хранит отдельно в `%LOCALAPPDATA%\ReTubeMusical2007`.

## Одиночный EXE для GitHub Release

Для публикации отдельного файла используйте сборку onefile:

```powershell
.\.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean --windowed --onefile --name ReTubeMusical-Portable-v2.8.3 --icon "assets\app.ico" --add-data "index.html;." --add-data "assets\app.ico;assets" --add-data "assets\mqtt.min.js;assets" --add-data "assets\MQTT-LICENSE.md;assets" --collect-data ytmusicapi desktop_app.py
```

Файл появится в `dist\ReTubeMusical-Portable-v2.8.3.exe`. Его можно прикрепить к GitHub Release отдельно; папка `_internal` не нужна. Приложение распаковывает свои внутренние компоненты во временную папку при запуске, а пользовательские данные хранит в `%LOCALAPPDATA%\ReTubeMusical2007`.
