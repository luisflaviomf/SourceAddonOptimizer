using GmodAddonCompressor.Interfaces;
using GmodAddonCompressor.Properties;
using GmodAddonCompressor.Systems;
using GmodAddonCompressor.Systems.Tools;
using Microsoft.Extensions.Logging;
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;

namespace GmodAddonCompressor.Objects
{
    /// <summary>
    /// Audio stream mode (GMOA v2.1 + Hybrid Native Vorbis-in-WAV + NMR-gated OGG/MP3):
    /// invokes the packaged worker command <c>audiostream</c> once for the whole addon,
    /// replacing WAV/OGG/MP3 single-file processing without double-processing.
    /// </summary>
    internal sealed class AudioStreamEdit : ICompress, ICompressBatch, ICompressStatus, ICompressSummary
    {
        private static readonly CultureInfo PtBr = CultureInfo.GetCultureInfo("pt-BR");

        internal const string DefaultProfile = "ultra_clean";

        private readonly string _addonRoot;
        private readonly string _profile;
        private readonly bool _reencodeOggMp3;
        private readonly ILogger _logger = LogSystem.CreateLogger<AudioStreamEdit>();

        internal AudioStreamEdit(string addonRoot, string? profile = DefaultProfile, bool reencodeOggMp3 = true)
        {
            _addonRoot = addonRoot;
            _profile = NormalizeProfile(profile);
            _reencodeOggMp3 = reencodeOggMp3;
        }

        public Action<string>? StatusChanged { get; set; }

        /// <summary>What the last run did, in the words of the interface (shown in the assistant's details).</summary>
        public string? Summary { get; private set; }

        internal string? LastReportPath { get; private set; }

        internal static string NormalizeProfile(string? profile)
        {
            if (string.IsNullOrWhiteSpace(profile))
                return DefaultProfile;
            return profile.Trim().ToLowerInvariant() switch
            {
                "balanced" => "balanced",
                "ultra_clean" => "ultra_clean",
                "pure_mdct" => "pure_mdct",
                "sweet_spot" => "sweet_spot",
                "compact" => "compact",
                _ => DefaultProfile
            };
        }

        internal static IReadOnlyList<string> BuildArguments(
            string addonRoot,
            string? profile,
            string ffmpegExePath,
            string workDir,
            string reportPath,
            bool keepOggMp3 = false)
        {
            var arguments = new List<string>
            {
                "audiostream",
                addonRoot,
                "--profile", NormalizeProfile(profile),
                "--ffmpeg", ffmpegExePath,
                "--work", workDir,
                "--report", reportPath
            };
            if (keepOggMp3)
                arguments.Add("--keep-ogg-mp3");
            return arguments;
        }

        public Task Compress(string audioFilePath) =>
            CompressBatchAsync(new[] { new FileInfo(audioFilePath) }, CancellationToken.None);

