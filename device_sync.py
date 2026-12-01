"""Opt-in WebDAV and GitHub sync for preferences and per-Mac results."""

import base64
import gzip
import hashlib
import io
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


FILE_NAME = 'ai-time-guard-v1.enc'
SYNC_PROVIDERS = ('github', 'webdav')
GITHUB_DIRECTORY = 'ai-time-guard-v1'
GITHUB_CHECK_FILE = 'passphrase-check.enc'
GITHUB_CHECK_RECORD = {'version': 1, 'type': 'github-passphrase-check'}
DEVICE_FILE = re.compile(r'([a-f0-9]{32})\.enc')
SYNC_INTERVAL = 180
MAX_FILE_SIZE = 32 * 1024 * 1024
MAX_DATA_SIZE = 256 * 1024 * 1024
FILE_HEADER = b'AITG-SYNC\x01'


def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def atomic_json(path, data):
    atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2).encode())


def read_json(path, default):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return default


def validate_destination(payload):
    if not isinstance(payload, dict):
        raise ValueError('无效的同步配置')
    github_fields = 'repository' in payload or 'token' in payload
    provider = payload.get('provider', 'github' if github_fields else 'webdav')
    if provider not in SYNC_PROVIDERS:
        raise ValueError('不支持的同步方式')
    if provider == 'webdav' and github_fields:
        raise ValueError('GitHub 仓库和 Token 需要选择 GitHub 私有仓库同步')
    keys = ('repository', 'token') if provider == 'github' else ('url', 'username', 'password')
    fields = {key: payload.get(key, '') for key in (*keys, 'passphrase')}
    if any(not isinstance(value, str) or len(value.encode('utf-8')) > 2048 for value in fields.values()):
        raise ValueError('同步配置过长或格式无效')
    if len(fields['passphrase']) < 12:
        raise ValueError('同步口令至少需要 12 个字符')
    fields['provider'] = provider
    if provider == 'github':
        repository = fields['repository'].strip()
        if repository.startswith('https://github.com/'):
            repository = repository[len('https://github.com/'):].rstrip('/').removesuffix('.git')
        if not re.fullmatch(r'[A-Za-z0-9-]+/[A-Za-z0-9_.-]+', repository) or repository.split('/')[1] in ('.', '..'):
            raise ValueError('请填写 GitHub 仓库地址或 owner/repo')
        token = fields['token'].strip()
        if not re.fullmatch(r'[A-Za-z0-9_]+', token):
            raise ValueError('请输入有效的 GitHub Token')
        return {**fields, 'repository': repository, 'token': token}
    address = fields['url'].strip()
    if any(ord(char) < 33 or ord(char) > 126 for char in address):
        raise ValueError('请填写有效的 HTTPS WebDAV 文件夹地址')
    url = urlsplit(address)
    if (url.scheme != 'https' or not url.hostname or url.username is not None or url.password is not None
            or url.query or url.fragment or url.port == 0):
        raise ValueError('请填写有效的 HTTPS WebDAV 文件夹地址')
    if ':' in fields['username']:
        raise ValueError('WebDAV 用户名不能包含冒号')
    fields['url'] = urlunsplit((url.scheme, url.netloc, url.path.rstrip('/') + '/', '', ''))
    return fields


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class WebDAV:
    def __init__(self, settings):
        self.url = settings['url'] + FILE_NAME
        self.headers = {'Cache-Control': 'no-cache'}
        if settings['username'] or settings['password']:
            credential = settings['username'] + ':' + settings['password']
            self.headers['Authorization'] = 'Basic ' + base64.b64encode(credential.encode()).decode()
        self.opener = build_opener(NoRedirects())

    def request(self, method, data=None, headers=None):
        request = Request(self.url, data, {**self.headers, **(headers or {})}, method=method)
        try:
            return self.opener.open(request, timeout=15)
        except HTTPError as error:
            if (method, error.code) in (('GET', 404), ('PUT', 412)):
                error.close()
                return None
            status = error.code
            error.close()
            raise RuntimeError(f'WebDAV 返回 HTTP {status}，请检查文件夹地址、凭据和写入权限') from None
        except (URLError, TimeoutError):
            raise RuntimeError('无法连接 WebDAV，请检查网络和 HTTPS 证书') from None

    def download(self):
        response = self.request('GET')
        if response is None:
            return None, None
        with response:
            if response.status != 200:
                raise RuntimeError('WebDAV 未返回完整同步文件')
            etag = response.headers.get('ETag', '').strip()
            if not re.fullmatch(r'"[^"\r\n]*"', etag):
                raise RuntimeError('WebDAV 需要提供强 ETag 才能安全同步')
            data = response.read(MAX_FILE_SIZE + 1)
            if len(data) > MAX_FILE_SIZE:
                raise RuntimeError('同步文件超过大小上限')
            return data, etag

    def upload(self, data, etag):
        condition = {'If-Match': etag} if etag is not None else {'If-None-Match': '*'}
        response = self.request('PUT', data, {**condition, 'Content-Type': 'application/octet-stream'})
        if response is None:
            return False
        with response:
            if response.status not in (200, 201, 204):
                raise RuntimeError('WebDAV 未确认同步文件已写入')
        return True


