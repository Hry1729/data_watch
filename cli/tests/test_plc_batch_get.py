"""``plc batch-get`` 走 Backend，输出 JSON，不打开本机 PLC 连接。"""

from __future__ import annotations

import json

from typer.testing import CliRunner

import cli.main as main_module
from cli.tests.test_command_policy_coverage import _leaf_commands
from typer.main import get_command


runner = CliRunner()


def test_batch_get_is_registered_without_a_write_command() -> None:
    commands = set(_leaf_commands(get_command(main_module.app)))
    assert "plc batch-get" in commands
    assert "plc write" not in commands


def test_batch_get_posts_diagnosis_api_and_prints_json(monkeypatch) -> None:
    captured = {}

    class Session:
        def __init__(self, _state) -> None:
            return None

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def authorize(self, command: str) -> dict:
            assert command == "plc batch-get"
            return {"userName": "operator", "permissions": ["device_monitor:diagnosis:batch_read"]}

        def request(self, method, path, *, json_body=None, params=None):
            captured["method"] = method
            captured["path"] = path
            captured["body"] = json_body
            return {
                "request_id": "req-cli",
                "historical_evidence": {"coverage": "partial", "tags": []},
                "post_fault_live": {
                    "status": "completed",
                    "points": [{"tag": "DB1.DBB0", "value": 3, "quality": 0, "source": "live_once"}],
                },
            }

    monkeypatch.setattr("cli.commands.common.AuthorizedSession", Session)
    result = runner.invoke(
        main_module.app,
        [
            "plc", "batch-get",
            "--device", "QC100",
            "--address", "DB1.DBB0",
            "--address", "DB1.DBB1",
            "--event-id", "evt-9",
            "--alarm-time", "1700000000000",
            "--history-before-ms", "1000",
            "--history-after-ms", "500",
            "--timeout", "1",
        ],
    )
    assert result.exit_code == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["command"] == "plc batch-get"
    assert payload["data"]["historical_evidence"]["coverage"] == "partial"
    assert payload["data"]["post_fault_live"]["points"][0]["value"] == 3
    assert captured["method"] == "POST"
    assert captured["path"] == "/api/device-monitor/diagnosis/batch-read"
    assert captured["body"]["deviceCode"] == "QC100"
    assert [item["address"] for item in captured["body"]["points"]] == ["DB1.DBB0", "DB1.DBB1"]
    assert captured["body"]["points"][0]["pointId"] == "DB1.DBB0"
    assert captured["body"]["eventId"] == "evt-9"
    assert captured["body"]["historyBeforeMs"] == 1000
    assert captured["body"]["liveReadMissing"] is True
