# UI Automation recipes for the MEB reader

All coordinates below are **physical screen pixels**. The Meb window is a
DPI-unaware WPF window; Windows scales it by the monitor DPI (often 1.5).
Always call `SetProcessDPIAware()` in helpers before measuring or capturing.

## Find the main window

```powershell
Get-Process Meb | Select-Object Id, MainWindowHandle, MainWindowTitle
```

`MainWindowHandle` is the HWND to pass to the extractor/click helper.
If the app is not running, start `C:\Program Files\Meb\Meb.exe`.

## Why plain clicks fail

The agent's terminal (e.g. TRAE) keeps taking the foreground between commands.
`mouse_event`/non-topmost `SendInput` then lands on the terminal. The reliable
sequence is:

1. `SetWindowPos(hwnd, HWND_TOPMOST, 0,0,0,0, SWP_NOMOVE|SWP_NOSIZE|SWP_NOACTIVATE)`
2. `SetForegroundWindow(hwnd)`
3. `SendInput` with absolute coordinates (`MOUSEEVENTF_MOVE|ABSOLUTE`,
   then `LEFTDOWN`, `LEFTUP`)
4. restore `HWND_NOTOPMOST`.

`scripts/TopmostClick.cs` implements this. A single left-down on a book tile
opens the book (the tile's XAML handler is `MouseLeftButtonDown` with
`ClickCount <= 1`). Click the cover centre, not the `...` button or the
download badge.

## Reader UIA tree

After the book opens, find:

- `ControlType.Document` named `Test Book` – the WebView2 document.
  Supports `TextPattern`.
- Toolbar buttons (all `ControlType.Button`, AutomationIds where present):
  - TOC button (no id) at the far left of the top toolbar
  - `ThemeButton`, `ReadModeButton`, `DoublePageButton`, `FontStyleButton`,
    `FontSizeButton`, `FullScreenButton`, `BookmarkButton`, `ReviewButton`,
    `ShareButton`
  - `PreviousPageButton` / `NextPageButton` at the left/right edges
- TOC overlay: `ControlType.ListItem` elements, each containing a `Text`
  with the chapter title. Each ListItem supports
  `SelectionItemPattern.Select()`.

### Find the TOC button without hard-coded coordinates

Find `Text` elements whose `Name == "TOC"`, then walk up with
`TreeWalker.ControlViewWalker.GetParent` until a `Button` is found; invoke it
with `InvokePattern`. Fallback: pick the leftmost `Button` whose Y is inside
the top toolbar band (window.Top + 40 … window.Top + 120).

### Select a chapter

```csharp
var sel = (SelectionItemPattern)item.GetCurrentPattern(SelectionItemPattern.Pattern);
sel.Select();
Thread.Sleep(1500);
```

Selecting closes the TOC. Reopen it for the next chapter.

### Read the decrypted text

```csharp
var doc = root.FindFirst(TreeScope.Descendants,
    new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Document));
var tp = (TextPattern)doc.GetCurrentPattern(TextPattern.Pattern);
string text = tp.DocumentRange.GetText(-1);
File.WriteAllText(path, text, new UTF8Encoding(true));
```

The text uses `\n` between paragraphs, `\u200b` for Thai word-break hints,
`\xa0` for nbsp. Image-only pages return BOM + `\uFFFC`.

### Alternative paragraph walk

If `TextPattern` is unavailable, walk the document's children; each paragraph
is a `ControlType.Text` element. Concatenate `Name` values in tree order.

## Trigger a chapter load

The reader may open on the cover with a black content area and the progress
`Cover — หน้า 1 จาก 1`. Do one of:

- invoke `NextPageButton` once, or
- open the TOC and select the first text chapter.

Then the document text becomes the decrypted chapter.

## Re-download a missing .mpub

The shelf `...` button opens a WPF context menu. Its items are `Button`s inside
a popup; the visible `Text` (`Mark Finished`, `Share to Facebook`, …,
`Re-Download to EPUB`) is a child. To invoke `Re-Download to EPUB`:

1. Invoke the book's `...` button (`InvokePattern`).
2. Find the `Text` element named `Re-Download to EPUB` from the desktop root.
3. Walk up to its parent `Button` and call `InvokePattern.Invoke()`.
4. Poll the book folder for `<book_id>.mpub` (5–30 s for ~5 MB).

If `InvokePattern` on the menu item does nothing, use a real topmost click on
the item's physical rect (see above).

## Screenshots and diagnostics

`scripts/ScreenInfo.cs` calls `SetProcessDPIAware()`, prints
`screen=WxH`, `window=L,T,R,B`, `cursor=X,Y`, and saves a full-resolution PNG.
Use it instead of PowerShell `CopyFromScreen`, which returns a cropped logical
bitmap when the process is DPI-virtualized.

## Encoding trap

PowerShell's console is often GBK. Thai text printed to the console becomes
`?`, even though the .NET string is correct. Never diagnose from console
glyphs; write files as UTF-8 and read them with Python (`-X utf8`).