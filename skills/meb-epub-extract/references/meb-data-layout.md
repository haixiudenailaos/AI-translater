# MEB data layout and .mpub internals

## Install / process

- Install dir: `C:\Program Files\Meb\`
  - `Meb.exe` – .NET Framework 4.8 WPF app (managed, obfuscated)
  - `MebCore.dll` – native x64 renderer/crypto helper (not managed)
  - `pdfium.dll`, `WebView2Loader.dll`, …
- Process name: `Meb.exe`; window title: `MEB: Mobile E-Books for Windows`.
- The app is **DPI-unaware**. On a 150% display its logical window rect is
  1120×597 while the physical rect is 1680×896. UIA reports physical
  coordinates; `GetWindowRect` called from a DPI-unaware process reports
  logical coordinates. Call `SetProcessDPIAware()` before measuring.

## File locations

```
%LOCALAPPDATA%\Packages\Meb\
  MySqLiteData.sqlite
  Books\<user_name>\<book_id>\
      <book_id>.mpub          # downloaded container
      zip-names-utf8          # 0-byte marker written after unpack/repack
      <book_id>\              # extraction cache, created when the reader opens
          .meb-extract-complete
          META-INF\container.xml
          OEBPS\book.opf, book.ncx, Chapter_*.html, images\, Font\, ...
  Thumbnail\middle\<book_id>_<edition>.png
%APPDATA%\Meb\EBWebView\      # WebView2 user data folder
```

The reader copies its own `DocumentTemplate.html`, `jquery-3.6.0.min.js` and
reader fonts into the extraction cache. Those are app assets, not book content.

## SQLite schema (relevant columns)

`mybooks` (one row per purchased book):

| column | meaning |
|---|---|
| `combined_primary_key` | `<user_name> <book_id>` |
| `book_id`, `book_name`, `author`, `publisher_name`, `category_name` | metadata |
| `is_sample`, `buy_date`, `download_date`, `local_buy_date` | purchase/download state |
| `file_type` | original file type, e.g. `meb` |
| `alter_file_type` | alternate edition, e.g. `mpub` |
| `is_use_alter` | 1 = use the alter edition |
| `book_filesize`, `alter_book_file_size` | expected sizes |
| `page_count`, `alter_page_count`, `pack_size` | pagination |
| `epub_chapter_count` | number of chapters |
| `chapter_stat` | JSON array `[{"chapter_no":N,"char_count":M}]` – use to verify extraction completeness |
| `enc_optkey`, `alter_enc_optkey` | server-wrapped content key; do not print |
| `content_type` | usually `book` |

`user`: `user_name`, `user_id`, `enc_token` (secret), display settings.
`appdata`: `book_folder_path`, `uuid`, `salt`, `mac_address`.

Open read-only:

```python
con = sqlite3.connect("file:" + path + "?mode=ro", uri=True)
```

WAL may be active; a read-only connection still sees committed data. If the
app is running and the DB is busy, copy the `.sqlite`, `-wal` and `-shm` files
together first.

## .mpub = EPUB ZIP with encrypted chapters

```
mimetype                       -> application/epub+zip (stored)
META-INF/container.xml         -> points to OEBPS/book.opf
OEBPS/book.opf                 -> metadata title/creator replaced with "-"
OEBPS/book.ncx                 -> nav labels are readable (chapter titles)
OEBPS/Chapter_*.html           -> ENCRYPTED (high-entropy bytes, not text)
OEBPS/CoverPage.html           -> ENCRYPTED
OEBPS/images/Cover.jpg         -> plaintext PNG/JPEG (often PNG bytes with .jpg name)
OEBPS/images/*.jpg             -> plaintext illustrations
```

Consequences:

- `unzip -l` and `zipfile` show the table of contents and file sizes, but
  `Chapter_*.html` cannot be read without the app.
- Images and the NCX labels are usable directly (for metadata/TOC).
- The OPF/NCX may carry an extra base64 blob in an XML namespace attribute or
  `dtb:uid`; this is key material, not needed for the UIA path.
- The app may re-pack the ZIP when the book is first opened; the outer
  container stays a valid EPUB.

## Why UIA instead of decryption

The reader injects the decrypted chapter HTML into a WebView2 document via
JavaScript (`ReplaceHtmlContent`) and renders it. Windows UI Automation exposes
that document's text (`ControlType.Document` + `TextPattern`), so the plaintext
can be read without reversing MEB's crypto or extracting the protected
assembly. This is the supported, fast path.

If the user explicitly needs byte-exact original markup (inline `<span>`
styles, class names), use the WebView2 DOM/CDP route instead; it is not
guaranteed to be available because the app may ignore
`WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS`. Text/structure extraction via UIA is
the reliable fallback.