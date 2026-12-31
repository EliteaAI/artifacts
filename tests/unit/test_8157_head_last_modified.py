"""#8157: a HEAD answer carries the object's real last-modified time, not the time of the request."""
import importlib
import sys
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest

ARTIFACTS_ROOT = Path(__file__).resolve().parents[2]
PKG = 'artifacts_8157'
MODIFIED = datetime(2026, 12, 9, 10, 49, 3, tzinfo=timezone.utc)
HTTP_MODIFIED = 'Wed, 09 Dec 2026 10:49:03 GMT'


class S3Engine:
    """S3/MinIO engine: has a boto3 client that can answer for one key."""

    def __init__(self, project=None):
        self.s3_client = types.SimpleNamespace(head_object=self._head)
        self.heads = []

    def _head(self, Bucket, Key):  # pylint: disable=C0103
        self.heads.append((Bucket, Key))
        return {'LastModified': MODIFIED}

    def format_bucket_name(self, bucket):
        return f'p--1.{bucket}'

    def list_files(self, bucket):
        raise AssertionError('the S3 engine must not list the bucket')


class ListingEngine:
    """Filesystem / libcloud engine: only the file listing knows the modified time (ISO string, no zone)."""

    def __init__(self, project=None):
        self.listed = 0

    def list_files(self, bucket):
        self.listed += 1
        return [{'name': 'other.txt', 'size': 1, 'modified': '2020-01-01T00:00:00'},
                {'name': 'a.txt', 'size': 5, 'modified': '2026-12-09T10:49:03.123456'}]


class BrokenEngine:
    def __init__(self, project=None):
        self.s3_client = types.SimpleNamespace(head_object=self._head)

    def _head(self, **kwargs):
        raise RuntimeError('boom')

    def format_bucket_name(self, bucket):
        return bucket

    def list_files(self, bucket):
        raise RuntimeError('boom')


def _package(monkeypatch, name, path):
    package = types.ModuleType(name)
    package.__path__ = [str(path)]
    monkeypatch.setitem(sys.modules, name, package)


@pytest.fixture
def handler_module(monkeypatch):
    log = types.SimpleNamespace(**{n: (lambda *a, **k: None) for n in ('debug', 'info', 'warning', 'error', 'exception')})
    for name, attrs in (('pylon', {}), ('pylon.core', {}), ('pylon.core.tools', {'log': log})):
        module = types.ModuleType(name)
        module.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, module)
    tools = types.ModuleType('tools')
    tools.MinioClient = S3Engine
    tools.VaultClient = object
    monkeypatch.setitem(sys.modules, 'tools', tools)
    for name, path in (('', ''), ('.s3', 's3'), ('.s3.handlers', 's3/handlers'), ('.utils', 'utils')):
        _package(monkeypatch, PKG + name, ARTIFACTS_ROOT / path)
    monkeypatch.setitem(sys.modules, 'flask', types.SimpleNamespace(request=None, Response=object))
    for name in ('utils.utils', 's3.responses', 's3.handlers.object'):
        monkeypatch.delitem(sys.modules, f'{PKG}.{name}', raising=False)
    return importlib.import_module(f'{PKG}.s3.handlers.object')


def _handler(module, engine):
    handler = module.ObjectHandler.__new__(module.ObjectHandler)
    handler.mc = engine
    return handler


def test_s3_engine_reports_the_stored_modified_time_with_one_direct_lookup(handler_module):
    engine = S3Engine()

    assert _handler(handler_module, engine)._get_last_modified('reports', 'a.txt') == HTTP_MODIFIED
    assert engine.heads == [('p--1.reports', 'a.txt')]


def test_listing_engines_report_the_modified_time_from_the_file_listing(handler_module):
    engine = ListingEngine()

    assert _handler(handler_module, engine)._get_last_modified('reports', 'a.txt') == 'Wed, 09 Dec 2026 10:49:03 GMT'


def test_a_modified_time_that_cannot_be_read_is_left_out_instead_of_replaced_by_now(handler_module):
    assert _handler(handler_module, BrokenEngine())._get_last_modified('reports', 'a.txt') == ''
    assert _handler(handler_module, ListingEngine())._get_last_modified('reports', 'missing.txt') == ''


def test_a_zone_aware_time_is_converted_to_utc(handler_module):
    plus_two = datetime.fromisoformat('2026-12-09T12:49:03+02:00')

    assert handler_module.ObjectHandler._http_date(plus_two) == HTTP_MODIFIED
    assert handler_module.ObjectHandler._http_date('2026-12-09T10:49:03Z') == HTTP_MODIFIED
    assert handler_module.ObjectHandler._http_date(None) == ''
