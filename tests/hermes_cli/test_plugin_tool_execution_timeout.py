"""Plugin tools must be able to declare the deadline the executor already honors."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_register_tool_forwards_execution_timeout_to_the_registry():
    from hermes_cli import plugins_context
    from agent.tool_dispatch_helpers import _extend_tool_timeout
    from hermes_cli.plugins import PluginContext, PluginManager, PluginManifest
    from tools.registry import registry

    assert Path(plugins_context.__file__).resolve().is_relative_to(ROOT)

    name = "plugin_timeout_forward_probe"
    scope = registry.current_scope_key()
    previous = registry.snapshot_registration(name, scope=scope)
    manager = PluginManager(scope_key=scope)
    context = PluginContext(PluginManifest(name="timeout_probe", key="timeout_probe"), manager)
    try:
        handle = context.register_tool(
            name=name,
            toolset="timeout_probe",
            schema={"name": name, "parameters": {"type": "object", "properties": {}}},
            handler=lambda args, **kwargs: "ok",
            execution_timeout=1300,
        )
        entry = registry.get_entry(name, scope=scope)
        assert handle is not None
        assert entry is not None
        assert entry.execution_timeout == 1300
        assert _extend_tool_timeout(name, 420) == 1300
    finally:
        current = registry.snapshot_registration(name, scope=scope)
        if current is not None:
            registry.restore_registration(name, current, previous, scope=scope)
        manager.unload("timeout_probe")


def test_register_tool_without_execution_timeout_keeps_the_generic_deadline():
    from agent.tool_dispatch_helpers import _extend_tool_timeout
    from hermes_cli.plugins import PluginContext, PluginManager, PluginManifest
    from tools.registry import registry

    name = "plugin_timeout_default_probe"
    scope = registry.current_scope_key()
    previous = registry.snapshot_registration(name, scope=scope)
    manager = PluginManager(scope_key=scope)
    context = PluginContext(PluginManifest(name="timeout_default", key="timeout_default"), manager)
    try:
        context.register_tool(
            name=name,
            toolset="timeout_default",
            schema={"name": name, "parameters": {"type": "object", "properties": {}}},
            handler=lambda args, **kwargs: "ok",
        )
        entry = registry.get_entry(name, scope=scope)
        assert entry is not None
        assert entry.execution_timeout is None
        assert _extend_tool_timeout(name, 420) == 420
    finally:
        current = registry.snapshot_registration(name, scope=scope)
        if current is not None:
            registry.restore_registration(name, current, previous, scope=scope)
        manager.unload("timeout_default")
