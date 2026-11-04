"""Known-snapshot migration checks; no game, GUI or deployment is accessed."""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tool'))
import ac8compact
import ac8migration as migration
import ac8tool as tool


def clear_caches():
    for name in ('_sources', '_entries', '_official_sources', '_font_coverage'):
        getattr(tool, name).cache_clear()


def row(index, text, key, domain='CP'):
    return dict(key=f'{domain}:{index:05d}', domain=domain, index=index,
                ja=text, en=text,
                text_ids=[] if key is None else [dict(hex=key.encode().hex(), ascii=key)])


def write_catalogs(directory, rows, official, buildid):
    directory.mkdir(parents=True, exist_ok=True)
    source_files = {
        'game-source-catalog.json': rows,
        'engine-source-catalog.json': [],
        'game-version-fingerprint.json': dict(buildid=buildid, supported_exe_sha256='a' * 64),
    }
    revision = hashlib.sha256(tool._canonical({name:
        hashlib.sha256(tool._canonical(value)).hexdigest()
        for name, value in source_files.items()})).hexdigest()
    for name, value in source_files.items():
        (directory / name).write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
    reference = dict(schema='ac8-official-zh-v1', buildid=buildid,
        supported_exe_sha256='a' * 64, source_revision=revision,
        rows=[dict(domain=item['domain'], index=item['index'],
                   text=official[(item['domain'], item['index'])]) for item in rows])
    (directory / 'official-zh-catalog.json').write_text(
        json.dumps(reference, ensure_ascii=False), encoding='utf-8')
    (directory / 'font-coverage.json').write_text('{"cjk_common":[]}', encoding='utf-8')
    return revision


class SnapshotMigrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='ac8-migration-')
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name)
        self.old_data = self.data / 'snapshots/old'
        self.old_rows = [row(0, 'Alpha', 'K0'), row(1, 'Alpha', 'K1'),
                         row(2, 'Bravo {count}', 'K2'), row(3, 'Unkeyed', None),
                         row(0, 'Online', 'Online0', 'ON')]
        self.old_official = {('CP', 0): 'Official A', ('CP', 1): 'Official B',
                             ('CP', 2): 'Official C', ('CP', 3): 'Unkeyed official',
                             ('ON', 0): 'Online official'}
        self.new_rows = [row(0, 'Alpha', 'K1'), row(1, 'Added menu', 'NewMenu'),
                         row(2, 'Alpha', 'K0'), row(3, 'Bravo {count}', 'K2'),
                         row(4, 'Unkeyed', None), row(0, 'Online', 'Online0', 'ON')]
        self.new_official = {('CP', 0): 'Official B', ('CP', 1): 'New official',
                             ('CP', 2): 'Official A', ('CP', 3): 'Official C',
                             ('CP', 4): 'Unkeyed official', ('ON', 0): 'Online official updated'}
        self.old_revision = write_catalogs(self.old_data, self.old_rows, self.old_official, 'old')
        self.new_revision = write_catalogs(self.data, self.new_rows, self.new_official, 'new')
        self.registration = dict(source_revision=self.old_revision,
            target_revision=self.new_revision, source_buildid='old', target_buildid='new',
            snapshot_directory='snapshots/old',
            index_shifts={'CP': [[0, 1, 2], [1, 2, -1], [2, 4, 1]], 'ON': [[0, 1, 0]]})
        self.write_registry()
        mocking = patch.object(tool, 'DATA_DIR', self.data)
        mocking.start()
        self.addCleanup(mocking.stop)
        clear_caches()
        self.addCleanup(clear_caches)
        self.old = migration._snapshot_engine(str(self.old_data), self.old_revision)
        self.document = self.old._document('game', include_official=True)
        for entry in self.document['entries']:
            if entry['ja'] == 'Alpha':
                entry['translation'] = ['Translation A', 'Translation B']
                entry['format_source'] = 'en'
            elif entry['ja'] == 'Bravo {count}':
                entry['translation'] = 'Translated Bravo {count}'
            elif entry['ja'] == 'Unkeyed':
                entry['translation'] = 'Translated unkeyed'

    def write_registry(self):
        (self.data / 'translation-migrations.json').write_text(json.dumps(dict(
            schema=migration.REGISTRY_SCHEMA, migrations=[self.registration])), encoding='utf-8')

    def refresh_current(self):
        self.new_revision = write_catalogs(self.data, self.new_rows, self.new_official, 'new')
        self.registration['target_revision'] = self.new_revision
        self.write_registry()
        clear_caches()

    def slot_values(self, document):
        return {(item['domain'], item['index']): tool.translation_for_occurrence(entry, index)
                for entry in document['entries']
                for index, item in enumerate(entry['occurrences'])}

    def test_insert_reorder_variants_and_null_keep_the_correct_slots(self):
        before = copy.deepcopy(self.document)
        result, report = migration.migrate_document(self.document)
        self.assertEqual(self.document, before)
        self.assertEqual(self.slot_values(result), {
            ('CP', 0): 'Translation B', ('CP', 1): None, ('CP', 2): 'Translation A',
            ('CP', 3): 'Translated Bravo {count}', ('CP', 4): 'Translated unkeyed', ('ON', 0): None})
        alpha = next(entry for entry in result['entries'] if entry['ja'] == 'Alpha')
        self.assertEqual(alpha['translation'], ['Translation B', 'Translation A'])
        self.assertEqual(alpha['format_source'], 'en')
        self.assertEqual(report['summary']['preserved_slots'], 4)
        self.assertEqual(report['summary']['new_slots'], 1)
        self.assertEqual(report['summary']['changed_source_slots'], 0)
        self.assertEqual(report['summary']['conflict_variants'], 0)
        self.assertTrue(report['requires_review'])
        self.assertTrue(tool._validate_document(result, missing_policy='keep')[0]['ok'])

    def test_compact_and_result_only_use_the_old_snapshot(self):
        with patch.object(ac8compact, '_engine', return_value=self.old):
            compact = ac8compact.pack_document(self.document)
        for result_only in (False, True):
            with self.subTest(result_only=result_only):
                source = copy.deepcopy(compact)
                if result_only:
                    source['columns'] = list(ac8compact.RESULT_COLUMNS)
                    source['rows'] = [[item[0], item[-1]] for item in source['rows']]
                migrated, _ = migration.migrate_document(source)
                self.assertEqual(self.slot_values(migrated)[('CP', 2)], 'Translation A')
                self.assertEqual(self.slot_values(migrated)[('CP', 0)], 'Translation B')
        self.assertEqual(tool._sources()[3], self.new_revision)
        self.assertEqual(self.old._sources()[3], self.old_revision)

    def test_changed_source_is_unfilled_and_old_translation_stays_in_report(self):
        self.new_rows[3]['ja'] = self.new_rows[3]['en'] = 'Updated Bravo {count}'
        self.refresh_current()
        result, report = migration.migrate_document(self.document)
        self.assertIsNone(self.slot_values(result)[('CP', 3)])
        self.assertEqual(report['summary']['changed_source_slots'], 1)
        self.assertEqual(report['changed'][0]['old_translation'], 'Translated Bravo {count}')
        self.assertEqual(report['changed'][0]['old_source']['ja'], 'Bravo {count}')
        self.assertEqual(report['changed'][0]['new_source']['ja'], 'Updated Bravo {count}')

    def test_official_text_changes_do_not_clear_unchanged_source_translation(self):
        self.new_official[('CP', 3)] = 'Revised official text'
        self.refresh_current()
        result, report = migration.migrate_document(self.document)
        self.assertEqual(self.slot_values(result)[('CP', 3)], 'Translated Bravo {count}')
        self.assertEqual(report['summary']['changed_source_slots'], 0)

    def test_reordered_full_entries_keep_catalog_short_ids_in_review_report(self):
        self.new_rows[3]['ja'] = self.new_rows[3]['en'] = 'Updated Bravo {count}'
        self.refresh_current()
        self.document['entries'].reverse()
        result, report = migration.migrate_document(self.document)
        self.assertEqual(report['changed'][0]['old_short_id'], 2)
        self.assertEqual(self.slot_values(result)[('CP', 2)], 'Translation A')

    def test_merged_official_variants_do_not_choose_one_old_translation(self):
        self.new_official[('CP', 0)] = self.new_official[('CP', 2)] = 'Same official'
        self.refresh_current()
        result, report = migration.migrate_document(self.document)
        self.assertIsNone(self.slot_values(result)[('CP', 0)])
        self.assertIsNone(self.slot_values(result)[('CP', 2)])
        self.assertEqual(report['summary']['conflict_variants'], 1)
        retained = {item['translation'] for item in report['conflicts'][0]['candidates']}
        self.assertEqual(retained, {'Translation A', 'Translation B'})

    def test_null_is_a_real_conflicting_candidate(self):
        self.new_rows[1]['ja'] = self.new_rows[1]['en'] = 'Alpha'
        self.new_official[('CP', 1)] = 'Official A'
        self.refresh_current()
        result, report = migration.migrate_document(self.document)
        self.assertEqual(self.slot_values(result)[('CP', 0)], 'Translation B')
        self.assertIsNone(self.slot_values(result)[('CP', 1)])
        self.assertIsNone(self.slot_values(result)[('CP', 2)])
        self.assertEqual(report['summary']['conflict_variants'], 1)
        retained = {item['translation'] for item in report['conflicts'][0]['candidates']}
        self.assertEqual(retained, {None, 'Translation A'})

    def test_classification_selection_survives_and_override_conflict_excludes(self):
        self.document = self.old._document('game', include_official=True,
                                          include_classification=True, selected_categories=[])
        for entry in self.document['entries']:
            if entry['ja'] == 'Alpha':
                entry['translate'] = True
            elif entry['ja'] == 'Bravo {count}':
                entry['translate'] = False
        self.new_rows[3]['ja'] = self.new_rows[3]['en'] = 'Alpha'
        self.refresh_current()
        result, report = migration.migrate_document(self.document)
        self.assertEqual(result['translation_selection'], self.document['translation_selection'])
        alpha = next(entry for entry in result['entries'] if entry['ja'] == 'Alpha')
        self.assertIs(alpha['translate'], False)
        self.assertTrue(any(item['kind'] == 'translate_override' for item in report['conflicts']))

    def test_key_mismatch_or_changed_unkeyed_slot_is_refused(self):
        self.new_rows[0]['text_ids'] = row(0, 'Alpha', 'WrongKey')['text_ids']
        self.refresh_current()
        with self.assertRaisesRegex(ValueError, '原始文本 ID'):
            migration.migrate_document(self.document)
        self.new_rows[0]['text_ids'] = row(0, 'Alpha', 'K1')['text_ids']
        self.new_rows[4]['ja'] = self.new_rows[4]['en'] = 'Uncertain unkeyed'
        self.refresh_current()
        with self.assertRaisesRegex(ValueError, '无原始文本 ID'):
            migration.migrate_document(self.document)

    def test_unknown_snapshot_and_bad_old_format_are_not_bypassed(self):
        unknown = copy.deepcopy(self.document)
        unknown['source_revision'] = 'f' * 64
        with self.assertRaisesRegex(ValueError, '迁移方案'):
            migration.migrate_document(unknown)
        for entry in self.document['entries']:
            if entry['ja'] == 'Bravo {count}':
                entry['translation'] = 'Missing placeholder'
        with self.assertRaisesRegex(ValueError, '格式错误'):
            migration.migrate_document(self.document)

    def test_current_revision_passes_through_unchanged(self):
        document = tool._document('game')
        result, report = migration.migrate_document(document)
        self.assertIs(result, document)
        self.assertIsNone(report)

    def test_snapshot_loader_uses_bundled_py_when_module_file_looks_compiled(self):
        migration._snapshot_engine.cache_clear()
        compiled_path = str(Path(tool.__file__).with_suffix('.pyc'))
        with patch.object(tool, '__file__', compiled_path):
            old = migration._snapshot_engine(str(self.old_data), self.old_revision)
        self.assertEqual(old._sources()[3], self.old_revision)
        migration._snapshot_engine.cache_clear()
        with patch.object(tool, '__file__', str(self.data / 'missing/ac8tool.pyc')):
            with self.assertRaisesRegex(ValueError, '缺少工具内置'):
                migration._snapshot_engine(str(self.old_data), self.old_revision)


