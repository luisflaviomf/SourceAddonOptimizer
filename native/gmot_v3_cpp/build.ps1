$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Resolve-Path (Join-Path $ScriptDir "..\..")
$OutDir = Join-Path $RepoRoot "tools\textures"
$BuildDir = Join-Path $ScriptDir "build"

New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
New-Item -ItemType Directory -Force -Path $BuildDir | Out-Null

# Locate MSVC vcvars64.bat
$vcvars = @(
    "C:\Program Files (x86)\Microsoft Visual Studio\18\BuildTools\VC\Auxiliary\Build\vcvars64.bat",
    "C:\Program Files\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars64.bat",
    "C:\Program Files\Microsoft Visual Studio\2022\Community\VC\Auxiliary\Build\vcvars64.bat",
    "C:\Program Files\Microsoft Visual Studio\2022\Professional\VC\Auxiliary\Build\vcvars64.bat",
    "C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars64.bat"
) | Where-Object { Test-Path $_ } | Select-Object -First 1

if (-not $vcvars) {
    throw "Could not locate MSVC vcvars64.bat"
}

$coreCpp = Join-Path $ScriptDir "gmot_v3_core.cpp"
$avx2Cpp = Join-Path $ScriptDir "gmot_v3_avx2.cpp"
$coreObj = Join-Path $BuildDir "gmot_v3_core.obj"
$avx2Obj = Join-Path $BuildDir "gmot_v3_avx2.obj"
$outDll  = Join-Path $OutDir "gmot_v3_native.dll"
$outLib  = Join-Path $BuildDir "gmot_v3_native.lib"
$outExp  = Join-Path $BuildDir "gmot_v3_native.exp"

# Compile core TU WITHOUT /arch:AVX2 (universal x64 SSE2), AVX2 TU WITH /arch:AVX2, link with /MT (static CRT)
$cmd = @"
call "$vcvars" >nul
cl /nologo /c /std:c++17 /O2 /MT /EHsc /W3 /fp:precise /DGMOT3_BUILDING_DLL /Fo"$coreObj" "$coreCpp" || exit /b 1
cl /nologo /c /std:c++17 /O2 /MT /EHsc /W3 /fp:precise /arch:AVX2 /DGMOT3_BUILDING_DLL /Fo"$avx2Obj" "$avx2Cpp" || exit /b 1
link /nologo /DLL /OUT:"$outDll" /IMPLIB:"$outLib" "$coreObj" "$avx2Obj" || exit /b 1
"@

$batPath = Join-Path $BuildDir "build_msvc.bat"
Set-Content -Path $batPath -Value $cmd -Encoding ASCII
& cmd.exe /c "`"$batPath`""
if ($LASTEXITCODE -ne 0) {
    throw "MSVC build failed with exit code $LASTEXITCODE"
}

Write-Host "Built $outDll ($([Math]::Round((Get-Item $outDll).Length / 1024.0, 1)) KiB)"
