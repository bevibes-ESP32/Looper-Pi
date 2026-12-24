import json
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]

try:
    import quickjs
except ImportError:
    quickjs = None


@unittest.skipIf(quickjs is None, "quickjs is required to exercise browser helpers")
class SooperLooperUiTests(unittest.TestCase):
    def setUp(self):
        self.context = quickjs.Context()
        self.context.eval("globalThis.window = globalThis;")
        self.context.eval(
            """
            globalThis.fakeTimers = new Map();
            globalThis.nextFakeTimer = 1;
            window.setTimeout = callback => {
                const id = nextFakeTimer++;
                fakeTimers.set(id, callback);
                return id;
            };
            window.clearTimeout = id => fakeTimers.delete(id);
            globalThis.fireFakeTimers = () => {
                const callbacks = Array.from(fakeTimers.values());
                fakeTimers.clear();
                callbacks.forEach(callback => callback());
            };
            globalThis.makeButton = () => ({
                disabled: false,
                listeners: {},
                addEventListener(name, callback) {
                    (this.listeners[name] ||= []).push(callback);
                },
                emit(name, overrides = {}) {
                    const event = {
                        button: 0,
                        detail: 1,
                        isPrimary: true,
                        pointerId: 7,
                        pointerType: "mouse",
                        preventDefault() {},
                        stopImmediatePropagation() {},
                        ...overrides
                    };
                    (this.listeners[name] || []).forEach(callback => callback(event));
                }
            });
            globalThis.assertEqual = (actual, expected) => {
                if (actual !== expected) {
                    throw new Error(`expected ${expected}, got ${actual}`);
                }
            };
            """
        )
        self.context.eval(
            (ROOT / "web" / "static" / "sooperlooper-ui.js").read_text(
                encoding="utf-8"
            )
        )

    def test_led_state_mapping_and_unknown_states(self):
        self.context.eval(
            """
            const expected = {
                0: "off", 1: "wait-start", 2: "recording", 3: "wait-stop",
                4: "playing", 5: "overdubbing", 6: "playing", 7: "playing",
                8: "playing", 9: "playing", 10: "muted", 11: "playing",
                12: "playing", 13: "playing", 14: "off", 15: "transition",
                16: "playing", 17: "transition", 18: "transition",
                19: "transition", 20: "muted"
            };
            Object.keys(expected).forEach(state => {
                assertEqual(
                    SooperLooperUI.ledState({state: Number(state)}),
                    expected[state]
                );
            });
            assertEqual(SooperLooperUI.ledState({state: 21}), "error");
            assertEqual(SooperLooperUI.ledState({state: null}), "error");
            assertEqual(SooperLooperUI.ledState({}), "error");
            assertEqual(
                SooperLooperUI.ledState({state: 4, waiting: true, next_state: 14}),
                "wait-stop"
            );
            assertEqual(
                SooperLooperUI.ledState({state: 0, waiting: true, next_state: 4}),
                "wait-start"
            );
            assertEqual(
                SooperLooperUI.ledState({state: 4, pending: true, next_state: 5}),
                "transition"
            );
            assertEqual(
                SooperLooperUI.historyAction({
                    secondary: {command: "undo", enabled: true}
                }),
                "undo"
            );
            assertEqual(
                SooperLooperUI.historyAction({
                    secondary: {command: "redo", enabled: true}
                }),
                "redo"
            );
            assertEqual(
                SooperLooperUI.historyAction({
                    secondary: {command: "redo", enabled: false}
                }),
                null
            );
            assertEqual(
                SooperLooperUI.commandFeedback({
                    status: "runtime_applied", confirmed: true, observed: true
                }).kind,
                "success"
            );
            assertEqual(
                SooperLooperUI.commandFeedback({
                    status: "pending", confirmed: false, observed: false
                }).kind,
                "warning"
            );
            assertEqual(
                SooperLooperUI.commandFeedback({
                    status: "recovery_required", confirmed: false
                }).kind,
                "error"
            );
            """
        )

    def test_led_refresh_keeps_the_same_animation_state(self):
        self.context.eval(
            """
            let writes = 0;
            const led = {
                dataset: {
                    current: "",
                    get ledState() { return this.current; },
                    set ledState(value) { this.current = value; writes += 1; }
                },
                setAttribute() {},
                title: ""
            };
            const loop = {state: 2};
            SooperLooperUI.applyLedState(led, loop, "Recording");
            SooperLooperUI.applyLedState(led, loop, "Recording");
            assertEqual(led.dataset.ledState, "recording");
            assertEqual(writes, 1);
            """
        )

    def test_bbt_formatting_and_unknown_timing(self):
        self.context.eval(
            """
            const timing44 = SooperLooperUI.formatTiming(
                {
                    has_loop: true,
                    timing: {
                        mode: "musical", phase_confirmed: true, meter: "4/4",
                        beats_per_bar: 4, position_bar: 1, position_beat: 3,
                        duration_bars: 4, duration_remainder_beats: 0
                    }
                },
                {meter: "4/4"}
            );
            assertEqual(timing44.position, "BAR 1.3/4");
            assertEqual(timing44.signature, "4/4");
            assertEqual(timing44.length, "LOOP 4 BAR");

            const timing68 = SooperLooperUI.formatTiming(
                {
                    has_loop: true,
                    timing: {
                        mode: "musical", phase_confirmed: true, meter: "6/8",
                        beats_per_bar: 6, position_bar: 2, position_beat: 4,
                        duration_bars: 1, duration_remainder_beats: 0
                    }
                },
                {meter: "6/8"}
            );
            assertEqual(timing68.position, "BAR 2.4/6");
            assertEqual(timing68.signature, "6/8");
            assertEqual(timing68.length, "LOOP 1 BAR");

            const unknown = SooperLooperUI.formatTiming(
                {has_loop: true, timing: {mode: "seconds"}},
                {meter: "4/4"}
            );
            assertEqual(unknown.position, "BAR —");
            assertEqual(unknown.signature, "4/4");
            assertEqual(unknown.length, "LOOP ? BAR");

            const partialLength = SooperLooperUI.formatTiming(
                {
                    has_loop: true,
                    timing: {
                        mode: "musical", phase_confirmed: true, meter: "4/4",
                        beats_per_bar: 4, position_bar: 1, position_beat: 1,
                        duration_bars: 1, duration_remainder_beats: 2
                    }
                },
                {meter: "4/4"}
            );
            assertEqual(partialLength.length, "LOOP 1+2/4 BAR");
            """
        )

    def test_browser_scripts_parse(self):
        for path in (
            ROOT / "web" / "static" / "sooperlooper-ui.js",
            ROOT / "web" / "static" / "sooperlooper.js",
        ):
            with self.subTest(path=path.name):
                source = json.dumps(path.read_text(encoding="utf-8"))
                self.context.eval(f"new Function({source});")

    def test_short_long_cancel_and_suppressed_click_gestures(self):
        self.context.eval(
            """
            let shortCount = 0;
            let longCount = 0;
            const shortButton = makeButton();
            SooperLooperUI.bindPressActions(
                shortButton,
                () => shortCount++,
                () => longCount++
            );
            shortButton.emit("pointerdown");
            shortButton.emit("pointerup");
            shortButton.emit("click");
            assertEqual(shortCount, 1);
            assertEqual(longCount, 0);

            const longButton = makeButton();
            SooperLooperUI.bindPressActions(
                longButton,
                () => shortCount++,
                () => longCount++
            );
            longButton.emit("pointerdown");
            fireFakeTimers();
            longButton.emit("pointerup");
            longButton.emit("click");
            assertEqual(shortCount, 1);
            assertEqual(longCount, 1);

            const canceledButton = makeButton();
            SooperLooperUI.bindPressActions(
                canceledButton,
                () => shortCount++,
                () => longCount++
            );
            canceledButton.emit("pointerdown");
            canceledButton.emit("pointerleave");
            fireFakeTimers();
            canceledButton.emit("click");
            assertEqual(shortCount, 1);
            assertEqual(longCount, 1);
            """
        )


if __name__ == "__main__":
    unittest.main()
