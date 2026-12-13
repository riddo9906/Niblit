from modules import venue_desk
import httpx


def test_missing_adapter_listener_has_distinct_diagnostic():
    error = venue_desk._adapter_failure(error=httpx.ConnectError("connection refused"))
    assert error.status_code == 503
    assert error.detail["code"] == "adapter_unreachable"
    assert error.detail["state"] == "listener_missing"


def test_unauthorized_adapter_handshake_has_distinct_diagnostic():
    class Response:
        status_code = 403

        @staticmethod
        def json():
            return {"error": "core_process_identity_required"}

    error = venue_desk._adapter_failure(response=Response())
    assert error.status_code == 503
    assert error.detail["code"] == "adapter_unauthorized"
    assert error.detail["state"] == "core_handshake_rejected"


def test_unattached_terminal_has_distinct_diagnostic():
    class Response:
        status_code = 503

        @staticmethod
        def json():
            return {"error": "terminal_unavailable"}

    error = venue_desk._adapter_failure(response=Response())
    assert error.status_code == 503
    assert error.detail["code"] == "terminal_unavailable"
    assert error.detail["state"] == "terminal_unattached"


def test_account_unavailable_has_distinct_diagnostic():
    class Response:
        status_code = 503

        @staticmethod
        def json():
            return {"error": "account_unavailable"}

    error = venue_desk._adapter_failure(response=Response())
    assert error.status_code == 503
    assert error.detail["code"] == "account_unavailable"
    assert error.detail["state"] == "account_unavailable"
