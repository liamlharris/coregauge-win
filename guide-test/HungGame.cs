using System;
using System.Drawing;
using System.Threading;
using System.Windows.Forms;
class HungGame {
    [STAThread] static void Main(string[] a) {
        var f = new Form { Text = "Hung game", FormBorderStyle = FormBorderStyle.None, WindowState = FormWindowState.Maximized,
                           TopMost = true, BackColor = Color.DarkRed };
        f.Controls.Add(new Label { Text = "FROZEN GAME (test window)", ForeColor = Color.White, Font = new Font("Segoe UI", 40), AutoSize = true, Location = new Point(60, 60) });
        f.Shown += (s, e) => { Application.DoEvents(); Thread.Sleep(500); Application.DoEvents(); Thread.Sleep(Timeout.Infinite); };
        Application.Run(f);
    }
}
