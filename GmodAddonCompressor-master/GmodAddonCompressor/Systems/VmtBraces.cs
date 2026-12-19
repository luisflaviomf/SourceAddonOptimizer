using System;
using System.Text;

namespace GmodAddonCompressor.Systems
{
    internal static class VmtBraces
    {
        private static readonly char[] AsciiWhitespace = { ' ', '\t', '\r', '\n' };

        /// <summary>Blocks opened and not closed, counting only braces that are KeyValues syntax: a brace inside
        /// a quoted string ("halflife/{grate2": GoldSrc-style alpha-tested texture names start with "{") or in a
        /// // comment is text. Counting every character made VmtSyntaxRepairService append a "}" to such valid
        /// VMTs, and the game then printed "KeyValues Error: LoadFromBuffer: missing {" (ttt_rooftops_2016_v1,
        /// 2026-11-14).</summary>
        internal static int UnclosedBlocks(string content) => Analyze(content).Unclosed;

        /// <summary>Returns the final brace depth and minimum depth reached across the VMT (outside double-quoted
        /// strings and // line comments). A negative MinDepth means an unmatched closing brace appeared earlier,
        /// so blindly appending closing braces at EOF would not fix the file.</summary>
        internal static (int Unclosed, int MinDepth) Analyze(string content)
        {
            int depth = 0;
            int minDepth = 0;
            bool quoted = false;
            for (int i = 0; i < content.Length; i++)
            {
                char ch = content[i];
                if (quoted)
                {
                    // an unterminated string ends with its line, as the game reads it
                    if (ch == '"' || ch == '\n')
                        quoted = false;
                    continue;
                }
                if (ch == '"')
                    quoted = true;
                else if (ch == '/' && i + 1 < content.Length && content[i + 1] == '/')
                {
                    int end = content.IndexOf('\n', i);
                    if (end < 0)
                        break;
                    i = end;
                }
                else if (ch == '{')
                    depth++;
                else if (ch == '}')
                {
                    depth--;
                    if (depth < minDepth)
                        minDepth = depth;
                }
            }
            return (depth, minDepth);
        }

        internal static bool CanAutoRepair(string content, int maxDelta, out int missingClosures)
        {
            var (unclosed, minDepth) = Analyze(content);
            if (minDepth < 0 || unclosed <= 0 || unclosed > maxDelta)
            {
                missingClosures = 0;
                return false;
            }
            missingClosures = unclosed;
            return true;
        }

        /// <summary>Appends missing closing braces on raw VMT bytes while preserving every original byte
        /// 0x00..0xFF verbatim (valid UTF-8, UTF-8 BOM, and Windows-1252 comments).</summary>
        internal static bool TryRepairBytes(byte[] raw, int maxDelta, out byte[] repaired, out int appendedClosures)
        {
            repaired = raw;
            appendedClosures = 0;
            if (raw.Length == 0)
                return false;
            // Skip UTF-16 BOM files (not 8-bit Source KeyValues).
            if (raw.Length >= 2 && ((raw[0] == 0xFF && raw[1] == 0xFE) || (raw[0] == 0xFE && raw[1] == 0xFF)))
                return false;

            string content = Encoding.Latin1.GetString(raw);
            if (!CanAutoRepair(content, maxDelta, out int missingClosures))
                return false;

            string lineEnding = content.Contains("\r\n", StringComparison.Ordinal) ? "\r\n" : "\n";
            var sb = new StringBuilder(content.TrimEnd(AsciiWhitespace));
            sb.Append(lineEnding);
            for (int i = 0; i < missingClosures; i++)
            {
                sb.Append('}');
                sb.Append(lineEnding);
            }

            repaired = Encoding.Latin1.GetBytes(sb.ToString());
            appendedClosures = missingClosures;
            return true;
        }
    }
}
