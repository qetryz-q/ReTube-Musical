package com.retube.musical

import android.app.Service
import android.content.Intent
import android.os.IBinder
import java.io.File
import java.io.FileOutputStream

class MyTubeNodeService : Service() {

    @Volatile
    private var started = false

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (!started) {
            started = true
            startNodeThread()
        }
        return START_NOT_STICKY
    }

    private fun copyAssetDir(assetPath: String, destDir: File) {
        val list = assets.list(assetPath) ?: return
        if (list.isEmpty()) {
            destDir.parentFile?.mkdirs()
            assets.open(assetPath).use { inp ->
                FileOutputStream(destDir).use { out -> inp.copyTo(out) }
            }
        } else {
            destDir.mkdirs()
            for (name in list) {
                copyAssetDir("$assetPath/$name", File(destDir, name))
            }
        }
    }

    private fun startNodeThread() {
        Thread {
            val logFile = File(filesDir, "mytube_node.log")
            try {
                logFile.writeText("=== MyTubeNodeService start ===\n")
                val mytubeDir = File(filesDir, "mytube")
                val verMarker = File(mytubeDir, ".apk_ver")
                val curVer = try { packageManager.getPackageInfo(packageName, 0).longVersionCode.toString() } catch (_: Exception) { "1" }
                if (!verMarker.exists() || verMarker.readText().trim() != curVer) {
                    mytubeDir.deleteRecursively()
                    copyAssetDir("mytube", mytubeDir)
                    verMarker.writeText(curVer)
                }
                val entry = File(mytubeDir, "server.mjs")
                if (!entry.exists()) {
                    logFile.appendText("ERROR: server.mjs not found in ${mytubeDir.absolutePath}\n")
                    return@Thread
                }
                if (!NodeBridge.loadedOk) {
                    logFile.appendText("ERROR: NodeBridge load failed: ${NodeBridge.loadError}\n")
                    return@Thread
                }
                val cookiesFile = File(filesDir, "cookies.txt").absolutePath
                val dlDir = File(filesDir, "downloads").apply { mkdirs() }.absolutePath
                logFile.appendText("Launching node server.mjs...\n")
                val code = NodeBridge.startNode(
                    mytubeDir.absolutePath,
                    cookiesFile,
                    dlDir,
                    logFile.absolutePath,
                    arrayOf("node", entry.absolutePath)
                )
                logFile.appendText("Node exited with code=$code\n")
            } catch (t: Throwable) {
                try { logFile.appendText("EXCEPTION: ${t.javaClass.simpleName}: ${t.message}\n") } catch (_: Throwable) {}
            }
        }.start()
    }

    override fun onBind(intent: Intent?): IBinder? = null
}
