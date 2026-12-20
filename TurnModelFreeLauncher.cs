// turn-model-free 免控制台启动器。
//
// 为什么需要它：`launch-desktop.cmd` 会留一个黑窗口。那个窗口有价值（打印网关
// 地址与 Key），但用户要的是「像 app 那样双击就开」。所以这里用 `winexe`
// （Windows 子系统，没有控制台）做一层薄壳：
//
//   1. 用 `pythonw.exe` 静默拉起 `gateway\launch_desktop.py`（它内部起 pywebview
//      窗口并跑 uvicorn，窗口关掉时进程一起退出）；
//   2. 子进程的退出码原样返回；
//   3. 失败才弹一个 MessageBox —— 没有控制台时这是唯一的报错通道，
//      同时指路「用 launch-desktop.cmd 看详细输出」。
//
// 不做的事：不自己起服务、不解析网关参数、不打印 Key。Key 在界面「接入设置」
// 里可复制，也在 `gateway\.gateway-api-key`。少一份逻辑就少一处会和 Python 侧
// 走偏的地方。
//
// 编译（见 scripts/build-launcher.ps1）：
//   csc.exe /target:winexe /platform:anycpu /optimize+ /win32icon:launcher\app.ico
//           /out:TurnModelFree.exe launcher\TurnModelFreeLauncher.cs

using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Text;
using System.Text.RegularExpressions;
using System.Windows.Forms;

internal static class TurnModelFreeLauncher
{
    private const int DefaultPort = 8199;
    // CREATE_NO_WINDOW：即使将来换回 python.exe（控制台子系统）也不弹黑框。
    private const int CreateNoWindow = 0x08000000;
    // 弹窗的硬长度上限。没有控制台时它是唯一的报错通道，但 MessageBox 不是日志
    // 查看器：超过这个长度用户根本读不完，也容易被系统裁掉一半。
    private const int MaxDialogChars = 3200;

    [STAThread]
    private static int Main(string[] args)
    {
        // 未捕获异常在这个进程里没有别的出口（没有控制台，也没有上层父进程能看见），
        // 表现就是「双击没反应 / 退出代码 1 但没有任何提示」。这里兜住它，走同一条
        // 失败通道，至少让用户知道崩在哪一步。
        AppDomain.CurrentDomain.UnhandledException += (sender, e) =>
        {
            var error = e.ExceptionObject as Exception;
            Fail("启动器内部异常：\r\n\r\n" + (error != null ? error.ToString() : "未知错误"));
        };
        try
        {
            return Run(args);
        }
        catch (Exception error)
        {
            return Fail("启动器内部异常：\r\n\r\n" + error);
        }
    }

