"""JSON configuration loader, validator, and defaults injector."""

import json
import logging
import os
from copy import deepcopy

import jsonschema

from streamdeck_ctrl.icon_renderer import BLANK_ICON

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# JSON Schema — derived from PRD sections 4.1–4.5
# ---------------------------------------------------------------------------

_HEX_COLOR = "^#[0-9A-Fa-f]{6}$"

# States a `task` key moves through. "running" is the only blinking one.
# "available": something to do (e.g. an update), drawn with its own border colour
# confirm: the task waits for a second press (hold) to go on, e.g. before
# a step that cannot be undone; the script that asked decides what a timeout means
TASK_STATES = ("idle", "running", "success", "failure", "available", "confirm")
# A toggle / radio key whose function this display does not have (its state_watch says so):
# drawn greyed out with its "off" icon, presses ignored.
UNAVAILABLE = "unavailable"

ACTION_SCHEMA = {
    "type": "object",
    "properties": {
        "on_press": {
            "type": "object",
            "properties": {
                "type": {"type": "string", "enum": ["script", "http"]},
                "command": {"type": "string"},
                "method": {"type": "string", "enum": ["GET", "POST", "PUT"]},
                "url": {"type": "string"},
                "body": {"type": "object"},
                "headers": {"type": "object"},
                "timeout_sec": {"type": "integer", "minimum": 1},
                "async": {"type": "boolean"},
            },
            "required": ["type"],
            "allOf": [
                {
                    "if": {"properties": {"type": {"const": "script"}}},
                    "then": {"required": ["command"]},
                },
                {
                    "if": {"properties": {"type": {"const": "http"}}},
                    "then": {"required": ["method", "url"]},
                },
            ],
        }
    },
    "required": ["on_press"],
}

KEY_COMMON = {
    "type": "object",
    "properties": {
        "position": {
            "type": "array",
            "items": {"type": "integer", "minimum": 0},
            "minItems": 2,
            "maxItems": 2,
        },
        "label": {"type": "string"},
        # what the key does, in plain words (the layout builder shows it)
        "description": {"type": "string"},
        "icon_type": {
            "type": "string",
            "enum": ["static", "toggle", "multistate", "live_value", "radio",
                     "task"],
        },
        "notification_id": {"type": "string"},
        # greyed out, presses ignored, unless the key with this
        # notification_id is in this state
        "enabled_when": {
            "type": "object",
            "properties": {
                "key": {"type": "string"},
                "state": {"type": "string"},
            },
            "required": ["key", "state"],
            "additionalProperties": False,
        },
        "state_watch": {
            "type": "object",
            "properties": {
                # a file, or candidates: the first whose directory exists
                "path": {"oneOf": [
                    {"type": "string"},
                    {"type": "array", "items": {"type": "string"}, "minItems": 1},
                ]},
                # or a command: its output's first word
                "command": {"type": "string"},
                "timeout_sec": {"type": "integer", "minimum": 1},
                # a JSON file's boolean, or the word through a map ("*": anything else)
                "json_key": {"type": "string"},
                # on/off for toggle and radio keys, and "unavailable" (the
                # function does not exist on this display: the key is greyed out
                # and ignores presses); a task key's states
                # (idle/running/success/failure) for a task key
                "text_map": {
                    "type": "object",
                    "additionalProperties": {
                        "type": "string",
                        "enum": ["on", "off", "unavailable"] + list(TASK_STATES),
                    },
                    "minProperties": 1,
                },
                "poll_interval_sec": {"type": "integer", "minimum": 1},
                "default_state": {
                    "type": "string",
                    "enum": ["on", "off", "unavailable"] + list(TASK_STATES),
                },
            },
            "oneOf": [{"required": ["path"]}, {"required": ["command"]}],
        },
        "action": {
            "oneOf": [
                ACTION_SCHEMA,
                {"type": "null"},
            ]
        },
    },
    "required": ["position", "label", "icon_type"],
}

STATIC_KEY_SCHEMA = {
    "allOf": [
        KEY_COMMON,
        {
            "properties": {
                "icon_type": {"const": "static"},
                "icons": {
                    "type": "object",
                    "properties": {"default": {"type": "string"}},
                    "required": ["default"],
                },
            },
            "required": ["icons"],
        },
    ]
}

