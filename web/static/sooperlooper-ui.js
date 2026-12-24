(() => {
    const root = typeof window === "undefined" ? globalThis : window;
    const START_STATES = new Set([4, 5, 6, 7, 8, 9, 11, 12, 13, 16]);
    const STOP_STATES = new Set([0, 10, 14, 20]);

    function ledState(loop) {
        if (
            !loop
            || typeof loop !== "object"
            || typeof loop.state !== "number"
            || !Number.isInteger(loop.state)
        ) {
            return "error";
        }

        const state = loop.state;
        const nextState = Number(loop.next_state);
        if (state === 1) return "wait-start";
        if (state === 3) return "wait-stop";
        if (loop.waiting === true || loop.pending === true) {
            if (STOP_STATES.has(state) && START_STATES.has(nextState)) {
                return "wait-start";
            }
            if (START_STATES.has(state) && STOP_STATES.has(nextState)) {
                return "wait-stop";
            }
            return "transition";
        }

        if (state === 0 || state === 14) return "off";
        if (state === 2) return "recording";
        if (state === 5) return "overdubbing";
        if (state === 10 || state === 20) return "muted";
        if (state === 4 || [6, 7, 8, 9, 11, 12, 13, 16].includes(state)) {
            return "playing";
        }
        if ([15, 17, 18, 19].includes(state)) return "transition";
        return "error";
    }

    function applyLedState(led, loop, stateLabel) {
        const nextState = ledState(loop);
        const label = nextState === "error"
            ? "État inconnu — vérification requise"
            : stateLabel;
        if (led.dataset.ledState !== nextState) {
            led.dataset.ledState = nextState;
        }
        led.setAttribute("aria-label", label);
        led.title = label;
        return nextState;
    }

    function validMeter(value) {
        if (typeof value !== "string" || !/^\d+\/\d+$/.test(value)) {
            return null;
        }
        const [numerator, denominator] = value.split("/").map(Number);
        return numerator > 0 && denominator > 0
            ? {text: value, numerator}
            : null;
    }

    function formatTiming(loop, transport) {
        const timing = loop && loop.timing && typeof loop.timing === "object"
            ? loop.timing
            : {};
        const meter = validMeter(timing.meter)
            || validMeter(transport && transport.meter);
        const unknownLength = loop && loop.has_loop === true
            ? "LOOP ? BAR"
            : loop && typeof loop.state === "number" && [1, 2, 3].includes(loop.state)
                ? "LOOP …"
                : "LOOP —";
        const result = {
            position: "BAR —",
            signature: meter ? meter.text : "—",
            length: unknownLength
        };
        if (
            !loop
            || loop.has_loop !== true
            || timing.mode !== "musical"
            || timing.phase_confirmed !== true
            || !meter
        ) {
            return result;
        }

        const positionBar = Number(timing.position_bar);
        const positionBeat = Number(timing.position_beat);
        const beatsPerBar = Number(timing.beats_per_bar);
        const durationBars = Number(timing.duration_bars);
        const remainderBeats = Number(timing.duration_remainder_beats);
        if (
            !Number.isInteger(positionBar) || positionBar < 1
            || !Number.isInteger(positionBeat) || positionBeat < 1
            || !Number.isInteger(beatsPerBar) || beatsPerBar !== meter.numerator
            || positionBeat > beatsPerBar
            || !Number.isInteger(durationBars) || durationBars < 0
            || !Number.isInteger(remainderBeats)
            || remainderBeats < 0 || remainderBeats >= beatsPerBar
        ) {
            return result;
        }

        result.position = `BAR ${positionBar}.${positionBeat}/${beatsPerBar}`;
        if (remainderBeats) {
            const bars = durationBars ? `${durationBars}+` : "";
            result.length = `LOOP ${bars}${remainderBeats}/${beatsPerBar} BAR`;
        } else {
            result.length = `LOOP ${durationBars} BAR`;
        }
        return result;
    }

    function historyAction(buttons) {
        const action = buttons && buttons.secondary;
        return action
            && action.enabled === true
            && ["undo", "redo"].includes(action.command)
            ? action.command
            : null;
    }

    function commandFeedback(result) {
        if (["failed", "partial_failure", "recovery_required"].includes(result.status)) {
            return {
                kind: "error",
                message: result.message || result.error || "La commande a échoué."
            };
        }
        if (result.status === "pending") {
            return {
                kind: "warning",
                message: result.message || "Commande en attente."
            };
        }
        if (result.confirmed === true && result.observed !== false) {
            return {
                kind: "success",
                message: result.message || "Commande confirmée."
            };
        }
        return {
            kind: "warning",
            message: result.message || "Commande envoyée; résultat non confirmé."
        };
    }

    function bindPressActions(button, onShortPress, onLongPress) {
        const longPressMs = 650;
        let pointerId = null;
        let timerId = null;
        let longPressed = false;
        let suppressPointerClick = false;

        function clearTimer() {
            if (timerId !== null) {
                root.clearTimeout(timerId);
                timerId = null;
            }
        }

        function pointerup(event) {
            if (pointerId === null) return;
            if (event.pointerId !== undefined && event.pointerId !== pointerId) return;
            clearTimer();
            pointerId = null;
            suppressPointerClick = longPressed;
        }

        function cancelPointer(event) {
            if (pointerId === null) return;
            if (event.pointerId !== undefined && event.pointerId !== pointerId) return;
            clearTimer();
            pointerId = null;
            suppressPointerClick = true;
        }

        button.addEventListener("pointerdown", event => {
            if (
                button.disabled
                || event.isPrimary === false
                || (event.pointerType === "mouse" && event.button !== 0)
                || pointerId !== null
            ) {
                return;
            }
            pointerId = event.pointerId === undefined ? 1 : event.pointerId;
            longPressed = false;
            suppressPointerClick = false;
            const activePointer = pointerId;
            timerId = root.setTimeout(() => {
                timerId = null;
                if (pointerId !== activePointer || button.disabled) return;
                longPressed = true;
                suppressPointerClick = true;
                onLongPress(event);
            }, longPressMs);
        });
        button.addEventListener("pointerup", pointerup);
        button.addEventListener("pointercancel", cancelPointer);
        button.addEventListener("pointerleave", cancelPointer);
        button.addEventListener("contextmenu", event => event.preventDefault());
        button.addEventListener("click", event => {
            if (event.detail > 0 && suppressPointerClick) {
                suppressPointerClick = false;
                event.preventDefault();
                event.stopImmediatePropagation();
                return;
            }
            if (!button.disabled) onShortPress(event);
        });
    }

    root.SooperLooperUI = {
        applyLedState,
        bindPressActions,
        commandFeedback,
        formatTiming,
        historyAction,
        ledState
    };
})();
