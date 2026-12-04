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

    static string ChooseInstallDir(string defaultDir) {
        using (var form = new Form()) {
            form.Text = "Gemini Web Bridge — Lokasi Instalasi";
            form.FormBorderStyle = FormBorderStyle.FixedDialog;
            form.MaximizeBox = false;
            form.MinimizeBox = false;
            form.StartPosition = FormStartPosition.CenterScreen;
            form.ClientSize = new System.Drawing.Size(470, 152);
            form.BackColor = System.Drawing.Color.FromArgb(15, 17, 23);
            form.ForeColor = System.Drawing.Color.FromArgb(236, 240, 248);
            form.Font = new System.Drawing.Font("Segoe UI", 9.5f);

            var lbl = new Label {
                Text = "Pilih folder tujuan instalasi (misalnya di drive C: atau D:):",
                Location = new System.Drawing.Point(16, 14),
                AutoSize = true
            };
            var tb = new TextBox {
                Text = defaultDir,
                Location = new System.Drawing.Point(16, 42),
                Size = new System.Drawing.Size(344, 25),
                BackColor = System.Drawing.Color.FromArgb(24, 28, 38),
                ForeColor = System.Drawing.Color.FromArgb(236, 240, 248),
                BorderStyle = BorderStyle.FixedSingle
            };
            var btnBrowse = new Button {
                Text = "Pilih…",
                Location = new System.Drawing.Point(368, 41),
                Size = new System.Drawing.Size(86, 27),
                FlatStyle = FlatStyle.Flat,
                BackColor = System.Drawing.Color.FromArgb(35, 41, 56),
                ForeColor = System.Drawing.Color.FromArgb(236, 240, 248)
            };
            btnBrowse.FlatAppearance.BorderColor = System.Drawing.Color.FromArgb(62, 72, 96);
            btnBrowse.Click += delegate {
                using (var dlg = new FolderBrowserDialog()) {
                    dlg.Description = "Pilih folder instalasi Gemini Web Bridge";
                    dlg.ShowNewFolderButton = true;
                    if (Directory.Exists(tb.Text)) dlg.SelectedPath = tb.Text;
                    if (dlg.ShowDialog(form) == DialogResult.OK && !string.IsNullOrWhiteSpace(dlg.SelectedPath)) {
                        string sel = dlg.SelectedPath.TrimEnd('\\');
                        string leaf = Path.GetFileName(sel);
                        if (!string.Equals(leaf, "Gemini Web Bridge", StringComparison.OrdinalIgnoreCase)) {
                            sel = Path.Combine(sel, "Gemini Web Bridge");
                        }
                        tb.Text = sel;
                    }
                }
            };

            var hint = new Label {
                Text = "Semua file aplikasi, Python .venv, dan data akun akan disimpan di folder ini.",
                Location = new System.Drawing.Point(16, 74),
                AutoSize = true,
                ForeColor = System.Drawing.Color.FromArgb(148, 160, 184),
                Font = new System.Drawing.Font("Segoe UI", 8.2f)
            };

            var btnCancel = new Button {
                Text = "Batal",
                DialogResult = DialogResult.Cancel,
                Location = new System.Drawing.Point(274, 108),
                Size = new System.Drawing.Size(86, 30),
                FlatStyle = FlatStyle.Flat,
                BackColor = System.Drawing.Color.FromArgb(35, 41, 56),
                ForeColor = System.Drawing.Color.FromArgb(236, 240, 248)
            };
            btnCancel.FlatAppearance.BorderColor = System.Drawing.Color.FromArgb(62, 72, 96);

            var btnOk = new Button {
                Text = "Lanjut",
                DialogResult = DialogResult.OK,
                Location = new System.Drawing.Point(368, 108),
                Size = new System.Drawing.Size(86, 30),
                FlatStyle = FlatStyle.Flat,
                BackColor = System.Drawing.Color.FromArgb(92, 124, 250),
                ForeColor = System.Drawing.Color.White
            };
            btnOk.FlatAppearance.BorderSize = 0;

            form.Controls.AddRange(new Control[] { lbl, tb, btnBrowse, hint, btnCancel, btnOk });
            form.AcceptButton = btnOk;
            form.CancelButton = btnCancel;
            if (form.ShowDialog() != DialogResult.OK) return null;
            return string.IsNullOrWhiteSpace(tb.Text) ? defaultDir : tb.Text.Trim();
        }
    }

    [STAThread]
    static int Main(string[] args) {
        Application.EnableVisualStyles();
        bool extractOnly = false;
        bool quiet = false;
        string customDir = Environment.GetEnvironmentVariable("GWB_INSTALL_DIR");
        string passthrough = "";
        for (int i = 0; i < args.Length; i++) {
            string a = args[i];
            if (a.Equals("--extract-only", StringComparison.OrdinalIgnoreCase)) {
                extractOnly = true;
            } else if (a.Equals("-Uninstall", StringComparison.OrdinalIgnoreCase) || a.Equals("--quiet", StringComparison.OrdinalIgnoreCase) || a.Equals("-Quiet", StringComparison.OrdinalIgnoreCase)) {
                quiet = true;
                passthrough += " \"" + a.Replace("\"", "") + "\"";
            } else if (a.Equals("--dir", StringComparison.OrdinalIgnoreCase) && i + 1 < args.Length) {
                customDir = args[++i];
            } else {
                passthrough += " \"" + a.Replace("\"", "") + "\"";
            }
        }

        string defaultDir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Gemini Web Bridge");
        string targetDir;
        if (!string.IsNullOrWhiteSpace(customDir)) {
            targetDir = customDir.Trim();
        } else if (extractOnly || quiet) {
            targetDir = defaultDir;
        } else {
            targetDir = ChooseInstallDir(defaultDir);
            if (string.IsNullOrWhiteSpace(targetDir)) return 0;
        }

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
