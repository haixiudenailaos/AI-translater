#!/usr/bin/env python3
"""Inventory the MEB (Mobile E-Books) local library.

Read-only. Prints per-book metadata, chapter stats and the .mpub path.
Never prints tokens or keys.

Usage:
    python -X utf8 -I discover_meb.py [--db PATH] [--json]
"""

import argparse
import glob
import json
import os
import sqlite3
import sys

DEFAULT_DB = os.path.join(
    os.environ.get("LOCALAPPDATA", ""), "Packages", "Meb", "MySqLiteData.sqlite"
)

COLUMNS = [
    "book_id", "book_name", "author", "publisher_name", "category_name",
    "file_type", "alter_file_type", "is_use_alter", "is_sample",
    "book_filesize", "alter_book_file_size", "page_count", "alter_page_count",
    "pack_size", "epub_chapter_count", "download_date", "buy_date",
    "content_type", "chapter_stat",
]


def open_ro(path):
    con = sqlite3.connect("file:" + path.replace("\\", "/") + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def book_dir(db_path, user_name, book_id):
    root = os.path.dirname(db_path)
    return os.path.join(root, "Books", user_name or "", str(book_id))


def parse_stats(raw):
    try:
        return json.loads(raw) if raw else []
    except Exception:
        return []


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    if not os.path.isfile(args.db):
        sys.exit("database not found: " + args.db)

    con = open_ro(args.db)
    rows = con.execute(
        "SELECT " + ", ".join(COLUMNS + ["user_name"]) + " FROM mybooks"
    ).fetchall()

    out = []
    for r in rows:
        d = {k: r[k] for k in COLUMNS}
        d["user_name"] = r["user_name"]
        d["chapter_stats"] = parse_stats(d.pop("chapter_stat", None))
        bdir = book_dir(args.db, d["user_name"], d["book_id"])
        # The app writes a zero-padded 10-digit name: 0000111117.mpub.
        padded = os.path.join(bdir, "%010d.mpub" % int(d["book_id"]))
        candidates = sorted(glob.glob(os.path.join(bdir, "*.mpub")))
        mpub = padded if os.path.isfile(padded) else (candidates[0] if candidates else None)
        d["book_dir"] = bdir
        d["mpub_path"] = mpub
        d["mpub_size"] = os.path.getsize(mpub) if mpub else None
        d["extracted_dir"] = os.path.join(bdir, str(d["book_id"])) if os.path.isdir(
            os.path.join(bdir, str(d["book_id"]))
        ) else None
        out.append(d)

    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return

    for d in out:
        print("=" * 60)
        print("%s  %s" % (d["book_id"], d["book_name"]))
        print("  author      :", d["author"])
        print("  publisher   :", d["publisher_name"])
        print("  category    :", d["category_name"])
        print("  file_type   :", d["file_type"], "| alter:", d["alter_file_type"],
              "| is_use_alter:", d["is_use_alter"])
        print("  chapters    :", d["epub_chapter_count"],
              "| stats:", [s.get("char_count") for s in d["chapter_stats"]])
        print("  downloaded  :", d["mpub_size"], "bytes" if d["mpub_path"] else "(missing)")
        print("  mpub        :", d["mpub_path"] or "-")
        print("  book dir    :", d["book_dir"])
        if d["extracted_dir"]:
            print("  extracted   :", d["extracted_dir"])


if __name__ == "__main__":
    main()