class GitHubSnapshots:
    """Read immutable blobs and update only the current Mac's file."""

    def __init__(self, settings):
        self.url = 'https://api.github.com/repos/' + settings['repository']
        self.headers = {'Authorization': 'Bearer ' + settings['token'],
                        'Accept': 'application/vnd.github+json', 'Cache-Control': 'no-cache',
                        'X-GitHub-Api-Version': '2022-11-28'}
        self.opener = build_opener(NoRedirects())
        info = self.request('')
        if info.get('private') is not True or info.get('visibility', 'private') != 'private':
            raise RuntimeError('GitHub 同步只支持私有仓库')
        self.branch = info.get('default_branch')
        if not self.branch:
            raise RuntimeError('请先为 GitHub 仓库初始化默认分支')

    def request(self, path, *, payload=None, raw=False, allow=()):
        headers = self.headers.copy()
        if raw:
            headers['Accept'] = 'application/vnd.github.raw+json'
        data = None
        if payload is not None:
            headers['Content-Type'] = 'application/json'
            data = json.dumps(payload).encode()
        request = Request(self.url + path, data, headers, method='PUT' if data is not None else 'GET')
        limit = MAX_FILE_SIZE if raw else 4 * 1024 * 1024
        try:
            with self.opener.open(request, timeout=15) as response:
                if payload is not None:
                    if response.status not in (200, 201):
                        raise RuntimeError('GitHub 未确认同步文件已写入')
                    return True
                body = response.read(limit + 1)
                if len(body) > limit:
                    raise RuntimeError('GitHub 同步文件或目录超过大小上限')
                return body if raw else json.loads(body)
        except HTTPError as error:
            status = error.code
            error.close()
            if status in allow:
                return None
            raise RuntimeError(f'GitHub 返回 HTTP {status}，请检查仓库和 Token 权限') from None
        except (URLError, TimeoutError):
            raise RuntimeError('无法连接 GitHub，请检查网络和 HTTPS 证书') from None

    def files(self):
        path = f'/contents/{GITHUB_DIRECTORY}?' + urlencode({'ref': self.branch})
        files = self.request(path, allow=(404,))
        if files is None:
            return {}
        if not isinstance(files, list) or len(files) >= 1000:
            raise RuntimeError('无法完整读取 GitHub 同步目录')
        snapshots = {}
        for file in files:
            name = file['name']
            if name == GITHUB_CHECK_FILE or DEVICE_FILE.fullmatch(name):
                if file['type'] != 'file' or not re.fullmatch(r'[a-f0-9]{40}', file['sha']):
                    raise RuntimeError('GitHub 同步目录包含无效的文件')
                snapshots[name] = file['sha']
        return snapshots

    def read(self, sha):
        return self.request('/git/blobs/' + sha, raw=True)

    def write(self, name, data, sha):
        payload = {'message': 'Update encrypted AI Time Guard sync', 'branch': self.branch,
                   'content': base64.b64encode(data).decode()}
        if sha is not None:
            payload['sha'] = sha
        return self.request(f'/contents/{GITHUB_DIRECTORY}/{name}', payload=payload,
                            allow=(409,) if sha is not None else (409, 422))


