cmake_minimum_required(VERSION 3.16)
project(gmoa_native LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

if(MSVC)
    set(CMAKE_MSVC_RUNTIME_LIBRARY "MultiThreaded$<$<CONFIG:Debug>:Debug>")
endif()

add_library(gmoa_native SHARED
    gmoa_native.cpp
    gmoa_native.h
)

target_compile_definitions(gmoa_native PRIVATE GMOA_NATIVE_EXPORTS)

if(MSVC)
    target_compile_options(gmoa_native PRIVATE /O2 /MT /EHsc /W3 /D_CRT_SECURE_NO_WARNINGS)
else()
    target_compile_options(gmoa_native PRIVATE -O3 -pthread -Wall -Wextra)
    target_link_options(gmoa_native PRIVATE -pthread)
endif()

if(WIN32)
    set_target_properties(gmoa_native PROPERTIES PREFIX "")
endif()

set_target_properties(gmoa_native PROPERTIES
    OUTPUT_NAME "gmoa_native"
    RUNTIME_OUTPUT_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}/../../tools/audio"
    RUNTIME_OUTPUT_DIRECTORY_RELEASE "${CMAKE_CURRENT_SOURCE_DIR}/../../tools/audio"
    LIBRARY_OUTPUT_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}/../../tools/audio"
)