TOGGLE_KEY_SCHEMA = {
    "allOf": [
        KEY_COMMON,
        {
            "properties": {
                "icon_type": {"const": "toggle"},
                "icons": {
                    "type": "object",
                    "properties": {
                        "on": {"type": "string"},
                        "off": {"type": "string"},
                    },
                    "required": ["on", "off"],
                },
                "initial_state": {
                    "type": "string",
                    "enum": ["on", "off"],
                },
            },
            "required": ["icons"],
        },
    ]
}

RADIO_KEY_SCHEMA = {
    "allOf": [
        KEY_COMMON,
        {
            "properties": {
                "icon_type": {"const": "radio"},
                "icons": {
                    "type": "object",
                    "properties": {
                        "on": {"type": "string"},
                        "off": {"type": "string"},
                    },
                    "required": ["on", "off"],
                },
                "initial_state": {
                    "type": "string",
                    "enum": ["on", "off"],
                },
            },
            "required": ["icons"],
        },
    ]
}

MULTISTATE_KEY_SCHEMA = {
    "allOf": [
        KEY_COMMON,
        {
            "properties": {
                "icon_type": {"const": "multistate"},
                "states": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 3,
                },
                "icons": {"type": "object"},
                "initial_state": {"type": "string"},
            },
            "required": ["states", "icons"],
        },
    ]
}

LIVE_VALUE_KEY_SCHEMA = {
    "allOf": [
        KEY_COMMON,
        {
            "properties": {
                "icon_type": {"const": "live_value"},
                "icons": {
                    "type": "object",
                    "properties": {"base": {"type": "string"}},
                    "required": ["base"],
                },
                "live": {
                    "type": "object",
                    "properties": {
                        "source": {
                            "type": "string",
                            "enum": ["poll", "notify_only", "poll+notify"],
                        },
                        "poll_command": {"type": "string"},
                        "poll_interval_sec": {
                            "type": "integer",
                            "minimum": 1,
                        },
                        "format": {"type": "string"},
                        "text_anchor": {
                            "type": "string",
                            "enum": ["top", "center", "bottom"],
                        },
                        "text_color": {"type": "string", "pattern": "^#[0-9A-Fa-f]{6}$"},
                        "font_size": {"type": "integer", "minimum": 1},
                        "font_path": {"type": "string"},
                    },
                    "required": ["source"],
                    "if": {
                        "properties": {
                            "source": {"enum": ["poll", "poll+notify"]}
                        }
                    },
                    "then": {
                        "required": ["poll_command", "poll_interval_sec"],
                    },
                },
            },
            "required": ["icons", "live"],
        },
    ]
}

TASK_KEY_SCHEMA = {
    "allOf": [
        KEY_COMMON,
        {
            "properties": {
                "icon_type": {"const": "task"},
                # default, plus an optional picture per task state (e.g.
                # "confirm": what the key asks)
                "icons": {
                    "type": "object",
                    "properties": dict({"default": {"type": "string"}},
                                       **{state: {"type": "string"} for state in TASK_STATES}),
                    "additionalProperties": False,
                    "required": ["default"],
                },
                "initial_state": {
                    "type": "string",
                    "enum": list(TASK_STATES),
                },
                "task": {
                    "type": "object",
                    "properties": {
                        "blink_interval_sec": {
                            "type": "number",
                            "exclusiveMinimum": 0,
                        },
                        "border_width": {"type": "integer", "minimum": 1},
                        # press-and-hold: the press only counts after this
                        # long; a bar fills while the key is held
                        "hold_sec": {"type": "number", "exclusiveMinimum": 0,
                                     "maximum": 10},
                        # the states in which a press starts the task
                        # (default: every state but running)
                        "press_states": {"type": "array", "minItems": 1,
                                         "items": {"enum": list(TASK_STATES)}},
                        # the states drawn greyed out (nothing to do)
                        "grey_states": {"type": "array",
                                        "items": {"enum": list(TASK_STATES)}},
                        "colors": {
                            "type": "object",
                            "properties": {
                                state: {"type": "string", "pattern": _HEX_COLOR}
                                for state in TASK_STATES
                            },
                        },
                    },
                },
            },
            "required": ["icons"],
        },
    ]
}

