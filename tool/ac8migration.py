"""Migrate known translation snapshots without reusing old pool positions.

Only bundled catalogs and an explicitly registered, key-verified index map are
read. Input documents, game files and translation files are never changed.
"""
from __future__ import annotations

from collections import defaultdict
from functools import lru_cache
import hashlib
import importlib.util
from pathlib import Path
import sys

import ac8tool as current


REGISTRY_SCHEMA = 'ac8-translation-migrations-v1'


def _slot(occurrence, category='GameData'):
    if category == 'GameData':
        return ('game', occurrence['domain'], occurrence['index'])
    return ('engine', occurrence['target_path'], occurrence['namespace'], occurrence['key'])


def _slot_description(identity):
    if identity[0] == 'game':
        return dict(domain=identity[1], index=identity[2])
    return dict(target_path=identity[1], namespace=identity[2], key=identity[3])


def _source(row):
    return dict(ja=row['ja'], en=row['en'])


def _raw_keys(row):
    try:
        return frozenset(bytes.fromhex(item['hex']) for item in row['text_ids'])
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError('迁移原文字库包含无效的原始文本 ID。') from error


def _catalog_rows(rows, category='GameData'):
    result = {}
    for row in rows:
        identity = _slot(row, category)
        if identity in result:
            raise ValueError('迁移原文字库包含重复文本槽。')
        result[identity] = row
    return result


@lru_cache(maxsize=4)
def _snapshot_engine(directory, revision):
    """Load our own engine with independent catalog globals and caches."""
    source_path = Path(current.__file__).resolve().with_name('ac8tool.py')
    if not source_path.is_file():
        raise ValueError('缺少工具内置的旧版翻译引擎源码。')
    name = '_ac8_snapshot_' + hashlib.sha256(
        (str(directory) + '\0' + revision).encode('utf-8')).hexdigest()
    spec = importlib.util.spec_from_file_location(name, source_path)
    if spec is None or spec.loader is None:
        raise ValueError('无法读取旧版翻译引擎。')
    engine = importlib.util.module_from_spec(spec)
    sys.modules[name] = engine
    try:
        spec.loader.exec_module(engine)
        engine.DATA_DIR = Path(directory)
        if engine._sources()[3] != revision:
            raise ValueError('旧版原文快照与迁移记录不一致。')
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return engine


def _registration(document, revision):
    path = current.DATA_DIR / 'translation-migrations.json'
    if not path.is_file():
        raise ValueError('此译文的原文版本没有已验证的迁移方案。')
    registry = current._json_read(path)
    if not isinstance(registry, dict) or registry.get('schema') != REGISTRY_SCHEMA:
        raise ValueError('翻译迁移注册表格式无效。')
    migrations = registry.get('migrations')
    if not isinstance(migrations, list):
        raise ValueError('翻译迁移注册表没有有效记录。')
    matches = [item for item in migrations if isinstance(item, dict)
               and item.get('source_revision') == document.get('source_revision')
               and item.get('target_revision') == revision]
    if len(matches) != 1:
        raise ValueError('此译文的原文版本没有唯一、已验证的迁移方案。')
    registration = matches[0]
    relative = registration.get('snapshot_directory')
    if not isinstance(relative, str) or not relative.startswith('snapshots/'):
        raise ValueError('旧版原文快照目录无效。')
    base = Path(current.DATA_DIR).resolve()
    directory = (base / relative).resolve()
    if not directory.is_relative_to(base / 'snapshots') or not directory.is_dir():
        raise ValueError('旧版原文快照不在工具的快照目录中。')
    return registration, directory


def _mapped_index(row, ranges):
    domain_ranges = ranges.get(row['domain'])
    if not isinstance(domain_ranges, list):
        raise ValueError('迁移记录缺少文本域的索引范围。')
    matches = []
    for item in domain_ranges:
        if (not isinstance(item, list) or len(item) != 3
                or type(item[0]) is not int or type(item[1]) is not int
                or (item[2] is not None and type(item[2]) is not int)
                or item[0] < 0 or item[1] <= item[0]):
            raise ValueError('迁移索引范围无效。')
        first, end, delta = item
        if first <= row['index'] < end:
            matches.append(row['index'] + delta if delta is not None else None)
    if len(matches) != 1 or (matches[0] is not None and matches[0] < 0):
        raise ValueError('旧文本槽没有唯一、有效的新位置。')
    if matches[0] is None:
        return None  # This known snapshot has no verified successor for the slot.
    return ('game', row['domain'], matches[0])


