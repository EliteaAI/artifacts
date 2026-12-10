"""#7590: the chat checks which of the files it shows still exist, without listing the buckets."""
import importlib
import sys
import types
from pathlib import Path

import pytest

ARTIFACTS_ROOT = Path(__file__).resolve().parents[2]
PKG = 'artifacts_7590'


def _passthrough(*args, **kwargs):
    return lambda func: func


class FakeRequest:
    def __init__(self):
        self.args = {}
        self.body = {}

    def get_json(self, silent=False):
        return self.body


class FakeMinioClient:
    """Project storage with one bucket; asking for the bucket or a file is counted."""

    def __init__(self, project, configuration_title=None):
        self.buckets = {'reports': {'a.html', 'dir/b.txt'}}
        self.bucket_lookups = []
        self.file_lookups = []
        INSTANCES.append(self)

    def format_bucket_name(self, bucket):
        return f'p--1.{bucket}'

    def bucket_exists(self, bucket):
        self.bucket_lookups.append(bucket)
        return bucket in self.buckets

    def is_file_exist(self, bucket, file_name):
        self.file_lookups.append((bucket, file_name))
        return file_name in self.buckets[bucket.removeprefix('p--1.')]

    def list_files(self, bucket):
        raise AssertionError('the existence check must not list a bucket')


INSTANCES = []


def _package(monkeypatch, name, path):
    package = types.ModuleType(name)
    package.__path__ = [str(path)]
    monkeypatch.setitem(sys.modules, name, package)


@pytest.fixture
def exists_api(monkeypatch):
    """The real existence endpoint and utils, with flask, auth and storage stubbed."""
    INSTANCES.clear()
    request = FakeRequest()
    tools = sys.modules['tools']
    monkeypatch.setattr(tools, 'MinioClient', FakeMinioClient)
    monkeypatch.setattr(tools, 'VaultClient', object, raising=False)
    monkeypatch.setattr(tools, 'context', types.SimpleNamespace(), raising=False)
    monkeypatch.setattr(tools, 'auth', types.SimpleNamespace(
        current_user=lambda: {'id': 5}, decorators=types.SimpleNamespace(check_api=_passthrough),
    ), raising=False)
    monkeypatch.setattr(tools, 'api_tools', types.SimpleNamespace(APIModeHandler=object, APIBase=object), raising=False)
    monkeypatch.setattr(tools, 'register_openapi', _passthrough, raising=False)
    monkeypatch.setitem(sys.modules, 'flask', types.SimpleNamespace(request=request, Response=object))
    for name, path in (('', ''), ('.utils', 'utils'), ('.api', 'api'), ('.api.v2', 'api/v2')):
        _package(monkeypatch, PKG + name, ARTIFACTS_ROOT / path)
    modules = {}
    for name in ('utils.utils', 'api.v2.artifact_exists'):
        monkeypatch.delitem(sys.modules, f'{PKG}.{name}', raising=False)
        modules[name] = importlib.import_module(f'{PKG}.{name}')
        monkeypatch.setitem(sys.modules, f'{PKG}.{name}', modules[name])
    monkeypatch.setattr(modules['api.v2.artifact_exists'], 'check_bucket_permission', lambda *args: True)

    api = modules['api.v2.artifact_exists'].ProjectAPI()
    api.module = types.SimpleNamespace(context=types.SimpleNamespace(rpc_manager=types.SimpleNamespace(
        call=types.SimpleNamespace(project_get_or_404=lambda project_id: {'id': project_id}))))

    def check(files, project_id=1):
        request.body = {'files': files}
        return api.post(project_id)

    return types.SimpleNamespace(check=check, request=request, modules=modules, endpoint=modules['api.v2.artifact_exists'])


def _file(bucket, path):
    return {'bucket': bucket, 'path': path}


def test_tells_apart_the_files_that_exist_and_the_ones_deleted(exists_api):
    body, status = exists_api.check([_file('reports', 'a.html'), _file('reports', 'gone.html'),
                                     _file('reports', 'dir/b.txt')])

    assert status == 200
    assert [(r['path'], r['status']) for r in body['results']] == [
        ('a.html', 'exists'), ('gone.html', 'not_found'), ('dir/b.txt', 'exists')]


def test_never_lists_a_bucket_and_looks_a_bucket_up_once(exists_api):
    exists_api.check([_file('reports', 'a.html'), _file('reports', 'gone.html'), _file('reports', 'dir/b.txt')])

    client = INSTANCES[0]
    assert client.bucket_lookups == ['reports']
    assert len(client.file_lookups) == 3


def test_a_deleted_bucket_makes_its_files_not_found_without_asking_for_each(exists_api):
    body, _ = exists_api.check([_file('old', 'a.html'), _file('old', 'b.html')])

    assert [r['status'] for r in body['results']] == ['not_found', 'not_found']
    assert INSTANCES[0].file_lookups == []


def test_a_bucket_the_user_may_not_read_is_forbidden_not_missing(exists_api, monkeypatch):
    monkeypatch.setattr(
        exists_api.endpoint, 'check_bucket_permission', lambda project_id, user_id, bucket, perm: bucket != 'secret'
    )

    body, _ = exists_api.check([_file('secret', 'a.html'), _file('reports', 'a.html')])

    assert [r['status'] for r in body['results']] == ['forbidden', 'exists']
    assert INSTANCES[0].bucket_lookups == ['reports']


def test_the_platform_managed_bucket_is_forbidden(exists_api):
    body, _ = exists_api.check([_file('skill-files', 'x.md')])

    assert body['results'][0]['status'] == 'forbidden'
    assert INSTANCES[0].bucket_lookups == []


def test_a_storage_failure_is_unknown_so_a_file_is_never_reported_deleted_by_mistake(exists_api, monkeypatch):
    def broken(self, bucket, file_name):
        raise RuntimeError('storage down')

    monkeypatch.setattr(FakeMinioClient, 'is_file_exist', broken)

    body, _ = exists_api.check([_file('reports', 'a.html')])

    assert body['results'][0]['status'] == 'unknown'


def test_a_storage_failure_on_the_bucket_is_unknown_too(exists_api, monkeypatch):
    def broken(self, bucket):
        raise RuntimeError('storage down')

    monkeypatch.setattr(FakeMinioClient, 'bucket_exists', broken)

    body, _ = exists_api.check([_file('reports', 'a.html')])

    assert body['results'][0]['status'] == 'unknown'


@pytest.mark.parametrize('payload', [
    None, {}, {'files': 'a'}, {'files': [{'bucket': 'reports'}]}, {'files': [{'bucket': '', 'path': 'a'}]},
    {'files': ['reports/a.html']},
])
def test_a_malformed_body_is_a_bad_request(exists_api, payload):
    exists_api.request.body = payload
    api = exists_api.modules['api.v2.artifact_exists'].ProjectAPI()
    api.module = types.SimpleNamespace()

    body, status = api.post(1)

    assert status == 400
    assert 'error' in body


def test_too_many_files_are_refused(exists_api):
    limit = exists_api.modules['api.v2.artifact_exists'].MAX_FILES_PER_CHECK

    body, status = exists_api.check([_file('reports', f'{i}.html') for i in range(limit + 1)])

    assert status == 400
    assert str(limit) in body['error']
    assert exists_api.check([_file('reports', f'{i}.html') for i in range(limit)])[1] == 200
