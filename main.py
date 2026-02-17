#!/usr/bin/env python3
"""
remove_watermark.py — Remove "SAMPLE" watermarks from PDF files.

Handles watermarks stored as:
  1. Text in page content streams
  2. Reusable XObject form overlays
  3. Annotations on pages
  4. AcroForm fields

Usage:
    python3 remove_watermark.py input.pdf output.pdf
    python3 remove_watermark.py input.pdf output.pdf --word "CONFIDENTIAL"
    python3 remove_watermark.py input.pdf output.pdf --word "SAMPLE" --verbose
"""

import re
import sys
import argparse
from pathlib import Path
import pikepdf


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def decode_stream(data: bytes) -> str:
    """Try to decode bytes as UTF-8, falling back to latin-1."""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def build_text_patterns(word: str) -> list[re.Pattern]:
    """
    Return compiled regex patterns that match the watermark word inside
    PDF content streams.  Covers common encodings:
      - plain:          (SAMPLE)
      - hex:            <53414d504c45>
      - spaced letters: (S A M P L E)
      - Tj / TJ        operators
    """
    w = re.escape(word)
    # Spaced-letter variant: S A M P L E
    spaced = r"\s+".join(list(word))
    hex_word = word.encode("latin-1").hex().upper()

    patterns = [
        # BT ... ET blocks that contain the word
        re.compile(
            r"BT\s.*?(?:\(" + w + r"\)|<" + hex_word + r">|"
            r"\(" + spaced + r"\)).*?ET",
            re.DOTALL | re.IGNORECASE,
        ),
        # Stand-alone Tj / TJ instructions that carry just the word
        re.compile(
            r"\(" + w + r"\)\s*Tj", re.IGNORECASE
        ),
        re.compile(
            r"\[.*?\(" + w + r"\).*?\]\s*TJ", re.IGNORECASE
        ),
        re.compile(
            r"<" + hex_word + r">\s*Tj", re.IGNORECASE
        ),
    ]
    return patterns


def scrub_content(raw: bytes, patterns: list[re.Pattern], verbose: bool = False) -> tuple[bytes, int]:
    """Remove watermark text from a decoded content-stream. Returns (new_bytes, hit_count)."""
    text = decode_stream(raw)
    hits = 0
    for pat in patterns:
        new_text, n = pat.subn("", text)
        if n:
            hits += n
            text = new_text
            if verbose:
                print(f"    ✓ Pattern '{pat.pattern[:60]}...' removed {n} match(es)")
    return text.encode("latin-1", errors="replace"), hits


# ---------------------------------------------------------------------------
# Core removal functions
# ---------------------------------------------------------------------------

def process_content_stream(
    obj: pikepdf.Object,
    patterns: list[re.Pattern],
    verbose: bool,
    label: str = "",
) -> int:
    """
    Decompress + scrub + recompress the /Contents stream of a page or XObject.
    Returns number of replacements made.
    """
    try:
        raw = obj.read_raw_bytes()
        # Decompress via pikepdf
        stream_obj = obj
    except AttributeError:
        return 0

    try:
        uncompressed = obj.read_bytes()  # decompressed
    except Exception:
        return 0

    cleaned, hits = scrub_content(uncompressed, patterns, verbose)
    if hits:
        obj.write(cleaned, filter=pikepdf.Name("/FlateDecode"))
        if verbose:
            print(f"  Scrubbed content stream on {label} ({hits} hit(s))")
    return hits


def remove_from_xobjects(page: pikepdf.Page, patterns: list[re.Pattern], verbose: bool) -> int:
    """Remove watermark from /XObject resources on a page."""
    hits = 0
    resources = page.obj.get("/Resources")
    if resources is None:
        return 0
    xobjects = resources.get("/XObject")
    if xobjects is None:
        return 0

    keys_to_delete = []
    for key in xobjects.keys():
        xobj = xobjects[key]
        subtype = xobj.get("/Subtype")
        if subtype == pikepdf.Name("/Form"):
            h = process_content_stream(xobj, patterns, verbose, label=f"XObject {key}")
            hits += h
            # If the whole XObject appears to exist solely for the watermark,
            # also check its /Name or contents length
            try:
                name_entry = str(xobj.get("/Name", ""))
                if re.search("|".join(p.pattern for p in patterns), name_entry, re.I):
                    keys_to_delete.append(key)
            except Exception:
                pass

    for key in keys_to_delete:
        if verbose:
            print(f"  Removing XObject resource key {key}")
        del xobjects[key]
        hits += 1

    return hits