    private static int Run(string[] args)
    {
        string baseDir = AppDomain.CurrentDomain.BaseDirectory;
        Trace("base=" + baseDir);
        string gatewayDir = FindGatewayDir(baseDir);
        Trace("gateway=" + (gatewayDir ?? "(null)"));
        if (gatewayDir == null)
        {
            return Fail("找不到 gateway 目录。\r\n\r\n" +
                        "这个 exe 应该和 launch-desktop.cmd 放在同一层，" +
                        "或者直接放在 gateway 目录里。\r\n当前目录：" + baseDir);
        }

        string script = Path.Combine(gatewayDir, "launch_desktop.py");
        Trace("script=" + script + " exists=" + File.Exists(script));
        if (!File.Exists(script))
        {
            return Fail("找不到启动脚本：\r\n" + script);
        }

        string pythonw = FindPythonw(gatewayDir);
        Trace("pythonw=" + (pythonw ?? "(null)"));
        if (pythonw == null)
        {
            return Fail("没有找到 pythonw.exe。\r\n\r\n" +
                        "装好 Python 后重试，或把解释器路径写进环境变量 TMF_PYTHONW。\r\n" +
                        "要用命令行看详细输出，请改双击 launch-desktop.cmd。");
        }

        // 起子进程之前先确认这个解释器能不能加载依赖。
        // 不能加载时**立刻**退出并说清原因，而不是等它崩溃之后贴一段日志：
        // 用户看到「退出代码 1 + 20 分钟前的旧日志」时，真正的原因（依赖不在
        // 这个解释器里）反而被埋掉了。
        string missing = MissingDependency(pythonw, gatewayDir);
        Trace("missing=" + (missing ?? "(none)"));
        if (missing != null)
        {
            return Fail("这个 Python 环境缺少本项目的依赖：" + missing + "\r\n\r\n" +
                        "用的解释器：" + pythonw + "\r\n" +
                        "它既没有装这些包，这个安装目录下也没有 .vendor。\r\n\r\n" +
                        "装依赖（在下面这个目录里执行）：\r\n\r\n" +
                        "  cd \"" + gatewayDir + "\"\r\n" +
                        "  python -m venv .venv\r\n" +
                        "  .venv\\Scripts\\python.exe -m pip install -r requirements.txt\r\n\r\n" +
                        "装完再双击这个 exe 就会优先用 .venv 里的解释器。\r\n" +
                        "要用命令行看详细输出，请改双击 launch-desktop.cmd。");
        }

        string port = PortOf(args, DefaultPort);
        var info = new ProcessStartInfo
        {
            FileName = pythonw,
            Arguments = Quote(script) + " --port " + port + Passthrough(args),
            WorkingDirectory = gatewayDir,
            UseShellExecute = false,
            CreateNoWindow = true,
            WindowStyle = ProcessWindowStyle.Hidden,
            // 抓 stderr：解释器起不来（缺依赖、脚本报错）时，Python 把原因写在这里，
            // 而 `.gateway-desktop.log` 只有**跑起来之后**才会写。不带这两行，用户看到
            // 的是一个 20 分钟前的旧日志 + 「退出代码 1」，等于什么都没说。
            RedirectStandardError = true,
            RedirectStandardOutput = true,
        };

        // 日志的修改时间要在启动**之前**记下来：之后用它判断这次有没有真的写日志。
        string log = Path.Combine(gatewayDir, ".gateway-desktop.log");
        DateTime logStamp = File.Exists(log) ? File.GetLastWriteTimeUtc(log) : DateTime.MinValue;

        Process child;
        try
        {
            child = Process.Start(info);
        }
        catch (Exception error)
        {
            return Fail("启动失败：" + error.Message);
        }
        if (child == null)
        {
            return Fail("启动失败：进程没有起来。");
        }

        const int MaxCapturedChars = 32768;
        var captured = new StringBuilder();
        Action<string> appendCaptured = line =>
        {
            lock (captured)
            {
                captured.AppendLine(line);
                if (captured.Length > MaxCapturedChars)
                {
                    captured.Remove(0, captured.Length - MaxCapturedChars);
                }
            }
        };
        child.ErrorDataReceived += (sender, e) => { if (e.Data != null) appendCaptured(e.Data); };
        child.OutputDataReceived += (sender, e) => { if (e.Data != null) appendCaptured(e.Data); };
        child.BeginErrorReadLine();
        child.BeginOutputReadLine();

        child.WaitForExit();
        int code = child.ExitCode;
        child.Dispose();
        if (code == 0) return 0;

        // 解释器根本没加载起来时 stderr 就是全部真相，优先展示它。
        string stderr;
        lock (captured) stderr = captured.ToString().Trim();
        bool fresh = File.Exists(log) && File.GetLastWriteTimeUtc(log) > logStamp;

        var message = new StringBuilder();
        message.Append("桌面控制台退出，").Append(ExplainExitCode(code)).Append("。\r\n\r\n");

        if (stderr.Length > 0)
        {
            message.Append("子进程输出：\r\n\r\n");
            message.Append(FoldNoise(stderr, 900));
            message.Append("\r\n\r\n");
        }

        if (fresh)
        {
            // 只有**本次**写进去的日志才有诊断价值：它带着这一次的错误行。
            message.Append("本次诊断日志（").Append(log).Append("）：\r\n\r\n");
            message.Append(FoldNoise(Tail(log, 1200), 1200));
            message.Append("\r\n\r\n");
        }
        else
        {
            // ⚠ 这里曾经会把整份历史日志贴进弹窗：一次启动失败之后，用户再启动
            // 仍旧看到同一段十几行 `INFO 诊断日志已启用 / 打开 http://…`，
            // 每失败一次弹窗更"长"一点，真正的原因一个字都没有。
            // 旧日志只可能给出误导，所以只留一行结论 + 该看哪里。
            message.Append("这次启动没有产生新的诊断日志")
                   .Append(stderr.Length == 0 ? "，也没有子进程输出" : "")
                   .Append("——多半是进程在写日志之前就退出了（被结束、解释器不对、或上一次的窗口还占着 ")
                   .Append(port).Append(" 端口）。\r\n")
                   .Append("实际使用的解释器：").Append(pythonw).Append("\r\n\r\n");
        }

        if (LooksLikeMissingDependency(stderr))
        {
            message.Append("这看起来是缺依赖。装上依赖再试：\r\n\r\n")
                   .Append("  cd \"").Append(gatewayDir).Append("\"\r\n")
                   .Append("  python -m venv .venv\r\n")
                   .Append("  .venv\\Scripts\\python.exe -m pip install -r requirements.txt\r\n\r\n");
        }

        message.Append("要看完整输出，请双击 launch-desktop.cmd（那个黑窗口是排障入口）。");
        return Fail(message.ToString());
    }

