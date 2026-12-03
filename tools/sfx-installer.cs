using System;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Windows.Forms;

[assembly: AssemblyTitle("Gemini Web Bridge Installer")]
[assembly: AssemblyDescription("Standalone single-file installer for Gemini Web Bridge")]
[assembly: AssemblyProduct("Gemini Web Bridge")]
[assembly: AssemblyCompany("Gemini Web Bridge")]
[assembly: AssemblyVersion("1.0.0.0")]
[assembly: AssemblyFileVersion("1.0.0.0")]

static class GeminiWebBridgeSfx {
    static void StopExistingInDir(string targetDir) {
        try {
            string fullTarget = Path.GetFullPath(targetDir).TrimEnd('\\') + "\\";
            foreach (var p in Process.GetProcessesByName("Gemini Web Bridge")) {
                try {
                    string exe = p.MainModule != null ? p.MainModule.FileName : "";
                    if (exe.StartsWith(fullTarget, StringComparison.OrdinalIgnoreCase)) {
                        p.Kill();
                        p.WaitForExit(3000);
                    }
                } catch { }
            }
        } catch { }
    }

    [STAThread]
    static int Main(string[] args) {
        bool extractOnly = false;
        string customDir = Environment.GetEnvironmentVariable("GWB_INSTALL_DIR");
        string passthrough = "";
        for (int i = 0; i < args.Length; i++) {
            string a = args[i];
            if (a.Equals("--extract-only", StringComparison.OrdinalIgnoreCase)) {
                extractOnly = true;
            } else if (a.Equals("--dir", StringComparison.OrdinalIgnoreCase) && i + 1 < args.Length) {
                customDir = args[++i];
            } else {
                passthrough += " \"" + a.Replace("\"", "") + "\"";
            }
        }

        string targetDir = !string.IsNullOrWhiteSpace(customDir)
            ? customDir.Trim()
            : Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Gemini Web Bridge");

        try {
            Directory.CreateDirectory(targetDir);
            StopExistingInDir(targetDir);

            string baseFull = Path.GetFullPath(targetDir).TrimEnd('\\') + "\\";
            var asm = Assembly.GetExecutingAssembly();
            using (Stream res = asm.GetManifestResourceStream("payload.zip")) {
                if (res == null) {
                    MessageBox.Show("Paket instalasi internal tidak ditemukan.", "Gemini Web Bridge", MessageBoxButtons.OK, MessageBoxIcon.Error);
                    return 2;
                }
                using (var archive = new ZipArchive(res, ZipArchiveMode.Read)) {
                    foreach (var entry in archive.Entries) {
                        if (string.IsNullOrEmpty(entry.Name)) continue;
                        string rel = entry.FullName.Replace('/', Path.DirectorySeparatorChar);
                        string dst = Path.GetFullPath(Path.Combine(targetDir, rel));
                        if (!dst.StartsWith(baseFull, StringComparison.OrdinalIgnoreCase)) continue;
                        Directory.CreateDirectory(Path.GetDirectoryName(dst));
                        entry.ExtractToFile(dst, true);
                    }
                }
            }

            if (extractOnly) return 0;

            string ui = Path.Combine(targetDir, "installer-ui.ps1");
            string ps = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.System), @"WindowsPowerShell\v1.0\powershell.exe");
            var psi = new ProcessStartInfo(
                ps,
                "-NoProfile -STA -ExecutionPolicy Bypass -WindowStyle Hidden -File \"" + ui + "\"" + passthrough
            );
            psi.UseShellExecute = false;
            psi.CreateNoWindow = true;
            psi.WorkingDirectory = targetDir;
            Process.Start(psi);
            return 0;
        } catch (Exception ex) {
            MessageBox.Show(
                "Gagal mengekstrak installer Gemini Web Bridge:\n" + ex.Message,
                "Gemini Web Bridge Installer",
                MessageBoxButtons.OK,
                MessageBoxIcon.Error
            );
            return 1;
        }
    }
}
