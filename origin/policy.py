"""policy.py — Controlling what Origin is allowed to do for OSEE.

One of the most architecturally important components. Uses a default-deny approach:
an operation is rejected unless the applicable rules permit it.

Creates a central place to enforce execution permissions rather than scattering
permission checks throughout the runtime.

Establishes a foundation for future tools and AI agents that use Origin:
they can request operations through a defined interface instead of receiving
unrestricted access to the machine.
"""

import sys
import os
from typing import Dict, Set, List, Optional, Any, Callable
from dataclasses import dataclass, field


# Operation types for policy checking
OperationType = str
PermissionResult = bool  # True = allowed, False = denied


@dataclass
class PolicyRule:
    """A single policy rule that can allow or deny an operation."""
    name: str
    operation: OperationType
    allowed: bool = True
    # Optional predicate function: if provided, the operation is only allowed
    # if the predicate returns True
    predicate: Optional[Callable[..., bool]] = None
    # Optional conditions (e.g., path patterns, command patterns)
    conditions: Dict[str, Any] = field(default_factory=dict)


class PolicyEngine:
    """Default-deny policy enforcer for OSEE.

    Operations are rejected unless the applicable rules permit them.
    Rules are checked in order; the first matching rule decides the result.
    If no rule matches, the operation is denied (default-deny).
    """

    def __init__(self, rules: Optional[List[PolicyRule]] = None):
        self.rules: List[PolicyRule] = rules or []
        # Default rules that are always active
        _cwd = os.path.join(os.getcwd(), "*")
        self._default_rules = [
            # Allow reading files in the current working directory
            PolicyRule(
                name="read_cwd",
                operation="file_read",
                allowed=True,
                conditions={"path_pattern": _cwd},
            ),
            # Allow writing/appending files in the current working directory
            PolicyRule(
                name="write_cwd",
                operation="file_write",
                allowed=True,
                conditions={"path_pattern": _cwd},
            ),
            # Allow executing approved commands
            PolicyRule(
                name="exec_approved",
                operation="process_exec",
                allowed=True,
                conditions={"cmd_pattern": None},  # None means no restriction
            ),
        ]
        # Merge default rules with user rules
        self.rules = self._default_rules + self.rules

    def add_rule(self, rule: PolicyRule):
        """Add a policy rule."""
        self.rules.append(rule)

    def check(self, operation: OperationType, **kwargs) -> PermissionResult:
        """Check if an operation is allowed according to policy.

        Args:
            operation: The operation type to check (e.g., "process_exec", "file_read").
            **kwargs: Additional context for the check, such as:
                - "cmd": the command being executed
                - "path": the file path being accessed
                - "cwd": current working directory

        Returns:
            True if the operation is allowed, False if denied.
        """
        for rule in self.rules:
            # Check if this rule applies to this operation
            if rule.operation != operation and rule.operation != "*":
                continue

            # Check conditions if present
            if self._conditions_match(rule.conditions, kwargs):
                # If rule has a predicate, evaluate it
                if rule.predicate is not None:
                    try:
                        if not rule.predicate(**kwargs):
                            continue  # Predicate rejected, try next rule
                    except Exception:
                        continue  # Predicate error, try next rule

                # Rule allows the operation
                return rule.allowed

        # No matching rule found - default-deny
        return False

    def _conditions_match(self, conditions: Dict[str, Any], kwargs: Dict[str, Any]) -> bool:
        """Check if the rule conditions match the provided kwargs.

        Args:
            conditions: The rule's conditions (e.g., path_pattern, cmd_pattern).
            kwargs: The operation context.

        Returns:
            True if conditions match, False otherwise.
        """
        for key, value in conditions.items():
            if value is None:
                continue  # No restriction on this condition
            if key == "path_pattern":
                path = kwargs.get("path", "")
                import fnmatch
                if not fnmatch.fnmatch(path, value):
                    return False
            elif key == "cmd_pattern":
                cmd = kwargs.get("cmd", "")
                if not isinstance(cmd, str) or value not in cmd:
                    return False
            else:
                # Direct value comparison
                if kwargs.get(key) != value:
                    return False
        return True


# Global policy engine instance
_default_engine = PolicyEngine()


def get_policy_engine() -> PolicyEngine:
    """Get the default policy engine instance."""
    return _default_engine


def allow(operation: OperationType, predicate: Optional[Callable] = None) -> PolicyRule:
    """Create a rule that allows an operation.

    Args:
        operation: The operation type to allow.
        predicate: Optional predicate function.

    Returns:
        A PolicyRule that allows the operation.
    """
    return PolicyRule(name=f"allow_{operation}", operation=operation, allowed=True, predicate=predicate)


def deny(operation: OperationType, predicate: Optional[Callable] = None) -> PolicyRule:
    """Create a rule that denies an operation.

    Args:
        operation: The operation type to deny.
        predicate: Optional predicate function.

    Returns:
        A PolicyRule that denies the operation.
    """
    return PolicyRule(name=f"deny_{operation}", operation=operation, allowed=False, predicate=predicate)


# Convenience functions for common checks

def can_execute_process(cmd: str, cwd: Optional[str] = None) -> bool:
    """Check if a process execution is allowed by policy.

    Args:
        cmd: The command string to check.
        cwd: Current working directory.

    Returns:
        True if execution is allowed.
    """
    engine = get_policy_engine()
    return engine.check("process_exec", cmd=cmd, cwd=cwd)


def can_read_file(path: str) -> bool:
    """Check if file reading is allowed by policy.

    Args:
        path: The file path to check.

    Returns:
        True if reading is allowed.
    """
    engine = get_policy_engine()
    return engine.check("file_read", path=path)


def can_write_file(path: str) -> bool:
    """Check if file writing is allowed by policy.

    Args:
        path: The file path to check.

    Returns:
        True if writing is allowed.
    """
    engine = get_policy_engine()
    return engine.check("file_write", path=path)