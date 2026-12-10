# pylint: disable=C0116
#
#   Copyright 2026 EPAM Systems
#
#   Licensed under the Apache License, Version 2.0 (the "License");
#   you may not use this file except in compliance with the License.
#   You may obtain a copy of the License at
#
#       http://www.apache.org/licenses/LICENSE-2.0
#
#   Unless required by applicable law or agreed to in writing, software
#   distributed under the License is distributed on an "AS IS" BASIS,
#   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#   See the License for the specific language governing permissions and
#   limitations under the License.

""" Artifact existence check — tells which of the given files are still in their buckets """

from flask import request
from pylon.core.tools import log

from tools import MinioClient, api_tools, auth, register_openapi

from ...utils.utils import (
    check_bucket_permission, is_platform_managed_bucket,
    FILE_STATUS_EXISTS, FILE_STATUS_NOT_FOUND, FILE_STATUS_FORBIDDEN, FILE_STATUS_UNKNOWN,
)

MAX_FILES_PER_CHECK = 100


def _parse_files(payload) -> list:
    """The ``files`` of the request body as (bucket, path) pairs; ``None`` when the body is malformed."""
    files = payload.get('files') if isinstance(payload, dict) else None
    if not isinstance(files, list):
        return None
    parsed = []
    for item in files:
        bucket = item.get('bucket') if isinstance(item, dict) else None
        path = item.get('path') if isinstance(item, dict) else None
        if not isinstance(bucket, str) or not isinstance(path, str) or not bucket or not path:
            return None
        parsed.append((bucket, path))
    return parsed


class ProjectAPI(api_tools.APIModeHandler):
    @register_openapi(
        name="Check Artifacts Exist",
        description=(
            "Check which of the given files still exist in their buckets, without listing the buckets. "
            f"Takes up to {MAX_FILES_PER_CHECK} files. Each result has the status exists, not_found, "
            "forbidden (the bucket is not readable by the user) or unknown (the storage could not be asked)."
        ),
        parameters=[
            {"name": "project_id", "in": "path", "schema": {"type": "integer"},
             "description": "Project identifier."},
            {"name": "configuration_title", "in": "query", "schema": {"type": "string"},
             "description": "Optional S3 configuration title override."},
        ],
        request_body={
            "required": True,
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "properties": {
                            "files": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "bucket": {"type": "string"},
                                        "path": {"type": "string"},
                                    },
                                    "required": ["bucket", "path"],
                                },
                            }
                        },
                        "required": ["files"],
                    }
                }
            },
        },
        available_to_users=True,
    )
    @auth.decorators.check_api(["configuration.artifacts.artifacts.view"])
    def post(self, project_id: int):
        files = _parse_files(request.get_json(silent=True))
        if files is None:
            return {'error': 'files must be a list of objects with bucket and path'}, 400
        if len(files) > MAX_FILES_PER_CHECK:
            return {'error': f'At most {MAX_FILES_PER_CHECK} files can be checked at once'}, 400

        user = auth.current_user()
        user_id = user.get('id') if user else None
        project = self.module.context.rpc_manager.call.project_get_or_404(project_id=project_id)
        configuration_title = request.args.get('configuration_title')
        try:
            mc = MinioClient(project, configuration_title=configuration_title)
        except AttributeError:
            return {'error': f'Error accessing s3: {configuration_title}'}, 400

        bucket_states = {}  # one permission check and one bucket lookup per bucket, not per file

        def bucket_state(bucket: str) -> str:
            if bucket not in bucket_states:
                bucket_states[bucket] = self._bucket_state(mc, project_id, user_id, bucket)
            return bucket_states[bucket]

        results = []
        for bucket, path in files:
            status = bucket_state(bucket)
            if status == FILE_STATUS_EXISTS:  # the bucket is readable: the file itself decides
                status = self._file_status(mc, bucket, path)
            results.append({'bucket': bucket, 'path': path, 'status': status})
        return {'results': results}, 200

    @staticmethod
    def _bucket_state(mc, project_id: int, user_id, bucket: str) -> str:
        """``exists`` when the user may read the bucket and it is there; otherwise why its files cannot be seen."""
        if is_platform_managed_bucket(project_id, bucket):
            return FILE_STATUS_FORBIDDEN
        if user_id and not check_bucket_permission(project_id, user_id, bucket, 'read'):
            return FILE_STATUS_FORBIDDEN
        try:
            return FILE_STATUS_EXISTS if mc.bucket_exists(bucket) else FILE_STATUS_NOT_FOUND
        except Exception:  # pylint: disable=W0703
            log.warning('Could not look up bucket %s', bucket, exc_info=True)
            return FILE_STATUS_UNKNOWN

    @staticmethod
    def _file_status(mc, bucket: str, path: str) -> str:
        try:
            exists = mc.is_file_exist(mc.format_bucket_name(bucket), path)
        except Exception:  # pylint: disable=W0703
            # A storage failure does not say the file is gone
            log.warning('Could not look up file %s/%s', bucket, path, exc_info=True)
            return FILE_STATUS_UNKNOWN
        return FILE_STATUS_EXISTS if exists else FILE_STATUS_NOT_FOUND


class API(api_tools.APIBase):
    url_params = [
        '<int:project_id>',
        '<string:mode>/<int:project_id>',
    ]

    mode_handlers = {
        'default': ProjectAPI,
    }
