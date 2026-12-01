"""Bucket list: `with_size=false` skips the per-bucket file walk, and tags come from one batched meta load."""
import importlib.util
import sys
from pathlib import Path

_SIBLING = Path(__file__).with_name('test_7185_platform_managed_bucket.py')
_spec = importlib.util.spec_from_file_location('artifacts_bucket_harness', _SIBLING)
_harness = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _harness
_spec.loader.exec_module(_harness)

FakeMinioClient = _harness.FakeMinioClient
_bucket_api = _harness._bucket_api
artifacts = _harness.artifacts
INSTANCES = _harness.INSTANCES


class CountingClient(FakeMinioClient):
    batched = True

    def __init__(self, project, configuration_title=None):
        super().__init__(project, configuration_title)
        self.size_calls = []
        self.tag_calls = []
        self.meta_calls = []
        if not self.batched:
            self.load_metas = None

    def list_bucket(self):
        return ['reports', 'alpha']

    def get_bucket_size(self, bucket):
        self.size_calls.append(bucket)
        return 10

    def get_bucket_tags(self, bucket):
        self.tag_calls.append(bucket)
        return {'TagSet': [{'Key': 'type', 'Value': 'x'}]}

    def load_metas(self, buckets):
        self.meta_calls.append(list(buckets))
        return {b: {'tags': {'type': 'y'}} if b == 'alpha' else {} for b in buckets}


class LegacyClient(CountingClient):
    batched = False


def _use(artifacts, monkeypatch, cls):
    monkeypatch.setattr(artifacts['api.v2.buckets'], 'MinioClient', cls)
    return _bucket_api(artifacts, 2)


def test_default_listing_keeps_size_for_the_ui(artifacts, monkeypatch):
    api = _use(artifacts, monkeypatch, CountingClient)

    body, status = api.get(2)

    assert status == 200
    assert [r['name'] for r in body['rows']] == ['alpha', 'reports']
    assert all('size' in r for r in body['rows'])


def test_with_size_false_never_walks_files(artifacts, monkeypatch):
    artifacts['request'].args = {'with_size': 'false'}
    api = _use(artifacts, monkeypatch, CountingClient)

    body, _ = api.get(2)

    assert all('size' not in r for r in body['rows'])
    client = INSTANCES[-1]
    assert client.size_calls == []


def test_tags_are_loaded_in_one_batch(artifacts, monkeypatch):
    api = _use(artifacts, monkeypatch, CountingClient)

    body, _ = api.get(2)

    client = INSTANCES[-1]
    assert len(client.meta_calls) == 1
    assert client.tag_calls == []
    assert {r['name']: r['tags'] for r in body['rows']} == {'alpha': {'type': 'y'}, 'reports': {}}


def test_engine_without_batch_loader_falls_back_to_per_bucket_tags(artifacts, monkeypatch):
    api = _use(artifacts, monkeypatch, LegacyClient)

    body, _ = api.get(2)

    client = INSTANCES[-1]
    assert sorted(client.tag_calls) == ['alpha', 'reports']
    assert body['rows'][0]['tags'] == {'type': 'x'}
