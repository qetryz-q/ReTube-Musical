package com.retube.musical

import android.app.Service
import android.content.Intent
import android.os.IBinder
import java.io.BufferedInputStream
import java.io.File
import java.io.FileOutputStream
import java.util.zip.ZipInputStream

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

    private fun unzipAsset(assetName: String, destDir: File) {
        destDir.mkdirs()
        val buf = ByteArray(16384)
        ZipInputStream(BufferedInputStream(assets.open(assetName))).use { zis ->
            var entry = zis.nextEntry
            while (entry != null) {
                val outFile = File(destDir, entry.name)
                if (entry.isDirectory) {
                    outFile.mkdirs()
                } else {
                    outFile.parentFile?.mkdirs()
                    FileOutputStream(outFile).use { fos ->
                        var n = zis.read(buf)
                        while (n > 0) {
                            fos.write(buf, 0, n)
                            n = zis.read(buf)
                        }
                    }
                }
                zis.closeEntry()
                entry = zis.nextEntry
            }
        }
    }

    private fun startNodeThread() {
        val runner = Runnable {
            val logFile = File(filesDir, "mytube_node.log")
            try {
                logFile.writeText("=== MyTubeNodeService start (8MB stack) ===\n")
                val mytubeDir = File(filesDir, "mytube")
                val verMarker = File(mytubeDir, ".apk_ver")
                val curVer = try { packageManager.getPackageInfo(packageName, 0).longVersionCode.toString() } catch (_: Exception) { "1" }
                if (!verMarker.exists() || verMarker.readText().trim() != curVer) {
                    val t0 = System.currentTimeMillis()
                    mytubeDir.deleteRecursively()
                    unzipAsset("mytube.zip", mytubeDir)
                    verMarker.writeText(curVer)
                    logFile.appendText("Unzipped mytube.zip in ${System.currentTimeMillis() - t0}ms\n")
                }
                val entry = File(mytubeDir, "server.mjs")
                if (!entry.exists()) {
                    logFile.appendText("ERROR: server.mjs not found\n")
                    return@Runnable
                }
                if (!NodeBridge.loadedOk) {
                    logFile.appendText("ERROR: NodeBridge load failed: ${NodeBridge.loadError}\n")
                    return@Runnable
                }
                val cookiesFile = File(filesDir, "cookies.txt").absolutePath
                val dlDir = File(filesDir, "downloads").apply { mkdirs() }.absolutePath
                logFile.appendText("Launching node server.mjs (stack=8MB)...\n")
                val bootJs = "if (typeof globalThis.Intl === 'undefined') {" +
                    "  globalThis.Intl = {" +
                    "    DateTimeFormat: function(l, o){ return { resolvedOptions: () => ({ locale: l || 'en-US', timeZone: (o && o.timeZone) || 'UTC' }), format: d => new Date(d || Date.now()).toISOString() }; }," +
                    "    NumberFormat: function(l){ return { resolvedOptions: () => ({ locale: l || 'en-US' }), format: n => String(n) }; }," +
                    "    Collator: function(){ return { compare: (a, b) => (String(a) < String(b) ? -1 : (String(a) > String(b) ? 1 : 0)) }; }," +
                    "    PluralRules: function(){ return { select: n => (n === 1 ? 'one' : 'other') }; }" +
                    "  };" +
                    "}" +
                    "process.on('uncaughtException', e => console.error('UNCAUGHT:', e && e.stack || e));" +
                    "process.on('unhandledRejection', e => console.error('UNHANDLED:', e && e.stack || e));" +
                    "import('./server.mjs').catch(e => console.error('IMPORT_ERR:', e && e.stack || e));"
                val code = NodeBridge.startNode(
                    mytubeDir.absolutePath,
                    cookiesFile,
                    dlDir,
                    logFile.absolutePath,
                    arrayOf("node", "--stack-size=4096", "-e", bootJs)
                )
                logFile.appendText("Node exited with code=$code\n")
            } catch (t: Throwable) {
                try { logFile.appendText("EXCEPTION: ${t.javaClass.simpleName}: ${t.message}\n") } catch (_: Throwable) {}
            }
        }
        Thread(null, runner, "mytube-node", 8L * 1024L * 1024L).start()
    }

    override fun onBind(intent: Intent?): IBinder? = null
}
