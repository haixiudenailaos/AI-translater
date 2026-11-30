// Extract every chapter of a book opened in the MEB reader via UI Automation.
//
// Build (Git Bash, .NET Framework 4.x):
//   CSC=/c/Windows/Microsoft.NET/Framework64/v4.0.30319/csc.exe
//   W=C:/Windows/Microsoft.NET/Framework64/v4.0.30319/WPF
//   "$CSC" -nologo -r:"$W/UIAutomationClient.dll" -r:"$W/UIAutomationTypes.dll" \
//     -r:"$W/WindowsBase.dll" -out:"$WORK/ExtractChapters.exe" ExtractChapters.cs
//
// Run:
//   ExtractChapters.exe <main-window-hwnd> <output-dir> [max-items]
//
// The reader must already be open. For each TOC item it selects the chapter,
// waits for the WebView2 document to update, and writes the decrypted text as
// UTF-8 (`NN.txt`) plus a `toc_map.tsv` mapping.

using System;
using System.IO;
using System.Text;
using System.Threading;
using System.Windows.Automation;

class ExtractChapters {
    static AutomationElement Root;
    static readonly Condition ListCond = new PropertyCondition(
        AutomationElement.ControlTypeProperty, ControlType.ListItem);
    static readonly Condition DocCond = new PropertyCondition(
        AutomationElement.ControlTypeProperty, ControlType.Document);
    static readonly Condition TextCond = new PropertyCondition(
        AutomationElement.ControlTypeProperty, ControlType.Text);
    static readonly Condition BtnCond = new PropertyCondition(
        AutomationElement.ControlTypeProperty, ControlType.Button);

    static AutomationElement FindTocButton() {
        // Preferred: the toolbar label "TOC" is a child of the TOC button.
        var texts = Root.FindAll(TreeScope.Descendants, TextCond);
        foreach (AutomationElement t in texts) {
            if (t.Current.Name != "TOC") continue;
            var p = TreeWalker.ControlViewWalker.GetParent(t);
            for (int i = 0; i < 4 && p != null; i++) {
                if (p.Current.ControlType == ControlType.Button) return p;
                p = TreeWalker.ControlViewWalker.GetParent(p);
            }
        }
        // Fallback: leftmost button in the top toolbar band.
        var wr = Root.Current.BoundingRectangle;
        var btns = Root.FindAll(TreeScope.Descendants, BtnCond);
        AutomationElement best = null;
        double bestX = double.MaxValue;
        foreach (AutomationElement b in btns) {
            var r = b.Current.BoundingRectangle;
            if (r.Y >= wr.Top + 20 && r.Y <= wr.Top + 140 &&
                r.X >= wr.Left - 10 && r.X <= wr.Left + 240 &&
                r.Width > 20 && r.Width < 320) {
                if (r.X < bestX) { bestX = r.X; best = b; }
            }
        }
        return best;
    }

    static bool OpenToc() {
        for (int attempt = 0; attempt < 8; attempt++) {
            var b = FindTocButton();
            if (b != null) {
                try { ((InvokePattern)b.GetCurrentPattern(InvokePattern.Pattern)).Invoke(); }
                catch { }
            }
            Thread.Sleep(700);
            var items = Root.FindAll(TreeScope.Descendants, ListCond);
            if (items.Count >= 2) return true;
        }
        return false;
    }

    static string ItemTitle(AutomationElement item) {
        var t = item.FindFirst(TreeScope.Descendants, TextCond);
        return t == null ? "" : t.Current.Name;
    }

    static string ReadDocument() {
        var doc = Root.FindFirst(TreeScope.Descendants, DocCond);
        if (doc == null) return null;
        try {
            var tp = (TextPattern)doc.GetCurrentPattern(TextPattern.Pattern);
            return tp.DocumentRange.GetText(-1);
        } catch {
            return null;
        }
    }

    static void Main(string[] args) {
        if (args.Length < 2) {
            Console.WriteLine("usage: ExtractChapters.exe <hwnd> <outdir> [max-items]");
            return;
        }
        Root = AutomationElement.FromHandle((IntPtr)long.Parse(args[0]));
        string outdir = args[1];
        int maxItems = args.Length >= 3 ? int.Parse(args[2]) : 100;
        Directory.CreateDirectory(outdir);

        var map = new StringBuilder();
        for (int i = 0; i < maxItems; i++) {
            if (!OpenToc()) {
                Console.WriteLine("TOC open failed at item " + i);
                map.AppendLine(i + "\tTOCFAIL");
                break;
            }
            var items = Root.FindAll(TreeScope.Descendants, ListCond);
            if (items.Count <= i) {
                Console.WriteLine("no item " + i + " (count=" + items.Count + ")");
                map.AppendLine(i + "\tMISSING");
                break;
            }
            var item = items[i];
            string title = ItemTitle(item);
            try {
                ((SelectionItemPattern)item.GetCurrentPattern(
                    SelectionItemPattern.Pattern)).Select();
            } catch (Exception ex) {
                Console.WriteLine("select error " + i + ": " + ex.Message);
            }
            Thread.Sleep(1600);
            string text = ReadDocument() ?? "";
            File.WriteAllText(Path.Combine(outdir, i.ToString("00") + ".txt"),
                              text, new UTF8Encoding(true));
            map.AppendLine(i + "\t" + title.Replace("\t", " ") + "\t" + text.Length);
            Console.WriteLine(i + " len=" + text.Length + " titleLen=" + title.Length);
        }
        File.WriteAllText(Path.Combine(outdir, "toc_map.tsv"),
                          map.ToString(), new UTF8Encoding(true));
        Console.WriteLine("done -> " + outdir);
    }
}