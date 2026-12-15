"""What a gcloud command is given to find its account and project.

The account and project are written to a properties file on the calling
service's disk. With pod isolation the command runs in another pod, which never
sees that file, so both must also be in the environment that travels with it.
"""

import shutil

import chat.backend.agent.tools.cloud_exec_tool as cloud_exec_tool


def test_account_and_project_travel_with_the_command(monkeypatch):
    monkeypatch.setattr(cloud_exec_tool, "get_mode_from_context", lambda: "ask")
    monkeypatch.setattr(
        cloud_exec_tool,
        "generate_contextual_access_token",
        lambda *args, **kwargs: {
            "access_token": "token-1",
            "project_id": "project-1",
            "service_account_email": "aurora@project-1.iam.gserviceaccount.com",
        },
    )

    ok, project_id, _, env = cloud_exec_tool.setup_gcp_environment_isolated("user-1")
    shutil.rmtree(env["_gcloud_tmpdir"], ignore_errors=True)

    assert ok and project_id == "project-1"
    assert env["CLOUDSDK_CORE_ACCOUNT"] == "aurora@project-1.iam.gserviceaccount.com"
    assert env["CLOUDSDK_CORE_PROJECT"] == "project-1"
