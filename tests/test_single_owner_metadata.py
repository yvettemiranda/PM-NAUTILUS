"""Single-account restarts don't need a second retained copy of each public row."""

import pytest
from fastapi.testclient import TestClient

from pm_nautilus.app import create_app
from pm_nautilus.store import Store
from pm_nautilus.test_metadata import TestMetadataMemo, decode_test_token, share_test_metadata
from test_test_optimization_equivalence import token_set


def test_primary_load_keeps_all_tokens_without_populating_shared_cache(tmp_path, monkeypatch):
    memo = TestMetadataMemo()
    monkeypatch.setattr("pm_nautilus.test_metadata._MEMO", memo)
    tokens = token_set(6)
    store = Store(tmp_path / "TEST" / "state.sqlite")
    try:
        for token in tokens:
            store.save_token(token)
    finally:
        store.close()
    with TestClient(create_app(tmp_path, public_data=False)) as client:
        runtime = client.app.state.test_runtimes[1]
        assert runtime.tokens == {token.token_id: token for token in tokens}
        assert memo.info().entries == memo.info().misses == 0


def test_uncached_startup_rejects_bad_identity_and_restores_sharing_after_error(monkeypatch):
    memo = TestMetadataMemo()
    monkeypatch.setattr("pm_nautilus.test_metadata._MEMO", memo)
    from dataclasses import asdict

    token = token_set(1)[0]
    payload = Store.encode_token_payload(asdict(token))
    with pytest.raises(ValueError, match="身份与主键"), share_test_metadata(False):
        decode_test_token("other", payload, Store.decode_token_payload)
    assert not memo.info().misses
    first = decode_test_token(token.token_id, payload, Store.decode_token_payload)
    assert decode_test_token(token.token_id, payload, Store.decode_token_payload) is first
    assert memo.info().hits == 1
