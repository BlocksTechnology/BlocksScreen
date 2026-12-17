"""Unit test for Printer typed signals"""

from unittest.mock import MagicMock

import pytest

from BlocksScreen.lib.printer import Printer


@pytest.fixture
def printer(qapp):
    ws = MagicMock()
    return Printer(None, ws)


class TestObjectUpdatedSignal:
    def test_emitted_on_mmu_update(self, printer, qtbot) -> None:
        with qtbot.waitSignal(printer.object_updated) as blocker:
            printer._check_callback("mmu", {"enabled": True})
        assert blocker.args == ["mmu", "", {"enabled": True}]

    def test_emitted_on_pre_gate_update(self, printer, qtbot) -> None:
        with qtbot.waitSignal(printer.object_updated) as blocker:
            printer._check_callback(
                "filament_switch_sensor Mmu Pre Gate 0", {"filament_detected": True}
            )
        assert blocker.args == [
            "filament_switch_sensor",
            "Mmu Pre Gate 0",
            {"filament_detected": True},
        ]

    def test_emitted_for_any_object(self, printer, qtbot) -> None:
        with qtbot.waitSignal(printer.object_updated) as blocker:
            printer._check_callback("extruder", {"temperature": 200.0})
        assert blocker.args[0] == "extruder"


class TestKlippyStateChangedSignal:
    def test_emitted_on_ready(self, printer, qtbot) -> None:
        with qtbot.waitSignal(printer.klippy_state_changed) as blocker:
            printer.on_klippy_status("ready")
        assert blocker.args[0] == "ready"

    def test_emitted_on_disconnect(self, printer, qtbot) -> None:
        with qtbot.waitSignal(printer.klippy_state_changed) as blocker:
            printer.on_klippy_status("disconnect")
        assert blocker.args[0] == "disconnect"

    def test_emitted_on_error(self, printer, qtbot) -> None:
        with qtbot.waitSignal(printer.klippy_state_changed) as blocker:
            printer.on_klippy_status("error")
        assert blocker.args[0] == "error"

    def test_ready_query_asks_heater_targets_before_print_stats(
        self, printer, qtbot
    ) -> None:
        with qtbot.waitSignal(printer.query_printer_object) as blocker:
            printer.on_klippy_status("ready")
        keys = list(blocker.args[0])
        assert keys.index("extruder") < keys.index("print_stats")
        assert keys.index("heater_bed") < keys.index("print_stats")


class TestPrinterBusy:
    def test_tracks_klipper_idle_timeout_state(self, printer) -> None:
        # Klipper sends "Printing" capitalised while any gcode runs
        printer._set_klippy_ready(True)
        printer._idle_timeout_object_updated({"state": "Printing"})
        assert printer.printer_busy
        printer._idle_timeout_object_updated({"state": "Ready"})
        assert not printer.printer_busy

    def test_not_stuck_busy_after_a_print(self, printer) -> None:
        # Ready can arrive before print_stats leaves "printing"; busy must not latch
        printer._set_klippy_ready(True)
        printer._print_stats_object_updated({"state": "printing"})
        printer._idle_timeout_object_updated({"state": "Ready"})
        assert printer.printer_busy
        printer._print_stats_object_updated({"state": "complete"})
        assert not printer.printer_busy

    def test_paused_print_counts_as_busy(self, printer) -> None:
        # Homing for a calibration during a pause would ruin the print
        printer._set_klippy_ready(True)
        printer._idle_timeout_object_updated({"state": "Ready"})
        printer._print_stats_object_updated({"state": "paused"})
        assert printer.printer_busy

    def test_never_busy_while_klippy_not_ready(self, printer) -> None:
        printer._print_stats_object_updated({"state": "printing"})
        printer._idle_timeout_object_updated({"state": "Printing"})
        assert not printer.printer_busy


