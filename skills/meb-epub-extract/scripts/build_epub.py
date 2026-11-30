#!/usr/bin/env python3
"""Build a standards-compliant EPUB 3 from extracted MEB chapter text/images.

Usage:
    python -X utf8 -I build_epub.py config.json

Config schema:
{
  "out": "C:/Users/Me/Desktop/Book.epub",
  "uid": "meb-111117",
  "title": "Book title",
  "author": "Author",
  "cover_zip": "C:/work/111117_backup/0000111117.mpub",
  "cover_entry": "OEBPS/images/Cover.jpg",
  "cover_file": "cover.png",
  "image_zip": "C:/work/111117_backup/0000111117.mpub",
  "images": [{"id": "img1", "entry": "OEBPS/images/1.jpg", "file": "image1.png"}],
  "sections": [
    {"type": "image", "image": "image1.png", "title": "Illustration"},
    {"type": "text", "file": "C:/work/ch/02.txt", "title": "Divider",
     "heading": false, "center": true},
    {"type": "text", "file": "C:/work/ch/03.txt", "title": "Copyright",
     "heading": true},
    {"type": "text", "file": "C:/work/ch/05.txt", "title": "Chapter 1",
     "heading": true, "drop_first": 2}
  ]
}
"""

import sys, os, json, zipfile, html, datetime

def clean_text(s):
    s = s.replace('\ufeff', '').replace('\u200b', '').replace('\xa0', ' ')
    return s

def split_paras(s):
    out = []
    for line in s.split('\n'):
        line = line.strip()
        if line:
            out.append(line)
    return out

def esc(s):
    return html.escape(s, quote=False)

def img_type(data):
    if data[:8] == b'\x89PNG\r\n\x1a\n':
        return 'image/png'
    if data[:2] == b'\xff\xd8':
        return 'image/jpeg'
    if data[:6] in (b'GIF87a', b'GIF89a'):
        return 'image/gif'
    return 'application/octet-stream'

def make_xhtml(title, body, lang='th', css='style.css'):
    return ('<?xml version="1.0" encoding="utf-8"?>\n'
            '<!DOCTYPE html>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="%s" lang="%s">\n'
            '<head><meta charset="utf-8"/><title>%s</title>'
            '<link rel="stylesheet" type="text/css" href="%s"/></head>\n'
            '<body>\n%s\n</body>\n</html>\n') % (lang, lang, esc(title), css, body)

