---
name: meb-epub-extract
description: >-
  Locate books downloaded in the MEB / Mobile E-Books Windows app (Meb.exe,
  .mpub files, MEB DRM) and rebuild them as standard EPUB files on the Desktop.
  Use when the user says the books they downloaded in Meb/MEB cannot be found,
  asks to convert .mpub to EPUB, or wants the decrypted content of their MEB
  shelf. Covers finding the encrypted .mpub files, backing them up, driving the
  official reader (WebView2) for decryption, extracting every chapter and the
  original images through Windows UI Automation, and packaging EPUB 3.
  中文触发词：Meb/MEB 下载的书找不到、.mpub 转 epub、把 MEB 书架里的书导出、
  阅读器打开后导出到桌面、保留章节和插图、MEB 电子书格式转换。
metadata:
  type: skill
  platform: windows
---

# MEB (.mpub) → EPUB

Windows-only. The target is the official **MEB: Mobile E-Books** desktop app
(`Meb.exe`, .NET WPF + WebView2). Books are stored as `.mpub` files: a valid
EPUB ZIP whose XHTML chapters are encrypted and whose OPF/NCX metadata has been
replaced with `-`. The official reader decrypts chapters at render time.

## Authorization and scope

- Use only for books the user legitimately owns in their own MEB account and
  only for personal format-shifting.
- Do not upload the extracted books or the user's account data to third
  parties, and do not help redistribute them.
- Read the minimum account data needed (book ids, titles, paths). Never print
  the user's `enc_token`, email, or other credentials.

## 1. Locate the data

