#include <jni.h>
#include <string>
#include <vector>
#include <cstdlib>
#include <cstring>
#include <cstdio>
#include <unistd.h>
#include "node.h"

extern "C" JNIEXPORT jint JNICALL
Java_com_retube_musical_NodeBridge_startNode(
        JNIEnv *env,
        jobject /* this */,
        jstring jWorkDir,
        jstring jCookiesFile,
        jstring jDownloadDir,
        jstring jLogFile,
        jobjectArray jArgs) {

    const char *workDir = env->GetStringUTFChars(jWorkDir, nullptr);
    const char *cookiesFile = env->GetStringUTFChars(jCookiesFile, nullptr);
    const char *downloadDir = env->GetStringUTFChars(jDownloadDir, nullptr);
    const char *logFile = env->GetStringUTFChars(jLogFile, nullptr);

    if (logFile && logFile[0]) {
        freopen(logFile, "a", stdout);
        freopen(logFile, "a", stderr);
        setvbuf(stdout, nullptr, _IONBF, 0);
        setvbuf(stderr, nullptr, _IONBF, 0);
    }

    setenv("RETUBE_COOKIES_FILE", cookiesFile, 1);
    setenv("RETUBE_DOWNLOAD_DIR", downloadDir, 1);
    setenv("NODE_ENV", "production", 1);
    chdir(workDir);

    env->ReleaseStringUTFChars(jWorkDir, workDir);
    env->ReleaseStringUTFChars(jCookiesFile, cookiesFile);
    env->ReleaseStringUTFChars(jDownloadDir, downloadDir);
    env->ReleaseStringUTFChars(jLogFile, logFile);

    jsize argc = env->GetArrayLength(jArgs);
    std::vector<std::string> argStrings;
    argStrings.reserve(argc);
    size_t totalSize = 0;
    for (jsize i = 0; i < argc; i++) {
        auto jStr = (jstring) env->GetObjectArrayElement(jArgs, i);
        const char *cStr = env->GetStringUTFChars(jStr, nullptr);
        argStrings.emplace_back(cStr);
        totalSize += argStrings.back().size() + 1;
        env->ReleaseStringUTFChars(jStr, cStr);
    }

    std::vector<char> buffer(totalSize);
    std::vector<char *> argv(argc);
    size_t offset = 0;
    for (jsize i = 0; i < argc; i++) {
        memcpy(buffer.data() + offset, argStrings[i].c_str(), argStrings[i].size() + 1);
        argv[i] = buffer.data() + offset;
        offset += argStrings[i].size() + 1;
    }

    return node::Start(argc, argv.data());
}