        public async Task CompressBatchAsync(IReadOnlyList<FileInfo> files, CancellationToken cancellationToken)
        {
            if (files.Count == 0)
                return;

            ToolExtractionSystem.EnsureSourceAddonOptimizerExtracted();
            ToolExtractionSystem.EnsureExtracted(
                ToolPaths.FfmpegToolName,
                ToolPaths.FfmpegToolVersion,
                Resources.ffmpeg,
                new[] { "ffmpeg.exe" });

            string workDir = Path.Combine(ToolPaths.WorkRoot, "audiostream");
            Directory.CreateDirectory(workDir);
            string stamp = $"{DateTime.Now:yyyyMMdd_HHmmss}_{Guid.NewGuid():N}";
            string report = Path.Combine(workDir, $"audiostream_{stamp}.json");

            IReadOnlyList<string> arguments = BuildArguments(
                _addonRoot,
                _profile,
                ToolPaths.FfmpegExePath,
                workDir,
                report,
                keepOggMp3: !_reencodeOggMp3);

            string profileLabel = _profile == "balanced" ? "Stream compacto" : "Stream";
            try { StatusChanged?.Invoke($"Sons: convertendo para {profileLabel} ({files.Count} arquivo(s))…"); }
            catch { }
            _logger.LogInformation($"[AudioStream] Running GMOA audio stream ({_profile}) on {files.Count} audio file(s).");

            int exitCode = await RunWorkerAsync(arguments, cancellationToken).ConfigureAwait(false);
            if (exitCode != 0 || !File.Exists(report))
                throw new InvalidOperationException($"Audio stream engine failed (exit {exitCode}).");
            LastReportPath = report;

            using var json = JsonDocument.Parse(await File.ReadAllTextAsync(report, cancellationToken).ConfigureAwait(false));
            JsonElement root = json.RootElement;
            if (root.TryGetProperty("skipped", out JsonElement skippedEl) && skippedEl.ValueKind == JsonValueKind.String)
            {
                string reason = skippedEl.GetString() ?? "skipped";
                _logger.LogInformation($"[AudioStream] Skipped ({reason}). Report: {report}");
                Summary = $"Sons ({profileLabel}): mantidos como estavam ({reason})";
                return;
            }

            long before = root.GetProperty("before_bytes").GetInt64();
            long after = root.GetProperty("after_bytes").GetInt64();
            int gmoaFiles = root.GetProperty("gmoa_files").GetInt32();
            int gmoaBlobs = root.GetProperty("gmoa_unique_blobs").GetInt32();
            int vorbisFiles = root.GetProperty("vorbis_in_wav_files").GetInt32();

            _logger.LogInformation(
                $"[AudioStream] ({_profile}) {before:N0} -> {after:N0} bytes " +
                $"({(before > 0 ? 100.0 * after / before : 100):0.0}%), " +
                $"GMOA={gmoaFiles} ({gmoaBlobs} blobs), VorbisWAV={vorbisFiles}. Report: {report}");

            Summary =
                $"Sons ({profileLabel}): {(before / 1048576.0).ToString("N1", PtBr)} MiB → {(after / 1048576.0).ToString("N1", PtBr)} MiB · " +
                $"{gmoaFiles.ToString("N0", PtBr)} em stream ({gmoaBlobs.ToString("N0", PtBr)} blobs)" +
                (vorbisFiles > 0 ? $" · {vorbisFiles.ToString("N0", PtBr)} Vorbis nativo" : string.Empty);
        }

        private async Task<int> RunWorkerAsync(IReadOnlyList<string> arguments, CancellationToken cancellationToken)
        {
            var startInfo = new ProcessStartInfo
            {
                FileName = ToolPaths.WorkerExePath,
                UseShellExecute = false,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                CreateNoWindow = true,
                StandardOutputEncoding = Encoding.UTF8,
                StandardErrorEncoding = Encoding.UTF8,
                WorkingDirectory = Path.GetDirectoryName(ToolPaths.WorkerExePath) ?? string.Empty
            };
            foreach (string argument in arguments)
                startInfo.ArgumentList.Add(argument);

            using var process = new Process { StartInfo = startInfo, EnableRaisingEvents = true };
            process.OutputDataReceived += (_, e) =>
            {
                if (string.IsNullOrWhiteSpace(e.Data))
                    return;
                _logger.LogInformation("[AudioStream] " + e.Data);
            };
            process.ErrorDataReceived += (_, e) =>
            {
                if (!string.IsNullOrWhiteSpace(e.Data))
                    _logger.LogWarning("[AudioStream] " + e.Data);
            };
            if (!process.Start())
                throw new InvalidOperationException("Failed to start the optimizer worker.");
            process.BeginOutputReadLine();
            process.BeginErrorReadLine();
            try
            {
                await process.WaitForExitAsync(cancellationToken).ConfigureAwait(false);
            }
            catch (OperationCanceledException)
            {
                if (!process.HasExited)
                    process.Kill(true);
                throw;
            }
            return process.ExitCode;
        }
    }
}