def remove_from_annotations(page: pikepdf.Page, word: str, verbose: bool) -> int:
    """Remove annotations whose content matches the watermark word."""
    hits = 0
    annots = page.obj.get("/Annots")
    if annots is None:
        return 0

    keep = []
    word_lower = word.lower()
    for annot in annots:
        try:
            contents = str(annot.get("/Contents", "")).lower()
            subj     = str(annot.get("/Subj", "")).lower()
            t        = str(annot.get("/T", "")).lower()
            if word_lower in contents or word_lower in subj or word_lower in t:
                if verbose:
                    print(f"  Removing annotation containing '{word}'")
                hits += 1
                continue  # drop it
        except Exception:
            pass
        keep.append(annot)

    if hits:
        page.obj["/Annots"] = pikepdf.Array(keep)
    return hits


def remove_from_acroform(pdf: pikepdf.Pdf, word: str, verbose: bool) -> int:
    """Remove AcroForm fields whose value or name matches the watermark word."""
    hits = 0
    try:
        acroform = pdf.Root.get("/AcroForm")
        if acroform is None:
            return 0
        fields = acroform.get("/Fields")
        if fields is None:
            return 0
    except Exception:
        return 0

    word_lower = word.lower()
    keep = []
    for field in fields:
        try:
            v  = str(field.get("/V", "")).lower()
            tu = str(field.get("/TU", "")).lower()
            t  = str(field.get("/T", "")).lower()
            if word_lower in v or word_lower in tu or word_lower in t:
                if verbose:
                    print(f"  Removing AcroForm field containing '{word}'")
                hits += 1
                continue
        except Exception:
            pass
        keep.append(field)

    if hits:
        acroform["/Fields"] = pikepdf.Array(keep)
    return hits


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def remove_watermark(
    input_path: str,
    output_path: str,
    word: str = "SAMPLE",
    verbose: bool = False,
) -> None:
    input_path  = Path(input_path)
    output_path = Path(output_path)

    if not input_path.exists():
        print(f"ERROR: Input file not found: {input_path}", file=sys.stderr)
        sys.exit(1)

    print(f"Opening:  {input_path}")
    pdf = pikepdf.open(input_path)

    patterns = build_text_patterns(word)
    total_hits = 0

    print(f"Scanning {len(pdf.pages)} page(s) for '{word}' watermarks …")

    for page_num, page in enumerate(pdf.pages, start=1):
        page_hits = 0
        if verbose:
            print(f"\nPage {page_num}:")

        # 1. Direct page content stream(s)
        contents = page.obj.get("/Contents")
        if contents is not None:
            # Contents can be a single stream or an array of streams
            if isinstance(contents, pikepdf.Array):
                stream_list = list(contents)
            else:
                stream_list = [contents]

            for stream in stream_list:
                h = process_content_stream(stream, patterns, verbose, label=f"page {page_num}")
                page_hits += h
        else:
            if verbose:
                print(f"  No /Contents on page {page_num}")

        # 2. XObject form resources
        page_hits += remove_from_xobjects(page, patterns, verbose)

        # 3. Annotations
        page_hits += remove_from_annotations(page, word, verbose)

        if page_hits and not verbose:
            print(f"  Page {page_num}: removed {page_hits} watermark element(s)")
        total_hits += page_hits

    # 4. AcroForm (document-level)
    total_hits += remove_from_acroform(pdf, word, verbose)

    if total_hits == 0:
        print(
            f"\nNo '{word}' watermarks found via text-stream scanning.\n"
            "Note: Watermarks that are rasterised images cannot be removed by this script."
        )
    else:
        print(f"\nTotal watermark elements removed: {total_hits}")

    print(f"Saving:   {output_path}")
    pdf.save(output_path)
    print("Done.")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Remove a text watermark (default: 'SAMPLE') from a PDF file.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("input",  help="Path to the input PDF")
    parser.add_argument("output", help="Path for the cleaned output PDF")
    parser.add_argument(
        "--word", "-w",
        default="SAMPLE",
        help="Watermark word to remove (default: SAMPLE)",
    )
    parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="Print detailed info about each match",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    remove_watermark(
        input_path=args.input,
        output_path=args.output,
        word=args.word,
        verbose=args.verbose,
    )