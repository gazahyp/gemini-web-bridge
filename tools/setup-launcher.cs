using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;

[assembly: AssemblyTitle("Gemini Web Bridge Setup")]
[assembly: AssemblyDescription("Gemini Web Bridge Setup")]
[assembly: AssemblyProduct("Gemini Web Bridge")]
[assembly: AssemblyCompany("Gemini Web Bridge")]
[assembly: AssemblyVersion("1.0.0.0")]
[assembly: AssemblyFileVersion("1.0.0.0")]

// Membuka tampilan install/uninstall (installer-ui.ps1) tanpa jendela konsol.
static class GeminiWebBridgeSetup {
    [STAThread]
    static int Main(string[] args) {
        string dir = Path.GetDirectoryName(Assembly.GetExecutingAssembly().Location);
        string ui = Path.Combine(dir, "installer-ui.ps1");
        string ps = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.System), @"WindowsPowerShell\v1.0\powershell.exe");
        string extra = "";
        foreach (string a in args) extra += " \"" + a.Replace("\"", "") + "\"";
        var psi = new ProcessStartInfo(ps, "-NoProfile -STA -ExecutionPolicy Bypass -WindowStyle Hidden -File \"" + ui + "\"" + extra);
        psi.UseShellExecute = false;
        psi.CreateNoWindow = true;
        psi.WorkingDirectory = dir;
        Process.Start(psi);
        return 0;
    }
}
