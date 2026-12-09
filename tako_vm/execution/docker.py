"""
Docker utilities for container management.

Shared utilities for Docker operations across worker and sandbox.
"""

import logging
import platform
import subprocess
import uuid
from typing import Optional

logger = logging.getLogger(__name__)


def is_native_linux() -> bool:
    """
    Check whether this process runs on Linux.

    It reads ``platform.system()`` of the process that runs ``docker``. A
    TakoVM started on macOS or Windows, where Docker is Docker Desktop, reads
    False; a TakoVM that itself runs in a Linux container reads True on any
    host, Docker Desktop included.

    Returns:
        True if this process runs on Linux, False otherwise
    """
    return platform.system() == "Linux"


def generate_container_name(prefix: str, job_id: Optional[str] = None) -> str:
    """
    Generate a unique container name for tracking.

    Uses job_id if provided, otherwise generates a UUID-based name
    to avoid collisions under high concurrency.

    Args:
        prefix: Container name prefix (e.g., "tako", "tako-sandbox")
        job_id: Optional job ID to include in name

    Returns:
        Unique container name like "tako-abc123" or "tako-a1b2c3d4"
    """
    if job_id:
        return f"{prefix}-{job_id}"
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def kill_container(container_name: str) -> None:
    """
    Kill and remove a container by name.

    Called on timeout or exception to clean up orphaned containers.
    When subprocess.run() times out, it kills the `docker run` CLI process
    but the container keeps running in the Docker daemon. This function
    ensures the container is properly stopped.

    Silently ignores errors (container may not exist or already be stopped).

    Args:
        container_name: Name of the container to kill
    """
    try:
        subprocess.run(
            ["docker", "kill", container_name],
            capture_output=True,
            timeout=10,
            check=False,
        )
        logger.debug("Killed container %s", container_name)
    except Exception as e:
        # Ignore errors - container may not exist or already be stopped
        logger.debug("Failed to kill container %s: %s", container_name, e)