Default paths (verify with the user's actual profile):

```
%LOCALAPPDATA%\Packages\Meb\
  MySqLiteData.sqlite          # books / user / appdata tables
  Books\<user_name>\<book_id>\
       <book_id>.mpub          # encrypted EPUB container
       zip-names-utf8          # marker written by the app
```

Run the discovery helper:

```bash
python -X utf8 -I scripts/discover_meb.py
```

It opens the SQLite database read-only and prints, per book: `book_id`,
`book_name`, `author`, `file_type`, `is_use_alter`, `alter_file_type`,
`epub_chapter_count`, `chapter_stat`, and the existing `.mpub` path/size.

The database is locked while Meb is running; use a read-only URI (`?mode=ro`)
as the helper does, or copy the file first.

## 2. Back up before touching the app

**The app may delete or replace the `.mpub` when a book is opened.** Copy the
whole book folder to a work directory *before* opening anything:

```bash
cp -a "$LOCALAPPDATA/Packages/Meb/Books/<user>/<book_id>" "$WORK/<book_id>_backup"
```

If the folder is empty later, the book was removed by the app. Re-download it
inside Meb: open the book's `...` menu on the shelf and choose
**Re-Download to EPUB**, then wait for `<book_id>.mpub` to reappear. The menu
items are WPF `Button`s; the visible `Text` element's parent supports
`InvokePattern` (see `references/uia-recipes.md`).

## 3. Open the book in the official reader

The reader is a WebView2 page. The shelf tile opens the book on a **single
left-button-down**; the tile has no UIA `InvokePattern`, so a real click is
needed.

- Find the Meb main window and its physical rect with UIA (UIA coordinates are
  physical; the app is DPI-unaware, so `GetWindowRect` may report logical
  coordinates).
- Use `scripts/TopmostClick.cs` to click the cover center:
  it calls `SetWindowPos(HWND_TOPMOST)`, `SetForegroundWindow`, then
  `SendInput` with absolute coordinates. This is required because the terminal
  that runs the agent steals focus between commands; plain `mouse_event` /
  non-topmost clicks land on the terminal.
- Wait until the UIA tree contains a `ControlType.Document` (the WebView2
  document). The document name is the template's generic `Test Book`.

If the app shows a black content area, the chapter has not been rendered yet.
Open the TOC or invoke `NextPageButton` once to trigger the chapter load.

## 4. Extract every chapter (fast, no screenshots)

The reader toolbar has a TOC button whose overlay is a list of `ListItem`
elements (one per cover/chapter). Each item supports
`SelectionItemPattern.Select()`, which navigates to that chapter and closes the
TOC.

Run `scripts/ExtractChapters.cs`:

```bash
CSC=/c/Windows/Microsoft.NET/Framework64/v4.0.30319/csc.exe
W=C:/Windows/Microsoft.NET/Framework64/v4.0.30319/WPF
"$CSC" -nologo -r:"$W/UIAutomationClient.dll" -r:"$W/UIAutomationTypes.dll" \
  -r:"$W/WindowsBase.dll" -out:"$WORK/ExtractChapters.exe" scripts/ExtractChapters.cs
"$WORK/ExtractChapters.exe" <main-window-hwnd> "$WORK/<book_id>_chapters" 20
```

What it does, per item:

1. Reopen the TOC (find the `TOC` Text's parent `Button`; `InvokePattern`).
2. Take `ListItem` *i*, read its child `Text` (the chapter title).
3. `SelectionItemPattern.Select()`, wait ~1.5 s.
4. Read the whole decrypted chapter with
   `TextPattern.DocumentRange.GetText(-1)`.
5. Write `<i>.txt` as UTF-8 (BOM) and append `<i>\t<title>\t<chars>` to
   `toc_map.tsv`.

Notes on the text:

- Paragraphs are separated by `\n`; Thai text contains `\u200b` (zero-width
  word-break hints) and `\xa0` (nbsp). Clean both in the EPUB builder.
- Image-only chapters return a 1–2 character string (BOM + `\uFFFC`, the UIA
  object-replacement character). Mark these as image pages.
- The console is often GBK; printing Thai to stdout mangles it. **Always write
  results to UTF-8 files and inspect them with Python**, never trust console
  glyphs.

## 5. Extract the original images

Images are NOT encrypted inside the `.mpub`. Read them directly:

```python
import zipfile
z = zipfile.ZipFile(mpub)
for name in z.namelist():
    if name.startswith("OEBPS/images/"):
        open(out + "/" + name.split("/")[-1], "wb").write(z.read(name))
```

They are usually PNG bytes even when named `*.jpg`; detect by magic and keep
the real media type in the OPF.

## 6. Build the EPUB

Use `scripts/build_epub.py` with a JSON config (schema in the script):

```bash
python -X utf8 -I scripts/build_epub.py "$WORK/<book_id>_cfg.json"
```

The builder produces a standards-compliant EPUB 3:

- `mimetype` stored first, `META-INF/container.xml`, `OEBPS/content.opf`,
  `OEBPS/nav.xhtml`, `OEBPS/toc.ncx`, `OEBPS/style.css`
- `cover.xhtml` + cover image
- one XHTML per section (`secNN.xhtml`)
- Thai metadata (`dc:language=th`), title, author, identifier

Text rules used by the config:

- `drop_first: N` removes duplicated heading lines that the chapter text
  repeats (e.g. discard `ตอนที่ 1` + the quoted title, then render the TOC
  title as `<h1>`).
- `heading: false, center: true` for divider/title pages.
- `type: "image"` for full-page illustrations.
- The builder strips BOM, `\u200b`, and normalises `\xa0`; it never dumps
  zero-width characters into the EPUB.

## 7. Validate before handing over

- `zipfile`: `mimetype` is the first entry, `ZIP_STORED`, content exactly
  `application/epub+zip`.
- Parse every `.opf`, `.xhtml`, `.ncx` with `xml.etree.ElementTree`.
- Compare cleaned character counts with the database `chapter_stat` JSON.
  A match within ~0.3% proves nothing was truncated.
- Confirm the last section contains the book's ending marker (e.g. `THE END`).
- Copy the final file to the user's Desktop as `<book_name>.epub`.

## Pitfalls learned the hard way

| Symptom | Cause / fix |
|---|---|
| `.mpub` disappears after opening the book | The app deleted/replaced it. Restore from backup, or use shelf `...` → **Re-Download to EPUB** and wait for the file. |
| Clicking the shelf does nothing | The terminal stole focus, or the click hit the `...` menu. Use `TopmostClick.cs` and hit the cover centre, not the progress badge. |
| Reader shows a black page | Chapter not rendered yet. Open TOC / invoke `NextPageButton` to load it. |
| Thai text prints as `?` | Console encoding only. Write UTF-8 files and inspect with Python. |
| TOC items not found | The toolbar may have auto-hidden. Move the mouse over the reader or re-invoke the TOC button; the TOC list is rebuilt on open. |
| WebView2 DevTools/CDP unavailable | The app creates the environment with `CreateAsync(null, userDataFolder)`; the env var `WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS=--remote-debugging-port=9222` may be ignored in some versions. Do not rely on CDP; UIA text extraction is the supported path here. |

## Files

- `scripts/discover_meb.py` – read-only book/DB inventory
- `scripts/ExtractChapters.cs` – UIA chapter extractor (compile with csc)
- `scripts/build_epub.py` – EPUB 3 builder (config JSON)
- `scripts/TopmostClick.cs` – topmost + SendInput click, optional timed screenshots
- `scripts/ScreenInfo.cs` – DPI-aware screen/window capture
- `references/meb-data-layout.md` – paths, DB fields, `.mpub` internals
- `references/uia-recipes.md` – UIA recipes, DPI and focus details