package com.retube.musical

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Intent
import android.content.pm.ServiceInfo
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.os.Build
import android.os.IBinder
import android.support.v4.media.MediaMetadataCompat
import android.support.v4.media.session.MediaSessionCompat
import android.support.v4.media.session.PlaybackStateCompat
import androidx.core.app.NotificationCompat
import androidx.media.app.NotificationCompat.MediaStyle
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import java.net.HttpURLConnection
import java.net.URL

class ReTubeService : Service() {

    companion object {
        const val CHANNEL_ID = "retube_media_channel"
        const val NOTIF_ID = 1001
        const val ACTION_PLAY_PAUSE = "com.retube.musical.ACTION_PLAY_PAUSE"
        const val ACTION_NEXT = "com.retube.musical.ACTION_NEXT"
        const val ACTION_PREV = "com.retube.musical.ACTION_PREV"
        const val ACTION_STOP = "com.retube.musical.ACTION_STOP"

        @Volatile
        var instance: ReTubeService? = null
    }

    private lateinit var mediaSession: MediaSessionCompat
    private var curTitle = "ReTube Musical"
    private var curArtist = "Готов к воспроизведению"
    private var curCoverUrl = ""
    private var curCoverBitmap: Bitmap? = null
    private var curPlaying = false
    private var curDurationMs = 0L
    private var curPositionMs = 0L

