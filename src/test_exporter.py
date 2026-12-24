import pytest
from celery.events.receiver import EventReceiver  # type: ignore

from .exporter import transform_option_value


def test_broker_password_is_not_logged_on_connection_error(
    exporter_instance, mocker, capsys
):
    # Regression test for https://github.com/danihodovic/celery-exporter/issues/308
    mocker.patch("src.exporter.start_http_server")
    mocker.patch.object(
        EventReceiver, "capture", side_effect=ConnectionResetError("reset by peer")
    )
    exporter_instance.cfg["broker_url"] = "memory://user:s3cr3t-pw@localhost//"
    exporter_instance.cfg["retry_interval"] = 0

    with pytest.raises(ConnectionResetError):
        exporter_instance.run(exporter_instance.cfg)

    output = capsys.readouterr().out
    assert "celery-exporter exception 'reset by peer'" in output
    assert "Traceback (most recent call last)" in output
    assert "s3cr3t-pw" not in output


def test_transform_option_value():
    test_cases = [
        {"input": "1423", "expected": 1423},
        {"input": '{"password": "pass"}', "expected": {"password": "pass"}},
        {
            "input": '{invalid_json: "value"}',
            "expected": '{invalid_json: "value"}',
        },
        {"input": "my_master", "expected": "my_master"},
    ]

    for case in test_cases:
        assert transform_option_value(case["input"]) == case["expected"]
