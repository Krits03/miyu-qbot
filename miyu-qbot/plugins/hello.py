"""Example miyu-qbot plugin.

Copy this file into MIYU_CONFIG_DIR/plugins/ to customize it; files there are
kept when the package is reinstalled. Reload with `miyu qbot` / the
qbot_reload_plugins tool.

Plugin hooks:
    on_load(api)              called when the plugin is loaded
    on_message(ctx)           return None to pass to Miyu, a string to reply directly,
                              {"ignore": True} to drop, or {"text": "...", "pass": True}
    on_event(ctx)             called for gateway events other than messages
    on_tool(name, args, call) called when one of TOOLS is invoked by the AI
    on_unload()               called when the plugin is unloaded
"""

PLUGIN = {
    "name": "hello",
    "version": "0.1.0",
    "description": "Built-in example: /ping and /echo commands plus a Miyu tool.",
}

TOOLS = [
    {
        "name": "qbot_plugin_ping",
        "description": "Return the current QQ bot id from the hello plugin.",
        "input_schema": {"type": "object", "properties": {}},
        "access": "read",
        "venues": ["local"],
        "display_name": {"en": "Plugin ping", "zh": "插件心跳"},
    },
]


_api = None


def on_load(api):
    global _api
    _api = api
    api.log("hello plugin loaded, bot_id={}".format(api.bot_id))


def on_message(ctx):
    text = (ctx.get("text") or "").strip()
    if text == "/ping":
        return "pong (miyu-qbot)"
    if text.startswith("/echo "):
        return text[len("/echo "):]
    return None


def on_tool(name, args, call):
    if name == "qbot_plugin_ping":
        return "bot id: {}".format(_api.bot_id if _api else "unknown")
    return "unknown tool"


def on_unload():
    pass
