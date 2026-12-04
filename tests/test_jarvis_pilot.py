import hashlib
import json
import tempfile
import unittest
import zipfile
from dataclasses import replace
from datetime import date
from pathlib import Path
from unittest.mock import patch


def row(jid: str, gap: float | str) -> dict:
    return {
        'jid': jid, 'formula': 'Si', 'func': 'OptB88vdW',
        'optb88vdw_bandgap': gap, 'spg_number': '164',
        'spg_symbol': 'P-3m1', 'crys': 'trigonal',
    }


class JarvisPilotTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='ucde-jarvis-test-')
        self.addCleanup(temp.cleanup)
        self.archive = Path(temp.name) / 'materials.zip'

    def write_release(self, rows: list[dict]):
        from benchmarks.real_data.jarvis import JarvisRelease

        with zipfile.ZipFile(self.archive, 'w') as archive:
            archive.writestr('materials.json', json.dumps(rows))
        return JarvisRelease(
            version=8, release_day=date(2024, 5, 6), member='materials.json',
            sha256=hashlib.sha256(self.archive.read_bytes()).hexdigest(),
        )

    def test_import_preserves_zero_gap_metadata_and_exact_source_pointer(self):
        from benchmarks.real_data.jarvis import read_jarvis

        release = self.write_release([
            row('JVASP-1', 1.42), row('JVASP-2', 0.0), row('JVASP-3', 'na'),
            row('JVASP-4', float('nan')), row('JVASP-5', float('inf')), row('JVASP-6', -float('inf')),
        ])
        first, zero = read_jarvis(self.archive, release=release)
        self.assertEqual(first.subject, 'Si')
        self.assertEqual(first.variable, 'band gap')
        self.assertEqual(first.method, 'OptB88-vdW')
        self.assertEqual(first.scale, 'eV')
        self.assertIn('1.42 eV', first.text)
        self.assertEqual(zero.id, 'JVASP-2')
        self.assertIn('0.0 eV', zero.text)
        self.assertEqual(zero.locator, 'JVASP-2')
        self.assertEqual(zero.source, 'https://doi.org/10.6084/m9.figshare.6815705.v8')
        self.assertEqual(zero.source_sha256, release.sha256)
        self.assertEqual(zero.observed_at, '2024-05-06T00:00:00Z')
        self.assertEqual(zero.context['observation_time_encoding'], 'dataset_release_day')
        self.assertEqual(zero.context['source_release'], 'figshare-v8')
        self.assertEqual(zero.context['spacegroup'], '164')

    def test_byte_changes_fail_integrity_check_before_parsing(self):
        from benchmarks.real_data.jarvis import read_jarvis

        release = self.write_release([row('JVASP-1', 1.42)])
        self.archive.write_bytes(self.archive.read_bytes() + b'changed')
        with self.assertRaisesRegex(ValueError, 'SHA-256'):
            read_jarvis(self.archive, release=release)

    def test_duplicate_jids_cannot_yield_ambiguous_locators(self):
        from benchmarks.real_data.jarvis import read_jarvis

        release = self.write_release([row('JVASP-1', 1.42), row('JVASP-1', 0)])
        with self.assertRaisesRegex(ValueError, 'duplicate.*JVASP-1'):
            read_jarvis(self.archive, release=release)

    def test_prior_release_collapses_identical_rows_and_preserves_zero_value(self):
        from benchmarks.real_data.jarvis import (
            PREVIOUS_PUBLISHED_AT,
            PREVIOUS_RELEASE,
            read_jarvis,
        )
        from benchmarks.real_data.sources import JARVIS_PREVIOUS

        original = row('JVASP-1', 0)
        fixture = self.write_release([original, original.copy()])
        release = replace(PREVIOUS_RELEASE, member=fixture.member, sha256=fixture.sha256)
        (record,) = read_jarvis(self.archive, release=release)
        self.assertIn('0.0 eV', record.text)
        self.assertEqual(record.source, 'https://doi.org/10.6084/m9.figshare.6815705.v7')
        self.assertEqual(record.source_sha256, fixture.sha256)
        self.assertEqual(record.context['source_release'], 'figshare-v7')
        self.assertEqual(record.observed_at, '2021-03-13T00:00:00Z')
        self.assertEqual(PREVIOUS_PUBLISHED_AT, '2021-03-13T19:25:49Z')
        self.assertEqual(JARVIS_PREVIOUS.sha256, PREVIOUS_RELEASE.sha256)

    def test_prior_release_rejects_conflicting_duplicate_rows(self):
        from benchmarks.real_data.jarvis import PREVIOUS_RELEASE, read_jarvis

        original = row('JVASP-1', 0)
        fixture = self.write_release([original, original | {'not_imported': 1}])
        release = replace(PREVIOUS_RELEASE, member=fixture.member, sha256=fixture.sha256)
        with self.assertRaisesRegex(ValueError, 'duplicate.*JVASP-1'):
            read_jarvis(self.archive, release=release)

    def test_prior_archive_download_requires_an_explicit_flag(self):
        from benchmarks.real_data.sources import main

        for options, include in (([], False), (['--include-jarvis-previous'], True)):
            with self.subTest(options=options), patch('sys.argv', ['sources', *options]), patch(
                'benchmarks.real_data.sources.fetch'
            ) as fetch:
                self.assertEqual(main(), 0)
                fetch.assert_called_once_with(Path('.pilot-data'), include_jarvis_previous=include)

    def test_gap_cannot_be_assigned_to_another_calculation_method(self):
        from benchmarks.real_data.jarvis import read_jarvis

        release = self.write_release([row('JVASP-1', 1.42) | {'func': 'PBE'}])
        with self.assertRaisesRegex(ValueError, 'OptB88vdW'):
            read_jarvis(self.archive, release=release)
