"""#8157: a HEAD answer carries the object's real size, so the Canvas and the agent do not see 0 for a non-empty file."""
import importlib.util
from pathlib import Path

from flask import Flask

RESPONSES = Path(__file__).resolve().parents[2] / 's3' / 'responses.py'


def _load_responses():
    spec = importlib.util.spec_from_file_location('artifacts_8157_responses', RESPONSES)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _head(content_length):
    responses = _load_responses()
    app = Flask('head_8157')

    @app.route('/object', methods=['HEAD'])
    def head_object():
        return responses.head_response(content_length=content_length, content_type='text/html', etag='"e"')

    return app.test_client().head('/object')


def test_head_response_keeps_the_object_size():
    response = _head(2048)
    assert response.status_code == 200
    assert response.headers['Content-Length'] == '2048'
    assert response.headers['Content-Type'].startswith('text/html')
    assert response.headers['ETag'] == '"e"'


def test_head_response_reports_zero_for_an_empty_object():
    assert _head(0).headers['Content-Length'] == '0'
