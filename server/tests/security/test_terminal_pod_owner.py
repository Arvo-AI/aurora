from types import SimpleNamespace
from unittest.mock import Mock
import pytest


def test_a_pod_can_only_be_reused_by_its_original_owner_and_session():
    from utils.terminal.terminal_pod_manager import TerminalPodManager
    manager = object.__new__(TerminalPodManager)
    manager.namespace = "fixture"
    manager.core_v1 = Mock()
    pod = SimpleNamespace(metadata=SimpleNamespace(uid="pod-1", labels={"app":"user-terminal"},
                annotations={"user-id-original": "user-1", "session-id-original": "session-1"}))
    manager.core_v1.read_namespaced_pod.return_value = pod
    assert manager.read_owned_pod("terminal", "user-1", "session-1", uid="pod-1") is pod
    for user, session, uid in [("user-2", "session-1", "pod-1"), ("user-1", "session-2", "pod-1"),
                               ("user-1", "session-1", "pod-2")]:
        with pytest.raises(PermissionError):
            manager.read_owned_pod("terminal", user, session, uid=uid)


def test_pod_names_preserve_identity_boundaries():
    from utils.terminal.terminal_pod_manager import TerminalPodManager
    manager = object.__new__(TerminalPodManager)
    a = manager.generate_pod_name("fixture", "member-session")
    b = manager.generate_pod_name("fixture-member", "session")
    assert a != b and len(a.rsplit("-", 1)[1]) >= 32
