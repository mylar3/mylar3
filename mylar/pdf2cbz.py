"""Convert a PDF comic into a CBZ (a zip of page images), so it can be tagged and read like any other comic.

Most comic PDFs are scans: each page is one full-page image. Those images are copied into the CBZ as they
are, so nothing is lost. A page that isn't a single plain image (text, vector art, several image strips, a
rotated page, an image with a transparency mask or in CMYK) is rendered at RENDER_DPI instead.

Needs PyMuPDF (pip install pymupdf). available() says whether it is installed.
"""
import os
import zipfile

RENDER_DPI = 300
JPEG_QUALITY = 92
# the image must cover at least this much of the page to be the page
FULL_PAGE = 0.95


def available():
    try:
        import pymupdf  # noqa: F401
        return True
    except ImportError:
        return False


def _page_image(doc, page):
    """The page's own image as (bytes, extension), or None when the page has to be rendered."""
    if page.rotation or page.get_text().strip():
        return None
    images = page.get_images(full=True)
    if len(images) != 1:
        return None
    xref, smask = images[0][0], images[0][1]
    if smask:
        return None
    info = doc.extract_image(xref)
    if not info or info.get('ext') not in ('jpeg', 'jpg', 'png') or info.get('colorspace', 3) not in (1, 3):
        return None
    rects = page.get_image_rects(xref)
    page_area = abs(page.rect)
    if len(rects) != 1 or page_area == 0 or abs(rects[0] & page.rect) / page_area < FULL_PAGE:
        return None
    return info['image'], 'jpg' if info['ext'] in ('jpeg', 'jpg') else 'png'


def convert(pdf_path, cbz_path):
    """Write cbz_path from pdf_path. Returns (pages copied as they were, pages rendered).
    Raises ValueError for a PDF that can't be converted (encrypted, or no pages)."""
    import pymupdf
    doc = pymupdf.open(pdf_path)
    try:
        if doc.needs_pass:
            raise ValueError('%s is password protected' % os.path.basename(pdf_path))
        if doc.page_count == 0:
            raise ValueError('%s has no pages' % os.path.basename(pdf_path))
        stem = os.path.splitext(os.path.basename(cbz_path))[0]
        digits = max(3, len(str(doc.page_count)))
        copied = rendered = 0
        tmp = cbz_path + '.part'
        try:
            # images are already compressed - store them as they are
            with zipfile.ZipFile(tmp, 'w', zipfile.ZIP_STORED) as zf:
                for number, page in enumerate(doc):
                    found = _page_image(doc, page)
                    if found is None:
                        pix = page.get_pixmap(dpi=RENDER_DPI)
                        found = pix.tobytes(output='jpg', jpg_quality=JPEG_QUALITY), 'jpg'
                        rendered += 1
                    else:
                        copied += 1
                    data, ext = found
                    zf.writestr('%s %s.%s' % (stem, str(number).zfill(digits), ext), data)
            os.replace(tmp, cbz_path)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
        return copied, rendered
    finally:
        doc.close()