    override fun onCreate() {
        super.onCreate()
        instance = this
        createChannel()
        initMediaSession()

        val notif = buildNotification()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(NOTIF_ID, notif, ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK)
        } else {
            startForeground(NOTIF_ID, notif)
        }
        startPythonServer()
        startMyTubeNodeServer()
    }

    private fun initMediaSession() {
        mediaSession = MediaSessionCompat(this, "ReTubeMusicalSession").apply {
            setCallback(object : MediaSessionCompat.Callback() {
                override fun onPlay() {
                    MainActivity.evalJs("if(typeof audio!=='undefined') audio.play();")
                }
                override fun onPause() {
                    MainActivity.evalJs("if(typeof audio!=='undefined') audio.pause();")
                }
                override fun onSkipToNext() {
                    MainActivity.evalJs("if(typeof nextTrack==='function') nextTrack();")
                }
                override fun onSkipToPrevious() {
                    MainActivity.evalJs("if(typeof prevTrack==='function') prevTrack();")
                }
                override fun onSeekTo(pos: Long) {
                    val sec = pos / 1000.0
                    MainActivity.evalJs("if(typeof audio!=='undefined' && isFinite($sec)) audio.currentTime=$sec;")
                }
            })
            isActive = true
        }
        pushMediaSessionState()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_STOP -> {
                stopForeground(STOP_FOREGROUND_REMOVE)
                stopSelf()
                android.os.Process.killProcess(android.os.Process.myPid())
                return START_NOT_STICKY
            }
            ACTION_PLAY_PAUSE -> MainActivity.evalJs("if(typeof togglePlay==='function') togglePlay();")
            ACTION_NEXT -> MainActivity.evalJs("if(typeof nextTrack==='function') nextTrack();")
            ACTION_PREV -> MainActivity.evalJs("if(typeof prevTrack==='function') prevTrack();")
        }
        return START_STICKY
    }

    fun updateMediaState(
        title: String,
        artist: String,
        coverUrl: String,
        isPlaying: Boolean,
        durationMs: Long,
        positionMs: Long
    ) {
        val cleanTitle = title.ifBlank { "ReTube Musical" }
        val cleanArtist = artist.ifBlank { "ReTube Engine" }
        val coverChanged = coverUrl.isNotBlank() && coverUrl != curCoverUrl

        curTitle = cleanTitle
        curArtist = cleanArtist
        curPlaying = isPlaying
        curDurationMs = if (durationMs > 0) durationMs else 0L
        curPositionMs = if (positionMs >= 0) positionMs else 0L

        if (coverChanged) {
            curCoverUrl = coverUrl
            loadCoverAsync(coverUrl)
        }
        pushMediaSessionState()
        refreshNotification()
    }

    private fun loadCoverAsync(rawUrl: String) {
        Thread {
            try {
                val fullUrl = when {
                    rawUrl.startsWith("http://") || rawUrl.startsWith("https://") -> rawUrl
                    rawUrl.startsWith("/") -> "http://127.0.0.1:5000$rawUrl"
                    else -> return@Thread
                }
                val conn = URL(fullUrl).openConnection() as HttpURLConnection
                conn.connectTimeout = 5000
                conn.readTimeout = 5000
                conn.instanceFollowRedirects = true
                if (conn.responseCode in 200..299) {
                    val bmp = BitmapFactory.decodeStream(conn.inputStream)
                    if (bmp != null && rawUrl == curCoverUrl) {
                        curCoverBitmap = bmp
                        pushMediaSessionState()
                        refreshNotification()
                    }
                }
                conn.disconnect()
            } catch (_: Exception) {}
        }.start()
    }

    private fun pushMediaSessionState() {
        if (!::mediaSession.isInitialized) return
        val meta = MediaMetadataCompat.Builder()
            .putString(MediaMetadataCompat.METADATA_KEY_TITLE, curTitle)
            .putString(MediaMetadataCompat.METADATA_KEY_ARTIST, curArtist)
            .putLong(MediaMetadataCompat.METADATA_KEY_DURATION, curDurationMs)
        curCoverBitmap?.let {
            meta.putBitmap(MediaMetadataCompat.METADATA_KEY_ALBUM_ART, it)
            meta.putBitmap(MediaMetadataCompat.METADATA_KEY_DISPLAY_ICON, it)
        }
        mediaSession.setMetadata(meta.build())

        val stateCode = if (curPlaying) PlaybackStateCompat.STATE_PLAYING else PlaybackStateCompat.STATE_PAUSED
        val speed = if (curPlaying) 1.0f else 0.0f
        val actions = PlaybackStateCompat.ACTION_PLAY or
            PlaybackStateCompat.ACTION_PAUSE or
            PlaybackStateCompat.ACTION_PLAY_PAUSE or
            PlaybackStateCompat.ACTION_SKIP_TO_NEXT or
            PlaybackStateCompat.ACTION_SKIP_TO_PREVIOUS or
            PlaybackStateCompat.ACTION_SEEK_TO
        val state = PlaybackStateCompat.Builder()
            .setActions(actions)
            .setState(stateCode, curPositionMs, speed)
            .build()
        mediaSession.setPlaybackState(state)
    }

    private fun refreshNotification() {
        val nm = getSystemService(NotificationManager::class.java)
        nm.notify(NOTIF_ID, buildNotification())
    }

    private fun copyAssetDir(assetPath: String, destDir: java.io.File) {
        val list = assets.list(assetPath) ?: return
        if (list.isEmpty()) {
            destDir.parentFile?.mkdirs()
            assets.open(assetPath).use { inp ->
                java.io.FileOutputStream(destDir).use { out -> inp.copyTo(out) }
            }
        } else {
            destDir.mkdirs()
            for (name in list) {
                copyAssetDir("$assetPath/$name", java.io.File(destDir, name))
            }
        }
    }

    private fun startMyTubeNodeServer() {
        Thread {
            try {
                val mytubeDir = java.io.File(filesDir, "mytube")
                val verMarker = java.io.File(mytubeDir, ".apk_ver")
                val curVer = try { packageManager.getPackageInfo(packageName, 0).longVersionCode.toString() } catch (_: Exception) { "1" }
                if (!verMarker.exists() || verMarker.readText().trim() != curVer) {
                    mytubeDir.deleteRecursively()
                    copyAssetDir("mytube", mytubeDir)
                    verMarker.writeText(curVer)
                }
                val entry = java.io.File(mytubeDir, "server.mjs")
                if (!entry.exists()) return@Thread
                val cookiesFile = java.io.File(filesDir, "cookies.txt").absolutePath
                val dlDir = java.io.File(filesDir, "downloads").apply { mkdirs() }.absolutePath
                if (!NodeBridge.loadedOk) {
                    java.io.File(filesDir, "retube_debug.log").appendText(
                        "\n[ANDROID] NodeBridge load failed: ${NodeBridge.loadError}\n"
                    )
                    return@Thread
                }
                NodeBridge.startNode(
                    mytubeDir.absolutePath,
                    cookiesFile,
                    dlDir,
                    arrayOf("node", "--dns-result-order=ipv4first", entry.absolutePath)
                )
            } catch (t: Throwable) {
                try {
                    java.io.File(filesDir, "retube_debug.log").appendText(
                        "\n[ANDROID] MyTube Node error: ${t.javaClass.simpleName}: ${t.message}\n"
                    )
                } catch (_: Throwable) {}
            }
        }.start()
    }

    private fun startPythonServer() {
        Thread {
            try {
                if (!Python.isStarted()) {
                    Python.start(AndroidPlatform(applicationContext))
                }
                val py = Python.getInstance()
                val mod = py.getModule("android_entry")
                mod.callAttr("start_server", filesDir.absolutePath)
            } catch (t: Throwable) {
                t.printStackTrace()
            }
        }.start()
    }

    private fun createChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val ch = NotificationChannel(
                CHANNEL_ID,
                "ReTube Musical Player",
                NotificationManager.IMPORTANCE_LOW
            ).apply {
                setShowBadge(false)
            }
            val nm = getSystemService(NotificationManager::class.java)
            nm.createNotificationChannel(ch)
        }
    }

    private fun svcPending(action: String, reqCode: Int): PendingIntent {
        val i = Intent(this, ReTubeService::class.java).apply { this.action = action }
        return PendingIntent.getService(
            this, reqCode, i,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
    }

    private fun buildNotification(): Notification {
        val openIntent = Intent(this, MainActivity::class.java)
        val openPending = PendingIntent.getActivity(
            this, 0, openIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        val playPauseIcon = if (curPlaying) android.R.drawable.ic_media_pause else android.R.drawable.ic_media_play
        val playPauseLabel = if (curPlaying) "Пауза" else "Играть"

        val builder = NotificationCompat.Builder(this, CHANNEL_ID)
            .setContentTitle(curTitle)
            .setContentText(curArtist)
            .setSmallIcon(R.mipmap.ic_launcher)
            .setContentIntent(openPending)
            .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
            .setOnlyAlertOnce(true)
            .setOngoing(curPlaying)
            .addAction(android.R.drawable.ic_media_previous, "Назад", svcPending(ACTION_PREV, 10))
            .addAction(playPauseIcon, playPauseLabel, svcPending(ACTION_PLAY_PAUSE, 11))
            .addAction(android.R.drawable.ic_media_next, "Далее", svcPending(ACTION_NEXT, 12))
            .addAction(android.R.drawable.ic_menu_close_clear_cancel, "Выход", svcPending(ACTION_STOP, 13))
            .setStyle(
                MediaStyle()
                    .setMediaSession(mediaSession.sessionToken)
                    .setShowActionsInCompactView(0, 1, 2)
            )
        curCoverBitmap?.let { builder.setLargeIcon(it) }
        return builder.build()
    }

    override fun onDestroy() {
        instance = null
        if (::mediaSession.isInitialized) {
            mediaSession.isActive = false
            mediaSession.release()
        }
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null
}
