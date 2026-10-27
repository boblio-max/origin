"""process.py — Process lifecycle management for OSEE.

Manages the entire lifecycle of running processes rather than merely starting them.
Provides spawn, wait, poll, terminate, kill, and result retrieval operations.

Established operating-system programming concepts. Python's subprocess API and
Java's Process API provide similar low-level capabilities.
"""

import subprocess
import sys
import os
import threading
import time
from dataclasses import dataclass
from typing import Optional, Tuple, Dict, Any


@dataclass
class ProcessResult:
    """Structured execution result from a process."""
    exit_code: Optional[int]
    stdout: str
    stderr: str
    pid: int
    running: bool


class ProcessManager:
    """Manages a running process with full lifecycle control."""

    def __init__(self, process: subprocess.Popen):
        self.process = process
        self._poll_event = threading.Event()
        self._result: Optional[ProcessResult] = None
        self._monitor_thread = threading.Thread(target=self._monitor, daemon=True)
        self._monitor_thread.start()

    def _monitor(self):
        """Background thread that monitors process status."""
        while self.process.poll() is None:
            time.sleep(0.1)
        self._poll_event.set()
        self._result = ProcessResult(
            exit_code=self.process.returncode,
            stdout=self._capture_output(self.process.stdout) if self.process.stdout else "",
            stderr=self._capture_output(self.process.stderr) if self.process.stderr else "",
            pid=self.process.pid,
            running=False,
        )

    def _capture_output(self, stream) -> str:
        """Capture output from a file-like stream."""
        if stream is None:
            return ""
        output = ""
        for line in iter(stream.readline, b""):
            output += line.decode(errors="replace") if isinstance(line, bytes) else line
        stream.close()
        return output

    def spawn(self, cmd: list, cwd: Optional[str] = None) -> bool:
        """Start a program or command.

        Args:
            cmd: Command and arguments as a list.
            cwd: Working directory for the process.

        Returns:
            True if process was successfully spawned.
        """
        try:
            self.process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                shell=False,
            )
            self._result = None
            self._poll_event = threading.Event()
            # Restart monitor thread for new process
            self._monitor_thread = threading.Thread(target=self._monitor, daemon=True)
            self._monitor_thread.start()
            return True
        except Exception as e:
            print(f"[OSEE] Failed to spawn process: {e}")
            return False

    def wait(self, timeout: Optional[float] = None) -> ProcessResult:
        """Wait for the process to finish.

        Args:
            timeout: Maximum time to wait in seconds. None means wait indefinitely.

        Returns:
            ProcessResult with exit code and output.
        """
        self._poll_event.wait(timeout=timeout)
        if self._result is not None:
            return self._result
        # If timeout expired and process still running
        if self.process.poll() is None:
            self.terminate()
        return self._result or ProcessResult(
            exit_code=None,
            stdout="",
            stderr="",
            pid=self.process.pid,
            running=True,
        )

    def poll(self) -> Optional[ProcessResult]:
        """Check whether the process has finished without waiting indefinitely.

        Returns:
            ProcessResult if process has finished, None if still running.
        """
        if self.process.poll() is not None:
            return self._get_result()
        return None

    def _get_result(self) -> ProcessResult:
        """Get the result from the last poll or monitor cycle."""
        if self._result is not None:
            return self._result
        return ProcessResult(
            exit_code=self.process.returncode,
            stdout="",
            stderr="",
            pid=self.process.pid,
            running=self.process.poll() is None,
        )

    def terminate(self):
        """Request that the process stop."""
        try:
            self.process.terminate()
            self._poll_event.set()
            self._monitor_thread.join(timeout=2.0)
        except Exception:
            pass

    def kill(self):
        """Force termination when appropriate."""
        try:
            self.process.kill()
            self._poll_event.set()
            self._monitor_thread.join(timeout=2.0)
        except Exception:
            pass

    def is_running(self) -> bool:
        """Check if the process is still running."""
        return self.process.poll() is None


# Global process registry for OSEE VM access
_process_registry: Dict[int, ProcessManager] = {}
_process_counter = 0


def register_process(pid: int, manager: ProcessManager):
    """Register a process manager by PID for VM access."""
    global _process_registry
    _process_registry[pid] = manager


def get_process(pid: int) -> Optional[ProcessManager]:
    """Get a registered process manager by PID."""
    return _process_registry.get(pid)


def unregister_process(pid: int):
    """Unregister a process manager."""
    global _process_registry
    if pid in _process_registry:
        _process_registry[pid].kill()
        del _process_registry[pid]


def spawn_process(cmd: list, cwd: Optional[str] = None) -> int:
    """Spawn a process and register it for OSEE VM access.

    Returns the PID of the spawned process.
    """
    global _process_counter
    manager = ProcessManager(subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=cwd, stdin=subprocess.DEVNULL))
    _process_counter += 1
    register_process(_process_counter, manager)
    return _process_counter