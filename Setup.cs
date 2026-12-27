using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading.Tasks;
using System.Windows.Forms;

[assembly: AssemblyVersion("2.6.0.0")]
[assembly: AssemblyProduct("Codex Telegram MCP")]

sealed class Setup : Form
{
    readonly string home = Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
    readonly Label title = new Label(), info = new Label(), detail = new Label();
    readonly TextBox field = new TextBox { UseSystemPasswordChar = true };
    readonly Button next = new Button { FlatStyle = FlatStyle.Flat };
    readonly LinkLabel link = new LinkLabel { Text = "Создать бота в @BotFather" };
    readonly ProgressBar bar = new ProgressBar();
    string address = "https://t.me/BotFather";
    bool busy, done;

    [STAThread]
    static void Main()
    {
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        Application.Run(new Setup());
    }

    void Place(Control c, int x, int y, int w, int h)
    {
        Controls.Add(c);
        c.SetBounds(x, y, w, h);
    }

    public Setup()
    {
        Text = "Codex Telegram MCP  2.6";
        Font = new Font("Segoe UI", 10);
        BackColor = Color.White;
        ForeColor = Color.FromArgb(25, 38, 53);
        ClientSize = new Size(524, 348);
        FormBorderStyle = FormBorderStyle.FixedDialog;
        MaximizeBox = false;
        StartPosition = FormStartPosition.CenterScreen;
        title.Font = new Font(Font.FontFamily, 17, FontStyle.Bold);
        next.BackColor = Color.FromArgb(18, 93, 161);
        next.ForeColor = Color.White;
        next.FlatAppearance.BorderSize = 0;
        detail.ForeColor = Color.FromArgb(65, 81, 103);
        Place(title, 28, 21, 468, 43);
        Place(info, 30, 75, 464, 56);
        Place(field, 31, 135, 462, 32);
        Place(link, 30, 174, 464, 30);
        Place(detail, 30, 214, 464, 56);
        Place(bar, 32, 275, 460, 5);
        Place(next, 326, 291, 167, 39);
        AcceptButton = next;
        next.Click += Install;
        link.LinkClicked += (s, e) => {
            try { Process.Start(new ProcessStartInfo(address) { UseShellExecute = true }); }
            catch { detail.Text = "Открой Telegram и найди бота по имени."; }
        };
        FormClosing += (s, e) => { if (busy) e.Cancel = true; };
        Ready();
    }

    void Ready()
    {
        var root = Path.Combine(home, @".codex\telegram");
        var old = Path.Combine(home, @".claude\channels\telegram");
        bool paired = File.Exists(Path.Combine(root, "bot.dat")) ||
            ((File.Exists(Path.Combine(root, "telegram_mcp.py")) || File.Exists(Path.Combine(root, "telegram_bridge.py")))
             && File.Exists(Path.Combine(old, ".env")) && File.Exists(Path.Combine(old, "access.json")));
        title.Text = paired ? "Обновление Telegram MCP" : "Подключи Telegram к Codex";
        info.Text = paired ? "Сохраним бота, список гостей и настройки Codex. После обновления перезапусти Codex CLI."
            : "Создай бота через /newbot в @BotFather. Скопируй токен и вставь его в поле ниже.";
        field.Clear();
        field.ReadOnly = false;
        field.UseSystemPasswordChar = true;
        field.Visible = link.Visible = !paired;
        link.Text = "Создать бота в @BotFather";
        address = "https://t.me/BotFather";
        next.Text = paired ? "Обновить" : "Установить";
        detail.Text = "Войди в Codex CLI на этом ПК. Python уже в комплекте. Установщик сохранит файлы в папке .codex.";
        bar.Visible = false;
    }

