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

""" Generic utility functions for artifacts plugin """

from typing import Tuple

from tools import VaultClient


# Default single-file upload limit when the vault secret is unset (MB).
DEFAULT_MAX_FILE_UPLOAD_SIZE_MB = 150

# Valid bucket permission values
VALID_BUCKET_PERMISSIONS = {'read', 'write'}

# What the existence check says about one file
FILE_STATUS_EXISTS = 'exists'
FILE_STATUS_NOT_FOUND = 'not_found'
FILE_STATUS_FORBIDDEN = 'forbidden'
FILE_STATUS_UNKNOWN = 'unknown'

PLATFORM_MANAGED_BUCKETS = frozenset({'skill-files'})
PLATFORM_MANAGED_BUCKET_ERROR = 'This bucket is managed by the platform'


def extract_project_id(project):
    """
    Get the project id from either a dict (v2 path) or a Project ORM object
    (S3 route path). Returns None if neither shape is present.
    """
    if project is None:
        return None
    if isinstance(project, dict):
        return project.get('id')
    return getattr(project, 'id', None)


def get_max_upload_bytes(project_id) -> int:
    """
    Max single-file upload size in bytes.

    Shares the vault knob ``chat_max_file_upload_size_mb`` with the chat
    attachment path so one secret governs every upload route. Falls back to
    the default on any vault error so a vault hiccup never blocks uploads.
    """
    try:
        secrets = VaultClient(project_id).get_all_secrets()
        mb = int(secrets.get('chat_max_file_upload_size_mb', DEFAULT_MAX_FILE_UPLOAD_SIZE_MB))
    except Exception:  # pylint: disable=W0703
        mb = DEFAULT_MAX_FILE_UPLOAD_SIZE_MB
    return mb * 1024 * 1024


def parse_filepath(filepath: str) -> Tuple[str, str]:
    """
    Parse filepath into bucket and filename components.
    
    Args:
        filepath: File path in format /{bucket}/{filename} or {bucket}/{filename}
        
    Returns:
        Tuple of (bucket, filename)
        
    Raises:
        ValueError: If filepath format is invalid
    """
    # Remove leading slash if present
    path = filepath.lstrip('/')
    
    if '/' not in path:
        raise ValueError(f"Invalid filepath format: {filepath}. Expected /{'{bucket}'}/{'{filename}'}")
    
    # Split on first slash only - filename may contain additional slashes (folders)
    bucket, filename = path.split('/', 1)
    
    if not bucket or not filename:
        raise ValueError(f"Invalid filepath format: {filepath}. Bucket and filename required.")
    
    return bucket, filename


def make_filepath(bucket: str, filename: str) -> str:
    """
    Construct filepath from bucket and filename.

    Args:
        bucket: Bucket name
        filename: File name (may include folder path)

    Returns:
        Filepath string in format /{bucket}/{filename}
    """
    return f"/{bucket}/{filename}"


def check_bucket_perm_from_dict(bucket_permissions: dict, bucket: str, required: str) -> bool:
    """
    Core permission check logic used by both REST API and S3 routes.

    Blacklist logic:
    - Empty dict {} = unrestricted access to all buckets
    - Bucket not in dict = no restriction for this bucket (allowed)
    - Bucket in dict with [] = explicitly blocked (no access)
    - Bucket in dict with ['read'] = read-only
    - Bucket in dict with ['read', 'write'] = full access

    Args:
        bucket_permissions: The bucket_permissions dict from a credential
        bucket: Bucket name to check
        required: Required permission - 'read' or 'write'

    Returns:
        True if permission is granted, False otherwise
    """
    if not bucket_permissions:
        return True

    # Bucket not in dict = no restriction = allowed
    if bucket not in bucket_permissions:
        return True

    # Bucket explicitly in dict - check permissions
    allowed = bucket_permissions[bucket]
    if not allowed:
        return False  # Explicitly set to [] = blocked

    if required == 'read':
        return True
    return 'write' in allowed


def check_bucket_permission(project_id: int, user_id: int, bucket: str, required: str) -> bool:
    """
    Check if a user has the required permission for a bucket.

    Uses the S3 credentials system to determine bucket-level access.
    Empty bucket_permissions means unrestricted access (for backwards compatibility).

    Args:
        project_id: Project ID
        user_id: User ID to check permissions for
        bucket: Bucket name
        required: Required permission - 'read' or 'write'

    Returns:
        True if user has permission, False otherwise
    """
    from tools import context

    try:
        credentials = context.rpc_manager.timeout(5).s3_credentials_list_by_project(
            project_id=project_id
        )

        for cred in credentials:
            if cred.get('user_id') != user_id:
                continue
            if not cred.get('is_active', True):
                continue

            return check_bucket_perm_from_dict(
                cred.get('bucket_permissions', {}), bucket, required
            )

        # No credential found for this user - allow access (user hasn't set up S3 credentials)
        # This maintains backwards compatibility: users without S3 credentials use project-level access
        return True
    except Exception as e:
        from pylon.core.tools import log
        log.error("Failed to check bucket permission: %s", e)
        return False


def is_platform_managed_bucket(project_id: int, bucket: str) -> bool:
    """Whether the bucket belongs to the platform, so the artifacts surface must neither expose nor change it."""
    return (bucket or '').removeprefix(f'p--{project_id}.') in PLATFORM_MANAGED_BUCKETS


def require_bucket_write_permission(get_bucket_from_request):
    """
    Decorator factory for bucket write permission checks on REST API endpoints.

    Args:
        get_bucket_from_request: Function that extracts bucket name from request context.
                                 Signature: (request, **kwargs) -> str

    Usage:
        @require_bucket_write_permission(lambda req, **kw: kw.get('bucket'))
        def post(self, project_id: int, bucket: str):
            ...
    """
    from functools import wraps
    from flask import request
    from tools import auth

    def decorator(f):
        @wraps(f)
        def wrapper(self, project_id: int, *args, **kwargs):
            user = auth.current_user()
            user_id = user.get('id') if user else None
            bucket = get_bucket_from_request(request, **kwargs)

            if is_platform_managed_bucket(project_id, bucket):
                return {'error': PLATFORM_MANAGED_BUCKET_ERROR}, 403
            if user_id and bucket and not check_bucket_permission(project_id, user_id, bucket, 'write'):
                return {'error': 'You have read-only permission for this bucket'}, 403

            return f(self, project_id, *args, **kwargs)
        return wrapper
    return decorator


def require_bucket_read_permission(get_bucket_from_request):
    """
    Decorator factory for bucket read permission checks on REST API endpoints.

    Args:
        get_bucket_from_request: Function that extracts bucket name from request context.
                                 Signature: (request, **kwargs) -> str

    Usage:
        @require_bucket_read_permission(lambda req, **kw: kw.get('bucket'))
        def get(self, project_id: int, bucket: str):
            ...
    """
    from functools import wraps
    from flask import request
    from tools import auth

    def decorator(f):
        @wraps(f)
        def wrapper(self, project_id: int, *args, **kwargs):
            user = auth.current_user()
            user_id = user.get('id') if user else None
            bucket = get_bucket_from_request(request, **kwargs)

            if is_platform_managed_bucket(project_id, bucket):
                return {'error': PLATFORM_MANAGED_BUCKET_ERROR}, 403
            if user_id and bucket and not check_bucket_permission(project_id, user_id, bucket, 'read'):
                return {'error': 'You do not have access to this bucket'}, 403

            return f(self, project_id, *args, **kwargs)
        return wrapper
    return decorator



