import re
from datetime import datetime

from dateutil.relativedelta import relativedelta
from werkzeug.exceptions import Forbidden
from hurry.filesize import size

from flask import request

from pylon.core.tools import log
from tools import MinioClient, api_tools, auth, register_openapi

from ...models.pd.api_models import BucketCreateRequest, BucketUpdateRequest, BucketPatchRequest
from ...utils.utils import (
    PLATFORM_MANAGED_BUCKET_ERROR, is_platform_managed_bucket, require_bucket_write_permission,
)


def _update_bucket_tags(mc, bucket, new_tags):
    response = mc.get_bucket_tags(bucket)
    existing_tags = {
        tag['Key']: tag['Value']
        for tag in response.get('TagSet', [])
    } if response else {}
    existing_tags.update(new_tags)
    mc.set_bucket_tags(bucket=bucket, tags=existing_tags)


def calculate_retention_days(project, expiration_value, expiration_measure):
    data_retention_limit = project.get_data_retention_limit()
    days = data_retention_limit or None
    if expiration_value and expiration_measure:
        today_date = datetime.today().date()
        expiration_date = today_date + relativedelta(**{expiration_measure: int(expiration_value)})
        time_delta = expiration_date - today_date
        days = time_delta.days
        if data_retention_limit != -1 and days > data_retention_limit:
            raise Forbidden(description="The data retention limit allowed in the project has been exceeded")
    return days


