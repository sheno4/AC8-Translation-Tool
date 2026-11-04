"""Refresh bundled catalogs from the eight independently verified DAT exports.

This reads only the game and writes tool data; it never installs a patch.
The preceding extraction report must verify the PAK indexes and DAT entries.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tool'))
import ac8tool
from ac8resourcecompat import _footer


def write_json(path, value):
    path.write_bytes((json.dumps(value, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))


def refresh(workspace, game):
    workspace, game = Path(workspace).resolve(), Path(game).resolve()
    report = json.loads((workspace / 'update-comparison.json').read_text(encoding='utf-8'))
    evidence = json.loads((workspace / 'decoded/complete-slot-mapping-evidence.json').read_text(encoding='utf-8'))
    if (not report['ok'] or not report['archive_indexes_self_verified']
            or report['differing_archive_occurrences']
            or not evidence['all_old_slots_mapped']
            or not evidence['all_key_alias_sets_preserved']):
        raise ValueError('新版提取或全槽映射尚未验证。')
    data = ROOT / 'tool/data'
    _, _, old_version, old_revision = ac8tool._sources()
    if old_version['buildid'] != '25201480' or report['game_buildid'] != '26002268':
        raise ValueError('此迁移计划只适用于已审核的 25201480 → 26002268 更新。')
    snapshot = data / 'snapshots' / old_version['buildid']
    snapshot.mkdir(parents=True, exist_ok=True)
    for name in ('game-source-catalog.json', 'engine-source-catalog.json',
                 'game-version-fingerprint.json', 'official-zh-catalog.json', 'font-coverage.json'):
        target = snapshot / name
        original = (data / name).read_bytes()
        if target.exists() and target.read_bytes() != original:
            raise ValueError('旧快照已存在且内容不一致：' + name)
        if not target.exists():
            target.write_bytes(original)
    for resource in report['resources']:
        raw = (workspace / 'extracted' / resource['path']).read_bytes()
        if hashlib.sha256(raw).hexdigest() != resource['new_sha256']:
            raise ValueError('已提取资源发生变化：' + resource['path'])
    exe = game / old_version['exe_path']
    if ac8tool._sha256(exe) != report['game_exe_sha256']:
        raise ValueError('游戏 EXE 在提取后发生变化。')
    pak = game / old_version['pak_path']
    info = _footer(pak)
    with pak.open('rb') as stream:
        stream.seek(-221, 2)
        footer = stream.read()
        stream.seek(info['index_offset'])
        index = stream.read(info['index_size'])
    version = dict(old_version, buildid=report['game_buildid'],
                   supported_exe_sha256=report['game_exe_sha256'], pak_size=info['size'],
                   footer_bytes=221, footer_sha256=hashlib.sha256(footer).hexdigest(),
                   index_offset=info['index_offset'], index_size=info['index_size'],
                   index_sha256=hashlib.sha256(index).hexdigest(), official_chinese_read=True)
    shutil.copyfile(workspace / 'decoded/new-game-source-catalog.json', data / 'game-source-catalog.json')
    write_json(data / 'game-version-fingerprint.json', version)
    ac8tool._sources.cache_clear()
    ac8tool._entries.cache_clear()
    revision = ac8tool._sources()[3]
    rows = json.loads((workspace / 'decoded/new-official-zh-rows.json').read_text(encoding='utf-8'))
    write_json(data / 'official-zh-catalog.json', dict(
        schema='ac8-official-zh-v1', buildid=version['buildid'],
        supported_exe_sha256=version['supported_exe_sha256'], source_revision=revision, rows=rows))
    ac8tool._official_sources.cache_clear()
    ac8tool._official_sources()
    previous_baseline = json.loads((data / 'resource-compatibility-baseline.json').read_text(encoding='utf-8'))
    baseline = dict(previous_baseline, source_snapshot_buildid=version['buildid'],
                    snapshot_fingerprint=hashlib.sha256(ac8tool._canonical(version)).hexdigest(),
                    resources=[dict(path=item['path'], size=item['new_size'], payload_sha256=item['new_sha256'])
                               for item in report['resources']])
    write_json(data / 'resource-compatibility-baseline.json', baseline)
    write_json(data / 'translation-migrations.json', dict(
        schema='ac8-translation-migrations-v1', migrations=[dict(
            source_revision=old_revision, target_revision=revision,
            source_buildid=old_version['buildid'], target_buildid=version['buildid'],
            snapshot_directory='snapshots/' + old_version['buildid'],
            index_shifts={'CP': [[0, 43944, 0], [43944, 43985, 3], [43985, 46584, 10]],
                          'ON': [[0, 9557, 0]]})]))
    print(json.dumps(dict(buildid=version['buildid'], source_revision=revision,
                          previous_revision=old_revision, slots=len(ac8tool._sources()[0]),
                          game_modified=False), ensure_ascii=False))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--workspace', required=True)
    parser.add_argument('--game-dir', required=True)
    args = parser.parse_args()
    refresh(args.workspace, args.game_dir)
