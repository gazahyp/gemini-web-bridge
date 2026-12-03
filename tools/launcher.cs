using System;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;

[assembly: AssemblyTitle("Gemini Web Bridge")]
[assembly: AssemblyDescription("Gemini Web Bridge")]
[assembly: AssemblyProduct("Gemini Web Bridge")]
[assembly: AssemblyCompany("Gemini Web Bridge")]
[assembly: AssemblyVersion("2.1.0.0")]
[assembly: AssemblyFileVersion("2.1.0.0")]

// Host: memuat python3XX.dll milik venv di dalam proses ini (tanpa pythonw anak),
// jadi Task Manager / Firewall menampilkan "Gemini Web Bridge".
// Versi Python dideteksi otomatis dari .venv\pyvenv.cfg (tidak terkunci ke 3.14).
static class GeminiWebBridgeHost {
    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    static extern bool SetDllDirectory(string lpPathName);

    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    static extern IntPtr LoadLibrary(string lpFileName);

    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Ansi)]
    static extern IntPtr GetProcAddress(IntPtr hModule, string procName);

    [UnmanagedFunctionPointer(CallingConvention.Cdecl, CharSet = CharSet.Unicode)]
    delegate int PyMainFn(int argc, [MarshalAs(UnmanagedType.LPArray, ArraySubType = UnmanagedType.LPWStr)] string[] argv);

    static string Cfg(string cfgPath, string key) {
        if (!File.Exists(cfgPath)) return null;
        foreach (string line in File.ReadAllLines(cfgPath)) {
            int eq = line.IndexOf('=');
            if (eq > 0 && line.Substring(0, eq).Trim().Equals(key, StringComparison.OrdinalIgnoreCase))
                return line.Substring(eq + 1).Trim();
        }
        return null;
    }

    static string FindPythonDll(string pyHome, string version) {
        if (!string.IsNullOrEmpty(version)) {
            string[] p = version.Split('.');
            if (p.Length >= 2) {
                string cand = Path.Combine(pyHome, "python" + p[0] + p[1] + ".dll");
                if (File.Exists(cand)) return cand;
            }
        }
        foreach (string f in Directory.GetFiles(pyHome, "python3*.dll")) {
            string n = Path.GetFileNameWithoutExtension(f);
            if (n.Length > 7 && n != "python3") return f;
        }
        return null;
    }

    static void Fail(string msg, string appDir) {
        try { File.AppendAllText(Path.Combine(appDir, "launcher.log"), DateTime.Now.ToString("s") + " " + msg + Environment.NewLine); } catch { }
    }

    [STAThread]
    static int Main(string[] args) {
        string appDir = Path.GetDirectoryName(Assembly.GetExecutingAssembly().Location);
        try { Directory.SetCurrentDirectory(appDir); } catch { }

        string venvPy = Path.Combine(appDir, ".venv", "Scripts", "pythonw.exe");
        string cfgPath = Path.Combine(appDir, ".venv", "pyvenv.cfg");
        string pyHome = Cfg(cfgPath, "home");
        string version = Cfg(cfgPath, "version") ?? Cfg(cfgPath, "version_info");
        if (string.IsNullOrEmpty(pyHome) || !Directory.Exists(pyHome)) {
            Fail("venv tidak ada / home python hilang -> jalankan Setup.cmd", appDir);
            return 100;
        }

        string dllPath = FindPythonDll(pyHome, version);
        if (dllPath == null) { Fail("python3XX.dll tidak ditemukan di " + pyHome, appDir); return 101; }

        SetDllDirectory(pyHome);
        Environment.SetEnvironmentVariable("PYTHONHOME", null);
        Environment.SetEnvironmentVariable("PYTHONUTF8", "1");
        Environment.SetEnvironmentVariable("PYTHONPATH", appDir);

        IntPtr h = LoadLibrary(dllPath);
        if (h == IntPtr.Zero) { Fail("LoadLibrary gagal: " + dllPath, appDir); return 102; }
        IntPtr fn = GetProcAddress(h, "Py_Main");
        if (fn == IntPtr.Zero) { Fail("Py_Main tidak ada di " + dllPath, appDir); return 103; }
        var pyMain = (PyMainFn)Marshal.GetDelegateForFunctionPointer(fn, typeof(PyMainFn));

        string trayScript = Path.Combine(appDir, "tray_app.py");
        var pyArgs = new string[4 + args.Length];
        pyArgs[0] = venvPy;
        pyArgs[1] = "-W";
        pyArgs[2] = "ignore::DeprecationWarning";
        pyArgs[3] = trayScript;
        for (int i = 0; i < args.Length; i++) pyArgs[4 + i] = args[i];
        return pyMain(pyArgs.Length, pyArgs);
    }
}
