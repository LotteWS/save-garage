import copy
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

import test_xbox_cloud as fixtures
from test_xbox_cloud import MemoryStorage, KEYS, X, app
from xbox_cloud import backup, catalog
from xbox_cloud.common import ToolError
from xbox_cloud.storage import Storage
from xbox_cloud.transport import Response, Transport


class PreviewStorage(MemoryStorage):
    def __init__(self):
        super().__init__()
        self.downloads = []
        self.previews = []
        self.ranges = True

    def download(self, atom):
        self.downloads.append(atom)
        return super().download(atom)

    def preview(self, atom, size, partial=False):
        self.previews.append((atom, size, partial))
        return self.objects[atom][:size] if self.ranges or not partial else None


class CatalogTests(unittest.TestCase):
    def test_headers_only_and_no_files(self):
        s = PreviewStorage()
        name = 'SARC0003,savedGame'
        s.entries[name.lower().replace('sarc', 'SARC')] = s.entries.pop(name)
        s.versions[name.lower().replace('sarc', 'SARC')] = s.versions.pop(name)
        rows, versions = catalog.scan(s, X)
        self.assertEqual(len(rows), 2)
        self.assertEqual([r['percent'] for r in rows], [99, 53.46])
        self.assertTrue(all(r['available'] for r in rows))
        self.assertEqual(len(versions), 2)
        self.assertEqual(s.downloads, [])
        self.assertEqual(sum(size for _, size, _ in s.previews), 2 * (296 + 368))

    def test_no_range_keeps_name_and_time(self):
        s = PreviewStorage()
        s.ranges = False
        rows, _ = catalog.scan(s, X)
        self.assertTrue(all(r['available'] and r['title'] and r['savedAt'] for r in rows))
        self.assertTrue(all(r['percent'] is None for r in rows))
        self.assertEqual(s.downloads, [])

    def test_broken_header_is_not_selectable(self):
        s = PreviewStorage()
        atom = next(a['atom'] for a in s.entries['SARC0003,savedGame']['atoms'] if a['name'] == X.BLOB_HEADER)
        s.objects[atom] = bytes(X.SGH_SIZE)
        rows, versions = catalog.scan(s, X)
        self.assertFalse(rows[0]['available'])
        self.assertNotIn(rows[0]['container'], versions)


class SelectionTests(unittest.TestCase):
    setUp = fixtures.CloudRoundTrips.setUp
    tearDown = fixtures.CloudRoundTrips.tearDown
    change_moderate_save = fixtures.CloudRoundTrips.change_moderate_save
    def test_selected_download_and_scoped_upload_restore(self):
        self.c.storage = PreviewStorage()
        self.c.list_slots()
        name = self.c.catalog[0]['container']
        other = self.c.catalog[1]['container']
        original = copy.deepcopy(self.c.storage.entries[other])
        self.assertFalse((self.c.root / 'downloads').exists())
        self.c.download_selected([name], self.c.catalog_id)
        self.assertEqual([s['container'] for s in self.c.saves], [name])
        other_atoms = {a['atom'] for a in original['atoms']}
        self.assertFalse(other_atoms.intersection(self.c.storage.downloads))
        save = self.c.saves[0]
        from test_xbox_cloud import story_jsav, template
        raw = X.encode(story_jsav(20), template(X.XBOX, percent=53.46), KEYS)
        (self.c.batch / save['dataPath']).write_bytes(raw)
        self.c.upload()
        self.assertEqual(self.c.transfer['status'], 'verified')
        self.assertEqual(self.c.storage.entries[other], original)
        self.assertFalse(other_atoms.intersection(self.c.storage.downloads))
        self.c.upload(restore=True)
        self.assertEqual(self.c.transfer['status'], 'verified')
        self.assertFalse(other_atoms.intersection(self.c.storage.downloads))

    def test_empty_unknown_duplicate_and_stale_selection(self):
        self.c.storage = PreviewStorage()
        self.c.list_slots()
        name = self.c.catalog[0]['container']
        for names, token in [([], self.c.catalog_id), ([name, name], self.c.catalog_id), (['missing'], self.c.catalog_id), ([name], 'old')]:
            with self.assertRaises(ToolError):
                self.c.download_selected(names, token)
        self.assertFalse((self.c.root / 'downloads').exists())
        self.assertEqual(self.c.storage.downloads, [])

    def test_changed_preview_refuses_body_download(self):
        self.c.storage = PreviewStorage()
        self.c.list_slots()
        name = self.c.catalog[0]['container']
        self.c.storage.versions[name] += 1
        with self.assertRaises(ToolError):
            self.c.download_selected([name], self.c.catalog_id)
        self.assertEqual(self.c.storage.downloads, [])

    def test_unrelated_slot_can_change(self):
        self.c.storage = PreviewStorage()
        self.c.list_slots()
        name = self.c.catalog[0]['container']
        self.c.storage.versions[self.c.catalog[1]['container']] += 1
        self.c.download_selected([name], self.c.catalog_id)
        self.assertEqual(len(self.c.saves), 1)

    def test_multiple_downloaded_slots_survive_partial_send(self):
        save, _ = self.change_moderate_save()
        other = self.c.saves[1]['container']
        self.c.upload()
        self.assertEqual({s['container'] for s in self.c.saves}, {save['container'], other})
        point, selected = self.c.restore_point
        before = backup.verify(point)
        self.assertEqual([c['container']['fileName'] for c in before['containers']], selected)
        self.c.upload(restore=True)
        self.assertEqual({s['container'] for s in self.c.saves}, {save['container'], other})


class PreviewProtocolTests(unittest.TestCase):
    def test_range_is_bounded_at_broker(self):
        commands = []
        def exchange(command):
            commands.append(command)
            return {'status': 206, 'headers': {'content-range': 'bytes 0-367/10000'}, 'body_base64': ''}
        t = Transport(SimpleNamespace(exchange=exchange))
        t.request('GET', 'https://titlestorage.xboxlive.com/connectedstorage/example', stage='PreviewHeader',
                  headers={'Range': 'bytes=0-367'}, expected=(206,), response_limit=368)
        self.assertEqual(commands[0]['response_limit'], 368)
        self.assertEqual(commands[0]['headers']['range'], 'bytes=0-367')

    def test_ignored_range_has_no_fallback(self):
        s = Storage.__new__(Storage)
        calls = []
        s.call = lambda *a, **kw: (calls.append(kw) or Response(200, {}, b''))
        self.assertIsNone(s.preview('00000000-0000-0000-0000-000000000001', 368, partial=True))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['response_limit'], 368)

    def test_invalid_content_range_is_not_a_preview(self):
        s = Storage.__new__(Storage)
        s.call = lambda *a, **kw: Response(206, {'content-range': 'bytes 1-368/10000'}, bytes(368))
        self.assertIsNone(s.preview('00000000-0000-0000-0000-000000000001', 368, partial=True))


if __name__ == '__main__':
    unittest.main()
