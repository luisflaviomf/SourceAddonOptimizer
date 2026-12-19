using GmodAddonCompressor.CustomExtensions;
using Microsoft.Extensions.Logging;
using System;
using System.IO;

namespace GmodAddonCompressor.Systems
{
    internal static class VmtSyntaxRepairService
    {
        private const int MaxAutoRepairBraceDelta = 4;
        private static readonly ILogger _logger = LogSystem.LoggerFactory.CreateLogger("VmtSyntaxRepairService");

        internal static int RepairUnder(string rootPath)
        {
            if (string.IsNullOrWhiteSpace(rootPath) || !Directory.Exists(rootPath))
                return 0;

            int repairedCount = 0;

            foreach (string vmtPath in Directory.EnumerateFiles(rootPath, "*.vmt", SearchOption.AllDirectories))
            {
                try
                {
                    if (TryRepairFile(vmtPath, out int appendedClosures))
                    {
                        repairedCount++;
                        _logger.LogInformation(
                            $"[VMTREPAIR] Repaired {vmtPath.GAC_ToLocalPath()} by appending {appendedClosures} closing brace(s).");
                    }
                }
                catch (Exception ex)
                {
                    _logger.LogError(ex.ToString());
                }
            }

            if (repairedCount > 0)
            {
                _logger.LogInformation(
                    $"[VMTREPAIR] Repaired {repairedCount} malformed VMT file(s) under {rootPath.GAC_ToLocalPath()}.");
            }

            return repairedCount;
        }

        internal static bool TryRepairFile(string vmtPath, out int appendedClosures)
        {
            byte[] raw = File.ReadAllBytes(vmtPath);
            if (!VmtBraces.TryRepairBytes(raw, MaxAutoRepairBraceDelta, out byte[] repaired, out appendedClosures))
                return false;

            File.WriteAllBytes(vmtPath, repaired);
            return true;
        }
    }
}
