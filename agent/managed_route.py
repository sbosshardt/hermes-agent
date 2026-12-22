"""Inference boundary for compute-only workers, including reserved children."""


_WORKER_MODES = ("codex_responses", "chat_completions", "anthropic_messages", "bedrock_converse")


class ManagedRouteRefused(RuntimeError):
    """Abort context construction without entering provider error recovery."""

    def __init__(self, result):
        super().__init__(result["error"])
        self.result = result


def managed_route_failure(agent, messages, api_calls=0, *, app_server=False):
    """Check the effective wire, not a provider name or a pre-resolution hint.

    Direct app-server entry already selected its wire regardless of the label.
    The worker sidecar vocabulary cannot persist its thread binding.
    """
    mode = getattr(agent, "api_mode", None)
    if not app_server and type(mode) is str and mode in _WORKER_MODES:
        return None
    from agent.runtime_session_store import RuntimeSessionStore, is_worker_process

    if not (is_worker_process() or isinstance(getattr(agent, "_session_db", None), RuntimeSessionStore)):
        return None
    return _refusal(agent, messages, api_calls)


def require_worker_mode(mode):
    """The fresh worker cannot use is_worker_process until AFTER adoption."""
    if type(mode) is not str or mode not in _WORKER_MODES:
        raise ManagedRouteRefused(_refusal(None, [], 0))


def _refusal(agent, messages, api_calls):
    text = "This model transport is not supported in a managed worker."
    return {
        "failed": True, "completed": False, "failure_retryable": False,
        "failure_reason": "managed_route_unsupported", "final_response": text, "error": text,
        "messages": messages, "api_calls": api_calls,
        **{key: getattr(agent, f"session_{key}", 0) for key in (
            "prompt_tokens", "completion_tokens", "total_tokens", "cache_read_tokens",
            "cache_write_tokens", "reasoning_tokens",
        )},
    }
