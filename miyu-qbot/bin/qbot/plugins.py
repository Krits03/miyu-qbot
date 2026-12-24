"""Plugin loader for miyu-qbot.

A plugin is a single .py file placed in MIYU_CONFIG_DIR/plugins/ (kept across
reinstalls) or shipped in the package's plugins/ folder. It can define:

    PLUGIN = {"name": "...", "version": "...", "description": "..."}
    def on_load(api): ...                  # optional
    def on_message(ctx): ...               # return None to pass to Miyu
    def on_event(ctx): ...                 # non-message gateway events
    def on_unload(): ...                   # optional
    TOOLS = [{...}]                        # optional Miyu tool specs
    def on_tool(name, args, call): ...     # handle a registered tool

`on_message` may return:
    None / {}                 -> pass through to the Miyu session
    "some text"               -> reply directly to QQ and stop
    {"text": "..."}           -> reply directly and stop
    {"ignore": True}          -> drop the message silently
    {"text": "...", "pass": True} -> reply and also pass to Miyu
"""

import importlib.util
import os
import sys
import threading
import traceback


class PluginApi:
    """The limited surface exposed to plugins."""

    def __init__(self, bridge):
        self._bridge = bridge

    @property
    def config(self):
        return self._bridge.config

    @property
    def bot_id(self):
        gw = self._bridge.gateway
        return gw.bot_id if gw else None

    def log(self, message):
        self._bridge.log("plugin: {}".format(message))

    def send(self, target, text, **kwargs):
        """Send to a venue id ('qbot:group:<id>' / 'qbot:private:<id>') or a bare openid."""
        return self._bridge.send_to_venue(target, text, **kwargs)

    def send_media(self, target, **kwargs):
        """Upload and send rich media to a venue id; accepts url, data, file_info, file_name, file_type."""
        return self._bridge.send_media_to_venue(target, **kwargs)

    def upload(self, kind, target, **kwargs):
        """Upload media directly: kind is 'group' or 'user', target is an openid."""
        return self._bridge.api.upload_media(kind, target, **kwargs)

    def api(self, method, path, body=None, params=None):
        return self._bridge.api.call(method, path, body, params)

    def session(self, venue):
        return self._bridge.session_for_venue(venue)


class PluginManager:
    def __init__(self, bridge):
        self.bridge = bridge
        self.api = PluginApi(bridge)
        self.plugins = []
        self._lock = threading.RLock()

    def load(self, directories):
        with self._lock:
            return self._load(directories)

    def _load(self, directories):
        self.unload()
        seen = set()
        for directory in directories:
            if not directory or not os.path.isdir(directory):
                continue
            for name in sorted(os.listdir(directory)):
                if not name.endswith(".py") or name.startswith("_"):
                    continue
                path = os.path.join(directory, name)
                if not os.path.isfile(path) or path in seen:
                    continue
                seen.add(path)
                self._load_one(path)
        self.bridge.refresh_tools()
        return self.plugins

    def _load_one(self, path):
        try:
            spec = importlib.util.spec_from_file_location("qbot_plugin_" + str(abs(hash(path))), path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            info = getattr(module, "PLUGIN", {}) or {}
            entry = {
                "path": path,
                "module": module,
                "name": info.get("name") or os.path.basename(path)[:-3],
                "version": info.get("version") or "0.0.0",
                "description": info.get("description") or "",
                "on_message": getattr(module, "on_message", None),
                "on_event": getattr(module, "on_event", None),
                "on_tool": getattr(module, "on_tool", None),
                "tools": getattr(module, "TOOLS", None) or [],
            }
            on_load = getattr(module, "on_load", None)
            if callable(on_load):
                on_load(self.api)
            self.plugins.append(entry)
            self.bridge.log("loaded plugin {} ({})".format(entry["name"], entry["version"]))
        except Exception:
            self.bridge.log("failed to load plugin {}:\n{}".format(path, traceback.format_exc()))

    def unload(self):
        with self._lock:
            return self._unload()

    def _unload(self):
        for entry in self.plugins:
            try:
                on_unload = getattr(entry["module"], "on_unload", None)
                if callable(on_unload):
                    on_unload()
            except Exception:
                self.bridge.log("plugin unload error: {}".format(traceback.format_exc()))
        self.plugins = []

    def dispatch_message(self, ctx):
        """Run on_message hooks in order; return (action, reply_text, pass_through)."""
        for entry in self.plugins:
            handler = entry["on_message"]
            if not callable(handler):
                continue
            try:
                result = handler(ctx)
            except Exception:
                self.bridge.log("plugin {} on_message error:\n{}".format(entry["name"], traceback.format_exc()))
                continue
            if result is None:
                continue
            if isinstance(result, str):
                return ("reply", result, False)
            if isinstance(result, dict):
                if result.get("ignore"):
                    return ("ignore", None, False)
                text = result.get("text")
                return ("reply" if text else "pass", text, bool(result.get("pass")))
        return ("pass", None, True)

    def dispatch_event(self, ctx):
        for entry in self.plugins:
            handler = entry["on_event"]
            if not callable(handler):
                continue
            try:
                handler(ctx)
            except Exception:
                self.bridge.log("plugin {} on_event error:\n{}".format(entry["name"], traceback.format_exc()))

    def tools(self):
        out = []
        for entry in self.plugins:
            for spec in entry["tools"]:
                item = dict(spec)
                item["_plugin"] = entry["name"]
                out.append(item)
        return out

    def call_tool(self, name, args, call):
        for entry in self.plugins:
            for spec in entry["tools"]:
                if spec.get("name") == name:
                    handler = entry["on_tool"]
                    if not callable(handler):
                        return "plugin {} has no on_tool handler".format(entry["name"])
                    try:
                        return handler(name, args, call)
                    except Exception:
                        return "plugin {} tool error:\n{}".format(entry["name"], traceback.format_exc())
        return "unknown tool: " + name
