from types import SimpleNamespace

from ingest import ocr_missing_text as ocr


def test_ocr_threshold_can_stop_reading_after_enough_native_text(tmp_path, monkeypatch):
    pdf = tmp_path / "example.pdf"
    pdf.write_bytes(b"test")
    calls = []

    def extract():
        calls.append(1)
        return "   example   "

    pages = [SimpleNamespace(extract_text=extract)] * 4
    reader = SimpleNamespace(is_encrypted=False, pages=pages)
    monkeypatch.setattr(ocr.pypdf, "PdfReader", lambda _: reader)
    assert ocr.extractable_text_chars(pdf, stop_at=14) == 14
    assert len(calls) == 2
    calls.clear()
    assert ocr.extractable_text_chars(pdf) == 28
    assert len(calls) == 4
