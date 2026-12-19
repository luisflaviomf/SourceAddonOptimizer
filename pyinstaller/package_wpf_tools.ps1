$ErrorActionPreference = "Stop"

Set-Location (Split-Path -Parent $PSScriptRoot)

Add-Type -AssemblyName System.IO.Compression
Add-Type -AssemblyName System.IO.Compression.FileSystem

function Get-WorkerSourceFiles {
    $sourcePaths = @(
        (Join-Path $PWD "worker\\worker_main.py"),
        (Join-Path $PWD "build_optimized_addon.py"),
        (Join-Path $PWD "batch_compile_opt_qc.py"),
        (Join-Path $PWD "batch_build_map_bsp.py"),
        (Join-Path $PWD "batch_decompile_organize.py"),
        (Join-Path $PWD "batch_merge_addons.py"),
        (Join-Path $PWD "batch_scan_map_bsp.py"),
        (Join-Path $PWD "batch_optimize_parallel.py"),
        (Join-Path $PWD "batch_optimize_qc.py"),
        (Join-Path $PWD "batch_optimize_selective_policy.py"),
        (Join-Path $PWD "batch_optimize_round_parts_policy.py"),
        (Join-Path $PWD "optimize_edge_transfer_policy_v1.py"),
        (Join-Path $PWD "optimize_fidelity_partition_policy_v1.py"),
        (Join-Path $PWD "batch_unpack_addons.py"),
        (Join-Path $PWD "bsp_repack.py"),
        (Join-Path $PWD "map_fps.py"),
        (Join-Path $PWD "render_previews.py"),
        (Join-Path $PWD "selective_policy_models.py"),
        (Join-Path $PWD "vehicle_steer_turn_basis_fix.py"),
        (Join-Path $PWD "vtx_tristrip_optimizer.py"),
        (Join-Path $PWD "vvd_engine_exact.py"),
        (Join-Path $PWD "tools\audio\gmoa_native.dll"),
        (Join-Path $PWD "tools\meshopt\meshopt_simplify.dll"),
        (Join-Path $PWD "tools\models\gmos_v9_native.dll"),
        (Join-Path $PWD "tools\native\gmo_native.dll"),
        (Join-Path $PWD "tools\oxipng\oxipng.exe"),
        (Join-Path $PWD "tools\oxipng\LICENSE.oxipng.txt"),
        (Join-Path $PWD "tools\textures\gmot_v3_native.dll"),
        (Join-Path $PWD "tools\\vtx\\meshopt_stripify.dll"),
        (Join-Path $PWD "tools\\vtx\\meshopt_vcache.dll"),
        (Join-Path $PWD "tools\\vtx\\LICENSE.meshoptimizer.txt"),
        (Join-Path $PWD "pyinstaller\\worker.spec")
    )

    foreach ($path in $sourcePaths) {
        if (Test-Path $path) {
            Get-Item $path
        }
    }
    Get-ChildItem -LiteralPath (Join-Path $PWD "exact_distribution") -File -Filter "*.py"
    $pinsPath = Join-Path $PWD "exact_distribution/vendor-pins.json"
    Get-Item -LiteralPath $pinsPath
    $pins = Get-Content -LiteralPath $pinsPath -Raw | ConvertFrom-Json
    foreach ($relative in $pins.files.PSObject.Properties.Name) {
        Get-Item -LiteralPath (Join-Path $PWD $relative)
    }

    Get-ChildItem -LiteralPath (Join-Path $PWD "model_screen") -File -Filter "*.py"
    Get-ChildItem -LiteralPath (Join-Path $PWD "png_lossless") -File -Filter "*.py"
    Get-ChildItem -LiteralPath (Join-Path $PWD "audio_stream") -File |
        Where-Object { $_.Extension -in @('.py', '.lua') }
    Get-ChildItem -LiteralPath (Join-Path $PWD "model_stream") -Recurse -File |
        Where-Object { $_.FullName -notmatch '[\\/]__pycache__[\\/]' -and $_.Extension -ne '.pyc' }
    Get-ChildItem -LiteralPath (Join-Path $PWD "texture_stream") -File |
        Where-Object { $_.Extension -in @('.py', '.lua') }
    foreach ($name in @("screen_compress", "npsolve", "bcnp", "vtf", "density", "materials", "source_model", "allocate", "plan", "native", "firstperson", "packing", "jobs", "size_bound", "__init__")) {
        Get-Item -LiteralPath (Join-Path $PWD ("texlab\" + $name + ".py"))
    }

    $maximumRoot = Join-Path $PWD "maximum_optimizer"
    if (Test-Path $maximumRoot) {
        Get-ChildItem -LiteralPath $maximumRoot -Recurse -File |
            Where-Object { $_.FullName -notmatch '[\\/]__pycache__[\\/]' -and $_.Extension -ne '.pyc' }
    }
}

function Test-WorkerRuntimeFilesHealthy {
    param(
        [Parameter(Mandatory = $true)]
        [string] $WorkerExe
    )

    if (!(Test-Path -LiteralPath $WorkerExe)) {
        return $false
    }

    $internalDir = Join-Path (Split-Path -Parent $WorkerExe) "_internal"
    $pythonDll = Join-Path $internalDir "python311.dll"
    $baseLibrary = Join-Path $internalDir "base_library.zip"
    foreach ($path in @($pythonDll, $baseLibrary)) {
        if (!(Test-Path -LiteralPath $path) -or (Get-Item -LiteralPath $path).Length -le 0) {
            return $false
        }
    }

    try {
        $archive = [System.IO.Compression.ZipFile]::OpenRead($baseLibrary)
        try {
            foreach ($entry in $archive.Entries) {
                if ($entry.FullName.EndsWith("/")) {
                    continue
                }
                $stream = $entry.Open()
                try {
                    $stream.CopyTo([System.IO.Stream]::Null)
                }
                finally {
                    $stream.Dispose()
                }
            }
        }
        finally {
            $archive.Dispose()
        }
    }
    catch {
        return $false
    }

    return $true
}

function Assert-WorkerStarts {
    param(
        [Parameter(Mandatory = $true)]
        [string] $WorkerExe
    )

    if (!(Test-WorkerRuntimeFilesHealthy -WorkerExe $WorkerExe)) {
        throw "Worker runtime is missing or corrupt: $WorkerExe"
    }

    $startInfo = [System.Diagnostics.ProcessStartInfo]::new()
    $startInfo.FileName = $WorkerExe
    $startInfo.Arguments = "--help"
    $startInfo.UseShellExecute = $false
    $startInfo.CreateNoWindow = $true
    $startInfo.RedirectStandardOutput = $true
    $startInfo.RedirectStandardError = $true
    $process = [System.Diagnostics.Process]::new()
    $process.StartInfo = $startInfo
    try {
        if (!$process.Start()) {
            throw "Worker process could not be started: $WorkerExe"
        }
        $stdoutTask = $process.StandardOutput.ReadToEndAsync()
        $stderrTask = $process.StandardError.ReadToEndAsync()
        if (!$process.WaitForExit(30000)) {
            $process.Kill()
            throw "Worker --help timed out after 30 seconds: $WorkerExe"
        }
        $stdout = $stdoutTask.GetAwaiter().GetResult()
        $stderr = $stderrTask.GetAwaiter().GetResult()
        if ($process.ExitCode -ne 0 -or $stdout -notmatch "normal,fidelity,maximum") {
            throw "Worker --help contract failed with exit $($process.ExitCode): $stderr$stdout"
        }
    }
    finally {
        $process.Dispose()
    }

    $audioStartInfo = [System.Diagnostics.ProcessStartInfo]::new()
    $audioStartInfo.FileName = $WorkerExe
    $audioStartInfo.Arguments = "audiostream --help"
    $audioStartInfo.UseShellExecute = $false
    $audioStartInfo.CreateNoWindow = $true
    $audioStartInfo.RedirectStandardOutput = $true
    $audioStartInfo.RedirectStandardError = $true
    $audioProcess = [System.Diagnostics.Process]::new()
    $audioProcess.StartInfo = $audioStartInfo
    try {
        if (!$audioProcess.Start()) {
            throw "Worker audiostream process could not be started: $WorkerExe"
        }
        $audioStdoutTask = $audioProcess.StandardOutput.ReadToEndAsync()
        $audioStderrTask = $audioProcess.StandardError.ReadToEndAsync()
        if (!$audioProcess.WaitForExit(30000)) {
            $audioProcess.Kill()
            throw "Worker audiostream --help timed out after 30 seconds: $WorkerExe"
        }
        $audioStdout = $audioStdoutTask.GetAwaiter().GetResult()
        $audioStderr = $audioStderrTask.GetAwaiter().GetResult()
        if ($audioProcess.ExitCode -ne 0 -or $audioStdout -notmatch "ultra_clean") {
            throw "Worker audiostream --help contract failed with exit $($audioProcess.ExitCode): $audioStderr$audioStdout"
        }
    }
    finally {
        $audioProcess.Dispose()
    }
}

function Test-WorkerRebuildNeeded {
    param(
        [Parameter(Mandatory = $true)]
        [string] $WorkerExe
    )

    if (!(Test-Path $WorkerExe)) {
        return $true
    }

    if (!(Test-WorkerRuntimeFilesHealthy -WorkerExe $WorkerExe)) {
        return $true
    }

    $workerTimestamp = (Get-Item $WorkerExe).LastWriteTimeUtc
    foreach ($source in Get-WorkerSourceFiles) {
        if ($source.LastWriteTimeUtc -gt $workerTimestamp) {
            return $true
        }
    }

    return $false
}

function Test-ZipHasEntry {
    param(
        [Parameter(Mandatory = $true)]
        [string] $ZipFile,

        [Parameter(Mandatory = $true)]
        [string] $EntryPath
    )

    $normalizedEntryPath = $EntryPath.Replace('\', '/')
    $archive = [System.IO.Compression.ZipFile]::OpenRead($ZipFile)
    try {
        foreach ($entry in $archive.Entries) {
            if ($entry.FullName.Replace('\', '/') -eq $normalizedEntryPath) {
                return $true
            }
        }

        return $false
    }
    finally {
        $archive.Dispose()
    }
}

function Assert-PackageZip {
    param(
        [Parameter(Mandatory = $true)]
        [string] $ZipFile
    )

    if (!(Test-Path $ZipFile)) {
        throw "Package zip was not created: $ZipFile"
    }

    $zipInfo = Get-Item $ZipFile
    if ($zipInfo.Length -le 0) {
        throw "Package zip is empty: $ZipFile"
    }

    $requiredEntries = @(
        "SourceAddonOptimizerWorker.exe",
        "CrowbarCommandLineDecomp.exe",
        "_internal/meshopt_stripify.dll",
        "_internal/meshopt_vcache.dll",
        "_internal/meshopt_simplify.dll",
        "_internal/gmo_native.dll",
        "_internal/LICENSE.meshoptimizer.txt",
        "_internal/oxipng.exe",
        "_internal/LICENSE.oxipng.txt",
        "_internal/tools/audio/gmoa_native.dll",
        "_internal/tools/models/gmos_v9_native.dll",
        "_internal/tools/textures/gmot_v3_native.dll",
        "_internal/audio_stream/decoder.lua",
        "_internal/audio_stream/runtime.lua",
        "_internal/audio_stream/server_shim.lua",
        "_internal/model_stream/runtime.lua",
        "_internal/model_stream/server.lua",
        "_internal/texture_stream/decoder.lua",
        "_internal/texture_stream/runtime.lua",
        "_internal/base_library.zip",
        "_internal/python311.dll",
        "_internal/maximum_optimizer/native/bin/win-x64/meshopt_bridge.dll",
        "_internal/maximum_optimizer/native/tool-package-manifest.json",
        "_internal/maximum_optimizer/profiles/maximum-adaptive-v2.json"
    )
    $requiredEntries += "_internal/exact_distribution/vendor-pins.json"
    $requiredEntries += Get-ChildItem -LiteralPath (Join-Path $PWD "exact_distribution") -File -Filter "*.py" |
        ForEach-Object { "_internal/exact_distribution/" + $_.Name }
    $pins = Get-Content -LiteralPath (Join-Path $PWD "exact_distribution/vendor-pins.json") -Raw | ConvertFrom-Json
    $requiredEntries += $pins.files.PSObject.Properties.Name | ForEach-Object { "_internal/" + $_ }

    foreach ($entry in $requiredEntries) {
        if (!(Test-ZipHasEntry -ZipFile $ZipFile -EntryPath $entry)) {
            throw "Package zip is missing required entry '$entry': $ZipFile"
        }
    }

    $archive = [System.IO.Compression.ZipFile]::OpenRead($ZipFile)
    try {
        foreach ($entry in $archive.Entries) {
            $ext = [System.IO.Path]::GetExtension($entry.FullName).ToLowerInvariant()
            if ($ext -in @('.obj', '.lib', '.exp', '.pdb')) {
                throw "Package zip unexpectedly contains build artifact '$($entry.FullName)': $ZipFile"
            }
        }
    }
    finally {
        $archive.Dispose()
    }
}

function New-PackageZip {
    param(
        [Parameter(Mandatory = $true)]
        [string] $SourceDirectory,

        [Parameter(Mandatory = $true)]
        [string] $DestinationZip
    )

    $destinationDir = Split-Path -Parent $DestinationZip
    $tempZip = Join-Path $destinationDir (
        [System.IO.Path]::GetFileNameWithoutExtension($DestinationZip) + ".$PID.$([Guid]::NewGuid().ToString('N')).tmp.zip"
    )
    $backupZip = "$DestinationZip.$PID.bak"

    if (Test-Path $tempZip) {
        Remove-Item $tempZip -Force
    }

    $maxAttempts = 5
    for ($attempt = 1; $attempt -le $maxAttempts; $attempt++) {
        try {
            [System.IO.Compression.ZipFile]::CreateFromDirectory(
                $SourceDirectory,
                $tempZip,
                [System.IO.Compression.CompressionLevel]::Optimal,
                $false
            )

            Assert-PackageZip -ZipFile $tempZip
            & python -m maximum_optimizer.tool_package_manifest $tempZip --zip
            if ($LASTEXITCODE -ne 0) {
                throw "Package ZIP manifest validation failed with exit code $LASTEXITCODE."
            }
            if (Test-Path -LiteralPath $DestinationZip) {
                [System.IO.File]::Replace($tempZip, $DestinationZip, $backupZip, $true)
                Remove-Item -LiteralPath $backupZip -Force -ErrorAction SilentlyContinue
            }
            else {
                [System.IO.File]::Move($tempZip, $DestinationZip)
            }
            Assert-PackageZip -ZipFile $DestinationZip
            return
        }
        catch {
            if (Test-Path $tempZip) {
                Remove-Item $tempZip -Force -ErrorAction SilentlyContinue
            }
            Remove-Item -LiteralPath $backupZip -Force -ErrorAction SilentlyContinue

            if ($attempt -eq $maxAttempts) {
                throw "Failed to build package zip after $maxAttempts attempts. $($_.Exception.Message)"
            }

            Start-Sleep -Milliseconds (400 * $attempt)
        }
    }
}

$workerDist = Join-Path $PWD "dist\\GModAddonOptimizerWorker"
$workerExe = Join-Path $workerDist "GModAddonOptimizerWorker.exe"
$internalDir = Join-Path $workerDist "_internal"
$crowbarExe = Join-Path $PWD "CrowbarCommandLineDecomp.exe"

$resourcesDir = Join-Path $PWD "GmodAddonCompressor-master\\GmodAddonCompressor\\Resources"
$zipPath = Join-Path $resourcesDir "SourceAddonOptimizer.win-x64.zip"

if (Test-WorkerRebuildNeeded -WorkerExe $workerExe) {
    Write-Host "Worker build is missing or stale, running PyInstaller..."
    $pyinstaller = (Get-Command pyinstaller -ErrorAction Stop).Source
    $process = Start-Process -FilePath $pyinstaller -ArgumentList @(
        "--noconfirm", "--clean", "pyinstaller/worker.spec"
    ) -WindowStyle Hidden -Wait -PassThru
    if ($process.ExitCode -ne 0) {
        throw "PyInstaller worker build failed (exit $($process.ExitCode))."
    }
}

Assert-WorkerStarts -WorkerExe $workerExe

if (!(Test-Path $workerExe)) { throw "Worker exe not found: $workerExe" }
if (!(Test-Path $internalDir)) { throw "Worker _internal folder not found: $internalDir" }
if (!(Test-Path $crowbarExe)) { throw "Crowbar exe not found: $crowbarExe" }

New-Item -ItemType Directory -Force -Path $resourcesDir | Out-Null

$stagingRoot = Join-Path $PWD "build\\wpf-tools\\SourceAddonOptimizer"
if (Test-Path $stagingRoot) { Remove-Item $stagingRoot -Recurse -Force }
New-Item -ItemType Directory -Force -Path $stagingRoot | Out-Null

Copy-Item $workerExe (Join-Path $stagingRoot "SourceAddonOptimizerWorker.exe") -Force
Copy-Item $crowbarExe (Join-Path $stagingRoot "CrowbarCommandLineDecomp.exe") -Force
Copy-Item $internalDir (Join-Path $stagingRoot "_internal") -Recurse -Force

$manifestScript = Join-Path $PWD "pyinstaller\New-SourceAddonOptimizerManifest.ps1"
& $manifestScript -PackageRoot $stagingRoot
& python -m maximum_optimizer.tool_package_manifest $stagingRoot --verify-native-abi
if ($LASTEXITCODE -ne 0) {
    throw "Package staging manifest validation failed with exit code $LASTEXITCODE."
}

New-PackageZip -SourceDirectory $stagingRoot -DestinationZip $zipPath

Write-Host "OK: $zipPath"
