"""Per-key state machines for all 5 icon types, render job enqueueing."""

import logging
import queue

from streamdeck_ctrl.config import TASK_STATES, UNAVAILABLE

# Task states whose border blinks: a job at work, and a job waiting for an answer
BLINK_STATES = ("running", "confirm")

logger = logging.getLogger(__name__)


class KeyState:
    """State machine for a single Stream Deck key.

    Handles press → next-state transitions and notify → jump-to-state.
    Enqueues render jobs to the shared render_queue.
    """

    def __init__(self, key_config, render_queue):
        self.config = key_config
        self.render_queue = render_queue
        self.icon_type = key_config["icon_type"]
        self.label = key_config["label"]
        self.position = tuple(key_config["position"])
        self.notification_id = key_config.get("notification_id")
        # enabled_when: set by KeyManager to a callable that says whether the
        # key it depends on is in the required state. None = always enabled.
        self._enabled_check = None

        # State initialization
        if self.icon_type == "static":
            self._state = "default"
        elif self.icon_type == "toggle":
            self._state = key_config.get("initial_state", "off")
        elif self.icon_type == "radio":
            self._state = key_config.get("initial_state", "off")
        elif self.icon_type == "multistate":
            self._states = key_config["states"]
            self._state = key_config.get("initial_state", self._states[0])
        elif self.icon_type == "live_value":
            self._state = "default"
            self._value = ""
            self._live_config = key_config.get("live", {})
        elif self.icon_type == "task":
            self._state = key_config.get("initial_state", "idle")
            self._task_config = key_config.get("task", {})
            self._blink_on = True
            # 0..100 while running, from the job's value notifications; None = no bar
            self._progress = None
            self._press_states = set(self._task_config.get("press_states") or
                                     [s for s in TASK_STATES if s != "running"])
            self._grey_states = set(self._task_config.get("grey_states", []))

    @property
    def state(self):
        return self._state

    @property
    def value(self):
        if self.icon_type == "live_value":
            return self._value
        return None

    @property
    def hold_sec(self):
        """Press-and-hold time for a task key (0 = a plain press counts)."""
        if self.icon_type != "task":
            return 0
        return float(self._task_config.get("hold_sec", 0))

    def can_press(self):
        """Whether a press would do something now (for the hold UI)."""
        if not self.enabled:
            return False
        if self.icon_type == "task":
            return self._state != "running" and self._state in self._press_states
        return True

    @property
    def enabled(self):
        """False while an `enabled_when` condition is not met: the key is
        drawn greyed out and presses are ignored. Also while a toggle / radio
        key is "unavailable": its function does not exist on this display."""
        if self._state == UNAVAILABLE:
            return False
        return self._enabled_check is None or bool(self._enabled_check())

    def press(self):
        """Handle a key press. Returns the new state and action config (or None).

        For toggle/multistate, advances to the next state.
        For static, stays in 'default'.
        For live_value, state doesn't change.

        Returns:
            tuple: (new_state, action_config_or_none)
        """
        action = self.config.get("action")

        if not self.enabled:
            # Greyed out: no state change, no action.
            return self._state, None

        if self.icon_type == "static":
            self._enqueue_render()
            return self._state, action

        elif self.icon_type == "toggle":
            self._state = "on" if self._state == "off" else "off"
            self._enqueue_render()
            return self._state, action

        elif self.icon_type == "multistate":
            idx = self._states.index(self._state)
            self._state = self._states[(idx + 1) % len(self._states)]
            self._enqueue_render()
            return self._state, action

        elif self.icon_type == "live_value":
            # No state change on press, but action may fire
            self._enqueue_render()
            return self._state, action

        elif self.icon_type == "radio":
            # Option A: action-only. State is controlled entirely by
            # external notifications (e.g. a sync script). No state
            # change, no render enqueued on press.
            return self._state, action

        elif self.icon_type == "task":
            # Swallow presses while the task runs. The action typically
            # drives hardware over a single port (a flasher, for one), and
            # starting a second run on top of the first would corrupt it.
            if self._state == "running":
                logger.info("Key '%s' is already running, press ignored", self.label)
                return self._state, None
            if self._state not in self._press_states:
                logger.info("Key '%s' is %s, press ignored", self.label, self._state)
                return self._state, None
            self._state = "running"
            self._progress = None
            self._blink_on = True
            self._enqueue_render()
            return self._state, action

        return self._state, None

    def notify_state(self, new_state):
        """Handle an external state notification (toggle/multistate).

        Args:
            new_state: The state to jump to.

        Returns:
            tuple: (success: bool, error_message: str or None)
        """
        if self.icon_type in ("toggle", "radio"):
            if new_state not in ("on", "off", UNAVAILABLE):
                return False, (
                    f"invalid state '{new_state}' for {self.icon_type} key "
                    f"'{self.label}', valid: on, off, {UNAVAILABLE}"
                )
            self._state = new_state
            self._enqueue_render()
            return True, None

        elif self.icon_type == "multistate":
            if new_state not in self._states:
                return False, (
                    f"invalid state '{new_state}' for key '{self.label}', "
                    f"valid: {','.join(self._states)}"
                )
            self._state = new_state
            self._enqueue_render()
            return True, None

        elif self.icon_type == "task":
            if new_state not in TASK_STATES:
                return False, (
                    f"invalid state '{new_state}' for task key "
                    f"'{self.label}', valid: {','.join(TASK_STATES)}"
                )
            self._state = new_state
            if new_state != "running":
                self._progress = None
            self._blink_on = True
            self._enqueue_render()
            return True, None

        return False, (
            f"key '{self.label}' (type={self.icon_type}) "
            f"does not accept state notifications"
        )

    def notify_value(self, new_value):
        """Handle an external value notification (live_value).

        Args:
            new_value: The value string to display.

        Returns:
            tuple: (success: bool, error_message: str or None)
        """
        if self.icon_type == "task":
            # A task's value is its progress, 0..100 ("" clears the bar)
            if new_value in (None, ""):
                self._progress = None
            else:
                try:
                    self._progress = max(0.0, min(100.0, float(new_value)))
                except (TypeError, ValueError):
                    return False, f"task key '{self.label}': progress '{new_value}' is not a number"
            self._enqueue_render()
            return True, None
        if self.icon_type != "live_value":
            return False, (
                f"key '{self.label}' (type={self.icon_type}) "
                f"does not accept value notifications"
            )
        self._value = str(new_value)
        self._enqueue_render()
        return True, None

    def update_poll_value(self, value):
        """Update live_value from polling. Same as notify_value but for internal use."""
        if self.icon_type == "live_value":
            self._value = str(value)
            self._enqueue_render()

    def advance_blink(self):
        """Flip the blink phase of a running (or confirm-waiting) task key.

        The caller owns the redraw: on a paginated deck only it knows which
        physical slot the key currently occupies.

        Returns:
            True if the phase changed and the key needs a redraw.
        """
        if self.icon_type != "task" or self._state not in BLINK_STATES:
            return False
        self._blink_on = not self._blink_on
        return True

    @property
    def blink_interval(self):
        """Blink period in seconds for a task key (0 for every other type)."""
        if self.icon_type != "task":
            return 0
        return self._task_config.get("blink_interval_sec", 0.5)

    def _task_border_color(self):
        """Border colour for the current task state, or None for no border."""
        if self._state in BLINK_STATES and not self._blink_on:
            return None  # dark half of the blink cycle
        return self._task_config.get("colors", {}).get(self._state)

    def restore_state(self, persisted):
        """Restore state from persisted data (loaded at startup).

        Args:
            persisted: dict with 'state' and/or 'value' keys.
        """
        if "state" in persisted:
            if self.icon_type in ("toggle", "radio") and persisted["state"] in ("on", "off"):
                self._state = persisted["state"]
            elif self.icon_type == "multistate" and persisted["state"] in self._states:
                self._state = persisted["state"]
        if "value" in persisted and self.icon_type == "live_value":
            self._value = str(persisted["value"])

    def get_render_info(self):
        """Get the information needed to render this key.

        Returns:
            dict with keys: position, icon_type, icon_path, overlay_text, live_config
        """
        info = {
            "position": self.position,
            "icon_type": self.icon_type,
            "label": self.label,
        }
        if not self.enabled:
            info["disabled"] = True

        icons = self.config.get("icons", {})

        if self.icon_type == "static":
            info["icon_path"] = icons.get("default")
        elif self.icon_type == "toggle":
            info["icon_path"] = icons.get(self._state) or icons.get("off")   # unavailable: "off", greyed
        elif self.icon_type == "radio":
            info["icon_path"] = icons.get(self._state) or icons.get("off")
        elif self.icon_type == "multistate":
            info["icon_path"] = icons.get(self._state)
        elif self.icon_type == "task":
            info["icon_path"] = icons.get(self._state) or icons.get("default")
            info["border_color"] = self._task_border_color()
            info["border_width"] = self._task_config.get("border_width", 0)
            if self._state == "running" and self._progress is not None:
                info["progress"] = self._progress / 100.0
                info["progress_color"] = self._task_config.get("colors", {}).get(
                    "running", "#00FF00")
            if self._state in self._grey_states:
                info["disabled"] = True
        elif self.icon_type == "live_value":
            info["icon_path"] = icons.get("base")
            live = self._live_config
            fmt = live.get("format", "{value}")
            try:
                # Attempt float conversion for numeric format specs like {value:.1f}
                try:
                    typed_value = float(self._value)
                except (ValueError, TypeError):
                    typed_value = self._value
                info["overlay_text"] = fmt.format(value=typed_value)
            except (ValueError, KeyError):
                info["overlay_text"] = str(self._value)
            info["live_config"] = live

        return info

    def _enqueue_render(self):
        """Enqueue a render job for this key."""
        try:
            self.render_queue.put_nowait(self.get_render_info())
        except queue.Full:
            logger.warning("Render queue full, dropping render for key '%s'", self.label)


