"""停写维护窗口中的旧库备份；manifest 记录实际 schema，不假定新应用表已存在。"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess


def run(args: list[str]) -> bytes:
    return subprocess.run(args, check=True, capture_output=True).stdout


def identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def query(container: str, sql: str, database: str) -> bytes:
    return subprocess.run(
        ['docker', 'exec', '-i', container, 'sh', '-ec',
         'exec psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$1" -At',
         'sh', database],
        input=sql.encode(), check=True, capture_output=True).stdout


def inventory(container: str, database: str, columns: dict[str, list[str]] | None = None) -> dict:
    if columns is None:
        columns = json.loads(query(container, "SELECT json_object_agg(table_name, cols) FROM "
            "(SELECT table_name, json_agg(column_name ORDER BY ordinal_position) cols "
            "FROM information_schema.columns WHERE table_schema='public' "
            "GROUP BY table_name) t;", database))
    tables = {}
    for table, names in sorted(columns.items()):
        projected = ','.join(identifier(name) for name in names)
        # 排序完整旧列投影；不输出任何业务行或密文内容。
        data = query(container, f"COPY (SELECT row_to_json(t)::text FROM "
            f"(SELECT {projected} FROM public.{identifier(table)}) t "
            "ORDER BY row_to_json(t)::text COLLATE \"C\") TO STDOUT;", database)
        count = int(query(container, f'SELECT count(*) FROM public.{identifier(table)};', database))
        tables[table] = {'columns': names, 'rows': count,
                         'sha256': hashlib.sha256(data).hexdigest()}
    return {'revision': query(container, 'SELECT version_num FROM alembic_version;', database).decode().strip(),
            'tables': tables}


def snapshot(args) -> dict:
    root = Path(args.output).resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    dump = root / 'ekc.dump'
    with dump.open('xb') as handle:
        subprocess.run(['docker', 'exec', args.container, 'sh', '-ec',
            'exec pg_dump -U "$POSTGRES_USER" -d "$1" -Fc', 'sh', args.database],
            stdout=handle, stderr=subprocess.PIPE, check=True)
    original = inventory(args.container, args.database)
    archive_script = Path(__file__).resolve().parents[2] / 'infra/scripts/archive_uploads.py'
    with (root / 'uploads.tar').open('xb') as handle:
        uploads = subprocess.run(['docker', 'run', '--rm', '--network', 'none',
            '--security-opt', 'no-new-privileges:true', '--cap-drop', 'ALL',
            '--entrypoint', 'python', '-v', f'{args.uploads_volume}:/source:ro',
            '-v', f'{archive_script}:/archive_uploads.py:ro', args.image,
            '/archive_uploads.py', '--source', '/source', '--archive', '-', '--manifest', '-'],
            stdout=handle, stderr=subprocess.PIPE, check=True)
    files = json.loads(uploads.stderr)
    payload = {'schema_version': 1, 'kind': 'preupgrade_actual_schema',
        'created_at': datetime.now(timezone.utc).isoformat(),
        'requires_quiesced_writers': True, 'database_name': args.database, 'database': original, 'uploads': files,
        'artifacts': {name: hashlib.sha256((root / name).read_bytes()).hexdigest()
                      for name in ('ekc.dump', 'uploads.tar')}}
    (root / 'preupgrade-manifest.json').write_text(json.dumps(payload, ensure_ascii=False,
                                                            indent=2) + '\n')
    for path in root.iterdir():
        path.chmod(0o600)
    return payload


def main() -> None:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--container', required=True)
    parser.add_argument('--database', required=True)
    parser.add_argument('--output', required=True)
    parser.add_argument('--uploads-volume')
    parser.add_argument('--image')
    parser.add_argument('--compare-manifest')
    args = parser.parse_args()
    if args.compare_manifest:
        expected = json.loads(Path(args.compare_manifest).read_text())['database']
        actual = inventory(args.container, args.database,
                           {name: row['columns'] for name, row in expected['tables'].items()})
        changed = [name for name, row in actual['tables'].items()
                   if name != 'alembic_version' and row != expected['tables'][name]]
        result = {'status': 'verified' if not changed else 'data_changed',
                  'original_revision': expected['revision'], 'actual_revision': actual['revision'],
                  'checked_tables': len(actual['tables']) - 1, 'changed_tables': changed,
                  'tables': actual['tables']}
        Path(args.output).write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
        if changed:
            raise SystemExit('旧列数据变化：' + ','.join(changed))
    else:
        if not args.uploads_volume or not args.image:
            parser.error('备份要求 --uploads-volume 和 --image')
        result = snapshot(args)
    print(json.dumps({'revision': result.get('database', {}).get('revision',
                      result.get('actual_revision')), 'output': args.output}, ensure_ascii=False))


if __name__ == '__main__':
    main()
