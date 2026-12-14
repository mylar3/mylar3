"""PDF to CBZ conversion (mylar/pdf2cbz.py) and its use when tagging (mylar/cmtagmylar.py)."""
import io
import os
import zipfile

import pytest

import mylar
from mylar import cmtagmylar, pdf2cbz

pymupdf = pytest.importorskip('pymupdf')


def _jpeg(colour=(200, 40, 40), size=(400, 600)):
    from PIL import Image
    buf = io.BytesIO()
    Image.new('RGB', size, colour).save(buf, 'JPEG', quality=90)
    return buf.getvalue()


def make_pdf(path, pages):
    """pages: a list of ('scan', jpeg bytes) - a page that is one full-page image - or ('text', words)."""
    doc = pymupdf.open()
    for kind, value in pages:
        page = doc.new_page(width=400, height=600)
        if kind == 'scan':
            page.insert_image(page.rect, stream=value)
        else:
            page.insert_text((50, 100), value)
    doc.save(str(path))
    return path


@pytest.mark.unit
def test_scanned_pages_are_copied_unchanged(tmp_path):
    scans = [_jpeg((200, 40, 40)), _jpeg((40, 200, 40)), _jpeg((40, 40, 200))]
    pdf = make_pdf(tmp_path / 'Action Comics 020 (2013).pdf', [('scan', s) for s in scans])
    cbz = tmp_path / 'Action Comics 020 (2013).cbz'
    assert pdf2cbz.convert(str(pdf), str(cbz)) == (3, 0)
    with zipfile.ZipFile(cbz) as z:
        assert z.namelist() == ['Action Comics 020 (2013) 000.jpg', 'Action Comics 020 (2013) 001.jpg',
                                'Action Comics 020 (2013) 002.jpg']
        assert [z.read(n) for n in z.namelist()] == scans          # the scans themselves, not re-encoded


@pytest.mark.unit
def test_pages_that_are_not_one_image_are_rendered(tmp_path):
    pdf = make_pdf(tmp_path / 'mixed.pdf', [('scan', _jpeg()), ('text', 'Letters page')])
    cbz = tmp_path / 'mixed.cbz'
    assert pdf2cbz.convert(str(pdf), str(cbz)) == (1, 1)
    with zipfile.ZipFile(cbz) as z:
        from PIL import Image
        rendered = Image.open(io.BytesIO(z.read('mixed 001.jpg')))
        assert rendered.size == (round(400 * 300 / 72), round(600 * 300 / 72))   # rendered at 300 dpi


@pytest.mark.unit
def test_unreadable_pdf_leaves_no_partial_cbz(tmp_path):
    bad = tmp_path / 'bad.pdf'
    bad.write_bytes(b'%PDF-1.4 truncated')
    with pytest.raises(Exception):
        pdf2cbz.convert(str(bad), str(tmp_path / 'bad.cbz'))
    assert sorted(os.listdir(tmp_path)) == ['bad.pdf']


def _tagging_config(tmp_path, monkeypatch):
    from tests.test_cmtagmylar import make_config
    monkeypatch.setattr(mylar, 'CONFIG', make_config(tmp_path, CBR2CBZ_ONLY=True), raising=False)
    monkeypatch.setattr(mylar, 'CMTAGGER_PATH', str(tmp_path), raising=False)
    monkeypatch.setattr(cmtagmylar, 'ct_check_version', lambda cmd: 'ComicTagger 1.6')
    calls = []
    monkeypatch.setattr(cmtagmylar, 'run_ct', lambda cmd, module, redact: calls.append(cmd) or ({'status': 'success'}, '', ''))
    return calls


@pytest.mark.unit
def test_pdf_is_converted_to_cbz_for_tagging(tmp_path, monkeypatch):
    calls = _tagging_config(tmp_path, monkeypatch)
    pdf = make_pdf(tmp_path / 'Action Comics 020 (2013).pdf', [('scan', _jpeg()), ('scan', _jpeg())])
    out = cmtagmylar.run(str(tmp_path), issueid='400116', filename=str(pdf))
    assert out.endswith('.cbz') and os.path.dirname(out).startswith(str(tmp_path / 'cache'))
    assert os.path.basename(out) == 'Action Comics 020 (2013).cbz'
    assert len(zipfile.ZipFile(out).namelist()) == 2
    assert calls[0][-1] == out                     # ComicTagger is given the cbz, not the PDF
    assert pdf.exists()                            # the original is left for post-processing to tidy up


@pytest.mark.unit
def test_pdf_that_cannot_be_converted_is_filed_as_it_is(tmp_path, monkeypatch):
    _tagging_config(tmp_path, monkeypatch)
    bad = tmp_path / 'Action Comics 020 (2013).pdf'
    bad.write_bytes(b'%PDF-1.4 truncated')
    assert cmtagmylar.run(str(tmp_path), issueid='400116', filename=str(bad)) == str(bad)
    assert os.listdir(tmp_path / 'cache') == []


@pytest.mark.unit
def test_pdf_is_filed_as_it_is_without_pymupdf(tmp_path, monkeypatch):
    _tagging_config(tmp_path, monkeypatch)
    monkeypatch.setattr(pdf2cbz, 'available', lambda: False)
    pdf = make_pdf(tmp_path / 'Action Comics 020 (2013).pdf', [('scan', _jpeg())])
    assert cmtagmylar.run(str(tmp_path), issueid='400116', filename=str(pdf)) == str(pdf)
