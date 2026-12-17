import signal
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from apps.api.app.config import Settings
from apps.notifications import main as runtime


@pytest.mark.parametrize('value', ['-1001', '0', '1,,2', 'name', '1.5', '9223372036854775808', '１', ','])
def test_alert_recipients_reject_invalid_or_non_private_ids(value):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, operational_alerts_recipient_ids=value)


def test_alert_configuration_defaults_and_normalization():
    settings = Settings(_env_file=None)
    assert not settings.operational_alerts_enabled
    assert settings.alert_recipient_ids == ()
    settings = Settings(_env_file=None, operational_alerts_recipient_ids=' 42, 007,42 ')
    assert settings.alert_recipient_ids == (42, 7)
    for values in ({'operational_alerts_interval_seconds': 0}, {'operational_alerts_batch_size': 101}):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, **values)


@pytest.mark.parametrize('missing', ['disabled', 'bot', 'url', 'recipients'])
def test_disabled_or_incomplete_process_never_constructs_external_clients(monkeypatch, missing):
    values = dict(operational_alerts_enabled=True, telegram_bot_token='test-only',
                  telegram_web_app_url='https://panel.example', operational_alerts_recipient_ids='42')
    values[{'disabled': 'operational_alerts_enabled', 'bot': 'telegram_bot_token',
            'url': 'telegram_web_app_url', 'recipients': 'operational_alerts_recipient_ids'}[missing]] = False if missing == 'disabled' else ''
    monkeypatch.setattr(runtime, 'Settings', lambda: Settings(_env_file=None, **values))
    constructors = []
    for name in ['Database', 'Telemetry', 'TelegramApi', 'AlertNotificationService']:
        constructor = Mock(side_effect=AssertionError('must not initialize'))
        monkeypatch.setattr(runtime, name, constructor)
        constructors.append(constructor)
    runtime.main()
    assert all(not item.called for item in constructors)


@pytest.mark.parametrize('failure', [False, True])
def test_process_stops_after_signal_and_sanitizes_loop_errors(monkeypatch, caplog, failure):
    settings = Settings(_env_file=None, operational_alerts_enabled=True, telegram_bot_token='test-only',
                        telegram_web_app_url='https://panel.example', operational_alerts_recipient_ids='42')
    monkeypatch.setattr(runtime, 'Settings', lambda: settings)
    handlers = {}
    monkeypatch.setattr(runtime.signal, 'signal', lambda key, value: handlers.__setitem__(key, value))
    database, telemetry, service = Mock(), Mock(), Mock()
    monkeypatch.setattr(runtime, 'Database', lambda _: database)
    monkeypatch.setattr(runtime, 'Telemetry', lambda *args, **kwargs: telemetry)
    monkeypatch.setattr(runtime, 'TelegramApi', lambda *args, **kwargs: Mock())
    monkeypatch.setattr(runtime, 'CredentialObserver', lambda *args, **kwargs: Mock())
    def cycle():
        handlers[signal.SIGTERM](signal.SIGTERM, None)
        if failure:
            raise RuntimeError('sensitive-test-payload')
    service.run_once.side_effect = cycle
    factory = Mock(return_value=service)
    monkeypatch.setattr(runtime, 'AlertNotificationService', factory)
    runtime.main()
    assert service.run_once.call_count == 1
    assert factory.call_args.kwargs['should_stop']()
    database.dispose.assert_called_once()
    telemetry.close.assert_called_once()
    assert 'sensitive-test-payload' not in caplog.text
    if failure:
        assert 'code=scan_failed' in caplog.text
