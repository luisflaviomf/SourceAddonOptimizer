cmake_minimum_required(VERSION 3.16)
project(gmot_v3_native LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

add_library(gmot_v3_native SHARED
    gmot_v3_core.cpp
    gmot_v3_avx2.cpp
)

target_compile_definitions(gmot_v3_native PRIVATE GMOT3_BUILDING_DLL)

if (MSVC)
    # Static CRT (/MT) -> zero external VCRUNTIME dependency; core TU has NO /arch:AVX2 (SSE2 baseline)
    target_compile_options(gmot_v3_native PRIVATE /O2 /MT /EHsc /W3 /fp:precise)
    # Compile ONLY gmot_v3_avx2.cpp with /arch:AVX2 (guarded by runtime CPUID+XGETBV dispatch)
    set_source_files_properties(gmot_v3_avx2.cpp PROPERTIES COMPILE_FLAGS "/arch:AVX2")
else()
    target_compile_options(gmot_v3_native PRIVATE -O3 -ffp-contract=off -Wall)
    set_source_files_properties(gmot_v3_avx2.cpp PROPERTIES COMPILE_FLAGS "-mavx2 -ffp-contract=off")
endif()

if(WIN32)
    set_target_properties(gmot_v3_native PROPERTIES PREFIX "")
endif()

set_target_properties(gmot_v3_native PROPERTIES
    OUTPUT_NAME "gmot_v3_native"
)