class KeyManager:
    """Manages all KeyState instances, dispatches presses and notifications."""

    def __init__(self, keys_config, render_queue, hidden_ids=()):
        self._keys_by_position = {}
        self._keys_by_notification_id = {}
        self.render_queue = render_queue
        # notification_ids of superset keys this layout leaves out (a USB
        # stick layout, a per-deck variant): the scripts that report them run
        # anyway, so their notifications are accepted and dropped, not errors
        self._hidden_ids = frozenset(hidden_ids)

        for key_cfg in keys_config:
            ks = KeyState(key_cfg, render_queue)
            self._keys_by_position[ks.position] = ks
            if ks.notification_id:
                self._keys_by_notification_id[ks.notification_id] = ks

        # enabled_when: a key enabled only while another key (by its
        # notification_id) is in a given state. load_config has checked the
        # reference; an unknown one here (a hand-built config) is ignored.
        self._dependents = {}
        for ks in self._keys_by_position.values():
            cond = ks.config.get("enabled_when")
            if not cond:
                continue
            dep = self._keys_by_notification_id.get(cond["key"])
            if dep is None:
                logger.warning("Key '%s': enabled_when names unknown key '%s', ignored",
                               ks.label, cond["key"])
                continue
            ks._enabled_check = (lambda d=dep, want=cond["state"]: d.state == want)
            self._dependents.setdefault(cond["key"], []).append(ks)

    def _render_dependents(self, key_state):
        """Redraw the keys whose enabled_when names this key."""
        for dep in self._dependents.get(key_state.notification_id, ()):
            dep._enqueue_render()

    def get_key(self, position):
        """Get KeyState by (row, col) position."""
        return self._keys_by_position.get(tuple(position))

    def get_key_by_notification_id(self, notification_id):
        """Get KeyState by notification_id."""
        return self._keys_by_notification_id.get(notification_id)

    def handle_press(self, position):
        """Handle a key press at the given position.

        Returns:
            tuple: (key_state, new_state, action_config) or None if no key at position.
        """
        ks = self.get_key(position)
        if ks is None:
            logger.debug("No key configured at position %s", position)
            return None
        if not ks.enabled:
            logger.info("Key press: '%s' at %s ignored (disabled by enabled_when)",
                        ks.label, position)
            return ks, ks.state, None
        new_state, action = ks.press()
        logger.info("Key press: '%s' at %s → state=%s", ks.label, position, new_state)
        self._render_dependents(ks)
        return ks, new_state, action

    def handle_notification(self, notification_id, state=None, value=None):
        """Handle an external notification.

        Args:
            notification_id: The dotted notification ID.
            state: New state (for toggle/multistate).
            value: New value (for live_value).

        Returns:
            tuple: (success: bool, error_message: str or None)
        """
        ks = self.get_key_by_notification_id(notification_id)
        if ks is None:
            if notification_id in self._hidden_ids:
                logger.debug("Notification for '%s' ignored: key not on this layout",
                             notification_id)
                return True, None
            return False, f"unknown notification_id: {notification_id}"

        if state is not None:
            result = ks.notify_state(state)
            if result[0]:
                self._render_dependents(ks)
                # a task key may carry its progress in the same message
                if value is not None and ks.icon_type == "task":
                    return ks.notify_value(value)
            return result
        elif value is not None:
            return ks.notify_value(value)
        else:
            return False, "notification must include 'state' or 'value'"

    def restore_states(self, persisted_data):
        """Restore all key states from persisted data.

        Args:
            persisted_data: dict mapping notification_id → {state/value}.
        """
        for nid, data in persisted_data.items():
            ks = self.get_key_by_notification_id(nid)
            if ks:
                ks.restore_state(data)
                logger.debug("Restored state for '%s': %s", ks.label, data)

    def all_keys(self):
        """Return all KeyState instances."""
        return list(self._keys_by_position.values())

    def task_keys(self):
        """Return the KeyState instances of every task key."""
        return [ks for ks in self._keys_by_position.values()
                if ks.icon_type == "task"]

    def get_positions(self):
        """Every position a key occupies, for blanking the rest."""
        return list(self._keys_by_position.keys())

    def enqueue_all_renders(self):
        """Enqueue render jobs for all keys (used on initial draw)."""
        for ks in self._keys_by_position.values():
            ks._enqueue_render()

    def get_persist_data(self):
        """Get data suitable for state persistence.

        Returns:
            dict mapping notification_id → {state/value}.
        """
        data = {}
        for nid, ks in self._keys_by_notification_id.items():
            if ks.icon_type in ("toggle", "multistate", "radio"):
                data[nid] = {"state": ks.state}
            elif ks.icon_type == "live_value" and ks.value:
                data[nid] = {"value": ks.value}
        return data
