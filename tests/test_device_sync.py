import base64
import hashlib
import io
import json
import stat
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from urllib.error import HTTPError
from urllib.parse import urlsplit
from unittest.mock import patch

from device_sync import DeviceSync, FILE_NAME, GITHUB_CHECK_FILE, GITHUB_DIRECTORY, pull_and_push, sum_daily
from event_reminders import EventReminders


class FakeCrypto:
    def seal(self, value, passphrase, salt):
        return b'sealed:' + json.dumps(value).encode()

    def open(self, data, passphrase):
        assert data.startswith(b'sealed:')
        return json.loads(data[7:]), b'salt'


class Response(io.BytesIO):
    def __init__(self, status, data=b'', etag=None):
        super().__init__(data)
        self.status = status
        self.headers = {'ETag': etag} if etag else {}


class WebDAVServer:
    def __init__(self):
        self.data = None
        self.version = 0
        self.puts = 0
        self.before_put = None
        self.fail = False

    def open(self, request, timeout):
        assert request.full_url == 'https://test.example/dav/' + FILE_NAME
        assert request.headers['Authorization'] == 'Basic dTpw'
        if self.fail:
            raise HTTPError(request.full_url, 503, '', {}, None)
        if request.method == 'PUT' and self.before_put:
            action, self.before_put = self.before_put, None
            action()
        etag = f'"{self.version}"'
        if request.method == 'GET':
            if self.data is None:
                raise HTTPError(request.full_url, 404, '', {}, None)
            return Response(200, self.data, etag)
        matches = (request.headers.get('If-none-match') == '*' if self.data is None
                   else request.headers.get('If-match') == etag)
        if not matches:
            raise HTTPError(request.full_url, 412, '', {}, None)
        self.data = request.data
        self.version += 1
        self.puts += 1
        return Response(201 if self.version == 1 else 204)


class GitHubServer:
    def __init__(self):
        self.files = {}
        self.blobs = {}
        self.writes = []
        self.private = True
        self.before_put = None
        self.branch = 'main'

    def open(self, request, timeout):
        assert request.headers['Authorization'] == 'Bearer github_pat_test'
        url = urlsplit(request.full_url)
        prefix = '/repos/test/aitg'
        assert url.netloc == 'api.github.com' and url.path.startswith(prefix)
        path = url.path[len(prefix):]
        contents = '/contents/' + GITHUB_DIRECTORY
        if not path:
            return Response(200, json.dumps({'private': self.private, 'default_branch': self.branch}).encode())
        if request.method == 'GET':
            if path.startswith('/git/blobs/'):
                assert request.headers['Accept'] == 'application/vnd.github.raw+json'
                return Response(200, self.blobs[path.rsplit('/', 1)[1]])
            assert path == contents and url.query == 'ref=' + self.branch
            if not self.files:
                raise HTTPError(request.full_url, 404, '', {}, None)
            return Response(200, json.dumps([{'name': name, 'type': 'file', 'sha': sha}
                                            for name, sha in self.files.items()]).encode())
        assert path.startswith(contents + '/')
        if self.before_put:
            action, self.before_put = self.before_put, None
            action(request)
        name = path.rsplit('/', 1)[1]
        payload = json.loads(request.data)
        assert payload['branch'] == self.branch
        old_sha = self.files.get(name)
        if payload.get('sha') != old_sha:
            raise HTTPError(request.full_url, 422 if 'sha' not in payload else 409, '', {}, None)
        data = base64.b64decode(payload['content'])
        sha = hashlib.sha1(data).hexdigest()
        self.blobs[sha] = data
        self.files[name] = sha
        self.writes.append(name)
        return Response(200 if old_sha else 201)


class PassphraseCheckingCrypto(FakeCrypto):
    def seal(self, value, passphrase, salt):
        return super().seal([passphrase, value], passphrase, salt)

    def open(self, data, passphrase):
        (expected, value), salt = super().open(data, passphrase)
        if expected != passphrase:
            raise RuntimeError('同步口令错误')
        return value, salt


SETTINGS = {'action': 'enable', 'url': 'https://test.example/dav/', 'username': 'u', 'password': 'p',
            'passphrase': 'a test passphrase'}
GITHUB = {'action': 'enable', 'provider': 'github', 'repository': 'test/aitg', 'token': 'github_pat_test',
          'passphrase': 'a test passphrase'}
DEVICE_A = 'a' * 32
DEVICE_B = 'b' * 32