class TestJobStateStore:
    @staticmethod
    def _edges(printer) -> list:
        edges: list = []
        printer.job_state_changed.connect(lambda prev, cur: edges.append((prev, cur)))
        return edges

    @pytest.mark.parametrize(
        ("state", "active"),
        [
            ("printing", True),
            ("paused", True),
            ("standby", False),
            ("complete", False),
            ("cancelled", False),
            ("error", False),
        ],
    )
    def test_job_active_per_state(self, printer, state, active) -> None:
        printer._set_klippy_ready(True)
        printer._print_stats_object_updated({"state": state})
        assert printer.job_active is active
        assert printer.job_state_known

    def test_job_state_unknown_until_ready(self, printer) -> None:
        printer._print_stats_object_updated({"state": "printing"})
        assert printer.job_state == ""
        assert not printer.job_active
        assert not printer.job_state_known

    def test_shutdown_mid_print_drops_the_job(self, printer) -> None:
        # Klipper flips print_stats to "paused" after a shutdown; it must not count
        printer.on_klippy_status("ready")
        printer._print_stats_object_updated({"state": "printing"})
        edges = self._edges(printer)
        printer._webhooks_object_updated({"state": "shutdown", "state_message": "x"})
        printer._print_stats_object_updated({"state": "paused"})
        assert printer.job_state == ""
        assert edges == [("printing", "")]

    def test_connection_lost_drops_the_job(self, printer) -> None:
        printer.on_klippy_status("ready")
        printer._print_stats_object_updated({"state": "printing"})
        printer.on_connection_lost("closed")
        assert not printer.klippy_ready
        assert not printer.job_active

    def test_ready_edge_drops_stale_state_and_requeries(self, printer, qtbot) -> None:
        printer._print_stats_object_updated({"state": "printing"})
        printer._extruder_object_updated({"target": 200.0})
        with qtbot.waitSignal(printer.query_printer_object) as blocker:
            printer.on_klippy_status("ready")
        assert printer.job_state == ""
        assert not printer.heater_on
        assert "print_stats" in blocker.args[0]

    def test_webhooks_ready_edge_requeries(self, printer, qtbot) -> None:
        printer.on_klippy_status("ready")
        printer._webhooks_object_updated({"state": "shutdown"})
        with qtbot.waitSignal(printer.query_printer_object):
            printer._webhooks_object_updated({"state": "ready"})
        assert printer.klippy_ready

    def test_repeated_ready_queries_once(self, printer) -> None:
        queries: list = []
        printer.query_printer_object.connect(queries.append)
        printer.on_klippy_status("ready")
        printer._webhooks_object_updated({"state": "ready"})
        assert len(queries) == 1


class TestHeaterStore:
    def test_heaters_off_on_the_last_heater_off(self, printer) -> None:
        printer._set_klippy_ready(True)
        fired: list = []
        printer.heaters_off.connect(lambda: fired.append(1))
        printer._extruder_object_updated({"target": 200.0})
        printer._heater_bed_object_updated({"target": 60.0})
        printer._extruder_object_updated({"target": 0.0})
        assert fired == []
        printer._heater_bed_object_updated({"target": 0.0})
        assert fired == [1]

    def test_power_alone_keeps_heater_on(self, printer) -> None:
        printer._set_klippy_ready(True)
        printer._heater_bed_object_updated({"target": 0.0, "power": 0.3})
        assert printer.heater_on
        assert not printer.heater_target_above(0.0)

    @pytest.mark.parametrize(("target", "above"), [(41.0, True), (40.0, False)])
    def test_heater_target_above(self, printer, target, above) -> None:
        printer._set_klippy_ready(True)
        printer._extruder_object_updated({"target": target})
        assert printer.heater_target_above(40.0) is above

    def test_heaters_ignored_while_not_ready(self, printer) -> None:
        printer._extruder_object_updated({"target": 200.0})
        assert not printer.heater_on
        assert not printer.heater_target_above(40.0)


class TestBusyWhenReadyLost:
    @pytest.mark.parametrize(
        ("update", "busy"),
        [
            (None, False),
            (("_extruder_object_updated", {"target": 200.0}), True),
            (("_print_stats_object_updated", {"state": "printing"}), True),
        ],
    )
    def test_snapshot_on_leaving_ready(self, printer, update, busy) -> None:
        printer._set_klippy_ready(True)
        if update:
            getattr(printer, update[0])(update[1])
        printer.on_klippy_status("disconnected")
        assert printer.busy_when_ready_lost is busy

    @pytest.mark.parametrize("state", ["shutdown", "error", "ready"])
    def test_halt_or_ready_clears_snapshot(self, printer, state) -> None:
        printer._set_klippy_ready(True)
        printer._extruder_object_updated({"target": 200.0})
        printer.on_klippy_status("disconnected")
        printer.on_klippy_status("startup")
        printer.on_klippy_status(state)
        assert not printer.busy_when_ready_lost

    def test_webhooks_shutdown_clears_snapshot(self, printer) -> None:
        printer.on_klippy_status("ready")
        printer._set_klippy_ready(True)
        printer._extruder_object_updated({"target": 200.0})
        printer._webhooks_object_updated({"state": "shutdown"})
        assert not printer.busy_when_ready_lost


