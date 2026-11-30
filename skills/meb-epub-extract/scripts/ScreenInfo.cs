// DPI-aware screen / window metrics + full-resolution screenshot.
//
// Build:
//   CSC=/c/Windows/Microsoft.NET/Framework64/v4.0.30319/csc.exe
//   "$CSC" -nologo -r:System.Drawing.dll -out:"$WORK/ScreenInfo.exe" ScreenInfo.cs
//
// Run:
//   ScreenInfo.exe <hwnd> <output.png>
//
// Prints:
//   screen=WxH
//   window=L,T,R,B
//   cursor=X,Y
// and saves a screenshot at the real physical resolution (not the cropped
// logical bitmap that PowerShell CopyFromScreen returns for a DPI-unaware
// process).

using System;
using System.Drawing;
using System.Drawing.Imaging;
using System.Runtime.InteropServices;

class ScreenInfo {
    [DllImport("user32.dll")] static extern bool SetProcessDPIAware();
    [DllImport("user32.dll")] static extern int GetSystemMetrics(int i);
    [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr h, out RECT r);
    [DllImport("user32.dll")] static extern bool GetCursorPos(out POINT p);

    struct RECT { public int L, T, R, B; }
    struct POINT { public int X, Y; }

    static void Main(string[] a) {
        SetProcessDPIAware();
        int w = GetSystemMetrics(0), h = GetSystemMetrics(1);
        Console.WriteLine("screen=" + w + "x" + h);
        if (a.Length > 0) {
            RECT r;
            GetWindowRect((IntPtr)long.Parse(a[0]), out r);
            Console.WriteLine("window=" + r.L + "," + r.T + "," + r.R + "," + r.B);
        }
        POINT p;
        GetCursorPos(out p);
        Console.WriteLine("cursor=" + p.X + "," + p.Y);
        if (a.Length > 1) {
            using (var bmp = new Bitmap(w, h)) {
                using (var g = Graphics.FromImage(bmp)) g.CopyFromScreen(0, 0, 0, 0, new Size(w, h));
                bmp.Save(a[1], ImageFormat.Png);
            }
            Console.WriteLine("saved " + a[1]);
        }
    }
}