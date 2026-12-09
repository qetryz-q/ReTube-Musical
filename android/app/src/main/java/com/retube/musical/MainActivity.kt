package com.retube.musical

import android.Manifest
import android.annotation.SuppressLint
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.webkit.CookieManager
import android.webkit.JavascriptInterface
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.TextView
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat
import org.json.JSONObject
import java.io.OutputStreamWriter
import java.net.HttpURLConnection
import java.net.URL

class MainActivity : AppCompatActivity() {

    companion object {
        @Volatile
        var activeWebView: WebView? = null
        private val mainHandler = Handler(Looper.getMainLooper())

        fun evalJs(js: String) {
            mainHandler.post {
                try {
                    activeWebView?.evaluateJavascript(js, null)
                } catch (_: Exception) {}
            }
        }
    }

    private lateinit var rootLayout: FrameLayout
    private lateinit var webView: WebView
    private lateinit var splashLayout: LinearLayout
    private lateinit var statusText: TextView
    private var loginOverlay: LinearLayout? = null
    private var loginWebView: WebView? = null
    private var loginWatching = false
    private var loginSaving = false
    private var filePathCallback: ValueCallback<Array<Uri>>? = null
    private val handler = Handler(Looper.getMainLooper())
    private var loaded = false

    private val fileChooserLauncher = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult()
    ) { result ->
        val cb = filePathCallback
        filePathCallback = null
        if (cb == null) return@registerForActivityResult
        val uris = WebChromeClient.FileChooserParams.parseResult(result.resultCode, result.data)
        cb.onReceiveValue(uris)
    }

    inner class AndroidBridge {
        @JavascriptInterface
        fun openGoogleLogin() {
            runOnUiThread { openGoogleLoginOverlay() }
        }

        @JavascriptInterface
        fun openExternalUrl(url: String) {
            if (url.startsWith("http://") || url.startsWith("https://")) {
                runOnUiThread {
                    try {
                        startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url)))
                    } catch (_: Exception) {}
                }
            }
        }

        @JavascriptInterface
        fun exportLogs(text: String, filename: String) {
            runOnUiThread {
                try {
                    val ts = java.text.SimpleDateFormat("yyyyMMdd_HHmmss", java.util.Locale.US).format(java.util.Date())
                    val cleanBase = (filename.ifBlank { "retube_debug.log" })
                        .replace(Regex("[^a-zA-Z0-9._-]"), "_")
                        .removeSuffix(".log")
                        .removeSuffix(".txt")
                    val finalName = "${cleanBase}_${ts}.log"
                    val bytes = text.toByteArray(Charsets.UTF_8)

                    var savedUri: android.net.Uri? = null
                    if (android.os.Build.VERSION.SDK_INT >= android.os.Build.VERSION_CODES.Q) {
                        val cv = android.content.ContentValues().apply {
                            put(android.provider.MediaStore.Downloads.DISPLAY_NAME, finalName)
                            put(android.provider.MediaStore.Downloads.MIME_TYPE, "text/plain")
                            put(android.provider.MediaStore.Downloads.RELATIVE_PATH, android.os.Environment.DIRECTORY_DOWNLOADS)
                        }
                        val uri = contentResolver.insert(android.provider.MediaStore.Downloads.EXTERNAL_CONTENT_URI, cv)
                        if (uri != null) {
                            contentResolver.openOutputStream(uri)?.use { it.write(bytes) }
                            savedUri = uri
                        }
                    } else {
                        val dlDir = android.os.Environment.getExternalStoragePublicDirectory(android.os.Environment.DIRECTORY_DOWNLOADS)
                        dlDir.mkdirs()
                        val outFile = java.io.File(dlDir, finalName)
                        outFile.writeBytes(bytes)
                        savedUri = android.net.Uri.fromFile(outFile)
                    }

                    if (savedUri != null) {
                        android.widget.Toast.makeText(
                            this@MainActivity,
                            "Лог сохранён в Загрузки: $finalName",
                            android.widget.Toast.LENGTH_LONG
                        ).show()
                        val share = android.content.Intent(android.content.Intent.ACTION_SEND).apply {
                            type = "text/plain"
                            putExtra(android.content.Intent.EXTRA_STREAM, savedUri)
                            putExtra(android.content.Intent.EXTRA_SUBJECT, finalName)
                            addFlags(android.content.Intent.FLAG_GRANT_READ_URI_PERMISSION)
                        }
                        startActivity(android.content.Intent.createChooser(share, "Поделиться файлом лога"))
                    } else {
                        android.widget.Toast.makeText(
                            this@MainActivity,
                            "Не удалось сохранить файл лога",
                            android.widget.Toast.LENGTH_SHORT
                        ).show()
                    }
                } catch (e: Exception) {
                    android.widget.Toast.makeText(
                        this@MainActivity,
                        "Ошибка сохранения лога: ${e.message}",
                        android.widget.Toast.LENGTH_LONG
                    ).show()
                }
            }
        }
                        val uri = contentResolver.insert(android.provider.MediaStore.Downloads.EXTERNAL_CONTENT_URI, cv)
                        if (uri != null) {
                            contentResolver.openOutputStream(uri)?.use { it.write(bytes) }
                            savedUri = uri
                        }
                    } else {
                        val dlDir = android.os.Environment.getExternalStoragePublicDirectory(android.os.Environment.DIRECTORY_DOWNLOADS)
                        dlDir.mkdirs()
                        val outFile = java.io.File(dlDir, finalName)
                        outFile.writeBytes(bytes)
                        savedUri = android.net.Uri.fromFile(outFile)
                    }

                    if (savedUri != null) {
                        android.widget.Toast.makeText(
                            this@MainActivity,
                            "Лог сохранён в Загрузки: $finalName",
                            android.widget.Toast.LENGTH_LONG
                        ).show()
                        val share = android.content.Intent(android.content.Intent.ACTION_SEND).apply {
                            type = "text/plain"
                            putExtra(android.content.Intent.EXTRA_STREAM, savedUri)
                            putExtra(android.content.Intent.EXTRA_SUBJECT, finalName)
                            addFlags(android.content.Intent.FLAG_GRANT_READ_URI_PERMISSION)
                        }
                        startActivity(android.content.Intent.createChooser(share, "Поделиться файлом лога"))
                    } else {
                        android.widget.Toast.makeText(
                            this@MainActivity,
                            "Не удалось сохранить файл лога",
                            android.widget.Toast.LENGTH_SHORT
                        ).show()
                    }
                } catch (e: Exception) {
                    android.widget.Toast.makeText(
                        this@MainActivity,
                        "Ошибка сохранения лога: ${e.message}",
                        android.widget.Toast.LENGTH_LONG
                    ).show()
                }
            }
        }
                    conn.disconnect()
                } catch (e: Exception) {
                    serverLog = "Failed to fetch server log: ${e.message}"
                }
                val combined = buildString {
                    append(serverLog)
                    if (frontendLogs.isNotBlank()) {
                        append("\n\n=== FRONTEND LOGS ===\n")
                        append(frontendLogs)
                    }
                }
                runOnUiThread {
                    try {
                        val sendIntent = Intent(Intent.ACTION_SEND).apply {
                            type = "text/plain"
                            putExtra(Intent.EXTRA_SUBJECT, "ReTube Musical Debug Log")
                            putExtra(Intent.EXTRA_TEXT, combined.takeLast(60000))
                        }
                        startActivity(Intent.createChooser(sendIntent, "Отправить / сохранить лог ReTube"))
                    } catch (_: Exception) {}
                }
            }.start()
        }

        @JavascriptInterface
        fun updateMediaState(
            title: String,
            artist: String,
            coverUrl: String,
            isPlaying: Boolean,
            durationMs: Long,
            positionMs: Long
        ) {
            ReTubeService.instance?.updateMediaState(
                title, artist, coverUrl, isPlaying, durationMs, positionMs
            )
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS)
                != PackageManager.PERMISSION_GRANTED
            ) {
                ActivityCompat.requestPermissions(
                    this, arrayOf(Manifest.permission.POST_NOTIFICATIONS), 101
                )
            }
        }

        val svcIntent = Intent(this, ReTubeService::class.java)
        ContextCompat.startForegroundService(this, svcIntent)

        rootLayout = FrameLayout(this).apply { setBackgroundColor(Color.parseColor("#062115")) }

        webView = WebView(this).apply {
            visibility = View.INVISIBLE
            setBackgroundColor(Color.parseColor("#062115"))
            overScrollMode = View.OVER_SCROLL_NEVER
            isVerticalScrollBarEnabled = false
            isHorizontalScrollBarEnabled = false
            settings.apply {
                javaScriptEnabled = true
                domStorageEnabled = true
                databaseEnabled = true
                mediaPlaybackRequiresUserGesture = false
                allowFileAccess = true
                allowContentAccess = true
                mixedContentMode = WebSettings.MIXED_CONTENT_ALWAYS_ALLOW
                cacheMode = WebSettings.LOAD_DEFAULT
                setSupportZoom(false)
                builtInZoomControls = false
                displayZoomControls = false
            }
            CookieManager.getInstance().setAcceptCookie(true)
            CookieManager.getInstance().setAcceptThirdPartyCookies(this, true)
            addJavascriptInterface(AndroidBridge(), "AndroidBridge")
            setDownloadListener { url, _, _, _, _ ->
                if (url.contains("/api/debug/log")) {
                    AndroidBridge().exportLogs("")
                } else {
                    try {
                        startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url)))
                    } catch (_: Exception) {}
                }
            }

            webViewClient = object : WebViewClient() {
                override fun onPageFinished(view: WebView?, url: String?) {
                    super.onPageFinished(view, url)
                    view?.evaluateJavascript(
                        """
                        (function(){
                          if (!document.getElementById('rtAndroidAppCss')) {
                            var st = document.createElement('style');
                            st.id = 'rtAndroidAppCss';
                            st.textContent = 'html { overflow-y: auto; } body:not(.video-mode) { overflow-y: visible; } * { -webkit-tap-highlight-color: transparent; }';
                            document.head.appendChild(st);
                          }
                          window.pywebview = window.pywebview || {
                            api: {
                              open_google_login: function(){ AndroidBridge.openGoogleLogin(); return Promise.resolve({ok:true}); },
                              open_external_url: function(u){ AndroidBridge.openExternalUrl(String(u||'')); return Promise.resolve({ok:true}); },
                              export_logs: function(lines){ AndroidBridge.exportLogs(Array.isArray(lines)?lines.join('\\n'):String(lines||'')); return Promise.resolve({ok:true}); }
                            }
                          };
                          if (!window.__rtMediaHooked) {
                            window.__rtMediaHooked = true;
                            var lastKey = '';
                            function pushMedia(force) {
                              try {
                                var a = document.getElementById('audioPlayer');
                                if (!a) return;
                                var tEl = document.getElementById('npTitle');
                                var arEl = document.getElementById('npArtist');
                                var cEl = document.getElementById('npCover');
                                var title = (tEl && tEl.textContent ? tEl.textContent.trim() : '') || 'ReTube Musical';
                                var artist = (arEl && arEl.textContent ? arEl.textContent.trim() : '') || 'ReTube Engine';
                                var cover = (cEl && cEl.getAttribute('src')) || '';
                                if (cover.indexOf('data:') === 0) cover = '';
                                var playing = !a.paused && !a.ended && !!a.src;
                                var dur = (a.duration && isFinite(a.duration)) ? Math.round(a.duration * 1000) : 0;
                                var pos = (a.currentTime && isFinite(a.currentTime)) ? Math.round(a.currentTime * 1000) : 0;
                                var key = title + '|' + artist + '|' + cover + '|' + playing + '|' + dur;
                                if (force || key !== lastKey) {
                                  lastKey = key;
                                  AndroidBridge.updateMediaState(title, artist, cover, playing, dur, pos);
                                }
                              } catch(e) {}
                            }
                            var au = document.getElementById('audioPlayer');
                            if (au) {
                              ['play','playing','pause','ended','loadedmetadata','durationchange','seeked'].forEach(function(ev){
                                au.addEventListener(ev, function(){ pushMedia(true); });
                              });
                            }
                            setInterval(function(){ pushMedia(false); }, 1000);
                          }
                        })();
                        """.trimIndent(),
                        null
                    )
                    splashLayout.visibility = View.GONE
                    webView.visibility = View.VISIBLE
                }
            }
            webChromeClient = object : WebChromeClient() {
                override fun onShowFileChooser(
                    vw: WebView?,
                    cb: ValueCallback<Array<Uri>>?,
                    params: FileChooserParams?
                ): Boolean {
                    filePathCallback?.onReceiveValue(null)
                    filePathCallback = cb
                    return try {
                        val intent = params?.createIntent() ?: Intent(Intent.ACTION_GET_CONTENT).apply {
                            addCategory(Intent.CATEGORY_OPENABLE)
                            type = "*/*"
                        }
                        fileChooserLauncher.launch(intent)
                        true
                    } catch (e: Exception) {
                        filePathCallback = null
                        false
                    }
                }
            }
        }
        activeWebView = webView

        splashLayout = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
            setBackgroundColor(Color.parseColor("#062115"))
            setPadding(48, 48, 48, 48)
        }
        val title = TextView(this).apply {
            text = "ReTube Musical"
            textSize = 26f
            setTextColor(Color.parseColor("#8FF57A"))
            gravity = Gravity.CENTER
        }
        statusText = TextView(this).apply {
            text = "Запуск локального сервера..."
            textSize = 14f
            setTextColor(Color.parseColor("#D8F8E0"))
            gravity = Gravity.CENTER
            setPadding(0, 16, 0, 28)
        }
        val bar = ProgressBar(this)
        splashLayout.addView(title)
        splashLayout.addView(statusText)
        splashLayout.addView(bar)

        rootLayout.addView(webView)
        rootLayout.addView(splashLayout)
        setContentView(rootLayout)

        waitForServer(0)
    }

    override fun onDestroy() {
        if (activeWebView === webView) activeWebView = null
        super.onDestroy()
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun openGoogleLoginOverlay() {
        if (loginOverlay != null) return
        loginWatching = true
        loginSaving = false

        val overlay = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(Color.parseColor("#0B1A12"))
            layoutParams = FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT
            )
        }

        val topBar = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setBackgroundColor(Color.parseColor("#0F2D1D"))
            setPadding(24, 18, 18, 18)
        }
        val headerTitle = TextView(this).apply {
            text = "Вход в YouTube Music"
            textSize = 15f
            setTextColor(Color.WHITE)
            layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
        }
        val doneBtn = Button(this).apply {
            text = "Готово"
            setTextColor(Color.WHITE)
            setBackgroundColor(Color.parseColor("#38A828"))
            setOnClickListener { tryCaptureCookies(force = true) }
        }
        val closeBtn = Button(this).apply {
            text = "✕"
            setTextColor(Color.WHITE)
            setBackgroundColor(Color.parseColor("#A82828"))
            setOnClickListener { closeGoogleLoginOverlay() }
        }
        topBar.addView(headerTitle)
        topBar.addView(doneBtn)
        topBar.addView(closeBtn)

        val lWeb = WebView(this).apply {
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                0,
                1f
            )
            overScrollMode = View.OVER_SCROLL_NEVER
            settings.apply {
                javaScriptEnabled = true
                domStorageEnabled = true
                databaseEnabled = true
                userAgentString = userAgentString.replace("; wv", "")
            }
            CookieManager.getInstance().setAcceptCookie(true)
            CookieManager.getInstance().setAcceptThirdPartyCookies(this, true)
            webViewClient = object : WebViewClient() {
                override fun onPageFinished(view: WebView?, url: String?) {
                    super.onPageFinished(view, url)
                    if (url != null && url.contains("music.youtube.com")) {
                        tryCaptureCookies(force = false)
                    }
                }
            }
        }

        overlay.addView(topBar)
        overlay.addView(lWeb)
        rootLayout.addView(overlay)
        loginOverlay = overlay
        loginWebView = lWeb

        lWeb.loadUrl("https://accounts.google.com/ServiceLogin?continue=https%3A%2F%2Fmusic.youtube.com")
        scheduleCookieWatch()
    }

    private fun scheduleCookieWatch() {
        if (!loginWatching || loginOverlay == null) return
        handler.postDelayed({
            if (!loginWatching || loginOverlay == null) return@postDelayed
            val curUrl = loginWebView?.url ?: ""
            if (curUrl.contains("music.youtube.com")) {
                tryCaptureCookies(force = false)
            }
            if (loginWatching) scheduleCookieWatch()
        }, 900)
    }

    private fun collectMergedYouTubeCookies(): String {
        val cm = CookieManager.getInstance()
        cm.flush()
        val map = LinkedHashMap<String, String>()
        val urls = listOf(
            "https://music.youtube.com",
            "https://www.youtube.com",
            "https://youtube.com"
        )
        for (u in urls) {
            val raw = cm.getCookie(u) ?: continue
            for (part in raw.split(";")) {
                val p = part.trim()
                val eq = p.indexOf('=')
                if (eq > 0) {
                    map[p.substring(0, eq).trim()] = p.substring(eq + 1).trim()
                }
            }
        }
        return map.entries.joinToString("; ") { "${it.key}=${it.value}" }
    }

    private fun tryCaptureCookies(force: Boolean) {
        if (loginSaving) return
        val cookieStr = collectMergedYouTubeCookies()
        val hasSap = cookieStr.contains("SAPISID=") || cookieStr.contains("__Secure-3PAPISID=")
        if (!hasSap) {
            if (force) {
                Toast.makeText(this, "Сначала войди в аккаунт Google и дождись загрузки YouTube Music", Toast.LENGTH_LONG).show()
            }
            return
        }
        loginSaving = true
        loginWatching = false
        Thread {
            var ok = false
            var errMsg = ""
            try {
                val conn = URL("http://127.0.0.1:5000/api/save_cookie_string").openConnection() as HttpURLConnection
                conn.requestMethod = "POST"
                conn.setRequestProperty("Content-Type", "application/json; charset=utf-8")
                conn.doOutput = true
                conn.connectTimeout = 5000
                conn.readTimeout = 5000
                val payload = JSONObject().put("cookie", cookieStr).toString()
                OutputStreamWriter(conn.outputStream, Charsets.UTF_8).use { it.write(payload) }
                ok = conn.responseCode in 200..299
                if (!ok) errMsg = "HTTP ${conn.responseCode}"
                conn.disconnect()
            } catch (e: Exception) {
                errMsg = e.message ?: "error"
            }
            runOnUiThread {
                loginSaving = false
                if (ok) {
                    Toast.makeText(this, "Вход выполнен! Куки сохранены", Toast.LENGTH_SHORT).show()
                    closeGoogleLoginOverlay()
                    webView.reload()
                } else {
                    Toast.makeText(this, "Не удалось сохранить куки: $errMsg", Toast.LENGTH_LONG).show()
                    if (!force) {
                        loginWatching = true
                        scheduleCookieWatch()
                    }
                }
            }
        }.start()
    }

    private fun closeGoogleLoginOverlay() {
        loginWatching = false
        loginSaving = false
        loginWebView?.stopLoading()
        loginWebView?.destroy()
        loginWebView = null
        loginOverlay?.let { rootLayout.removeView(it) }
        loginOverlay = null
    }

    private fun waitForServer(attempt: Int) {
        if (loaded || isFinishing) return
        Thread {
            var ok = false
            try {
                val conn = URL("http://127.0.0.1:5000/").openConnection() as HttpURLConnection
                conn.connectTimeout = 400
                conn.readTimeout = 400
                conn.requestMethod = "GET"
                ok = conn.responseCode in 200..399
                conn.disconnect()
            } catch (_: Exception) {}

            handler.post {
                if (ok) {
                    loaded = true
                    webView.loadUrl("http://127.0.0.1:5000/")
                } else {
                    if (attempt > 20) statusText.text = "Инициализация Python и модулей..."
                    handler.postDelayed({ waitForServer(attempt + 1) }, 300)
                }
            }
        }.start()
    }

    @Deprecated("Deprecated in Java")
    override fun onBackPressed() {
        if (loginOverlay != null) {
            val lw = loginWebView
            if (lw != null && lw.canGoBack()) {
                lw.goBack()
            } else {
                closeGoogleLoginOverlay()
            }
            return
        }
        if (::webView.isInitialized && webView.canGoBack()) {
            webView.goBack()
        } else {
            moveTaskToBack(true)
        }
    }
}