class TestDisplayMessage:
    @staticmethod
    def _shown(printer) -> list:
        shown: list = []
        printer.display_update[str, str].connect(lambda _n, v: shown.append(v))
        return shown

    def test_subscribe_snapshot_is_not_shown(self, printer) -> None:
        # Klipper keeps the last M117 (RESUME's) until replaced; a restart re-reads it
        shown = self._shown(printer)
        printer._display_status_object_updated({"message": "Print Resumed"})
        assert shown == []

    def test_new_message_after_snapshot_is_shown(self, printer) -> None:
        shown = self._shown(printer)
        printer._display_status_object_updated({"message": None})
        printer._display_status_object_updated({"message": "Priming"})
        assert shown == ["Priming"]

    def test_same_snapshot_after_reconnect_is_not_shown(self, printer) -> None:
        shown = self._shown(printer)
        printer._display_status_object_updated({"message": "Print Resumed"})
        printer._display_status_object_updated({"message": "Print Resumed"})
        assert shown == []

    def test_klippy_restart_rearms_the_snapshot(self, printer) -> None:
        shown = self._shown(printer)
        printer._display_status_object_updated({"message": ""})
        printer.on_klippy_status("startup")
        printer._display_status_object_updated({"message": "Print Resumed"})
        assert shown == []


class TestFanSpeedMaxPower:
    def test_reported_speed_is_divided_by_max_power(self, printer, monkeypatch) -> None:
        settings = {
            "fan": {"max_power": 0.4},
            "fan_generic exhaust_fan": {"max_power": 0.5},
        }
        monkeypatch.setattr(printer, "configfile", {"settings": settings})
        seen = []
        printer.fan_update[str, str, float].connect(
            lambda name, _field, value: seen.append((name, round(value, 6)))
        )
        printer._check_callback("fan", {"speed": 0.2})
        printer._check_callback("fan_generic Exhaust_Fan", {"speed": 0.5})
        printer._check_callback("controller_fan board", {"speed": 0.3})
        assert seen == [
            ("fan", 0.5),
            ("fan_generic Exhaust_Fan", 1.0),
            ("controller_fan board", 0.3),
        ]

    def test_rpm_is_rounded_and_skipped_without_tachometer(self, printer) -> None:
        seen = []
        printer.fan_update[str, str, int].connect(
            lambda name, field, value: seen.append((name, field, value))
        )
        printer._check_callback("fan", {"rpm": None})
        printer._check_callback("controller_fan board", {"rpm": 2999.6})
        assert seen == [("controller_fan board", "rpm", 3000)]


class TestFilamentRoutineStatus:
    @staticmethod
    def _collect(signal) -> list:
        seen = []
        signal[dict].connect(seen.append)
        return seen

    def test_partial_updates_are_merged(self, printer) -> None:
        seen = self._collect(printer.load_filament_update)
        name = "load_filament load_toolhead"
        printer._check_callback(name, {"state": True, "step": "None"})
        printer._check_callback(name, {"step": "heating"})
        printer._check_callback(name, {"avail_steps": ["heating"]})
        printer._check_callback(name, {"state": False, "step": None})
        assert [(s["state"], s["step"]) for s in seen] == [
            (True, ""),
            (True, "heating"),
            (False, ""),
        ]

    def test_load_end_order_emits_stop_once(self, printer) -> None:
        seen = self._collect(printer.load_filament_update)
        name = "load_filament load_toolhead"
        printer._check_callback(name, {"state": True, "step": "purging"})
        printer._check_callback(name, {"state": False})
        printer._check_callback(name, {"step": "None"})
        assert [(s["state"], s["step"]) for s in seen] == [
            (True, "purging"),
            (False, "purging"),
        ]

    def test_unload_uses_its_own_status(self, printer) -> None:
        seen = self._collect(printer.unload_filament_update)
        printer._check_callback("load_filament a", {"state": True, "step": "x"})
        printer._check_callback("unload_filament a", {"state": True})
        assert seen == [{"state": True, "step": ""}]

    def test_cleared_with_printer_objects(self, printer) -> None:
        seen = self._collect(printer.load_filament_update)
        printer._check_callback("load_filament a", {"state": True, "step": "x"})
        printer.clear_printer_objs()
        printer._check_callback("load_filament a", {"state": True})
        assert seen[-1] == {"state": True, "step": ""}

    def test_emits_a_copy_not_the_cache(self, printer) -> None:
        seen = self._collect(printer.load_filament_update)
        printer._check_callback("load_filament a", {"state": True, "step": "x"})
        seen[0]["step"] = "mutated"
        printer._check_callback("load_filament a", {"state": True})
        assert seen[1]["step"] == "x"