CONFIG_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "properties": {
        "device": {
            "type": "object",
            "properties": {
                "brightness": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 100,
                },
                "reconnect_timeout_sec": {
                    "type": "integer",
                    "minimum": 0,
                },
                "reconnect_interval_sec": {
                    "type": "integer",
                    "minimum": 1,
                },
                # row of the page arrows when the keys need more than one page
                "nav_position": {"type": "string", "enum": ["bottom", "top"]},
                "layout": {
                    "type": "array",
                    "items": {"type": "integer", "minimum": 1},
                    "minItems": 2,
                    "maxItems": 2,
                    "description": "[rows, cols] — e.g. [3,5] for 15-key, [2,3] for Mini",
                },
            },
        },
        "notification": {
            "type": "object",
            "properties": {
                "type": {"type": "string", "enum": ["unix_socket"]},
                "socket_path": {"type": "string"},
                "state_persist_path": {"type": "string"},
            },
            "required": ["type", "socket_path"],
        },
        "keys": {
            "type": "array",
            "items": {
                "type": "object",
                "discriminator": {"propertyName": "icon_type"},
                "oneOf": [
                    STATIC_KEY_SCHEMA,
                    TOGGLE_KEY_SCHEMA,
                    MULTISTATE_KEY_SCHEMA,
                    LIVE_VALUE_KEY_SCHEMA,
                    RADIO_KEY_SCHEMA,
                    TASK_KEY_SCHEMA,
                ],
            },
        },
    },
    "required": ["keys"],
}

# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------

DEVICE_DEFAULTS = {
    "brightness": 80,
    "layout": [3, 5],
    "reconnect_timeout_sec": 30,
    "reconnect_interval_sec": 2,
    "nav_position": "bottom",
}

NOTIFICATION_DEFAULTS = {
    "type": "unix_socket",
    "socket_path": "/run/streamdeck-ctrl/notify.sock",
    "state_persist_path": "/run/streamdeck-ctrl/state.json",
}

TASK_DEFAULTS = {
    "blink_interval_sec": 0.5,
    "border_width": 6,
}

# "idle" is deliberately absent: an idle task key shows the bare icon.
TASK_COLOR_DEFAULTS = {
    "running": "#00FF00",
    "success": "#00FF00",
    "failure": "#FF0000",
}

LIVE_DEFAULTS = {
    "format": "{value}",
    "text_anchor": "bottom",
    "text_color": "#FFFFFF",
    "font_size": 14,
}

# ---------------------------------------------------------------------------
# Loader
# ---------------------------------------------------------------------------


def config_for_layout(path, rows, cols):
    """Pick the config for a deck of rows x cols keys.

    A sibling file named ``<stem>-<cols>x<rows>.json`` (e.g. display-control-3x2.json
    for a 6-key Mini) wins when it exists; otherwise the given file is used.
    """
    stem, ext = os.path.splitext(path)
    variant = f"{stem}-{cols}x{rows}{ext or '.json'}"
    return variant if os.path.isfile(variant) else path


