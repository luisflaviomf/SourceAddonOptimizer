cmake_minimum_required(VERSION 3.16)
project(gmos_v9_native LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

add_library(gmos_v9_native SHARED gmos_v9_native.cpp)

if(MSVC)
    target_compile_options(gmos_v9_native PRIVATE /O2 /MT /EHsc /W3)
    set_property(TARGET gmos_v9_native PROPERTY MSVC_RUNTIME_LIBRARY "MultiThreaded")
else()
    target_compile_options(gmos_v9_native PRIVATE -O3 -Wall -Wextra)
endif()

if(WIN32)
    set_target_properties(gmos_v9_native PROPERTIES PREFIX "")
endif()

set_target_properties(gmos_v9_native PROPERTIES
    RUNTIME_OUTPUT_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}/../../tools/models"
    RUNTIME_OUTPUT_DIRECTORY_RELEASE "${CMAKE_CURRENT_SOURCE_DIR}/../../tools/models"
    LIBRARY_OUTPUT_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}/../../tools/models"
)