class GitHubSyncTests(unittest.TestCase):
    def setUp(self):
        self.server = GitHubServer()
        self.crypto = PassphraseCheckingCrypto()
        opener = patch('device_sync.build_opener', return_value=self.server)
        opener.start()
        self.addCleanup(opener.stop)

    def sync(self, device, preferences, total, settings=GITHUB):
        return pull_and_push(settings, device, preferences, {'ai': {'2026-11-19': {'total': total}}},
                             self.crypto, lambda: True)[0]

    def test_concurrent_first_sync_and_device_files_leave_other_snapshots_intact(self):
        a = {'theme': {'version': [1, DEVICE_A], 'value': 'tencent-blue'}}
        b = {'daily_limit_minutes': {'version': [1, DEVICE_B], 'value': 90}}
        self.server.before_put = lambda request: self.sync(DEVICE_B, b, 75)
        merged = self.sync(DEVICE_A, a, 150)
        self.assertEqual(self.server.writes, [GITHUB_CHECK_FILE, DEVICE_B + '.enc', DEVICE_A + '.enc'])
        self.assertEqual(merged['preferences'], {**a, **b})
        self.assertEqual(sum(snapshot['ai']['2026-11-19']['total'] for snapshot in merged['devices'].values()), 225)
        self.sync(DEVICE_A, {**a, **b}, 150)
        self.assertEqual(len(self.server.writes), 3)

        def concurrent_device_write(request):
            self.sync(DEVICE_B, b, 100)
            self.server.before_put = None
            raise HTTPError(request.full_url, 409, '', {}, None)

        self.server.before_put = concurrent_device_write
        merged = self.sync(DEVICE_A, a, 0)
        self.assertEqual(self.server.writes[-2:], [DEVICE_B + '.enc', DEVICE_A + '.enc'])
        self.assertEqual(sum(snapshot['ai']['2026-11-19']['total'] for snapshot in merged['devices'].values()), 100)

    def test_settings_conflicts_and_deletions_resolve_by_revision(self):
        event = 'event:standing'
        a = {event: {'version': [2, DEVICE_A], 'value': None},
             'theme': {'version': [1, DEVICE_A], 'value': 'tencent-blue'}}
        b = {event: {'version': [1, DEVICE_B], 'value': {'name': '站立'}},
             'theme': {'version': [1, DEVICE_B], 'value': 'dark'}}
        self.sync(DEVICE_A, a, 100)
        merged = self.sync(DEVICE_B, b, 200)
        self.assertIsNone(merged['preferences'][event]['value'])
        self.assertEqual(merged['preferences']['theme']['value'], 'dark')

    def test_wrong_passphrase_and_public_repo_do_not_write(self):
        self.sync(DEVICE_A, {}, 10)
        with self.assertRaisesRegex(RuntimeError, '同步口令'):
            self.sync(DEVICE_B, {}, 10, {**GITHUB, 'passphrase': 'incorrect passphrase'})
        self.server.private = False
        with self.assertRaisesRegex(RuntimeError, '私有仓库'):
            self.sync(DEVICE_A, {}, 20)
        self.assertEqual(self.server.writes, [GITHUB_CHECK_FILE, DEVICE_A + '.enc'])

    def test_shard_with_mismatched_device_is_rejected_before_writing(self):
        self.sync(DEVICE_A, {}, 10)
        self.server.files[DEVICE_B + '.enc'] = self.server.files[DEVICE_A + '.enc']
        with self.assertRaisesRegex(RuntimeError, '设备标识'):
            self.sync(DEVICE_B, {}, 20)
        self.assertEqual(len(self.server.writes), 2)

    def test_credentials_are_local_and_repository_link_is_normalized(self):
        with TemporaryDirectory() as directory:
            sync = DeviceSync(Path(directory), Path('unused.swift'), {})
            sync.configure({**GITHUB, 'repository': 'https://github.com/test/aitg.git/'})
            self.assertEqual(sync.status()['repository'], 'test/aitg')
            self.assertEqual(sync.status()['provider'], 'github')
            self.assertNotIn('token', sync.status())
            self.assertNotIn('passphrase', sync.status())
            self.assertEqual(stat.S_IMODE(sync.credentials_path.stat().st_mode), 0o600)
            with self.assertRaises(ValueError):
                sync.configure({**GITHUB, 'repository': 'https://evil.example/test/aitg'})


class DeviceSyncTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.server = WebDAVServer()
        opener = patch('device_sync.build_opener', return_value=self.server)
        opener.start()
        self.addCleanup(opener.stop)

    def push(self, device, preferences, results, active=lambda: True):
        return pull_and_push(SETTINGS, device, preferences, results, FakeCrypto(), active)[0]

    def test_conditional_creation_and_conflict_retry_merge_both_devices(self):
        record_a = {'theme': {'version': [1, 'a'], 'value': 'tencent-blue'}}
        record_b = {'daily_limit_minutes': {'version': [1, 'b'], 'value': 90}}
        self.server.before_put = lambda: self.push('b', record_b, {'ai': {'2026-11-19': {'total': 75}}})
        snapshot = self.push('a', record_a, {'ai': {'2026-11-19': {'total': 150}}})
        self.assertEqual(snapshot['preferences'], {**record_a, **record_b})
        self.assertEqual(set(snapshot['devices']), {'a', 'b'})
        self.assertEqual(self.server.puts, 2)
        self.push('a', record_a, snapshot['devices']['a'])
        self.assertEqual(self.server.puts, 2)
        merged = sum_daily(snapshot['devices']['a']['ai'], [snapshot['devices']['b']['ai']], ('total',))
        self.assertEqual(merged['2026-11-19']['total'], 225)

    def test_cancelled_sync_leaves_remote_file_untouched(self):
        with self.assertRaisesRegex(RuntimeError, '连接已变更'):
            self.push('a', {}, {}, lambda: False)
        self.assertIsNone(self.server.data)

    def test_reset_replaces_only_originating_device_and_tombstone_wins(self):
        key = 'event:standing'
        old = {key: {'version': [1, 'a'], 'value': {'name': '站立'}}}
        removed = {key: {'version': [2, 'a'], 'value': None}}
        self.push('a', old, {'ai': {'total': 120}})
        self.push('b', old, {'ai': {'total': 60}})
        self.push('a', removed, {'ai': {'total': 0}})
        snapshot = self.push('b', old, {'ai': {'total': 60}})
        self.assertIsNone(snapshot['preferences'][key]['value'])
        self.assertEqual(snapshot['devices'], {'a': {'ai': {'total': 0}}, 'b': {'ai': {'total': 60}}})

    def test_existing_event_deadline_is_local_and_deleted_event_history_survives(self):
        engine = EventReminders(self.root / 'events.json', {})
        engine.command('start', 'standing', now=100)
        engine.command('complete', 'standing', now=110)
        deadline = engine.snapshot()['events'][1]['due']
        expected = engine.preferences()
        new_definition = {**expected['event:standing'], 'seconds': 1800}
        engine.apply_preferences({'event:standing': new_definition, 'event:other': new_definition}, expected)
        current = {event['id']: event for event in engine.snapshot()['events']}
        self.assertEqual(current['standing']['due'], deadline)
        self.assertEqual(current['other']['state'], 'idle')
        engine.apply_preferences({'event:standing': None}, engine.preferences())
        self.assertNotIn('event:standing', engine.preferences())
        self.assertEqual(engine.snapshot()['history'][0]['kind'], 'completed')

    def test_edit_during_network_round_survives_and_credentials_stay_local(self):
        sync = DeviceSync(self.root, Path('unused.swift'), {'theme': 'dark'})
        sync.crypto = FakeCrypto()
        sync.configure(SETTINGS)
        self.assertEqual(stat.S_IMODE(sync.credentials_path.stat().st_mode), 0o600)
        self.assertNotIn('password', sync.status())
        self.assertNotIn('passphrase', sync.status())
        current = {'theme': 'dark'}
        apply = lambda desired, expected: current.update(desired)
        self.push('b', {'theme': {'version': [5, 'b'], 'value': 'tencent-blue'}}, {})

        with patch('device_sync.threading.Thread') as worker:
            worker.side_effect = lambda target, args, daemon: type('Task', (), {'start': lambda _: target(*args)})()
            sync.tick(dict, current.copy, apply)
            current['theme'] = 'other local edit'
            sync.tick(dict, current.copy, apply)
            self.assertIsNotNone(sync.status()['last_sync'])
            self.assertEqual(current['theme'], 'other local edit')
            sync.configure({'action': 'now'})
            sync.tick(dict, current.copy, apply)
            sync.tick(dict, current.copy, apply)
        snapshot, _ = sync.crypto.open(self.server.data, SETTINGS['passphrase'])
        self.assertEqual(snapshot['preferences']['theme']['value'], 'other local edit')
        sync.configure({'action': 'disable'})
        self.assertFalse(sync.credentials_path.exists())
        self.assertEqual(sync.results, {})

    def test_restart_offline_restores_cached_results_and_preserves_local_preference(self):
        current = {'theme': 'dark'}
        self.push('b', {'theme': {'version': [1, 'b'], 'value': 'tencent-blue'}}, {'ai': {'2026-11-19': {'total': 60}}})
        sync = DeviceSync(self.root, Path('unused.swift'), current)
        sync.crypto = FakeCrypto()
        sync.configure(SETTINGS)
        apply = lambda desired, expected: current.update(desired)

        with patch('device_sync.threading.Thread') as worker:
            worker.side_effect = lambda target, args, daemon: type('Task', (), {'start': lambda _: target(*args)})()
            sync.tick(dict, current.copy, apply)
            sync.tick(dict, current.copy, apply)
            self.assertEqual(current['theme'], 'tencent-blue')
            current['theme'] = 'dark'
            self.server.fail = True
            sync = DeviceSync(self.root, Path('unused.swift'), {'theme': 'dark'})
            sync.crypto = FakeCrypto()
            sync.tick(dict, current.copy, apply)
            sync.tick(dict, current.copy, apply)
        self.assertEqual(sync.results['b']['ai']['2026-11-19']['total'], 60)
        self.assertIn('503', sync.status()['error'])
        self.assertEqual(current['theme'], 'dark')


if __name__ == '__main__':
    unittest.main()