class SnapshotCrypto:
    def __init__(self, root, source):
        self.root = root
        self.source = source
        self.executable = None
        self.key_cache = None

    def _helper(self):
        if self.executable is not None and self.executable.exists():
            return self.executable
        runtime = self.root / 'runtime'
        runtime.mkdir(parents=True, exist_ok=True)
        fingerprint = hashlib.sha256(self.source.read_bytes()).hexdigest()[:16]
        executable = runtime / ('sync-crypto-' + fingerprint)
        if not executable.exists():
            with tempfile.TemporaryDirectory(dir=runtime) as directory:
                binary = os.path.join(directory, 'sync-crypto')
                command = ['/usr/bin/swiftc', '-swift-version', '5', '-O', '-module-cache-path',
                           str(runtime / 'swift-module-cache'), str(self.source), '-o', binary]
                try:
                    subprocess.run(command, capture_output=True, timeout=120, check=True)
                except (OSError, subprocess.SubprocessError):
                    raise RuntimeError('无法构建同步加密组件，请检查 Apple Command Line Tools') from None
                os.replace(binary, executable)
        self.executable = executable
        return executable

    def _run(self, action, payload, passphrase, salt):
        if self.key_cache is None or self.key_cache[:2] != (passphrase, salt):
            key = hashlib.pbkdf2_hmac('sha256', passphrase.encode(), salt, 600_000, dklen=32)
            self.key_cache = (passphrase, salt, key)
        try:
            return subprocess.run([str(self._helper()), action], input=self.key_cache[2] + payload,
                                  capture_output=True, timeout=30, check=True).stdout
        except (OSError, subprocess.SubprocessError):
            raise RuntimeError('无法加密或解密同步文件，请检查同步口令和文件完整性') from None

    def seal(self, snapshot, passphrase, salt):
        salt = salt if salt is not None else os.urandom(16)
        encoded = json.dumps(snapshot, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()
        if len(encoded) > MAX_DATA_SIZE:
            raise RuntimeError('同步数据超过大小上限')
        payload = self._run('seal', gzip.compress(encoded, compresslevel=3), passphrase, salt)
        if len(payload) + len(FILE_HEADER) + len(salt) > MAX_FILE_SIZE:
            raise RuntimeError('同步文件超过大小上限')
        return FILE_HEADER + salt + payload

    def open(self, data, passphrase):
        if not data.startswith(FILE_HEADER) or len(data) < len(FILE_HEADER) + 44:
            raise RuntimeError('同步文件格式无效或版本不受支持')
        start = len(FILE_HEADER)
        salt = data[start:start + 16]
        compressed = self._run('open', data[start + 16:], passphrase, salt)
        with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as stream:
            decoded = stream.read(MAX_DATA_SIZE + 1)
        if len(decoded) > MAX_DATA_SIZE:
            raise RuntimeError('同步数据超过大小上限')
        return json.loads(decoded), salt


def merge_records(left, right):
    """Merge independently edited fields. A null value is an event deletion."""
    combined = left.copy()
    for key, record in right.items():
        if key not in combined or tuple(record['version']) > tuple(combined[key]['version']):
            combined[key] = record
    return combined


def merge_snapshot(remote, device, preferences, results):
    return {'version': 1, 'preferences': merge_records(remote['preferences'], preferences),
            'devices': {**remote['devices'], device: results}}


def pull_and_push(settings, device, preferences, results, crypto, active):
    if settings.get('provider') == 'github':
        return pull_github(settings, device, preferences, results, crypto, active)
    endpoint = WebDAV(settings)
    for _ in range(4):
        data, etag = endpoint.download()
        if data is None:
            remote, salt = {'version': 1, 'preferences': {}, 'devices': {}}, None
        else:
            remote, salt = crypto.open(data, settings['passphrase'])
            if not isinstance(remote, dict) or remote.get('version') != 1:
                raise RuntimeError('同步数据版本不受支持')
        merged = merge_snapshot(remote, device, preferences, results)
        if merged == remote:
            return merged, data
        sealed = crypto.seal(merged, settings['passphrase'], salt)
        if not active():
            raise RuntimeError('同步连接已变更')
        if endpoint.upload(sealed, etag):
            return merged, sealed
    raise RuntimeError('其它设备正在更新同步文件，请稍后重试')


def pull_github(settings, device, preferences, results, crypto, active):
    endpoint = GitHubSnapshots(settings)
    passphrase = settings['passphrase']
    name = device + '.enc'
    local_records = {key: value for key, value in preferences.items() if value['version'][1] == device}
    read_shards = {}
    for _ in range(5):
        files = endpoint.files()
        if GITHUB_CHECK_FILE not in files:
            if files:
                raise RuntimeError('GitHub 同步目录缺少加密校验文件')
            sealed = crypto.seal(GITHUB_CHECK_RECORD, passphrase, None)
            if not active():
                raise RuntimeError('同步连接已变更')
            endpoint.write(GITHUB_CHECK_FILE, sealed, None)
            continue

        check_record, salt = crypto.open(endpoint.read(files.pop(GITHUB_CHECK_FILE)), passphrase)
        if check_record != GITHUB_CHECK_RECORD:
            raise RuntimeError('GitHub 同步加密校验文件格式无效')

        shards = {}
        for file, sha in files.items():
            source_device = file[:-4]
            key = (source_device, sha)
            if key not in read_shards:
                shard, shard_salt = crypto.open(endpoint.read(sha), passphrase)
                if (not isinstance(shard, dict) or shard.get('version') != 1
                        or shard.get('device') != source_device or shard_salt != salt
                        or not isinstance(shard.get('results'), dict) or not isinstance(shard.get('preferences'), dict)
                        or any(record['version'][1] != source_device for record in shard['preferences'].values())):
                    raise RuntimeError('GitHub 同步文件与设备标识不匹配')
                read_shards[key] = shard
            shards[source_device] = read_shards[key]

        own = shards.get(device, {})
        local = {'version': 1, 'device': device, 'results': results,
                 'preferences': merge_records(own.get('preferences', {}), local_records)}
        if own != local:
            sealed = crypto.seal(local, passphrase, salt)
            if not active():
                raise RuntimeError('同步连接已变更')
            if not endpoint.write(name, sealed, files.get(name)):
                continue
        shards[device] = local
        merged = {'version': 1, 'preferences': {}, 'devices': {}}
        for source_device, shard in shards.items():
            merged['preferences'] = merge_records(merged['preferences'], shard['preferences'])
            merged['devices'][source_device] = shard['results']
        try:
            cache = crypto.seal(merged, passphrase, salt)
        except RuntimeError:
            cache = None  # An oversized local cache does not invalidate committed shards.
        return merged, cache
    raise RuntimeError('GitHub 同步写入冲突或仓库尚未初始化，请检查默认分支后重试')


def collect_camera_results(root):
    daily = read_json(root / 'camera-history.json', {})
    path = root / 'blink-history.sqlite3'
    if not path.exists():
        return daily, []
    connection = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=3)
    try:
        rows = connection.execute('SELECT minute, target, blinks, observed FROM minutes ORDER BY minute, target')
        return daily, [list(row) for row in rows]
    finally:
        connection.close()


