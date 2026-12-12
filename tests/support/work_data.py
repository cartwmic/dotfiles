"""The desktop profiles the render tests name, and the local data keys each one requires (docs/profiles.md, "Local data keys").

Placeholder values only (documentation addresses): a test that renders a profile gets these, never a real host or key. Imported by
tests/seat-policy/test_conformance.py, tests/container-mode/test_container_mode.py and tests/profiles/render_diff.py.
"""

PROFILES = ("personal", "axon-work-computer")
WORK_DATA = {"workGitHost": "git.example.test", "workGlmBaseUrl": "https://gateway.test", "workGlmKeyRef": "op://test/gateway",
             "workGlmModelId": "test-model", "workAwsProfile": "test-aws", "workDevportalMcpUrlRef": "op://test/devportal"}
_HOST = {"address": "192.0.2.1", "user": "tester"}
_PHONE = {"wgAddress": "192.0.2.2", "lanAddress": "192.0.2.3", "user": "tester"}
PERSONAL_DATA = {"rustdesk": {"server": "192.0.2.4"},
                 "sshHosts": {"kgate": _HOST, "dailyPhone": _PHONE, "sshPhone": _PHONE, "server": _HOST, "laptop": _HOST}}


def data_for(profile):
    """The local data keys a render of PROFILE needs (none the test does not name)."""
    if profile == "axon-work-computer":
        return dict(WORK_DATA)
    if profile == "personal":
        return {k: (dict(v) if isinstance(v, dict) else v) for k, v in PERSONAL_DATA.items()}
    raise KeyError("unknown profile: %r" % profile)