    /// <summary>把 Windows 退出码翻译成用户能动手的方向，而不是一个数字。</summary>
    private static string ExplainExitCode(int code)
    {
        // pythonw 被外部结束（任务管理器、注销、父进程带走的）在 Windows 上
        // 通常表现为 -1 / 0xFFFFFFFF；直接说「代码 -1」用户只会更糊涂。
        if (code == -1 || code == unchecked((int)0xFFFFFFFF))
            return "进程被强制结束（代码 -1）";
        if (code == 1) return "代码 1，通常是启动时报错";
        if (code == 2) return "代码 2，通常是参数或文件找不到";
        if (code == 3) return "代码 3，通常是路径问题";
        return "代码 " + code;
    }

    /// <summary>
    /// 折叠重复行并压到长度上限。
    ///
    /// 网关的 INFO 日志每行只有时间戳不同，原文贴出来占满弹窗却零信息量；
    /// 这里把连续重复的同类行折成 `…（同类行 N 条）`，再截断到 limit。
    /// </summary>
    private static string FoldNoise(string text, int limit)
    {
        if (string.IsNullOrEmpty(text)) return string.Empty;
        var kept = new List<string>();
        string previous = null;
        int repeats = 0;
        foreach (string raw in text.Replace("\r\n", "\n").Split('\n'))
        {
            string line = raw.TrimEnd();
            if (line.Length == 0) continue;
            // 只抹掉行首时间戳再比较：同一句 INFO 的差别只在时间。
            string shape = Regex.Replace(line, @"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}[,.]\d*\s*", "");
            if (shape == previous)
            {
                repeats++;
                continue;
            }
            if (repeats > 0) kept.Add("…（同类行 " + repeats + " 条重复，已折叠）");
            repeats = 0;
            previous = shape;
            kept.Add(line);
        }
        if (repeats > 0) kept.Add("…（同类行 " + repeats + " 条重复，已折叠）");

        string joined = string.Join("\r\n", kept.ToArray());
        if (joined.Length <= limit) return joined;
        // 截尾而不是截头：Python traceback 的最后一帧才是真正抛错的地方。
        return "…" + joined.Substring(joined.Length - limit);
    }

    /// <summary>把 traceback 里最常见的「模块不存在」认出来，好给出可执行的修法。</summary>
    private static bool LooksLikeMissingDependency(string stderr)
    {
        if (string.IsNullOrEmpty(stderr)) return false;
        return stderr.IndexOf("ModuleNotFoundError", StringComparison.Ordinal) >= 0
            || stderr.IndexOf("ImportError", StringComparison.Ordinal) >= 0
            || stderr.IndexOf("No module named", StringComparison.Ordinal) >= 0;
    }

    /// <summary>
    /// exe 的三种落法都要能开：
    ///   · 发布包根目录（<c>TurnModelFree.exe</c> 与 <c>gateway\</c> 同级）；
    ///   · <c>launcher\</c> 里（本仓库的构建产物位置，上一级才是包根）；
    ///   · 直接被拖进 <c>gateway\</c> 里。
    /// </summary>
    private static string FindGatewayDir(string baseDir)
    {
        string[] candidates =
        {
            Path.Combine(baseDir, "gateway"),
            baseDir,
            Path.GetFullPath(Path.Combine(baseDir, "..", "gateway")),
            Path.GetFullPath(Path.Combine(baseDir, "..")),
        };
        foreach (string candidate in candidates)
        {
            if (File.Exists(Path.Combine(candidate, "launch_desktop.py"))) return candidate;
        }
        return null;
    }

