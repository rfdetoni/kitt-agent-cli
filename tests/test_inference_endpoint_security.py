from unittest.mock import Mock
from concurrent.futures import ThreadPoolExecutor

import pytest

from kitt.adapters.providers.endpoint_security import (
    ProviderEndpointTrustStore,
    inference_credential_ref,
    inference_endpoint_origin,
    resolve_endpoint_credential,
)
from kitt.domain.providers import ProviderAuthError


@pytest.mark.parametrize("url", [
    "http://gpu.lan:8443", "http://localhost:8443", "http://8.8.8.8:8080", "http://169.254.169.254:8080", "https://user@host",
    "https://host/v1/models", "https://host?", "https://host/#x",
])
def test_rejects_unsafe_inference_endpoints(url):
    with pytest.raises(ValueError):
        inference_endpoint_origin(url)


def test_credentials_are_bound_to_origin(tmp_path):
    policy = ProviderEndpointTrustStore(tmp_path / "private" / "trust.json")
    first = "https://one.example/v1"
    second = "https://two.example"
    auth = Mock()
    auth.resolve.side_effect = lambda ref: {inference_credential_ref(first): "secret"}.get(ref)
    policy.trust("kitt-inference", first)
    policy.trust("kitt-inference", second)
    assert resolve_endpoint_credential(auth, "kitt-inference", first, policy=policy) == "secret"
    assert resolve_endpoint_credential(auth, "kitt-inference", second, policy=policy) is None
    with pytest.raises(ProviderAuthError):
        resolve_endpoint_credential(auth, "kitt-inference", second,
                                    credential_ref=inference_credential_ref(first), policy=policy)
    assert inference_credential_ref(first) == inference_credential_ref("https://one.example:443")


def test_untrusted_endpoint_never_resolves_credential(tmp_path):
    auth = Mock()
    policy = ProviderEndpointTrustStore(tmp_path / "private" / "trust.json")
    with pytest.raises(ProviderAuthError):
        resolve_endpoint_credential(auth, "kitt-inference", "https://untrusted.example", policy=policy)
    auth.resolve.assert_not_called()


def test_concurrent_trust_updates_keep_all_origins(tmp_path):
    path = tmp_path / "private" / "trust.json"
    origins = [f"https://host-{index}.example" for index in range(30)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda origin: ProviderEndpointTrustStore(path).trust("kitt-inference", origin), origins))
    policy = ProviderEndpointTrustStore(path)
    assert all(policy.is_trusted("kitt-inference", origin) for origin in origins)
