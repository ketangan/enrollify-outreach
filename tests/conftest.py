import pytest


@pytest.fixture(autouse=True)
def block_live_network(monkeypatch):
    """A missing test double must fail instead of spending API credits."""
    import socket
    original = socket.socket.connect
    original_ex = socket.socket.connect_ex

    def guard(method):
        def connect(sock, address):
            if sock.family in {socket.AF_INET, socket.AF_INET6}:
                raise AssertionError("Tests must not connect to live network services")
            return method(sock, address)
        return connect

    monkeypatch.setattr(socket.socket, "connect", guard(original))
    monkeypatch.setattr(socket.socket, "connect_ex", guard(original_ex))


@pytest.fixture(autouse=True)
def block_live_internal_notifications(monkeypatch, request):
    """Prevent tests from sending real operational emails."""
    if request.path.name == "test_gmail_client.py":
        return

    from src import gmail_client

    def blocked_notification(*args, **kwargs):
        raise AssertionError(
            "Tests must not send real Gmail notifications. "
            "Monkeypatch the script-level summary sender or gmail_client."
        )

    monkeypatch.setattr(
        gmail_client,
        "send_internal_notification",
        blocked_notification,
    )


@pytest.fixture(autouse=True)
def block_live_r2_uploads(monkeypatch, request):
    """Prevent tests from writing to the real R2 bucket.

    r2_storage.is_configured() reads real credentials from .env, so on any
    machine with the site-generator's R2 keys set up, unstubbed tests would
    silently upload real objects to the production bucket that serves
    sites.mypontora.com instead of exercising the local-disk fallback they
    were written to test. This had left ~990 fake test orgs (7800+ objects)
    sitting in production storage. Tests that need is_configured() to
    return True can still monkeypatch it back themselves.
    """
    if request.path.name == "test_r2_storage.py":
        return

    from src import r2_storage

    monkeypatch.setattr(r2_storage, "is_configured", lambda: False)


@pytest.fixture(autouse=True)
def block_live_mock_content_llm_calls(monkeypatch, request):
    """Prevent broad tests from escaping into Anthropic.

    The dedicated mock_content_llm tests pass fake clients and are allowed to
    exercise the parser wrappers. All other tests must stub the higher-level
    inference function they need; otherwise a missing mock can burn real
    Anthropic credits and sit through SDK retries.
    """
    if request.path.name == "test_mock_content_llm.py":
        return

    from src import mock_content_llm

    def blocked_call(*args, **kwargs):
        raise AssertionError(
            "Tests must not call Anthropic through mock_content_llm. "
            "Monkeypatch infer_program_labels, infer_theme_colors, "
            "infer_owner_name, or infer_category_offerings in this test."
        )

    monkeypatch.setattr(mock_content_llm, "_call_with_retry", blocked_call)


@pytest.fixture(scope="session", autouse=True)
def offline_zip_data(tmp_path_factory):
    """GeoNames US postal codes (CA and Austin 78701), via pgeocode.
    https://download.geonames.org/export/zip/ (CC BY 4.0).
    Keep the generated index out of the user's real cache.
    """
    from pathlib import Path
    import shutil
    import pgeocode

    cache = tmp_path_factory.mktemp("postal")
    shutil.copyfile(Path(__file__).parent / "fixtures/zip_sample.csv", cache / "US.txt")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pgeocode, "STORAGE_DIR", str(cache))
        yield
