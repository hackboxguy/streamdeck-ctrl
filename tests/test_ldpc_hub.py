"""The LD / PC keys and the Display Power key through display-hub's LD record (display-hub
protocol.md §6.2b), against a fake display-hub-ctl and a fake disptool.

- Through the hub: ld_controls.set as client "streamdeck", never under /tmp/fpga-ldpc.lock (the
  hub takes it itself), the shared file written at once with both values as the hub has them.
- A hub refusal turns the key back and never falls back to a direct write.
- No hub, an older hub, or a display without LD controls in the hub: the direct disptool path,
  as before.
- Display Power: panel.set_power through the hub, then ld_controls.restore after a power-on.
"""
import json
import os
import subprocess

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(REPO, "screens", "display-control", "scripts")

FAKE_CTL = """#!/bin/sh
# fake display-hub-ctl: records its arguments, answers $FAKE_HUB_DIR/reply-<cmd> (exit code in rc-<cmd>)
d="$FAKE_HUB_DIR"
cmd=""
for a in "$@"; do
    case "$a" in --*) ;; *) if [ -z "$cmd" ]; then cmd="$a"; fi ;; esac
done
printf '%s\\n' "$*" >> "$d/calls"
[ -f "$d/rc-$cmd" ] && rc=$(cat "$d/rc-$cmd") || rc=0
[ -f "$d/reply-$cmd" ] && cat "$d/reply-$cmd"
exit "$rc"
"""

FAKE_DISPTOOL = """#!/bin/sh
# fake disptool: records its arguments; the IOC runs display_manager, the panel follows the writes
d="$FAKE_HUB_DIR"
printf '%s\\n' "$*" >> "$d/disptool"
case "$*" in
    *--command=iocversion*) echo "App Name : display_manager" ;;
    *--command=disppower*--value=*) v=${*##*--value=}; echo "$v" > "$d/power" ;;
    *--command=disppower*) p=$(cat "$d/power" 2>/dev/null || echo off)
                           [ "$p" = on ] && echo "Display Power: ON" || echo "Display Power: OFF" ;;
    *--device=ioc*--command=localdim*) exit 1 ;;     # not a 3x QVue
esac
exit 0
"""


def ok_reply(fpga, ld, pc):
    return json.dumps({"v": 1, "id": 1, "ok": True,
                       "data": {"fpga": fpga, "applied": True, "revision": 5,
                                "controls": {"ld": {"value": ld, "source": "remembered"},
                                             "pc": {"value": pc, "source": "remembered"}}}})


def err_reply(code, reason):
    return json.dumps({"v": 1, "id": 1, "ok": False, "error": {"code": code, "reason": reason, "message": "x"}})


@pytest.fixture
def rig(tmp_path):
    d = tmp_path
    (d / "cluster").mkdir()
    ctl = d / "display-hub-ctl"
    ctl.write_text(FAKE_CTL)
    ctl.chmod(0o755)
    home = d / "micropanel"
    (home / "bin").mkdir(parents=True)
    dt = home / "bin" / "disptool"
    dt.write_text(FAKE_DISPTOOL)
    dt.chmod(0o755)
    env = dict(os.environ, FAKE_HUB_DIR=str(d), DISPLAY_HUB_CTL=str(ctl), DISPTOOL=str(dt),
               MICROPANEL_HOME=str(home), FPGA_LDPC_STATE_FILE=str(d / "cluster" / "fpga-ldpc-state.json"),
               FPGA_LDPC_LOCK_FILE=str(d / "fpga-ldpc.lock"), STREAMDECK_SOCKET=str(d / "no.sock"))

    class R:
        dir = d
        state = d / "cluster" / "fpga-ldpc-state.json"
        lock = d / "fpga-ldpc.lock"

        def reply(self, cmd, text, rc=0):
            (d / f"reply-{cmd}").write_text(text)
            (d / f"rc-{cmd}").write_text(str(rc))

        def run(self, script, arg):
            return subprocess.run([os.path.join(SCRIPTS, script), arg], env=env, capture_output=True, text=True,
                                  timeout=20)

        def calls(self):
            p = d / "calls"
            return p.read_text().splitlines() if p.exists() else []

        def disptool(self):
            p = d / "disptool"
            return p.read_text().splitlines() if p.exists() else []

    return R()


