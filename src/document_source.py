from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import date, datetime
from io import BytesIO
from pathlib import Path
from urllib.parse import urljoin, urlparse
from zipfile import BadZipFile, ZipFile

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from src.config import SOURCE_PAGE_URL, SOURCE_PRINT_URL

MIRROR_PAGE = 'https://docs.dtkt.ua/doc/z0380-25'
IPLEX_PAGE = 'https://iplex.com.ua/doc.php?code=z0380-25'
MIN_CURRENT_EDITION = date(2026, 11, 13)
MIN_SUPPORTED_EDITION = date(2026, 8, 21)
REGIONAL_GROUPS = (
    ('дніпропетровська', 'донецька', 'запорізька', 'київська'),
    ('луганська', 'миколаївська', 'одеська', 'сумська'),
    ('харківська', 'херсонська', 'чернігівська', 'крим'),
)
ALLOWED_HOSTS = {'zakon.rada.gov.ua', 'docs.dtkt.ua', 'api-cf.dtkt.ua', 'dodatok.iplex.com.ua'}


@dataclass(frozen=True)
class SourceDocument:
    content: bytes
    file_hash: str
    source_file_url: str
    source_page_url: str
    edition_date: date | None
    additional_parts: tuple[bytes, ...] = ()

    @property
    def parts(self) -> tuple[bytes, ...]:
        return (self.content, *self.additional_parts)


def build_http_session() -> requests.Session:
    retry = Retry(total=2, connect=2, read=2, backoff_factor=1.2,
                  status_forcelist=(429, 500, 502, 503, 504),
                  allowed_methods=frozenset({'GET'}), respect_retry_after_header=True)
    session = requests.Session()
    adapter = HTTPAdapter(max_retries=retry)
    session.mount('https://', adapter)
    session.headers.update({'User-Agent': 'TerritoriesMonitor/2.1 (+https://github.com/arsenyefremov25-maker/territories-monitor)',
                            'Accept-Language': 'uk-UA,uk;q=0.9,en;q=0.6'})
    return session


