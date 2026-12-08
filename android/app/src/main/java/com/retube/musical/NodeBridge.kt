package com.retube.musical

object NodeBridge {
    init {
        System.loadLibrary("node")
        System.loadLibrary("nodebridge")
    }

    external fun startNode(
        workDir: String,
        cookiesFile: String,
        downloadDir: String,
        args: Array<String>
    ): Int
}
