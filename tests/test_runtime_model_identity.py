from modules.unified_runtime import RuntimeState, _apply_provider_model_identity


def test_provider_identity_is_not_overwritten_by_local_model_name():
    state = RuntimeState(active_provider="stale-provider")
    _apply_provider_model_identity(
        state,
        {"active_provider": "qwen"},
        {"active_model": "gemma-3-4b-it-Q4_K_M.gguf", "registered_models": ["gemma"]},
    )
    assert state.active_provider == "qwen"
    assert state.model_manager["active_model"] == "gemma-3-4b-it-Q4_K_M.gguf"
    assert state.model_manager["registered_models"] == ["gemma"]