def load_config(path, *, validate_icons=True, data=None):
    """Load, validate, inject defaults, and resolve icon paths.

    Args:
        path: Path to the JSON config file.
        validate_icons: If True, verify that all referenced icon files exist.
        data: An already parsed config to use instead of reading path; relative
            paths in it are still resolved against path's directory.

    Returns:
        dict: The fully resolved configuration.

    Raises:
        FileNotFoundError: If the config file or any icon file is missing.
        json.JSONDecodeError: If the JSON is malformed.
        jsonschema.ValidationError: If the config violates the schema.
        ValueError: If semantic validation fails (duplicate positions, etc.).
    """
    path = os.path.abspath(path)
    config_dir = os.path.dirname(path)

    if data is not None:
        cfg = deepcopy(data)
    else:
        with open(path, "r") as f:
            cfg = json.load(f)

    # --- schema validation ---
    jsonschema.validate(cfg, CONFIG_SCHEMA)

    # --- inject defaults ---
    cfg.setdefault("device", {})
    for k, v in DEVICE_DEFAULTS.items():
        cfg["device"].setdefault(k, v)

    cfg.setdefault("notification", {})
    for k, v in NOTIFICATION_DEFAULTS.items():
        cfg["notification"].setdefault(k, v)

    for key in cfg["keys"]:
        _inject_key_defaults(key)

    # --- semantic validation ---
    layout = cfg["device"]["layout"]
    total_slots = layout[0] * layout[1]
    # Only enforce position bounds when all keys fit on a single page.
    # With pagination (>total_slots keys), positions are identifiers
    # and the array order determines page layout.
    check_bounds = len(cfg["keys"]) <= total_slots
    _validate_positions(cfg["keys"], max_rows=layout[0], max_cols=layout[1],
                        check_bounds=check_bounds)
    _validate_notification_ids(cfg["keys"])
    _validate_multistate_keys(cfg["keys"])
    _validate_state_watch_keys(cfg["keys"])
    _validate_task_keys(cfg["keys"])
    _validate_enabled_when(cfg["keys"])
    _warn_stateful_keys_without_notification_id(cfg["keys"])

    # --- resolve icon paths ---
    _resolve_icon_paths(cfg["keys"], config_dir)

    # --- validate icon files exist ---
    if validate_icons:
        _validate_icon_files(cfg["keys"])

    logger.info("Config loaded: %s%s (%d keys)", path,
                " (USB override keys)" if data is not None else "", len(cfg["keys"]))
    return cfg


def _inject_key_defaults(key):
    """Inject per-key defaults based on icon_type."""
    icon_type = key["icon_type"]

    if icon_type in ("toggle", "radio"):
        key.setdefault("initial_state", "off")
    elif icon_type == "multistate":
        key.setdefault("initial_state", key["states"][0])
    elif icon_type == "live_value":
        key.setdefault("live", {})
        for k, v in LIVE_DEFAULTS.items():
            key["live"].setdefault(k, v)
    elif icon_type == "task":
        key.setdefault("initial_state", "idle")
        key.setdefault("task", {})
        for k, v in TASK_DEFAULTS.items():
            key["task"].setdefault(k, v)
        key["task"].setdefault("colors", {})
        for k, v in TASK_COLOR_DEFAULTS.items():
            key["task"]["colors"].setdefault(k, v)


def _validate_positions(keys, max_rows=3, max_cols=5, check_bounds=True):
    """Ensure no two keys share the same position and optionally check bounds."""
    seen = {}
    for key in keys:
        pos = tuple(key["position"])
        row, col = pos
        if check_bounds and (row >= max_rows or col >= max_cols):
            raise ValueError(
                f"Key '{key['label']}': position {list(pos)} is out of bounds "
                f"for {max_rows}x{max_cols} deck (max row={max_rows - 1}, "
                f"max col={max_cols - 1})"
            )
        if pos in seen:
            raise ValueError(
                f"Duplicate position {list(pos)}: "
                f"'{key['label']}' and '{seen[pos]}'"
            )
        seen[pos] = key["label"]


def _validate_notification_ids(keys):
    """Ensure no two keys share the same notification_id."""
    seen = {}
    for key in keys:
        nid = key.get("notification_id")
        if nid is None:
            continue
        if nid in seen:
            raise ValueError(
                f"Duplicate notification_id '{nid}': "
                f"'{key['label']}' and '{seen[nid]}'"
            )
        seen[nid] = key["label"]


def _validate_multistate_keys(keys):
    """Validate multistate-specific constraints."""
    for key in keys:
        if key["icon_type"] != "multistate":
            continue
        states = key["states"]
        # Every state must have an icon
        for state in states:
            if state not in key["icons"]:
                raise ValueError(
                    f"Key '{key['label']}': multistate missing icon "
                    f"for state '{state}'"
                )
        # initial_state must be valid
        if key.get("initial_state") and key["initial_state"] not in states:
            raise ValueError(
                f"Key '{key['label']}': initial_state "
                f"'{key['initial_state']}' not in states {states}"
            )