def _value_candidates(entry, occurrence_indices, values):
    candidates = []
    for occurrence_index in occurrence_indices:
        identity = _slot(entry['occurrences'][occurrence_index], entry['category'])
        value = values.get(identity)
        found = next((item for item in candidates if item['translation'] == value), None)
        if found is None:
            found = dict(translation=value, occurrences=[])
            candidates.append(found)
        found['occurrences'].append(_slot_description(identity))
    return candidates


def migrate_document(document):
    """Return a current full document and an audit report for a known revision.

    Current-version documents pass through unchanged, including compact ones.
    Unknown revisions are rejected rather than interpreted using current IDs.
    """
    revision = current._sources()[3]
    if isinstance(document, dict) and document.get('source_revision') == revision:
        return document, None
    if (not isinstance(document, dict)
            or document.get('schema') not in (current.SCHEMA, 'ac8-ai-v1')):
        raise ValueError('不是受支持的汉化翻译文件。')
    registration, directory = _registration(document, revision)
    old = _snapshot_engine(str(directory), registration['source_revision'])
    if document['schema'] == 'ac8-ai-v1':
        from ac8compact import expand_document
        old_document = expand_document(document, engine=old)
    else:
        old_document = document
    validation, _ = old._validate_document(
        old_document, missing_policy='keep',
        import_options={'hud_labels': False, 'equipment_short': False})
    if not validation['ok']:
        raise ValueError('旧版译文存在格式错误，请先修正后再迁移。')
    old_game, old_engine_rows, old_version, _ = old._sources()
    new_game, new_engine_rows, new_version, _ = current._sources()
    if (str(old_version.get('buildid')) != str(registration.get('source_buildid'))
            or str(new_version.get('buildid')) != str(registration.get('target_buildid'))):
        raise ValueError('迁移记录与新旧游戏原文版本不一致。')
    ranges = registration.get('index_shifts')
    if not isinstance(ranges, dict):
        raise ValueError('迁移记录缺少已验证的索引范围。')
    classified = 'classification_reference' in old_document
    official = ('official_reference' in old_document
                or any(isinstance(entry['translation'], list) for entry in old_document['entries']))
    result = current._document(old_document['scope'], include_official=official,
                               include_classification=classified)
    if classified:
        result['translation_selection'] = dict(old_document['translation_selection'])

    old_rows = _catalog_rows(old_game)
    new_rows = _catalog_rows(new_game)
    if old_document['scope'] == 'all':
        old_rows.update(_catalog_rows(old_engine_rows, 'Engine'))
        new_rows.update(_catalog_rows(new_engine_rows, 'Engine'))
    old_slots, new_slots = {}, {}
    old_short_ids = {entry['id']: number
                     for number, entry in enumerate(old._entries(old_document['scope']), 1)}
    for entry in old_document['entries']:
        for position, occurrence in enumerate(entry['occurrences']):
            identity = _slot(occurrence, entry['category'])
            if identity in old_slots:
                raise ValueError('旧译文包含重复目标槽。')
            old_slots[identity] = dict(entry=entry, short_id=old_short_ids[entry['id']],
                translation=old.translation_for_occurrence(entry, position))
    for number, entry in enumerate(result['entries'], 1):
        for occurrence in entry['occurrences']:
            identity = _slot(occurrence, entry['category'])
            if identity in new_slots:
                raise ValueError('新版译文包含重复目标槽。')
            new_slots[identity] = dict(entry=entry, short_id=number)
    if set(old_slots) != set(old_rows) or set(new_slots) != set(new_rows):
        raise ValueError('迁移文档与对应原文字库的槽位覆盖不一致。')

    report = dict(schema='ac8-snapshot-migration-v1',
        source_revision=registration['source_revision'], target_revision=revision,
        source_buildid=str(old_version['buildid']), target_buildid=str(new_version['buildid']),
        summary={}, changed=[], new=[], removed=[], conflicts=[],
        requires_review=False, game_files_changed=False,
        source_translation_file_modified=False, runtime_verified=False)
    values, formats, overrides, mapped = {}, defaultdict(set), defaultdict(set), set()
    unchanged = set()
    for identity, row in old_rows.items():
        target = (_mapped_index(row, ranges) if identity[0] == 'game' else identity)
        original = old_slots[identity]
        source_entry = original['entry']
        if target not in new_rows:
            if identity[0] == 'game' and target is not None:
                raise ValueError('迁移后的文本槽不在新版字库中。')
            report['removed'].append(dict(old_slot=_slot_description(identity),
                old_source=_source(row), old_translation=original['translation'],
                old_id=source_entry['id'], old_short_id=original['short_id']))
            continue
        if target in mapped:
            raise ValueError('多个旧文本槽对应同一新版位置，已停止迁移。')
        mapped.add(target)
        new_row = new_rows[target]
        if identity[0] == 'game':
            keys = _raw_keys(row)
            if keys != _raw_keys(new_row):
                raise ValueError('原始文本 ID 与已验证的迁移位置不一致，已停止迁移。')
            if not keys and _source(row) != _source(new_row):
                raise ValueError('无原始文本 ID 的槽位日英发生变化，无法确认迁移。')
        destination = new_slots[target]
        target_entry = destination['entry']
        if classified:
            overrides[target_entry['id']].add(source_entry.get('translate'))
        if _source(row) != _source(new_row):
            report['changed'].append(dict(old_slot=_slot_description(identity),
                new_slot=_slot_description(target), old_source=_source(row),
                new_source=_source(new_row), old_translation=original['translation'],
                old_id=source_entry['id'], old_short_id=original['short_id'],
                new_id=target_entry['id'], new_short_id=destination['short_id']))
            continue
        unchanged.add(target)
        values[target] = original['translation']
        formats[target_entry['id']].add(source_entry['format_source'])
    for identity in new_rows.keys() - mapped:
        destination = new_slots[identity]
        report['new'].append(dict(slot=_slot_description(identity),
            source=_source(new_rows[identity]), id=destination['entry']['id'],
            short_id=destination['short_id']))
    report['new'].sort(key=lambda item: (item['short_id'], str(item['slot'])))

    conflict_variants = 0
    for number, entry in enumerate(result['entries'], 1):
        if entry['category'] == 'GameData' and official:
            count, indices = current._official_variant_indices(entry)
            variants = [[position for position, variant in enumerate(indices) if variant == index]
                        for index in range(count)]
        else:
            variants = [list(range(len(entry['occurrences'])))]
        translations = []
        for variant_index, positions in enumerate(variants):
            candidates = _value_candidates(entry, positions, values)
            if len(candidates) > 1:
                conflict_variants += 1
                report['conflicts'].append(dict(kind='translation_variant', id=entry['id'],
                    short_id=number, variant_index=variant_index, candidates=candidates))
                translations.append(None)
            else:
                translations.append(candidates[0]['translation'])
        entry['translation'] = (translations[0] if all(value == translations[0] for value in translations)
                                else translations)
        candidates = formats[entry['id']]
        if len(candidates) == 1:
            entry['format_source'] = next(iter(candidates))
        elif len(candidates) > 1:
            report['conflicts'].append(dict(kind='format_source', id=entry['id'],
                short_id=number, candidates=sorted(candidates), selected=entry['format_source']))
        if classified:
            candidates = overrides[entry['id']]
            if len(candidates) == 1:
                entry['translate'] = next(iter(candidates))
            elif len(candidates) > 1:
                entry['translate'] = False
                report['conflicts'].append(dict(kind='translate_override', id=entry['id'],
                    short_id=number, candidates=sorted(candidates, key=repr), selected=False))

    preserved = 0
    for entry in result['entries']:
        for position, occurrence in enumerate(entry['occurrences']):
            identity = _slot(occurrence, entry['category'])
            if identity in unchanged and values[identity] is not None:
                if current.translation_for_occurrence(entry, position) == values[identity]:
                    preserved += 1
    report['summary'] = dict(old_slots=len(old_rows), target_slots=len(new_rows),
        mapped_slots=len(mapped), unchanged_source_slots=len(unchanged), preserved_slots=preserved,
        changed_source_slots=len(report['changed']), new_slots=len(report['new']),
        removed_slots=len(report['removed']), conflict_variants=conflict_variants,
        conflicts=len(report['conflicts']))
    report['requires_review'] = bool(report['changed'] or report['new'] or report['removed'] or report['conflicts'])
    report['old_translations_retained'] = True
    return result, report