class BundledSnapshotMigrationTests(unittest.TestCase):
    def test_registered_real_snapshot_moves_every_old_key_without_reading_game(self):
        data = ROOT / 'tool/data'
        registry_path = data / 'translation-migrations.json'
        if not registry_path.is_file():
            self.skipTest('This checkout does not contain the registered update fixture')
        registry = json.loads(registry_path.read_text(encoding='utf-8'))
        record = next((item for item in registry['migrations']
                       if str(item['source_buildid']) == '25201480'
                       and str(item['target_buildid']) == '26002268'), None)
        if record is None:
            self.skipTest('The original-to-November update fixture is not registered')
        with patch.object(tool, 'DATA_DIR', data):
            clear_caches()
            self.addCleanup(clear_caches)
            old = migration._snapshot_engine(str((data / record['snapshot_directory']).resolve()),
                                               record['source_revision'])
            document = old._document('game', include_official=True)
            document['entries'][0]['translation'] = 'Fixture translated'
            result, report = migration.migrate_document(document)
            first = document['entries'][0]
            migrated = next(entry for entry in result['entries'] if entry['id'] == first['id'])
            self.assertEqual(migrated['translation'], 'Fixture translated')
            self.assertEqual(report['summary']['old_slots'], 56141)
            self.assertEqual(report['summary']['mapped_slots'], 56141)
            self.assertEqual(report['summary']['new_slots'], 10)
            self.assertEqual(report['summary']['conflict_variants'], 0)
            self.assertEqual(report['summary']['changed_source_slots'], 25)
            self.assertEqual(report['source_buildid'], '25201480')
            self.assertEqual(report['target_buildid'], '26002268')
            self.assertTrue(report['requires_review'])
            self.assertFalse(report['runtime_verified'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