class DeviceSync:
    """Capture and apply from the UI thread. Network and serialization run in a worker."""
    def __init__(self, root, source, defaults):
        self.root = root
        self.credentials_path = root / 'sync-credentials.json'
        self.identity_path = root / 'sync-device.json'
        self.defaults = defaults
        self.crypto = SnapshotCrypto(root, source)
        self.lock = threading.Lock()
        self.error = None
        try:
            stored = read_json(self.credentials_path, None)
            self.settings = validate_destination(stored) if stored is not None else None
        except (ValueError, OSError):
            self.settings = None
            self.error = '本机同步设置无法读取，请重新填写'
        self.device = None
        self.generation = 0
        self.next_sync = 0
        self.last_sync = None
        self.running = False
        self.finished = None
        self.results = {}

    def status(self):
        with self.lock:
            settings = self.settings or {}
            return {'enabled': self.settings is not None, 'running': self.running,
                    'provider': settings.get('provider', 'github'), 'repository': settings.get('repository', ''),
                    'supported_providers': SYNC_PROVIDERS,
                    'url': settings.get('url', ''), 'username': settings.get('username', ''),
                    'device_id': self.device if self.settings else None, 'last_sync': self.last_sync, 'error': self.error}

    def configure(self, payload):
        with self.lock:
            action = payload.get('action') if isinstance(payload, dict) else None
            if action == 'now':
                if self.settings is None:
                    raise ValueError('请先启用同步')
                self.next_sync = 0
                return
            if action == 'disable':
                self.credentials_path.unlink(missing_ok=True)
                settings = None
            elif action == 'enable':
                settings = validate_destination(payload)
                atomic_json(self.credentials_path, settings)
            else:
                raise ValueError('无效的同步操作')
            self.settings = settings
            self.generation += 1
            self.next_sync = 0
            self.last_sync = self.error = None
            self.results = {}

    def _identity(self):
        if self.device is None:
            self.device = read_json(self.identity_path, {}).get('id')
            if self.device is None:
                device = uuid.uuid4().hex
                atomic_json(self.identity_path, {'id': device})
                self.device = device
            elif not isinstance(self.device, str) or not DEVICE_FILE.fullmatch(self.device + '.enc'):
                self.device = None
                raise ValueError('本机同步设备标识无效')
        return self.device

    def _metadata(self, settings):
        destination = ('github:' + settings['repository'].lower()
                       if settings.get('provider') == 'github' else settings['url'])
        endpoint = hashlib.sha256(destination.encode()).hexdigest()
        return self.root / 'sync-state' / (endpoint + '.json')

    def _capture_edits(self, metadata, current):
        previous = metadata.get('previous', self.defaults)
        records = metadata.get('records', {}).copy()
        changed = {key for key in previous.keys() | current.keys() if previous.get(key) != current.get(key)}
        if changed:
            revision = max((record['version'][0] for record in records.values()), default=0) + 1
            for key in changed:
                records[key] = {'version': [revision, self.device], 'value': current.get(key)}
        return {'previous': current, 'records': records}

    def _is_active(self, generation):
        with self.lock:
            return self.generation == generation

    def tick(self, capture, read_preferences, apply_preferences):
        with self.lock:
            settings = self.settings
            finished, self.finished = self.finished, None
            generation = self.generation
            should_start = settings is not None and not self.running and time.monotonic() >= self.next_sync
            if should_start:
                self.running = True
                self.next_sync = time.monotonic() + SYNC_INTERVAL
        path = self._metadata(settings) if settings else None
        if finished is not None and finished[0] == generation:
            _, snapshot, error, synced_at = finished
            try:
                if snapshot is not None and error is None:
                    metadata = read_json(path, {})
                    current = read_preferences()
                    combined = merge_records(metadata['records'], snapshot['preferences'])
                    # Edits made while HTTP was in flight follow the newly observed revision.
                    metadata['records'] = combined
                    current_metadata = self._capture_edits(metadata, current)
                    desired = {key: record['value'] for key, record in current_metadata['records'].items()}
                    apply_preferences(desired, current)
                    current_metadata['previous'] = read_preferences()
                    atomic_json(path, current_metadata)
                results = {key: value for key, value in snapshot['devices'].items()
                           if key != self.device} if snapshot is not None else None
            except (OSError, ValueError, TypeError, KeyError, RuntimeError):
                error, results = '无法应用同步数据，请检查本机存储和应用版本', None
            with self.lock:
                if self.generation == generation:
                    self.error = error
                    if results is not None:
                        self.results = results
                        self.last_sync = synced_at
        if should_start:
            try:
                device = self._identity()
                metadata = self._capture_edits(read_json(path, {}), read_preferences())
                atomic_json(path, metadata)
                results = capture()
                threading.Thread(target=self._worker, args=(generation, settings, device, metadata['records'], results),
                                 daemon=True).start()
            except (OSError, ValueError, TypeError, KeyError, RuntimeError):
                with self.lock:
                    self.running = False
                    self.error = '无法读取本机同步数据'

    def _worker(self, generation, settings, device, preferences, results):
        snapshot, error, synced_at = None, None, None
        cache = self._metadata(settings).with_suffix('.enc')
        try:
            results['camera'], results['blink'] = collect_camera_results(self.root)
            snapshot, sealed = pull_and_push(settings, device, preferences, results, self.crypto,
                                             lambda: self._is_active(generation))
            synced_at = time.time()
        except RuntimeError as exc:
            error = str(exc)
        except Exception:
            error = '无法读取同步数据或连接已中断'
        finally:
            if snapshot is not None and sealed is not None and self._is_active(generation):
                try:
                    atomic_write(cache, sealed)
                except OSError:
                    pass  # The online sync succeeded even if the optional cache failed.
            elif snapshot is None and self._is_active(generation) and not self.results:
                try:
                    with cache.open('rb') as stream:
                        sealed = stream.read(MAX_FILE_SIZE + 1)
                    if len(sealed) <= MAX_FILE_SIZE:
                        snapshot, _ = self.crypto.open(sealed, settings['passphrase'])
                        synced_at = cache.stat().st_mtime
                except Exception:
                    pass  # Keep the network error and continue serving local results.
            with self.lock:
                self.finished = (generation, snapshot, error, synced_at)
                self.running = False


def sum_daily(local, sources, fields):
    merged = {day: values.copy() for day, values in local.items()}
    for source in sources:
        for day, values in source.items():
            target = merged.setdefault(day, {})
            for field in fields:
                target[field] = target.get(field, 0) + values.get(field, 0)
            if 'tools' in values:
                tools = target.setdefault('tools', {}).copy()
                for name, duration in values['tools'].items():
                    tools[name] = tools.get(name, 0) + duration
                target['tools'] = tools
    return merged
