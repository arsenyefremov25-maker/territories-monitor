from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path

import pandas as pd

from src.config import load_settings
from src.database import TerritoryRepository, create_database_engine
from src.document_source import (MIN_SUPPORTED_EDITION, REGIONAL_GROUPS, available_revisions,
                                 download_current_document, load_local_document)
from src.parser import extract_rows
from src.validation import validate_snapshot


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='Завантаження та збереження актуального переліку територій.')
    parser.add_argument('--file', help='Локальний повний DOCX замість завантаження з сайту.')
    parser.add_argument('--edition-date', help='Дата редакції локального DOCX YYYY-MM-DD.')
    parser.add_argument('--revision-date', help='Архівна редакція YYYY-MM-DD.')
    parser.add_argument('--catch-up', action='store_true', help='Завантажити пропущені редакції послідовно.')
    parser.add_argument('--dry-run', action='store_true', help='Перевірити без запису в базу.')
    parser.add_argument('--output', default='artifacts/territories_preview.csv')
    parser.add_argument('--allow-large-drop', action='store_true', help='Дозволити значне скорочення після ручної перевірки.')
    return parser.parse_args()


def write_github_summary(lines: list[str]) -> None:
    summary_path = os.getenv('GITHUB_STEP_SUMMARY')
    if summary_path:
        with open(summary_path, 'a', encoding='utf-8') as summary:
            summary.write('\n'.join(lines) + '\n')


def check_regional_coverage(frames):
    if len(frames) != 3:
        raise ValueError('Очікуються три регіональні частини')
    for i, (frame, group) in enumerate(zip(frames, REGIONAL_GROUPS), 1):
        names = ' | '.join(frame['oblast'].dropna().astype(str).str.lower().unique())
        missing = [region for region in group if region not in names]
        if missing:
            raise ValueError(f'Частина {i}: відсутні очікувані регіони: {", ".join(missing)}')


def process_source(source, args, settings, repository, previous_count=None, output=None):
    print(f'Джерело: {source.source_file_url}')
    print(f'Дата редакції: {source.edition_date}; SHA-256: {source.file_hash}')
    latest = repository.latest_document() if repository else None
    if not args.dry_run:
        if source.edition_date is None:
            raise ValueError('Дата редакції невідома; запис заблоковано')
        if latest and latest.get('edition_date') and source.edition_date < latest['edition_date']:
            raise ValueError('Редакція старіша за останню у базі; запис заблоковано')
        existing = repository.find_document_by_hash(source.file_hash)
        if existing:
            print('Цю редакцію вже завантажено; запис пропущено.')
            write_github_summary([f'Редакція {source.edition_date}: документ уже є в базі.'])
            return int(existing['row_count'])
    if previous_count is None and latest:
        previous_count = int(latest['row_count'])
    print('2/4 Розбір DOCX...')
    frames = [extract_rows(part) for part in source.parts]
    if len(frames) > 1:
        check_regional_coverage(frames)
    frame = pd.concat(frames, ignore_index=True)
    print(f'Опрацьовано частин: {len(frames)}; записів: {len(frame)}')
    print('3/4 Перевірка якості...')
    report = validate_snapshot(frame, min_rows=settings.min_rows,
                               previous_row_count=previous_count,
                               min_previous_ratio=settings.min_previous_ratio,
                               allow_large_drop=args.allow_large_drop)
    print(json.dumps(report.metrics, ensure_ascii=False, indent=2, default=str))
    for warning in report.warnings:
        print(f'WARNING: {warning}')
    report.raise_for_errors()
    if args.dry_run:
        path = Path(output or args.output)
        path.parent.mkdir(parents=True, exist_ok=True)
        frame.to_csv(path, index=False, encoding='utf-8-sig')
        write_github_summary([f'Редакція {source.edition_date}: перевірено {len(frame)} записів, без запису в базу.'])
        print(f'Dry-run: {path}')
        return len(frame)
    print('4/4 Транзакційний запис у базу...')
    result = repository.save_snapshot(source, frame)
    print(f'Готово: document_id={result.document_id}, rows={result.row_count}, changes={result.changes_count}, skipped={result.skipped}')
    write_github_summary([f'## Редакція {source.edition_date}', f'- Записів: **{result.row_count}**',
                          f'- Змін: **{result.changes_count}**', f'- Document ID: `{result.document_id}`',
                          f'- SHA-256: `{source.file_hash}`', f'- Джерело: {source.source_page_url}'])
    return result.row_count


def main() -> int:
    args = parse_args()
    settings = load_settings(require_database=not args.dry_run)
    if sum(bool(x) for x in (args.file, args.revision_date, args.catch_up)) > 1:
        raise ValueError('--file, --revision-date та --catch-up взаємовиключні')
    if args.edition_date and not args.file:
        raise ValueError('--edition-date використовується лише з --file')
    edition = datetime.strptime(args.edition_date, '%Y-%m-%d').date() if args.edition_date else None
    revision = datetime.strptime(args.revision_date, '%Y-%m-%d').date() if args.revision_date else None
    repository = TerritoryRepository(create_database_engine(settings.database_url)) if settings.database_url else None
    if args.catch_up:
        latest = repository.latest_document() if repository else None
        last_date = latest.get('edition_date') if latest else None
        if latest and (not last_date or last_date < MIN_SUPPORTED_EDITION):
            raise ValueError('Остання редакція в базі невідома або старіша за підтримувану історію. Потрібна ручна перевірка.')
        revisions = available_revisions(settings.request_timeout_seconds)
        if last_date and last_date > revisions[-1]:
            raise ValueError('Каталог відстає від останньої редакції в базі')
        pending = [d for d in revisions if d > last_date] if last_date else [revisions[-1]]
        if not pending:
            # Still fetch and validate the newest version; verify actual content.
            pending = [revisions[-1]]
        print(f'Редакції для перевірки: {pending}')
        count = None
        for day in pending:
            print(f'1/4 Отримання документа {day}...')
            source = download_current_document(settings.request_timeout_seconds, revision_date=day)
            output = str(Path(args.output).with_name(f'territories_{day}.csv')) if len(pending) > 1 else args.output
            count = process_source(source, args, settings, repository, count, output)
    else:
        print('1/4 Отримання документа...')
        source = load_local_document(args.file, edition) if args.file else download_current_document(settings.request_timeout_seconds, revision_date=revision)
        process_source(source, args, settings, repository)
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        write_github_summary(['## Оновлення переліку територій — помилка', f'```text\n{exc}\n```'])
        raise