    public static string Unpack(string home)
    {
        var root = Path.Combine(home, @".codex\telegram", "runtime-" + typeof(Setup).Module.ModuleVersionId.ToString("N").Substring(0, 12));
        if (File.Exists(Path.Combine(root, "installed.ok"))) return root;
        if (Directory.Exists(root)) root += "-" + Guid.NewGuid().ToString("N").Substring(0, 8);
        using (var stream = typeof(Setup).Assembly.GetManifestResourceStream("payload.zip"))
        using (var archive = new ZipArchive(stream, ZipArchiveMode.Read))
            archive.ExtractToDirectory(root);
        File.WriteAllText(Path.Combine(root, "installed.ok"), "2.6");
        return root;
    }

    async void Install(object sender, EventArgs e)
    {
        if (done) { Close(); return; }
        string value = field.Text.Trim();
        if (field.Visible && !Regex.IsMatch(value, @"^\d+:[A-Za-z0-9_-]+$")) {
            detail.Text = "Вставь токен бота целиком. Его выдаёт @BotFather после создания бота.";
            return;
        }
        busy = true;
        next.Enabled = field.Visible = link.Visible = false;
        field.Clear();
        bar.Style = ProgressBarStyle.Marquee;
        bar.Visible = true;
        info.Text = "Подготавливаю Python и проверяю файлы MCP…";
        detail.Text = "При первом запуске это может занять минуту.";
        string problem = "Не удалось установить MCP. Проверь доступ к папке .codex и настройки config.toml.";
        try {
            var root = await Task.Run(() => Unpack(home));
            var start = new ProcessStartInfo(Path.Combine(root, "python.exe"), "-I -B -u -X utf8 install.py --bundled") {
                WorkingDirectory = root, CreateNoWindow = true, UseShellExecute = false,
                RedirectStandardInput = true, RedirectStandardOutput = true, RedirectStandardError = true,
                StandardOutputEncoding = Encoding.UTF8, StandardErrorEncoding = Encoding.UTF8
            };
            using (var p = Process.Start(start)) {
                var errors = p.StandardError.ReadToEndAsync();
                p.StandardInput.WriteLine(value);
                p.StandardInput.Close();
                value = null;
                string line;
                while ((line = await p.StandardOutput.ReadLineAsync()) != null) {
                    var name = Regex.Match(line, @"^Открой @([A-Za-z0-9_]+) ");
                    if (name.Success) {
                        address = "https://t.me/" + name.Groups[1].Value;
                        link.Text = "Открыть @" + name.Groups[1].Value;
                        title.Text = "Подтверди свой аккаунт";
                        info.Text = "Скопируй команду и отправь её боту в личку в течение трёх минут. Никому её не пересылай.";
                    }
                    if (Regex.IsMatch(line, @"^/start \d{8}$")) {
                        field.UseSystemPasswordChar = false;
                        field.ReadOnly = true;
                        field.Text = line;
                        field.Visible = link.Visible = true;
                        field.SelectAll();
                        field.Focus();
                        detail.Text = "Жду подтверждения в Telegram…";
                    }
                }
                string error = await errors;
                await Task.Run(() => p.WaitForExit());
                if (p.ExitCode != 0) {
                    if (error.Contains("Время ожидания")) problem = "Время истекло. Повтори привязку и отправь новую команду.";
                    if (error.Contains("уже подключён")) problem = "Бот уже занят. Создай отдельного бота в @BotFather.";
                    if (error.Contains("proxy.txt")) problem = "Проверь адрес прокси в файле .codex\\telegram\\proxy.txt.";
                    if (error.Contains("подключиться к боту")) problem = "Проверь токен и подключение к Telegram.";
                    throw new InvalidOperationException();
                }
            }
            done = true;
            field.Clear();
            field.Visible = bar.Visible = link.Visible = false;
            title.Text = "Telegram MCP установлен";
            info.Text = "Закрой окна Codex CLI. Открой одно окно в папке проекта.";
            detail.Text = "Отправь боту /status. Если появилась панель агентов, можно давать задачи.";
            next.Text = "Закрыть";
        } catch {
            Ready();
            detail.Text = problem;
        } finally {
            next.Enabled = true;
            busy = false;
        }
    }
}
