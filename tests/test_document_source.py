from datetime import date
from io import BytesIO
from zipfile import ZipFile
from types import SimpleNamespace

import pytest
import requests
from docx import Document

from src import document_source as ds

HTML = '''<a href="/doc/z0380-25F65">Дніпропетровська, Донецька, Запорізька, Київська області</a>
<a href="/doc/z0380-25F66">Луганська, Миколаївська, Одеська, Сумська області</a>
<a href="/doc/z0380-25F69">Харківська, Херсонська, Чернігівська області, Автономна Республіка Крим</a>'''
REVISIONS = '''<a href="/doc/1244.545.21">13.11.2026 внесення змін (наказ)</a>
<a href="/doc/1244.545.20">16.10.2026 внесення змін (наказ)</a>'''


def docx(marker):
    out = BytesIO()
    doc = Document()
    doc.add_paragraph(marker)
    doc.save(out)
    return out.getvalue()


def test_requires_all_three_parts():
    urls = ds._regional_links(HTML, ds.MIRROR_PAGE)
    assert [u.rsplit('/', 1)[-1] for u in urls] == ['z0380-25F65', 'z0380-25F66', 'z0380-25F69']
    with pytest.raises(RuntimeError):
        ds._regional_links(HTML.splitlines()[0], ds.MIRROR_PAGE)
    with pytest.raises(RuntimeError):
        ds._regional_links(HTML.replace('F66', 'F65'), ds.MIRROR_PAGE)


def test_date_and_challenge():
    assert ds.extract_edition_date('Редакція документа: 13.11.2026 внесення змін') == date(2026,11,13)
    assert ds._is_challenge("Verify that you're not a robot")
    with pytest.raises(RuntimeError):
        ds._check_docx(b'<html>Forbidden</html>')
    out = BytesIO()
    with ZipFile(out, 'w') as z:
        z.writestr('word/document.xml', 'x')
    with pytest.raises(RuntimeError):
        ds._check_docx(out.getvalue())


def test_three_hop_download(monkeypatch):
    part = 'https://docs.dtkt.ua/doc/z0380-25F65'
    landing = 'https://api-cf.dtkt.ua/documents/download/htm/1244.4354.1'
    direct = 'https://dodatok.iplex.com.ua/?f=z0380-25F65.docx'
    content = docx('test')
    responses = {part: SimpleNamespace(content=b'html', text=f'<a href="{landing}">Завантажити документ</a>', url=part),
                 landing: SimpleNamespace(content=b'html', text=f'<a href="{direct}">Завантажити на пристрій</a>', url=landing),
                 direct: SimpleNamespace(content=content, text='', url=direct)}
    monkeypatch.setattr(ds, '_get', lambda session, url, timeout: responses[url])
    assert ds._download_part(None, part, 1) == (content, direct)


def test_bundle_and_duplicate(monkeypatch):
    urls = ds._regional_links(HTML, ds.MIRROR_PAGE)
    parts = {url: docx(url) for url in urls}
    monkeypatch.setattr(ds, '_download_part', lambda session, url, timeout: (parts[url], url))
    result = ds._build_source(None, urls, ds.MIRROR_PAGE, date(2026,11,13), 1)
    assert len(result.parts) == 3
    assert result.file_hash == ds._build_source(None, urls, ds.MIRROR_PAGE, date(2026,11,13), 1).file_hash
    monkeypatch.setattr(ds, '_download_part', lambda *args: (parts[urls[0]], urls[0]))
    with pytest.raises(RuntimeError, match='дублюються'):
        ds._build_source(None, urls, ds.MIRROR_PAGE, date(2026,11,13), 1)


def test_catalogue_agreement(monkeypatch):
    class Today(date):
        @classmethod
        def today(cls):
            return cls(2026,12,13)
    monkeypatch.setattr(ds, 'date', Today)
    monkeypatch.setattr(ds, '_get', lambda session, url, timeout: SimpleNamespace(text=REVISIONS+HTML if url==ds.MIRROR_PAGE else 'Редакція документа: 13.11.2026'))
    latest, revisions, _ = ds._mirror_catalog(None, 1)
    assert latest == date(2026,11,13)
    assert revisions[date(2026,10,16)].endswith('.20')
    monkeypatch.setattr(ds, '_get', lambda session, url, timeout: SimpleNamespace(text=REVISIONS+HTML if url==ds.MIRROR_PAGE else 'Редакція документа: 16.10.2026'))
    with pytest.raises(RuntimeError, match='актуальність'):
        ds._mirror_catalog(None, 1)


def test_official_403_falls_back(monkeypatch):
    class Today(date):
        @classmethod
        def today(cls):
            return cls(2026,12,13)
    monkeypatch.setattr(ds, 'date', Today)
    def get(session, url, timeout):
        if url in (ds.SOURCE_PAGE_URL, ds.SOURCE_PRINT_URL):
            raise requests.HTTPError('403 Forbidden')
        return SimpleNamespace(text=REVISIONS+HTML if url==ds.MIRROR_PAGE else 'Редакція документа: 13.11.2026')
    monkeypatch.setattr(ds, '_get', get)
    urls = ds._regional_links(HTML, ds.MIRROR_PAGE)
    parts = {url: docx(url) for url in urls}
    monkeypatch.setattr(ds, '_download_part', lambda session, url, timeout: (parts[url], url))
    source = ds.download_current_document(1)
    assert source.edition_date == date(2026,11,13)
    assert source.source_page_url == ds.MIRROR_PAGE
    assert len(source.parts) == 3
