param(
    [string]$OutDir = "",
    [switch]$VerifyDeps = $true
)

$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Resolve-Path (Join-Path $ScriptDir "..\..")
if ([string]::IsNullOrWhiteSpace($OutDir)) {
    $OutDir = Join-Path $RepoRoot "tools\audio"
}
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

# Locate MSVC cl.exe (fast direct discovery, avoiding slow vcvars64.bat)
$vcRoot = "C:\Program Files (x86)\Microsoft Visual Studio\18\BuildTools\VC\Tools\MSVC"
if (-not (Test-Path $vcRoot)) {
    $vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
    if (Test-Path $vswhere) {
        $inst = & $vswhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
        if ($inst) { $vcRoot = Join-Path $inst "VC\Tools\MSVC" }
    }
}
$msvcVer = Get-ChildItem -Path $vcRoot -Directory | Sort-Object Name -Descending | Select-Object -First 1
if (-not $msvcVer) { throw "MSVC toolset not found under $vcRoot" }
$msvc = $msvcVer.FullName

$sdkBase = "C:\Program Files (x86)\Windows Kits\10"
$sdkVer = Get-ChildItem -Path (Join-Path $sdkBase "Include") -Directory | Sort-Object Name -Descending | Select-Object -First 1
if (-not $sdkVer) { throw "Windows 10/11 SDK not found under $sdkBase" }
$sdk = $sdkVer.Name

$env:PATH = "$msvc\bin\Hostx64\x64;$sdkBase\bin\$sdk\x64;$env:PATH"
$env:INCLUDE = "$msvc\include;$sdkBase\Include\$sdk\ucrt;$sdkBase\Include\$sdk\shared;$sdkBase\Include\$sdk\um"
$env:LIB = "$msvc\lib\x64;$sdkBase\Lib\$sdk\ucrt\x64;$sdkBase\Lib\$sdk\um\x64"

$src = Join-Path $ScriptDir "gmoa_native.cpp"
$outDll = Join-Path $OutDir "gmoa_native.dll"
$tmpBuild = Join-Path $ScriptDir "_build_tmp"
New-Item -ItemType Directory -Force -Path $tmpBuild | Out-Null

Write-Host "[gmoa_cpp] Compiling $src -> $outDll (/O2 /MT /std:c++17)..."
& cl.exe /nologo /O2 /MT /EHsc /W3 /std:c++17 /LD /DGMOA_NATIVE_EXPORTS /D_CRT_SECURE_NO_WARNINGS `
    $src "/Fo$tmpBuild\gmoa_native.obj" "/Fe$outDll" `
    /link "/IMPLIB:$tmpBuild\gmoa_native.lib" "/OUT:$outDll"
if ($LASTEXITCODE -ne 0) {
    throw "cl.exe failed with exit code $LASTEXITCODE"
}

Remove-Item -Recurse -Force $tmpBuild -ErrorAction SilentlyContinue

if ($VerifyDeps) {
    $deps = & dumpbin.exe /nologo /dependents $outDll
    Write-Host "[gmoa_cpp] DLL dependents:"
    $deps | Where-Object { $_ -match "\.dll" } | ForEach-Object { Write-Host "  $_" }
    $bad = $deps | Where-Object { $_ -match "VCRUNTIME|MSVCP|ucrtbase|api-ms-win-crt" }
    if ($bad) {
        throw "Dynamic CRT dependency detected (expected static /MT): $($bad -join ', ')"
    }
}

$fi = Get-Item $outDll
Write-Host "[gmoa_cpp] Built $outDll ($($fi.Length) bytes)"