class ProjectAPI(api_tools.APIModeHandler):
    @register_openapi(
        name="List Buckets",
        description="List all S3 buckets for a project.",
        mcp_tool=True,
        mcp_description="Use this tool when you need to discover which buckets exist in a project before listing files or uploading artifacts. Do not use this tool to inspect files inside a bucket — use List Artifacts. Do not use to create, update, or pin buckets. This is the top-level discovery endpoint for project storage structure.",
        parameters=[
            {"name": "project_id", "in": "path", "schema": {"type": "integer"},
             "description": "Project identifier."},
            {"name": "configuration_title", "in": "query", "schema": {"type": "string"},
             "description": "Optional S3 configuration title override."},
            {"name": "with_size", "in": "query", "schema": {"type": "boolean", "default": True},
             "description": "Set to false to omit sizes. Sizes are the stored ones (recalculated nightly and on every upload or delete), see size_updated_at."},
        ],
        available_to_users=True,
    )
    @auth.decorators.check_api(["configuration.artifacts.artifacts.view"])
    def get(self, project_id: int):
        project = self.module.context.rpc_manager.call.project_get_or_404(project_id=project_id)
        configuration_title = request.args.get('configuration_title')
        try:
            mc = MinioClient(project, configuration_title=configuration_title)
        except AttributeError:
            return {'error': f'Error accessing s3: {configuration_title}'}, 400
        buckets = [bucket for bucket in mc.list_bucket() if not is_platform_managed_bucket(project_id, bucket)]

        # Apply bucket-level access filter for non-admin users
        current_user = auth.current_user()
        user_id = current_user.get('id')
        rpc = self.module.context.rpc_manager
        user_is_admin = rpc.call.admin_check_user_is_admin(project_id, user_id)
        if not user_is_admin:
            cred = rpc.call.s3_credentials_list_by_project(project_id=project_id)
            user_cred = next((c for c in cred if c.get('user_id') == user_id and c.get('is_active', True)), None)
            if user_cred:
                bucket_permissions = user_cred.get('bucket_permissions', {})
                if bucket_permissions:
                    buckets = [b for b in buckets if b in bucket_permissions]

        with_size = request.args.get('with_size', 'true').lower() != 'false'
        load_metas = getattr(mc, 'load_metas', None)
        # Engines without load_metas fall back to one tag lookup per bucket.
        metas = load_metas(buckets) if callable(load_metas) else None
        get_stored_sizes = getattr(mc, 'get_stored_sizes', None)
        sizes = get_stored_sizes(buckets, metas=metas) if with_size and callable(get_stored_sizes) else {}
        rows = []
        for bucket in buckets:
            if metas is not None:
                tags = (metas.get(bucket) or {}).get('tags') or {}
            else:
                response = mc.get_bucket_tags(bucket)
                tags = {tag['Key']: tag['Value'] for tag in response['TagSet']} if response else {}
            row = dict(name=bucket, tags=tags, id=mc.format_bucket_name(bucket))
            if with_size:
                stored = sizes.get(bucket)
                if stored:
                    row['size'] = size(stored['size'])
                    row['size_updated_at'] = stored['size_updated_at']
                else:
                    row['size'] = size(mc.get_bucket_size(bucket)) if get_stored_sizes is None else size(0)
                    row['size_updated_at'] = None
            rows.append(row)
        rows.sort(key=lambda x: x['name'])
        return {"total": len(rows), "rows": rows}, 200

    @register_openapi(
        name="Create Bucket",
        description="Create a new S3 bucket with an optional retention policy.",
        mcp_tool=True,
        mcp_description="Use this tool when you need a new storage container for artifacts in a project. Do not use this tool to upload files — create the bucket first, then use Upload Artifact. Do not use to change retention on an existing bucket — use Update Bucket Retention. This tool has important side effects: retention policies can trigger automatic file deletion later, so it should be chosen only when a new bucket is actually needed.",
        parameters=[
            {"name": "project_id", "in": "path", "schema": {"type": "integer"},
             "description": "Project identifier."},
            {"name": "configuration_title", "in": "query", "schema": {"type": "string"},
             "description": "Optional S3 configuration title override."},
        ],
        request_body=BucketCreateRequest,
        available_to_users=True,
    )
    @auth.decorators.check_api(["configuration.artifacts.artifacts.create"])
    def post(self, project_id: int):
        args = request.json
        bucket = args.get("name").replace("_", "").replace(" ", "").lower()
        if not bucket:
            return {"message": "Name of bucket not provided"}, 400

        # regular expression to validate bucket name
        # ^[a-zA-Z] ensures the name starts with a letter
        # [a-zA-Z0-9-]* ensures the rest of the name contains only letters, numbers, and hyphens
        bucket_pattern = r"^[a-z][a-z0-9-]*$"

        if not re.match(bucket_pattern, bucket):
            return {
                "message": "Invalid bucket name. Bucket name must start with a "
                "letter and contain only letters, numbers, and hyphens."
            }, 400
        if is_platform_managed_bucket(project_id, bucket):
            return {'error': PLATFORM_MANAGED_BUCKET_ERROR}, 403

        expiration_measure = args.get("expiration_measure")
        expiration_value = args.get("expiration_value")

        # Set default to 1 year if no expiration provided
        if expiration_value is None and expiration_measure is None:
            expiration_value = 1
            expiration_measure = "years"

        configuration_title = request.args.get('configuration_title')

        project = self.module.context.rpc_manager.call.project_get_or_404(project_id=project_id)
        try:
            mc = MinioClient(project, configuration_title=configuration_title)
        except AttributeError:
            return {'error': f'Error accessing s3: {configuration_title}'}, 400

        if mc.bucket_exists(bucket):
            return {"message": f"Bucket with name {bucket} already exists"}, 400

        days = calculate_retention_days(project, expiration_value, expiration_measure)
        response = mc.create_bucket(bucket=bucket, bucket_type='local')
        if isinstance(response, dict) and response['Location'] and days:
            mc.configure_bucket_lifecycle(bucket=bucket, days=days)

            today = datetime.today().date()
            expiration_date = today + relativedelta(**{expiration_measure: int(expiration_value)})
            _update_bucket_tags(mc, bucket, {
                'expiration_date': expiration_date.isoformat(),
                'notified_warnings': '',
            })

            if days <= 1:
                try:
                    current_user = auth.current_user()
                    user_id = current_user.get('id')
                    if user_id:
                        self.module.context.event_manager.fire_event(
                            'notifications_stream', {
                                'project_id': project_id,
                                'user_id': user_id,
                                'meta': {
                                    'bucket_name': bucket,
                                    'expiration_date': expiration_date.isoformat(),
                                    'days_remaining': days,
                                    'warning_threshold': 0,
                                    'message': (
                                        f'Bucket [{bucket}]() will start deleting files '
                                        f'in 24 hours according to its retention policy (files are removed based '
                                        f"on each file's creation date; the bucket itself will remain)."
                                    ),
                                },
                                'event_type': 'bucket_expiration_warning',
                            }
                        )
                except Exception as e:
                    log.warning('Failed to send immediate bucket expiration notification: %s', e)

            return {
                "message": "Created",
                "id": response['Location'].lstrip('/'),
                'name': mc.purify_bucket_name(bucket)
            }, 200
        else:
            return {"message": response}, 400

    @register_openapi(
        name="Update Bucket Retention",
        description="Update the retention policy of an existing bucket.",
        mcp_tool=True,
        mcp_description="Use this tool when you need to change how long files in an existing bucket are retained before lifecycle deletion begins. Do not use this tool to rename a bucket, create a new bucket, or upload files. Do not use when you only want to pin or unpin a bucket — use Patch Bucket. This tool changes deletion behavior for files, so it should be treated as a storage-governance operation rather than a cosmetic update.",
        parameters=[
            {"name": "project_id", "in": "path", "schema": {"type": "integer"},
             "description": "Project identifier."},
            {"name": "configuration_title", "in": "query", "schema": {"type": "string"},
             "description": "Optional S3 configuration title override."},
        ],
        request_body=BucketUpdateRequest,
        available_to_users=True,
    )
    @auth.decorators.check_api({
        "permissions": ["configuration.artifacts.artifacts.edit"],
        "recommended_roles": {
            "administration": {"admin": True, "viewer": False, "editor": True},
            "default": {"admin": True, "viewer": False, "editor": True},
        }})
    @require_bucket_write_permission(lambda req, **kw: (req.json or {}).get('name', '').replace('_', '').replace(' ', '').lower())
    def put(self, project_id: int):
        args = request.json
        bucket = args.get("name").replace("_", "").replace(" ", "").lower()
        if not bucket:
            return {"message": "Name of bucket not provided"}, 400

        expiration_measure = args.get("expiration_measure")
        expiration_value = args.get("expiration_value")
        configuration_title = request.args.get('configuration_title')

        project = self.module.context.rpc_manager.call.project_get_or_404(project_id=project_id)
        try:
            mc = MinioClient(project, configuration_title=configuration_title)
        except AttributeError:
            return {'error': f'Error accessing s3: {configuration_title}'}, 400
        days = calculate_retention_days(project, expiration_value, expiration_measure)
        if days:
            try:
                mc.configure_bucket_lifecycle(bucket=bucket, days=days)

                today = datetime.today().date()
                expiration_date = today + relativedelta(**{expiration_measure: int(expiration_value)})
                _update_bucket_tags(mc, bucket, {
                    'expiration_date': expiration_date.isoformat(),
                    'notified_warnings': '',
                })

                if days <= 1:
                    try:
                        current_user = auth.current_user()
                        user_id = current_user.get('id')
                        if user_id:
                            self.module.context.event_manager.fire_event(
                                'notifications_stream', {
                                    'project_id': project_id,
                                    'user_id': user_id,
                                    'meta': {
                                        'bucket_name': bucket,
                                        'expiration_date': expiration_date.isoformat(),
                                        'days_remaining': days,
                                        'warning_threshold': 0,
                                        'message': (
                                            f'Bucket [{bucket}]() will start deleting files '
                                            f'in 24 hours according to its retention policy (files are removed based '
                                            f"on each file's creation date; the bucket itself will remain)."
                                        ),
                                    },
                                    'event_type': 'bucket_expiration_warning',
                                }
                            )
                    except Exception as e:
                        log.warning('Failed to send bucket expiration notification on update: %s', e)

                return {"message": f"Updated", "id": f"p--{project_id}.{bucket}"}, 200
            except Exception as e:
                return {"message": str(e), "id": f"p--{project_id}.{bucket}"}, 400
        else:
            return {"message": "The data retention limit not specify or provided data is not correct"}, 400

    @register_openapi(
        name="Delete Bucket",
        description="Delete a bucket by name.",
        parameters=[
            {"name": "project_id", "in": "path", "schema": {"type": "integer"},
             "description": "Project identifier."},
            {"name": "name", "in": "query", "schema": {"type": "string"},
             "description": "Bucket name to delete."},
            {"name": "configuration_title", "in": "query", "schema": {"type": "string"},
             "description": "Optional S3 configuration title override."},
        ],
        available_to_users=True,
    )
    @auth.decorators.check_api(["configuration.artifacts.artifacts.delete"])
    def delete(self, project_id: int):
        if is_platform_managed_bucket(project_id, request.args.get('name')):
            return {'error': PLATFORM_MANAGED_BUCKET_ERROR}, 403
        configuration_title = request.args.get('configuration_title')
        project = self.module.context.rpc_manager.call.project_get_or_404(project_id=project_id)
        try:
            mc = MinioClient(project, configuration_title=configuration_title)
        except AttributeError:
            return {'error': f'Error accessing s3: {configuration_title}'}, 400
        mc.remove_bucket(request.args["name"])
        return {"message": "Deleted"}, 200

    @register_openapi(
        name="Patch Bucket",
        description="Update bucket metadata tags (e.g. pin/unpin a bucket).",
        mcp_tool=True,
        mcp_description="Use this tool when you need to change lightweight bucket metadata such as pinned state for UI or organizational purposes. Do not use this tool to change retention, create a bucket, or upload/delete files. Do not use for any action that affects stored objects directly. This is a metadata-only bucket update endpoint.",
        parameters=[
            {"name": "project_id", "in": "path", "schema": {"type": "integer"},
             "description": "Project identifier."},
            {"name": "name", "in": "query", "schema": {"type": "string"},
             "description": "Bucket name to patch."},
            {"name": "configuration_title", "in": "query", "schema": {"type": "string"},
             "description": "Optional S3 configuration title override."},
        ],
        request_body=BucketPatchRequest,
        available_to_users=True,
    )
    @auth.decorators.check_api({
        "permissions": ["configuration.artifacts.artifacts.edit"],
        "recommended_roles": {
            "administration": {"admin": True, "viewer": False, "editor": True},
            "default": {"admin": True, "viewer": False, "editor": True},
        }})
    @require_bucket_write_permission(lambda req, **kw: req.args.get('name'))
    def patch(self, project_id: int):
        bucket = request.args.get("name")
        if not bucket:
            return {"message": "Name of bucket not provided"}, 400

        project = self.module.context.rpc_manager.call.project_get_or_404(project_id=project_id)
        configuration_title = request.args.get('configuration_title')
        try:
            mc = MinioClient(project, configuration_title=configuration_title)
        except AttributeError:
            return {'error': f'Error accessing s3: {configuration_title}'}, 400

        args = request.json or {}
        tags = {}
        if 'is_pinned' in args:
            tags['is_pinned'] = 'true' if args['is_pinned'] else 'false'

        if not tags:
            return {"message": "No valid fields to update"}, 400

        _update_bucket_tags(mc, bucket, tags)
        return {"message": "Updated"}, 200



class API(api_tools.APIBase):
    url_params = [
        '<int:project_id>',
        '<string:mode>/<int:project_id>',
    ]

    mode_handlers = {
        'default': ProjectAPI,
        # 'administration': AdminAPI
    }