    /// <summary>
    /// 探一下这个解释器能不能加载依赖，缺就返回模块名。
    ///
    /// 为什么要多这一步：`launch_desktop.py` 会先看 `ROOT/.vendor/fastapi` 在不在，
    /// 在就插进 sys.path。所以「能不能跑」不是「venv 里装没装」，而是
    /// 「venv 或者 .vendor 里有没有」。探测必须模拟同一条路径，否则会对一个
    /// 明明能跑的安装误报缺依赖 —— 那比不检查更糟。
    ///
    /// 探测用 `-c` 直接复现那段 sys.path 逻辑，而不是自己猜。
    /// </summary>
    private static string MissingDependency(string pythonw, string gatewayDir)
    {
        string gatewayQuoted = gatewayDir.Replace("'", "''");
        // 复现 launch_desktop.py 顶部的两段：sys.path[0] = 脚本目录，
        // 以及「.vendor/fastapi 存在就把它插进 sys.path」。
        // 不能靠 os.getcwd()：`-c` 的工作目录由调用方决定，与脚本位置无关。
        string probeCode =
            "import sys,os;" +
            "root=r'" + gatewayQuoted + "';" +
            "vendor=os.path.join(root,'.vendor');" +
            "sys.path.insert(0,root);" +
            "sys.path.insert(0,vendor) if os.path.isdir(os.path.join(vendor,'fastapi')) else None;" +
            "import uvicorn,webview";
        try
        {
            var probe = new ProcessStartInfo
            {
                FileName = pythonw,
                Arguments = "-c \"" + probeCode.Replace("\"", "\\\"") + "\"",
                WorkingDirectory = gatewayDir,
                UseShellExecute = false,
                CreateNoWindow = true,
                WindowStyle = ProcessWindowStyle.Hidden,
                RedirectStandardError = true,
                RedirectStandardOutput = true,
            };
            using (var child = Process.Start(probe))
            {
                if (child == null) return null;   // 探不出来就当没问题，让真实启动去报错
                // 必须先把两个流读干净，否则子进程可能卡在管道写满上。
                var stdout = child.StandardOutput.ReadToEndAsync();
                var stderr = child.StandardError.ReadToEndAsync();
                if (!child.WaitForExit(20000))
                {
                    try { child.Kill(); } catch (Exception) { }
                    return null;
                }
                string text = (stderr.Result ?? "") + (stdout.Result ?? "");
                if (child.ExitCode == 0) return null;
                var match = System.Text.RegularExpressions.Regex.Match(
                    text, @"No module named '([^']+)'");
                if (match.Success) return match.Groups[1].Value;
                // 报错不是「缺模块」时不要冒充依赖问题，交给真实启动去暴露。
                Trace("probe stderr: " + text.Replace("\r\n", " / "));
                return null;
            }
        }
        catch (Exception error)
        {
            // 探测本身失败（权限、解释器拒绝执行）不该拦住启动。
            Trace("probe failed: " + error.Message);
            return null;
        }
    }