def test_ld_key_through_the_hub(rig):
    rig.reply("ld_controls.set", ok_reply("legacy", False, False))
    r = rig.run("local-dimming-toggle.sh", "off")
    assert r.returncode == 0, r.stderr
    call = rig.calls()[0]
    assert "ld_controls.set" in call
    assert json.loads(call.split("ld_controls.set ", 1)[1]) == {"ld": False, "client": "streamdeck"}
    st = json.loads(rig.state.read_text())
    # both values as the hub has them (LD off took PC off), the legacy protocol
    assert (st["local_dimming"], st["pixel_compensation"], st["protocol"]) == (False, False, "legacy")
    assert not rig.lock.exists(), "the key holds no lock around the hub call"
    assert not any("localdim" in c and "--value" in c for c in rig.disptool()), "no direct write"


def test_pc_key_through_the_hub_on_a_spartan7(rig):
    rig.reply("ld_controls.set", ok_reply("spartan7", True, False))
    r = rig.run("pixel-compensation-toggle.sh", "off")
    assert r.returncode == 0, r.stderr
    st = json.loads(rig.state.read_text())
    assert (st["local_dimming"], st["pixel_compensation"], st["protocol"]) == (True, False, "new")


@pytest.mark.parametrize("reason", ["ld_off", "flash_lock", "fpga_new_present"])
def test_hub_refusal_turns_the_key_back_and_never_writes_directly(rig, reason):
    rig.reply("ld_controls.set", err_reply("busy" if reason == "flash_lock" else "unsupported", reason), rc=1)
    r = rig.run("pixel-compensation-toggle.sh", "on")
    assert r.returncode == 1
    assert "display-hub refused" in r.stderr
    assert not rig.state.exists()
    assert not any("pixelcomp" in c for c in rig.disptool())


@pytest.mark.parametrize("case", ["no_hub", "unknown_command", "feature_absent"])
def test_no_hub_path_falls_back_to_the_direct_write(rig, case):
    if case == "no_hub":
        rig.reply("ld_controls.set", "", rc=2)
    else:
        rig.reply("ld_controls.set", err_reply("unknown_command" if case == "unknown_command" else "unsupported",
                                               None if case == "unknown_command" else "feature_absent"), rc=1)
    r = rig.run("local-dimming-toggle.sh", "off")
    assert r.returncode == 0, r.stderr
    assert any("--command=localdim" in c and "--value=off" in c for c in rig.disptool())
    assert json.loads(rig.state.read_text())["local_dimming"] is False


def test_display_power_through_the_hub_then_restore(rig):
    rig.reply("panel.set_power", json.dumps({"v": 1, "id": 1, "ok": True, "data": {"on": False, "requested": True}}))
    rig.reply("ld_controls.restore", ok_reply("legacy", True, True))
    (rig.dir / "power").write_text("on\n")    # the IOC applies it (read back by disptool)
    r = rig.run("display-power.sh", "on")
    assert r.returncode == 0, r.stderr
    calls = [c for c in rig.calls() if "hub.get_capabilities" not in c]   # the press asks first (no I2C)
    assert json.loads(calls[0].split("panel.set_power ", 1)[1]) == {"on": True}
    assert "ld_controls.restore" in calls[1] and '"client":"streamdeck"' in calls[1]
    assert not any("--value=" in c for c in rig.disptool()), "no direct write when the hub did it"


def test_display_power_off_without_restore_and_fallback_without_hub(rig):
    rig.reply("panel.set_power", "", rc=2)              # no hub
    r = rig.run("display-power.sh", "off")
    assert r.returncode == 0, r.stderr
    assert any("--command=disppower" in c and "--value=off" in c for c in rig.disptool())
    assert not any("ld_controls.restore" in c for c in rig.calls())


CAPS_NO_PANEL = json.dumps({"v": 1, "id": 1, "ok": True,
                            "data": {"features": {"panel_power": {"state": "absent"}, "ld_legacy": {"state": "supported"}}}})


def test_display_power_unavailable_without_panel_power(rig):
    """The 12.3" NQ1 (no display IOC): the key's state poll says "unavailable" (greyed out) from
    the hub's capabilities alone, with no disptool read of 0x66; a press is refused the same way."""
    rig.reply("hub.get_capabilities", CAPS_NO_PANEL)
    r = rig.run("display-power.sh", "state")
    assert (r.returncode, r.stdout.strip()) == (0, "unavailable")
    r = rig.run("display-power.sh", "on")
    assert r.returncode == 1 and "no panel power" in r.stderr
    assert rig.disptool() == [], "nothing touched 0x66"
    assert not any("panel.set_power" in c for c in rig.calls())


def test_display_power_state_as_before_with_panel_power(rig):
    rig.reply("hub.get_capabilities", json.dumps({"v": 1, "id": 1, "ok": True,
                                                  "data": {"features": {"panel_power": {"state": "supported"}}}}))
    (rig.dir / "power").write_text("on\n")
    r = rig.run("display-power.sh", "state")
    assert (r.returncode, r.stdout.strip()) == (0, "on")
