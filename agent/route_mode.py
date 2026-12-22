"""Pure transport decisions shared by agent construction and managed route preparation."""


def provider_model_requires_responses_api(model: str, *, provider: str | None = None) -> bool:
    """Return True when this provider/model pair should use Responses API."""
    from hermes_cli.providers import is_actual_route
    normalized_provider = (provider or "").strip().lower()
    # Nous serves GPT-5.x via chat completions (its /v1/responses returns 404); generic custom endpoints
    # may relay GPT-5 without full Responses semantics — only direct OpenAI/xAI URLs auto-upgrade.
    if normalized_provider in ("nous", "custom") or is_actual_route(provider):
        return False
    # ACP facades expose the OpenAI-compatible chat.completions shape regardless of model
    # family and have no ``responses`` attribute, so neither primary routing nor GPT-5
    # fallback activation may upgrade them. Keyed on the profile's auth_type: every
    # external-process provider, not one vendor's names.
    from hermes_cli.runtime_provider_backends import _is_external_process_provider
    if _is_external_process_provider(normalized_provider):
        return False
    # A provider serving several wires behind one endpoint decides per model (pure, no I/O).
    from providers import get_provider_profile
    profile = get_provider_profile(normalized_provider) if normalized_provider else None
    from agent.provider_route_hooks import model_api_mode
    derived = model_api_mode(profile, model) if profile is not None else None
    if derived is not None:
        return derived == "codex_responses"
    return model.lower().rsplit("/", 1)[-1].startswith("gpt-5")
