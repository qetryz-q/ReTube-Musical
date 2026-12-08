cmake_minimum_required(VERSION 3.22.1)
project("nodebridge")

add_library(nodebridge SHARED node-bridge.cpp)

add_library(libnode SHARED IMPORTED)
set_target_properties(libnode PROPERTIES
    IMPORTED_LOCATION "${CMAKE_CURRENT_SOURCE_DIR}/../../../libnode/bin/${ANDROID_ABI}/libnode.so"
)

target_include_directories(nodebridge PRIVATE
    "${CMAKE_CURRENT_SOURCE_DIR}/../../../libnode/include/node"
)

find_library(log-lib log)
target_link_libraries(nodebridge libnode ${log-lib})
