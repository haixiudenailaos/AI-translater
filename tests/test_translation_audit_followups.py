"""Regression coverage for mixed secret migration and frozen transport endpoints."""

import json

import httpx
import pytest

from src.api.base_api import BaseAPI
from src.application.translation_admission import resolve_translation_admission
from src.config.config_manager import ConfigManager
from src.domain.errors import TranslationAdmissionError
from src.domain.secret import StorageStatus


class MixedMigrationStore:
    def __init__(self, failing_status, persisted=None):
        self.failing_status = failing_status
        self.persisted = dict(persisted or {})
        self.session = {}

    def store(self, identifier, key):
        status = self.failing_status if identifier == "preset:pending" else StorageStatus.PERSISTED
        if status is StorageStatus.PERSISTED:
            self.persisted[identifier] = key
        elif status is StorageStatus.SESSION_ONLY:
            self.session[identifier] = key
        return status

    def retrieve(self, identifier):
        return self.session.get(identifier, self.persisted.get(identifier, ""))

    def delete(self, identifier):
        self.persisted.pop(identifier, None)
        self.session.pop(identifier, None)
        return True


@pytest.mark.parametrize("failing_status", [StorageStatus.FAILED, StorageStatus.SESSION_ONLY])
@pytest.mark.parametrize("pending_first", [True, False])
def test_mixed_preset_migration_preserves_original_until_all_keys_are_durable(
    tmp_app_paths, failing_status, pending_first, caplog
):
    payload = {
        "ready": {"model_name": "model-a", "api_key": "synthetic-ready-key"},
        "pending": {"model_name": "model-b", "api_key": "synthetic-pending-key"},
    }
    if pending_first:
        payload = dict(reversed(list(payload.items())))
    path = tmp_app_paths.config_dir / "api_presets.json"
    original = json.dumps(payload, indent=3).encode("utf-8")
    path.write_bytes(original)
    store = MixedMigrationStore(failing_status)
    manager = ConfigManager(app_paths=tmp_app_paths, secret_store=store)

    first = manager.load_api_presets()
    assert first["pending"]["api_key"] == payload["pending"]["api_key"]
    assert path.read_bytes() == original
    assert not (path.parent / ".translation_runtime_backups").exists()

    # A new process retains durable storage, but no session-only overrides.
    restarted_store = MixedMigrationStore(failing_status, store.persisted)
    restarted = ConfigManager(app_paths=tmp_app_paths, secret_store=restarted_store)
    after_restart = restarted.load_api_presets()
    for name, data in payload.items():
        assert after_restart[name]["api_key"] == data["api_key"]
        assert data["api_key"] not in caplog.text
    assert path.read_bytes() == original

    # Retry cleanup only once the remaining secret really becomes durable.
    restarted_store.failing_status = StorageStatus.PERSISTED
    recovered = restarted.load_api_presets()
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    for name, data in payload.items():
        assert "api_key" not in on_disk[name]
        assert restarted_store.persisted[f"preset:{name}"] == data["api_key"]
        assert recovered[name]["api_key"] == data["api_key"]


@pytest.mark.parametrize(
    ("original_url", "changed_url"),
    [
        ("https://localhost/v1", "http://localhost/v1"),
        ("https://api.deepseek.com/v1", "https://api.deepseek.com:9443/v1"),
        ("https://api.deepseek.com/v1", "https://api.deepseek.com/alternate"),
    ],
)
@pytest.mark.parametrize("replace_transport", [True, False])
@pytest.mark.parametrize("streaming", [True, False])
@pytest.mark.parametrize("cache_hit", [True, False])
def test_changed_endpoint_rejects_old_run_before_cache_or_http(
    original_url, changed_url, replace_transport, streaming, cache_hit
):
    config = {
        "provider": "deepseek",
        "model_name": "deepseek-v4-pro",
        "base_url": original_url,
        "api_key": "synthetic-key",
        "enable_stream": streaming,
        "enable_cache": False,
        "api_max_attempts": 1,
    }
    frozen = resolve_translation_admission(config)
    api = BaseAPI(dict(config, base_url=changed_url) if replace_transport else config)
    if not replace_transport:
        api.base_url = changed_url
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(500, text="unexpected request")

    class SpyCache:
        gets = 0

        def get(self, text, context):
            self.gets += 1
            return "cached" if cache_hit else None

    cache = SpyCache()
    api.cache = cache
    api._current_client.close()
    api._current_client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(TranslationAdmissionError) as excinfo:
            api.translate_document_stream(
                "synthetic source", None, {}, expected_identity_digest=frozen.identity_digest
            )
        assert excinfo.value.reason_code == "identity_changed"
        assert cache.gets == 0
        assert requests == []
    finally:
        api.close()


@pytest.mark.parametrize(
    "equivalent_url",
    [
        "https://API.DEEPSEEK.COM:443/v1",
        "https://api.deepseek.com/v1/",
        "https://api.deepseek.com/v1/chat/completions",
        "https://api.deepseek.com/v1/chat/completions/",
    ],
)
def test_equivalent_transport_endpoints_share_digest(equivalent_url):
    config = {"base_url": "https://api.deepseek.com/v1", "model_name": "deepseek-v4-pro"}
    original = resolve_translation_admission(config)
    equivalent = resolve_translation_admission(dict(config, base_url=equivalent_url))
    assert equivalent.identity_digest == original.identity_digest
    assert equivalent.allowed
    assert "可能会很慢" in equivalent.warning_message


@pytest.mark.parametrize("streaming", [True, False])
@pytest.mark.parametrize("replace_transport", [True, False])
@pytest.mark.parametrize(
    "equivalent_url",
    [
        "https://API.DEEPSEEK.COM:443/v1",
        "https://api.deepseek.com/v1/",
        "https://api.deepseek.com/v1/chat/completions",
        "https://api.deepseek.com/v1/chat/completions/",
    ],
)
def test_equivalent_endpoint_keeps_request_route_and_pro_allowed(
    equivalent_url, replace_transport, streaming
):
    config = {
        "provider": "deepseek",
        "model_name": "deepseek-v4-pro",
        "base_url": "https://api.deepseek.com/v1",
        "api_key": "synthetic-key",
        "enable_cache": False,
        "enable_stream": streaming,
        "api_max_attempts": 1,
    }
    frozen = resolve_translation_admission(config)
    api = BaseAPI(dict(config, base_url=equivalent_url) if replace_transport else config)
    if not replace_transport:
        api.base_url = equivalent_url
    requests = []

    def handler(request):
        requests.append(request)
        if streaming:
            payload = {"choices": [{"delta": {"content": "translated"}, "finish_reason": "stop"}]}
            return httpx.Response(
                200,
                text=f"data: {json.dumps(payload)}\n\ndata: [DONE]\n\n",
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "translated"}, "finish_reason": "stop"}]}
        )

    api._current_client.close()
    api._current_client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        result = api.translate_document_stream(
            "synthetic source", None, {}, expected_identity_digest=frozen.identity_digest
        )
        assert result == "translated"
        assert len(requests) == 1
        assert str(requests[0].url) == "https://api.deepseek.com/v1/chat/completions"
        assert api._admission.allowed
        assert "可能会很慢" in api._admission.warning_message
    finally:
        api.close()
