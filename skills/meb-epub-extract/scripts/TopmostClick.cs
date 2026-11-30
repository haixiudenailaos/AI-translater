// Reliable click for the MEB WPF window when a terminal keeps stealing focus.
//
// Build:
//   CSC=/c/Windows/Microsoft.NET/Framework64/v4.0.30319/csc.exe
//   "$CSC" -nologo -r:System.Drawing.dll -out:"$WORK/TopmostClick.exe" TopmostClick.cs
//
// Run:
//   TopmostClick.exe <hwnd> <x> <y> [clicks] [delay_ms] [screenshot-prefix]
//
// Temporarily sets the window topmost, sends an absolute left click via
// SendInput, then restores the z-order. With a prefix it also writes timed
// PNGs: <prefix>_0.png (immediate), _1 (+300ms), _2 (+1s), _3 (+2.5s),
// _4 (+5.5s).

using System;
using System.Drawing;
using System.Drawing.Imaging;
using System.Runtime.InteropServices;
using System.Threading;

class TopmostClick {
    [StructLayout(LayoutKind.Sequential)] struct MOUSEINPUT { public int dx, dy; public uint mouseData, dwFlags, time; public UIntPtr dwExtraInfo; }
    [StructLayout(LayoutKind.Sequential)] struct INPUT { public uint type; public MOUSEINPUT mi; }
    [DllImport("user32.dll", SetLastError = true)] static extern uint SendInput(uint n, INPUT[] inputs, int size);
    [DllImport("user32.dll")] static extern bool SetWindowPos(IntPtr h, IntPtr after, int x, int y, int cx, int cy, uint flags);
    [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr h);
    [DllImport("user32.dll")] static extern bool SetCursorPos(int x, int y);
    [DllImport("user32.dll")] static extern int GetSystemMetrics(int i);
    [DllImport("user32.dll")] static extern bool SetProcessDPIAware();

    static readonly IntPtr HWND_TOPMOST = new IntPtr(-1);
    static readonly IntPtr HWND_NOTOPMOST = new IntPtr(-2);
    const uint SWP = 0x0001 | 0x0002 | 0x0010;

    static INPUT Mouse(int x, int y, uint flags) {
        var i = new INPUT(); i.type = 0;
        i.mi.dx = (int)((long)x * 65535 / Math.Max(1, GetSystemMetrics(0) - 1));
        i.mi.dy = (int)((long)y * 65535 / Math.Max(1, GetSystemMetrics(1) - 1));
        i.mi.dwFlags = flags;
        return i;
    }

    static void Cap(string path) {
        int w = GetSystemMetrics(0), h = GetSystemMetrics(1);
        using (var bmp = new Bitmap(w, h)) {
            using (var g = Graphics.FromImage(bmp)) g.CopyFromScreen(0, 0, 0, 0, new Size(w, h));
            bmp.Save(path, ImageFormat.Png);
        }
    }

    static void Main(string[] a) {
        if (a.Length < 3) {
            Console.WriteLine("usage: TopmostClick.exe <hwnd> <x> <y> [clicks] [delay_ms] [screenshot-prefix]");
            return;
        }
        SetProcessDPIAware();
        IntPtr h = (IntPtr)long.Parse(a[0]);
        int x = int.Parse(a[1]), y = int.Parse(a[2]);
        int clicks = a.Length > 3 ? int.Parse(a[3]) : 1;
        int delay = a.Length > 4 ? int.Parse(a[4]) : 0;
        string prefix = a.Length > 5 ? a[5] : null;

        if (delay > 0) Thread.Sleep(delay);
        SetWindowPos(h, HWND_TOPMOST, 0, 0, 0, 0, SWP);
        SetForegroundWindow(h);
        Thread.Sleep(200);
        SetCursorPos(x, y);
        Thread.Sleep(100);
        SendInput(1, new[] { Mouse(x, y, 0x0001 | 0x8000) }, Marshal.SizeOf(typeof(INPUT)));
        Thread.Sleep(100);
        for (int i = 0; i < clicks; i++) {
            SendInput(1, new[] { Mouse(x, y, 0x0002 | 0x8000) }, Marshal.SizeOf(typeof(INPUT)));
            Thread.Sleep(60);
            SendInput(1, new[] { Mouse(x, y, 0x0004 | 0x8000) }, Marshal.SizeOf(typeof(INPUT)));
            Thread.Sleep(180);
        }
        if (prefix != null) {
            Cap(prefix + "_0.png");
            Thread.Sleep(300); Cap(prefix + "_1.png");
            Thread.Sleep(700); Cap(prefix + "_2.png");
            Thread.Sleep(1500); Cap(prefix + "_3.png");
            Thread.Sleep(3000); Cap(prefix + "_4.png");
        } else {
            Thread.Sleep(400);
        }
        SetWindowPos(h, HWND_NOTOPMOST, 0, 0, 0, 0, SWP);
        Console.WriteLine("done");
    }
}