def sha256_bytes(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _parse_ukrainian_date(value: str) -> date | None:
    for fmt in ('%d.%m.%Y', '%Y-%m-%d'):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


def extract_edition_date(html: str) -> date | None:
    text = BeautifulSoup(html, 'html.parser').get_text(' ', strip=True)
    for pattern in (r'поточна\s+редакція\s*[—–-]?\s*редакція\s+від\s+(\d{2}\.\d{2}\.\d{4})',
                    r'поточна\s+редакція\s*[—–-]?\s*(\d{2}\.\d{2}\.\d{4})',
                    r'редакція\s+від\s+(\d{2}\.\d{2}\.\d{4})',
                    r'редакція\s+документа:\s*(\d{2}\.\d{2}\.\d{4})'):
        match = re.search(pattern, text, re.I)
        if match:
            return _parse_ukrainian_date(match.group(1))
    return None


def _is_challenge(html: str) -> bool:
    lowered = html.lower()
    return '380/43786' not in lowered and any(x in lowered for x in (
        "verify that you're not a robot", 'javascript is disabled', 'captcha',
        'checking your browser', 'access denied', 'перевірка браузера'))


def _get(session, url, timeout):
    response = session.get(url, timeout=timeout)
    response.raise_for_status()
    return response


def _check_docx(content: bytes) -> None:
    try:
        with ZipFile(BytesIO(content)) as archive:
            if not {'word/document.xml', '[Content_Types].xml'} <= set(archive.namelist()):
                raise ValueError('Відсутні обов’язкові компоненти DOCX')
    except (BadZipFile, ValueError) as exc:
        raise RuntimeError('Завантажений файл не є коректним DOCX') from exc


def _regional_links(html: str, base_url: str) -> list[str]:
    groups = [set() for _ in REGIONAL_GROUPS]
    for a in BeautifulSoup(html, 'html.parser').find_all('a', href=True):
        label = a.get_text(' ', strip=True).lower()
        for i, group in enumerate(REGIONAL_GROUPS):
            if all(name in label for name in group):
                url = urljoin(base_url, str(a['href']))
                if urlparse(url).hostname in ALLOWED_HOSTS:
                    groups[i].add(url)
    if any(len(group) != 1 for group in groups):
        raise RuntimeError('Не знайдено однозначно всі три регіональні частини Переліку')
    urls = [next(iter(group)) for group in groups]
    if len(set(urls)) != 3:
        raise RuntimeError('Посилання на регіональні частини повторюються')
    return urls


def _revision_links(html: str) -> dict[date, str]:
    revisions = {}
    for a in BeautifulSoup(html, 'html.parser').find_all('a', href=True):
        match = re.match(r'(\d{2}\.\d{2}\.\d{4})\s+внесення змін', a.get_text(' ', strip=True), re.I)
        if match:
            day = _parse_ukrainian_date(match.group(1))
            url = urljoin(MIRROR_PAGE, str(a['href']))
            if day and day <= date.today() and urlparse(url).hostname == 'docs.dtkt.ua':
                revisions[day] = url
    if not revisions:
        raise RuntimeError('Резервний каталог не містить дат редакцій')
    return revisions


def _mirror_catalog(session, timeout):
    html = _get(session, MIRROR_PAGE, timeout).text
    revisions = _revision_links(html)
    current = max(revisions)
    if current < MIN_CURRENT_EDITION:
        raise RuntimeError(f'Резервний каталог застарів: {current}')
    # The two publicly available catalogues must agree before using the mirror.
    other = extract_edition_date(_get(session, IPLEX_PAGE, timeout).text)
    if other != current:
        raise RuntimeError(f'Не підтверджено актуальність: Дебет-Кредит {current}, ipLex {other}')
    return current, revisions, html


def available_revisions(timeout: int = 60) -> list[date]:
    with build_http_session() as session:
        _, revisions, _ = _mirror_catalog(session, timeout)
        return sorted(d for d in revisions if d >= MIN_SUPPORTED_EDITION)


def _download_part(session, url, timeout):
    seen = set()
    for _ in range(5):
        parsed = urlparse(url)
        if parsed.scheme != 'https' or parsed.hostname not in ALLOWED_HOSTS or url in seen:
            raise RuntimeError(f'Непідтримуване або циклічне посилання: {url}')
        seen.add(url)
        response = _get(session, url, timeout)
        actual = getattr(response, 'url', None) or url
        if urlparse(actual).hostname not in ALLOWED_HOSTS:
            raise RuntimeError(f'Неочікуване перенаправлення: {actual}')
        if response.content.startswith(b'PK'):
            _check_docx(response.content)
            return response.content, actual
        candidates = set()
        for a in BeautifulSoup(response.text, 'html.parser').find_all('a', href=True):
            href = urljoin(actual, str(a['href']))
            host = urlparse(href).hostname
            if host in ALLOWED_HOSTS and href not in seen and (
                    '.docx' in href.lower() or
                    (host == 'api-cf.dtkt.ua' and '/documents/download/' in href) or
                    (host == 'dodatok.iplex.com.ua' and 'завантажити' in a.get_text(' ', strip=True).lower())):
                candidates.add(href)
        if len(candidates) != 1:
            raise RuntimeError(f'Не знайдено однозначного DOCX: {actual}')
        url = next(iter(candidates))
    raise RuntimeError('Забагато переходів під час завантаження DOCX')


def _build_source(session, urls, page, edition, timeout):
    if len(urls) != 3:
        raise RuntimeError('Очікуються всі три регіональні частини')
    parts, actual_urls = [], []
    for url in urls:
        content, actual = _download_part(session, url, timeout)
        parts.append(content)
        actual_urls.append(actual)
    hashes = [sha256_bytes(p) for p in parts]
    if len(set(hashes)) != 3:
        raise RuntimeError('Завантажені частини документа дублюються')
    digest = sha256_bytes('|'.join(hashes).encode('ascii'))
    return SourceDocument(parts[0], digest, ' | '.join(actual_urls), page, edition, tuple(parts[1:]))


def download_current_document(timeout: int = 60, revision_date: date | None = None) -> SourceDocument:
    errors = []
    with build_http_session() as session:
        # Try the official consolidated text first. Never accept just one part.
        if revision_date is None:
            for page in (SOURCE_PRINT_URL, SOURCE_PAGE_URL):
                try:
                    html = _get(session, page, timeout).text
                    if _is_challenge(html):
                        raise RuntimeError('Сторінка перевірки доступу замість нормативного акта')
                    edition = extract_edition_date(html)
                    if edition is None or not MIN_CURRENT_EDITION <= edition <= date.today():
                        raise RuntimeError('Не підтверджено дату актуальної редакції')
                    return _build_source(session, _regional_links(html, page), page, edition, timeout)
                except (requests.RequestException, RuntimeError, ValueError) as exc:
                    errors.append(f'{page}: {exc}')
        try:
            current, revisions, html = _mirror_catalog(session, timeout)
            edition = revision_date or current
            if edition < MIN_SUPPORTED_EDITION or edition not in revisions:
                raise RuntimeError(f'Редакція {edition} не знайдена або не підтримується')
            page = MIRROR_PAGE if edition == current else revisions[edition]
            if edition != current:
                html = _get(session, page, timeout).text
            print(f'Резервне джерело: {page}; редакція {edition}; три частини')
            return _build_source(session, _regional_links(html, page), page, edition, timeout)
        except (requests.RequestException, RuntimeError, ValueError) as exc:
            errors.append(f'{MIRROR_PAGE}: {exc}')
    raise RuntimeError('Не вдалося отримати повний актуальний Перелік. ' + ' | '.join(errors))


def load_local_document(path: str | Path, edition_date: date | None = None) -> SourceDocument:
    file_path = Path(path)
    content = file_path.read_bytes()
    _check_docx(content)
    return SourceDocument(content, sha256_bytes(content), file_path.resolve().as_uri(), SOURCE_PAGE_URL, edition_date)