def _validate_state_watch_keys(keys):
    """Ensure a state watch can drive a named toggle or radio key."""
    for key in keys:
        if "state_watch" not in key:
            continue
        watch = key["state_watch"]
        if key["icon_type"] not in ("toggle", "radio", "task"):
            raise ValueError(
                f"Key '{key['label']}': state_watch is only supported on toggle, radio and task keys"
            )
        if ("json_key" in watch) == ("text_map" in watch):
            raise ValueError(
                f"Key '{key['label']}': state_watch needs exactly one of json_key and text_map"
            )
        if "command" in watch and "text_map" not in watch:
            raise ValueError(
                f"Key '{key['label']}': a state_watch command needs text_map"
            )
        # The states the map and the default may name are the key type's own
        valid = TASK_STATES if key["icon_type"] == "task" else ("on", "off", UNAVAILABLE)
        named = list(watch.get("text_map", {}).values())
        if "default_state" in watch:
            named.append(watch["default_state"])
        if key["icon_type"] == "task" and "json_key" in watch:
            raise ValueError(
                f"Key '{key['label']}': a task key's state_watch needs text_map"
            )
        for state in named:
            if state not in valid:
                raise ValueError(
                    f"Key '{key['label']}': state_watch state '{state}' is not one of "
                    f"{', '.join(valid)}"
                )
        if not key.get("notification_id"):
            raise ValueError(
                f"Key '{key['label']}': state_watch requires notification_id"
            )


def _validate_enabled_when(keys):
    """enabled_when must name another key's notification_id and a state that
    key can be in."""
    by_id = {k["notification_id"]: k for k in keys if k.get("notification_id")}
    for key in keys:
        cond = key.get("enabled_when")
        if not cond:
            continue
        other = by_id.get(cond["key"])
        if other is None:
            raise ValueError(
                f"Key '{key['label']}': enabled_when names unknown key '{cond['key']}'"
            )
        if other is key:
            raise ValueError(f"Key '{key['label']}': enabled_when cannot name the key itself")
        kind = other["icon_type"]
        if kind in ("toggle", "radio"):
            valid = ("on", "off")
        elif kind == "multistate":
            valid = tuple(other.get("states", ()))
        elif kind == "task":
            valid = TASK_STATES
        else:
            raise ValueError(
                f"Key '{key['label']}': enabled_when names '{cond['key']}', a {kind} key "
                f"with no state"
            )
        if cond["state"] not in valid:
            raise ValueError(
                f"Key '{key['label']}': enabled_when state '{cond['state']}' is not one of "
                f"{', '.join(valid)}"
            )


def _validate_task_keys(keys):
    """A task key needs a notification_id to ever leave the running state.

    Only the script the key launches knows whether the task succeeded, and it
    reports that over the notification socket. Without an ID there is nothing
    to address, so the key would blink green forever after the first press.
    """
    for key in keys:
        if key["icon_type"] != "task":
            continue
        if not key.get("notification_id"):
            raise ValueError(
                f"Key '{key['label']}': task keys require notification_id "
                f"so the launched script can report success or failure"
            )


def _warn_stateful_keys_without_notification_id(keys):
    """Warn about toggle/multistate/live_value/radio keys without notification_id."""
    for key in keys:
        if key["icon_type"] in ("toggle", "multistate", "live_value", "radio"):
            if not key.get("notification_id"):
                logger.warning(
                    "Key '%s' (type=%s) has no notification_id — "
                    "state will not persist across restarts and cannot "
                    "be updated via notifications",
                    key["label"], key["icon_type"],
                )


def _resolve_icon_paths(keys, config_dir):
    """Resolve relative icon paths to absolute paths based on config dir."""
    for key in keys:
        icons = key.get("icons", {})
        for icon_key, icon_path in icons.items():
            if icon_path == BLANK_ICON:
                continue
            if not os.path.isabs(icon_path):
                icons[icon_key] = os.path.normpath(
                    os.path.join(config_dir, icon_path)
                )
        # Also resolve font_path for live_value keys
        if key["icon_type"] == "live_value":
            live = key.get("live", {})
            font_path = live.get("font_path")
            if font_path and not os.path.isabs(font_path):
                live["font_path"] = os.path.normpath(
                    os.path.join(config_dir, font_path)
                )


def _validate_icon_files(keys):
    """Verify all referenced icon files exist on disk."""
    for key in keys:
        icons = key.get("icons", {})
        for icon_key, icon_path in icons.items():
            if icon_path != BLANK_ICON and not os.path.isfile(icon_path):
                raise FileNotFoundError(
                    f"Icon not found: {icon_path} "
                    f"(key '{key['label']}', icons.{icon_key})"
                )
