using GmodAddonCompressor.DataContexts;
using GmodAddonCompressor.Objects;
using GmodAddonCompressor.Systems.Audio;
using Xunit;

namespace GmodAddonOptimizer.AudioAdaptive.Tests;

public sealed class WavEditCompatibilityTests
{
    [Fact]
    public async Task ManualMode_AlreadyMatchingWavRemainsByteIdentical()
    {
        string root = Path.Combine(Path.GetTempPath(), "gmod-wav-manual-test-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(root);
        try
        {
            string path = Path.Combine(root, "manual.wav");
            byte[] original = WaveFixture.Create(44100, includeLoops: true, dataBytes: 4000, trailingJunk: true);
            await File.WriteAllBytesAsync(path, original);
            CompressDirectoryContext.DirectoryPath = root;
            AudioContext.WavOptimization = AudioContext.WavOptimizationKind.Manual;
            AudioContext.WavCodec = AudioContext.WavCodecKind.Pcm16;
            AudioContext.WavSampleRate = 44100;
            AudioContext.WavChannels = 1;
            AudioContext.PreserveLoopMetadata = true;
            var editor = new WAVEdit();

            editor.Prepare();
            await editor.Compress(path);
            await editor.CompleteAsync();

            Assert.Equal(original, await File.ReadAllBytesAsync(path));
        }
        finally
        {
            try { Directory.Delete(root, recursive: true); } catch { }
        }
    }

    [Fact]
    public async Task ManualMode_LoopedSoundInAdpcm_IsWrittenForTheWayTheEngineLoops()
    {
        string root = Path.Combine(Path.GetTempPath(), "gmod-wav-manual-test-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(root);
        try
        {
            // 30000 samples at 44100 Hz mono, loop start 17640: 8820 at 22050 Hz, four blocks + 676
            string path = Path.Combine(root, "loop.wav");
            await File.WriteAllBytesAsync(path, WaveFixture.WithLoopStart(WaveFixture.Create(44100, includeLoops: true, dataBytes: 60000), 17640));
            CompressDirectoryContext.DirectoryPath = root;
            AudioContext.WavOptimization = AudioContext.WavOptimizationKind.Manual;
            AudioContext.WavCodec = AudioContext.WavCodecKind.AdpcmMs;
            AudioContext.WavSampleRate = 22050;
            AudioContext.WavChannels = 1;
            AudioContext.PreserveLoopMetadata = true;
            var editor = new WAVEdit();

            editor.Prepare();
            await editor.Compress(path);
            await editor.CompleteAsync();

            byte[] output = await File.ReadAllBytesAsync(path);
            var spec = new AudioEncodingSpec(AudioCodec.MsAdpcm, 22050, 1, 1024);
            Assert.True(RiffWaveValidator.TryValidateEncoding(output, spec, allowShortLastBlock: true, out string reason), reason);
            Assert.True(RiffWaveDuration.TryGetLogicalSampleCount(output, out ulong samples, out reason), reason);
            Assert.Equal(15000ul, samples);
            uint mark = BitConverter.ToUInt32(WaveFixture.ChunkData(output, "cue "), 24);
            Assert.Equal(4u * 1024u + 676u, mark);
            Assert.Equal(8820, MsAdpcmLoop.EngineRestart(mark, 1024, 1));
            Assert.Equal(mark, BitConverter.ToUInt32(WaveFixture.ChunkData(output, "smpl"), 44));
            Assert.Equal(15000ul, MsAdpcmLoop.DecodableSamples(WaveFixture.ChunkData(output, "data").Length, 1024, 1));
        }
        finally
        {
            AudioContext.WavCodec = AudioContext.WavCodecKind.Pcm16;
            try { Directory.Delete(root, recursive: true); } catch { }
        }
    }

    [Fact]
    public async Task ManualMode_LoopNoAdpcmBlockReaches_StaysPcm16WithItsLoopMarks()
    {
        string root = Path.Combine(Path.GetTempPath(), "gmod-wav-manual-test-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(root);
        try
        {
            uint unreachable = (uint)Enumerable.Range(1, 200000).First(s => s % 2036 >= 1024 && s % 4084 >= 2048 && s % 1012 >= 512);
            string path = Path.Combine(root, "loop.wav");
            await File.WriteAllBytesAsync(path, WaveFixture.WithLoopStart(WaveFixture.Create(44100, includeLoops: true, dataBytes: 60000), unreachable * 2));
            CompressDirectoryContext.DirectoryPath = root;
            AudioContext.WavOptimization = AudioContext.WavOptimizationKind.Manual;
            AudioContext.WavCodec = AudioContext.WavCodecKind.AdpcmMs;
            AudioContext.WavSampleRate = 22050;
            AudioContext.WavChannels = 1;
            AudioContext.PreserveLoopMetadata = true;
            var editor = new WAVEdit();

            editor.Prepare();
            await editor.Compress(path);
            await editor.CompleteAsync();

            byte[] output = await File.ReadAllBytesAsync(path);
            Assert.True(RiffWaveFormat.TryRead(output, out RiffWaveFormat? format, out string reason), reason);
            Assert.Equal(1, format!.FormatTag);
            Assert.Equal(22050, format.SampleRate);
            Assert.Equal(unreachable, BitConverter.ToUInt32(WaveFixture.ChunkData(output, "cue "), 24));
        }
        finally
        {
            AudioContext.WavCodec = AudioContext.WavCodecKind.Pcm16;
            try { Directory.Delete(root, recursive: true); } catch { }
        }
    }

    [Fact]
    public void UiContext_DefaultsToManualButExposesAdaptiveAndStreamProfiles()
    {
        var context = new MainWindowContext();

        Assert.Equal(0, context.WavOptimizationIndex);
        Assert.Equal(4, context.WavOptimizationList.Length);
        Assert.Contains("Manual", context.WavOptimizationList[0], StringComparison.OrdinalIgnoreCase);
        Assert.Contains("Adaptativo", context.WavOptimizationList[1], StringComparison.OrdinalIgnoreCase);
        Assert.Contains("Stream", context.WavOptimizationList[2], StringComparison.OrdinalIgnoreCase);
        Assert.Contains("compacto", context.WavOptimizationList[3], StringComparison.OrdinalIgnoreCase);
        Assert.False(context.WavOptimizationIsStream);
        Assert.Null(context.AudioStreamProfileName);

        context.WavOptimizationIndex = 2;
        Assert.True(context.WavOptimizationIsStream);
        Assert.Equal("ultra_clean", context.AudioStreamProfileName);

        context.WavOptimizationIndex = 3;
        Assert.True(context.WavOptimizationIsStream);
        Assert.Equal("balanced", context.AudioStreamProfileName);

        Assert.False(context.CompressPngLossless);
        Assert.False(context.CompressPngQualityGuarded);
        Assert.False(context.CompressPngQualityGuardedEnabled);
        context.CompressPngLossless = true;
        Assert.True(context.CompressPngQualityGuardedEnabled);
    }

    [Fact]
    public void AudioStreamEdit_BuildsExpectedWorkerArguments()
    {
        var args = AudioStreamEdit.BuildArguments(
            @"C:\addons\lvs_cars",
            "ultra_clean",
            @"C:\tools\ffmpeg.exe",
            @"C:\work\audiostream",
            @"C:\work\audiostream\report.json");

        Assert.Equal("audiostream", args[0]);
        Assert.Equal(@"C:\addons\lvs_cars", args[1]);
        Assert.Contains("--profile", args);
        Assert.Equal("ultra_clean", args[args.ToList().IndexOf("--profile") + 1]);
        Assert.Equal(@"C:\tools\ffmpeg.exe", args[args.ToList().IndexOf("--ffmpeg") + 1]);
        Assert.Equal(@"C:\work\audiostream", args[args.ToList().IndexOf("--work") + 1]);
        Assert.Equal(@"C:\work\audiostream\report.json", args[args.ToList().IndexOf("--report") + 1]);
        Assert.DoesNotContain("--keep-ogg-mp3", args);

        var compactArgs = AudioStreamEdit.BuildArguments(
            @"C:\addons\lvs_cars",
            "balanced",
            @"C:\tools\ffmpeg.exe",
            @"C:\work\audiostream",
            @"C:\work\audiostream\report.json",
            keepOggMp3: true);
        Assert.Equal("balanced", compactArgs[compactArgs.ToList().IndexOf("--profile") + 1]);
        Assert.Contains("--keep-ogg-mp3", compactArgs);
    }

    [Fact]
    public void LosslessPngEdit_QualityGuardedFlagIsOptIn()
    {
        var losslessArgs = LosslessPngEdit.BuildArguments(
            @"C:\addons\test", @"C:\work", @"C:\work\r.json", @"C:\work\f.txt", 4);
        Assert.Equal("pnglossless", losslessArgs[0]);
        Assert.DoesNotContain("--quality-guarded", losslessArgs);

        var guardedArgs = LosslessPngEdit.BuildArguments(
            @"C:\addons\test", @"C:\work", @"C:\work\r.json", @"C:\work\f.txt", 4, qualityGuarded: true);
        Assert.Equal("pnglossless", guardedArgs[0]);
        Assert.Contains("--quality-guarded", guardedArgs);
    }
}
