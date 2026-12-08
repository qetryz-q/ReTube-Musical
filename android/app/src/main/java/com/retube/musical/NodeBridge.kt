package com.retube.musical

object NodeBridge {
    @Volatile
    var loadedOk = false
    @Volatile
    var loadError: String? = null

    init {
        try {
            System.loadLibrary("c++_shared")
            System.loadLibrary("node")
            System.loadLibrary("nodebridge")
            loadedOk = true
        } catch (t: Throwable) {
            loadedOk = false
            loadError = "${t.javaClass.simpleName}: ${t.message}"
        }
    }

    external fun startNode(
        workDir: String,
        cookiesFile: String,
        downloadDir: String,
        logFile: String,
        args: Array<String>
    ): Int
}
