"""system.py — Understanding the machine for OSEE.

Provides information about the environment in which Origin is operating.
Initial version exposes OS and platform details, available system resources,
runtime and environment information, and relevant paths and execution context.
"""

import os
import sys
import platform
import subprocess
import json
from dataclasses import dataclass
from typing import Dict, Any, Optional, Tuple


@dataclass
class SystemInfo:
    """Structured system information snapshot."""
    platform: str
    system: str
    release: str
    version: str
    machine: str
    processor: str
    python_version: str
    python_executable: str
    working_directory: str
    origin_home: str


def get_system_info() -> SystemInfo:
    """Get structured system information.

    Returns:
        SystemInfo object with details about the environment.
    """
    return SystemInfo(
        platform=platform.platform(),
        system=platform.system(),
        release=platform.release(),
        version=platform.version(),
        machine=platform.machine(),
        processor=platform.processor() or "unknown",
        python_version=sys.version.split()[0],
        python_executable=sys.executable,
        working_directory=os.getcwd(),
        origin_home=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    )


def get_environment_vars() -> Dict[str, str]:
    """Get relevant environment variables.

    Returns:
        Dictionary of environment variables.
    """
    # Return a subset of relevant vars
    relevant = ["PATH", "HOME", "USER", "TEMP", "TMP", "ORIGIN_HOME"]
    result = {}
    for key in relevant:
        val = os.environ.get(key)
        if val is not None:
            result[key] = val
    return result


def get_os_paths() -> Dict[str, str]:
    """Get OS-specific paths relevant to Origin execution.

    Returns:
        Dictionary of important paths.
    """
    return {
        "temp": os.environ.get("TEMP", os.path.join(os.environ.get("USERPROFILE", "."), "Temp")) if os.name == "nt" else os.environ.get("TMPDIR", "/tmp"),
        "home": os.path.expanduser("~"),
        "cwd": os.getcwd(),
        "origin": os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    }


def execute_command(cmd: list, cwd: Optional[str] = None) -> Tuple[int, str, str]:
    """Execute a command and return its result.

    Args:
        cmd: Command and arguments as a list.
        cwd: Working directory for the command.

    Returns:
        Tuple of (exit_code, stdout, stderr).
    """
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            cwd=cwd,
            timeout=30,
        )
        return result.returncode, result.stdout, result.stderr
    except subprocess.TimeoutExpired:
        return -1, "", "Command timed out"
    except Exception as e:
        return -1, "", str(e)


def check_os() -> str:
    """Check the operating system name.

    Returns:
        'nt' for Windows, 'posix' for Linux/macOS.
    """
    return os.name


# Convenience function for the VM
def info() -> Dict[str, Any]:
    """Return system info as a dictionary for easy VM access.

    Returns:
        Dictionary with system information.
    """
    info = get_system_info()
    return {
        "platform": info.platform,
        "system": info.system,
        "release": info.release,
        "version": info.version,
        "machine": info.machine,
        "processor": info.processor,
        "python_version": info.python_version,
        "python_executable": info.python_executable,
        "working_directory": info.working_directory,
        "origin_home": info.origin_home,
    }