    /// <summary>
    /// pythonw 的查找顺序：本包自带 .venv → 同级的 .venv → TMF_PYTHONW → PATH → pyw.exe。
    ///
    /// `.venv` 必须排在 PATH 前面：PATH 上那个是不带本项目依赖的通用解释器，用它
    /// 启动只会得到「退出代码 1 + 一段旧日志」。仓库里编译出来的 exe 旁边没有
    /// `.venv`，正好会踩这个坑，所以顺序和提示都要写清楚。
    /// </summary>
    private static string FindPythonw(string gatewayDir)
    {
        string[] local =
        {
            Path.Combine(gatewayDir, ".venv", "Scripts", "pythonw.exe"),
            Path.Combine(gatewayDir, "..", ".venv", "Scripts", "pythonw.exe"),
        };
        foreach (string candidate in local)
        {
            string full;
            try { full = Path.GetFullPath(candidate); }
            catch (Exception) { continue; }
            if (File.Exists(full)) return full;
        }

        string fromEnv = Environment.GetEnvironmentVariable("TMF_PYTHONW");
        if (!string.IsNullOrEmpty(fromEnv) && File.Exists(fromEnv)) return fromEnv;

        string onPath = SearchPath("pythonw.exe");
        if (onPath != null) return onPath;
        // py launcher 的窗口版：`pyw.exe -3`，但这里只需要可执行文件，
        // 参数交给下面 Arguments 拼装（默认解释器）。
        string pyw = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Windows), "pyw.exe");
        return File.Exists(pyw) ? pyw : null;
    }

    private static string SearchPath(string name)
    {
        string path = Environment.GetEnvironmentVariable("PATH") ?? string.Empty;
        foreach (string part in path.Split(Path.PathSeparator))
        {
            if (part.Length == 0) continue;
            try
            {
                string candidate = Path.Combine(part.Trim('"'), name);
                if (File.Exists(candidate)) return candidate;
            }
            catch (ArgumentException)
            {
                // PATH 里有非法字符的条目，跳过即可。
            }
        }
        return null;
    }

    /// <summary>取 --port 的值（缺省 8199），只用于拼参数和提示。</summary>
    private static string PortOf(string[] args, int fallback)
    {
        for (int i = 0; i < args.Length; i++)
        {
            if (args[i] == "--port" && i + 1 < args.Length) return args[i + 1];
            if (args[i].StartsWith("--port=", StringComparison.Ordinal))
                return args[i].Substring("--port=".Length);
        }
        return fallback.ToString();
    }

    /// <summary>把除 --port 之外的参数原样转给 Python（--real 之类）。</summary>
    private static string Passthrough(string[] args)
    {
        var builder = new StringBuilder();
        for (int i = 0; i < args.Length; i++)
        {
            if (args[i] == "--port") { i++; continue; }
            if (args[i].StartsWith("--port=", StringComparison.Ordinal)) continue;
            builder.Append(' ').Append(Quote(args[i]));
        }
        return builder.ToString();
    }

    private static string Quote(string value)
    {
        if (value.Length == 0) return "\"\"";
        if (value.IndexOf(' ') < 0 && value.IndexOf('"') < 0) return value;
        return "\"" + value.Replace("\"", "\\\"") + "\"";
    }

    private static string Tail(string path, int limit)
    {
        try
        {
            string text = File.ReadAllText(path);
            if (text.Length <= limit) return text;
            return "…" + text.Substring(text.Length - limit);
        }
        catch (IOException)
        {
            return "（日志读取失败）";
        }
        catch (UnauthorizedAccessException)
        {
            return "（日志读取失败）";
        }
    }

    /// <summary>把启动过程写进 TMF_LAUNCHER_TRACE 指定的文件（没有该变量就什么都不做）。</summary>
    private static void Trace(string line)
    {
        string path = Environment.GetEnvironmentVariable("TMF_LAUNCHER_TRACE");
        if (string.IsNullOrEmpty(path)) return;
        try
        {
            File.AppendAllText(path, DateTime.Now.ToString("HH:mm:ss.fff") + " " + RedactDiagnostics(line) + "\r\n",
                               new UTF8Encoding(false));
        }
        catch (Exception) { }
    }

    /// <summary>
    /// 失败出口。没有控制台，所以只能靠 MessageBox；自动化测试用
    /// TMF_LAUNCHER_NO_DIALOG=1 关掉它，只留退出码。
    ///
    /// `TMF_LAUNCHER_REPORT=<path>` 会把同一段文案写进文件：弹窗在自动化里读不到，
    /// 而「报错说了什么」恰恰是最该被测试锁住的部分（曾经它只显示一份 20 分钟前
    /// 的旧日志）。
    /// </summary>
    private static string RedactDiagnostics(string message)
    {
        string envKey = Environment.GetEnvironmentVariable("GATEWAY_API_KEY");
        if (!string.IsNullOrEmpty(envKey)) message = message.Replace(envKey, "[REDACTED]");
        try
        {
            string dir = FindGatewayDir(AppDomain.CurrentDomain.BaseDirectory);
            string file = dir == null ? null : Path.Combine(dir, ".gateway-api-key");
            if (file != null && File.Exists(file) && new FileInfo(file).Length <= 512)
            {
                string key = File.ReadAllText(file).Trim();
                if (key.Length > 0) message = message.Replace(key, "[REDACTED]");
            }
        }
        catch (Exception) { }
        return Regex.Replace(message, @"(?im)((?:gateway\s*key|api[_ ]?key|网关密钥|网关\s*key)\s*[:：]\s*)[^\r\n]+", "$1[REDACTED]");
    }

    private static int Fail(string message)
    {
        message = RedactDiagnostics(message);
        // 硬上限放在失败出口这一层，而不是各调用点：任何一个新加的报错分支都
        // 不该有能力把弹窗撑到读不完。截尾保留结论与「怎么办」的后半段。
        if (message.Length > MaxDialogChars)
            message = "…" + message.Substring(message.Length - MaxDialogChars);
        Trace("FAIL: " + message.Replace("\r\n", " / "));
        string report = Environment.GetEnvironmentVariable("TMF_LAUNCHER_REPORT");
        if (!string.IsNullOrEmpty(report))
        {
            try { File.WriteAllText(report, message, new UTF8Encoding(false)); }
            catch (Exception) { /* 写不进去不影响退出码 */ }
        }
        if (Environment.GetEnvironmentVariable("TMF_LAUNCHER_NO_DIALOG") != "1")
        {
            try
            {
                MessageBox.Show(message, "turn-model-free",
                                MessageBoxButtons.OK, MessageBoxIcon.Error);
            }
            catch (Exception)
            {
                // 无桌面会话（服务/计划任务）时弹不出来，仍然用退出码表达失败。
            }
        }
        return 1;
    }
}