def build(cfg):
    out_path = cfg['out']
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    oebps = 'OEBPS'
    files = {}
    manifest = []
    spine = []
    navpoints = []

    cover_zip = zipfile.ZipFile(cfg['cover_zip'])
    cover_bytes = cover_zip.read(cfg['cover_entry'])
    files[oebps + '/' + cfg['cover_file']] = cover_bytes
    manifest.append(('cover-image', cfg['cover_file'], img_type(cover_bytes), 'cover-image'))

    img_zip = zipfile.ZipFile(cfg['image_zip']) if cfg.get('image_zip') else None
    for im in cfg.get('images', []):
        data = img_zip.read(im['entry'])
        files[oebps + '/' + im['file']] = data
        manifest.append((im['id'], im['file'], img_type(data), ''))

    cover_body = ('<div class="cover"><img src="%s" alt="%s"/></div>' %
                  (cfg['cover_file'], esc(cfg['title'])))
    files[oebps + '/cover.xhtml'] = make_xhtml(cfg['title'], cover_body).encode('utf-8')
    manifest.append(('cover', 'cover.xhtml', 'application/xhtml+xml', ''))
    spine.append('cover')
    navpoints.append(('nav-cover', 'Cover', 'cover.xhtml'))

    for i, sec in enumerate(cfg['sections']):
        sid = 'sec%02d' % i
        href = sid + '.xhtml'
        title = sec.get('title', '')
        if sec.get('type') == 'image':
            body = '<div class="imagepage"><img src="%s" alt=""/></div>' % sec['image']
        else:
            raw = open(sec['file'], encoding='utf-8-sig').read()
            lines = split_paras(clean_text(raw))
            lines = lines[sec.get('drop_first', 0):]
            parts = []
            if sec.get('heading', True) and title:
                parts.append('<h1>%s</h1>' % esc(title))
            inner = ''.join('<p>%s</p>\n' % esc(l) for l in lines)
            if sec.get('center'):
                body = '<div class="centerpage">\n%s</div>' % inner
            else:
                body = inner
        files[oebps + '/' + href] = make_xhtml(title or cfg['title'], body).encode('utf-8')
        manifest.append((sid, href, 'application/xhtml+xml', ''))
        spine.append(sid)
        navpoints.append(('nav-' + sid, title or ('Section %d' % i), href))

    css = (
        'body { font-family: "Noto Sans Thai", "Tahoma", sans-serif; line-height: 1.9;'
        ' margin: 0; padding: 1.2em; color: #222; background: #fff; }\n'
        'h1 { font-size: 1.35em; text-align: center; margin: 0.8em 0 1.2em; font-weight: 700; }\n'
        'p { margin: 0 0 0.85em; text-indent: 1.2em; text-align: justify; }\n'
        'div.centerpage { text-align: center; padding-top: 25%; }\n'
        'div.centerpage p { text-indent: 0; text-align: center; font-size: 1.55em; margin: 0.5em 0; }\n'
        '.cover, .imagepage { margin: 0; padding: 0; text-align: center; }\n'
        '.cover img, .imagepage img { max-width: 100%; max-height: 100%; }\n'
    )
    files[oebps + '/style.css'] = css.encode('utf-8')
    manifest.append(('css', 'style.css', 'text/css', ''))

    nav_items = ''.join('<li><a href="%s">%s</a></li>\n' % (h, esc(l)) for _, l, h in navpoints)
    nav = ('<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n'
           '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="th" lang="th">\n'
           '<head><meta charset="utf-8"/><title>Contents</title></head><body>\n'
           '<nav epub:type="toc" id="toc"><h1>สารบัญ</h1><ol>\n%s</ol></nav>\n</body></html>\n') % nav_items
    files[oebps + '/nav.xhtml'] = nav.encode('utf-8')
    manifest.append(('nav', 'nav.xhtml', 'application/xhtml+xml', 'nav'))

    pts = []
    for order, (np_id, label, href) in enumerate(navpoints, 1):
        pts.append('<navPoint id="%s" playOrder="%d"><navLabel><text>%s</text></navLabel>'
                   '<content src="%s"/></navPoint>' % (np_id, order, esc(label), href))
    ncx = ('<?xml version="1.0" encoding="utf-8"?>\n'
           '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1" xml:lang="th">\n'
           '<head><meta name="dtb:uid" content="%s"/></head>\n'
           '<docTitle><text>%s</text></docTitle>\n<navMap>\n%s\n</navMap></ncx>\n') % (
           cfg['uid'], esc(cfg['title']), '\n'.join(pts))
    files[oebps + '/toc.ncx'] = ncx.encode('utf-8')
    manifest.append(('ncx', 'toc.ncx', 'application/x-dtbncx+xml', ''))

    mod = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    man = '\n'.join('    <item id="%s" href="%s" media-type="%s"%s/>' % (
        mid, href, mt, (' properties="%s"' % pr) if pr else '')
        for mid, href, mt, pr in manifest)
    spi = '\n'.join('    <itemref idref="%s"/>' % s for s in spine)
    opf = ('<?xml version="1.0" encoding="utf-8"?>\n'
           '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid" xml:lang="th">\n'
           '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
           '    <dc:identifier id="bookid">%s</dc:identifier>\n'
           '    <dc:title>%s</dc:title>\n'
           '    <dc:creator>%s</dc:creator>\n'
           '    <dc:language>th</dc:language>\n'
           '    <meta property="dcterms:modified">%s</meta>\n'
           '    <meta name="cover" content="cover-image"/>\n'
           '  </metadata>\n  <manifest>\n%s\n  </manifest>\n  <spine toc="ncx">\n%s\n  </spine>\n</package>\n') % (
           cfg['uid'], esc(cfg['title']), esc(cfg['author']), mod, man, spi)
    files[oebps + '/content.opf'] = opf.encode('utf-8')

    container = ('<?xml version="1.0" encoding="utf-8"?>\n'
                 '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
                 '  <rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>\n'
                 '</container>\n')
    files['META-INF/container.xml'] = container.encode('utf-8')

    with zipfile.ZipFile(out_path, 'w') as z:
        zi = zipfile.ZipInfo('mimetype')
        zi.compress_type = zipfile.ZIP_STORED
        z.writestr(zi, b'application/epub+zip')
        for name in sorted(files):
            z.writestr(name, files[name], compress_type=zipfile.ZIP_DEFLATED)
    print('WROTE', out_path, os.path.getsize(out_path))

if __name__ == '__main__':
    build(json.load(open(sys.argv[1], encoding='utf-8')))