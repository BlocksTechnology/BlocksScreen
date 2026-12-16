from __future__ import annotations

import logging
import typing

import events
from lib.moonrakerComm import MoonWebSocket
from PyQt6 import QtCore, QtWidgets

logger = logging.getLogger(__name__)


class Printer(QtCore.QObject):
    request_available_objects_signal = QtCore.pyqtSignal(name="get_available_objects")
    request_object_subscription_signal = QtCore.pyqtSignal(
        dict, name="object_subscription"
    )
    toolhead_number_signal = QtCore.pyqtSignal(int, name="toolhead_number_received")

    on_printcore_update = QtCore.pyqtSignal(dict, name="on_printcore_update")

    extruder_update = QtCore.pyqtSignal(str, str, float, name="extruder_update")
    heater_bed_update = QtCore.pyqtSignal(str, str, float, name="heater_bed_update")
    fan_update = QtCore.pyqtSignal(
        [str, str, float], [str, str, int], name="fan_update"
    )

    idle_timeout_update = QtCore.pyqtSignal(
        [str, float], [str, str], name="idle_timeout_update"
    )

    save_variables_update = QtCore.pyqtSignal(dict, name="save_variables_update")

    gcode_move_update = QtCore.pyqtSignal(
        [str, list], [str, float], [str, bool], name="gcode_move_update"
    )
    toolhead_update = QtCore.pyqtSignal(
        [str, float], [str, list], [str, str], name="toolhead_update"
    )
    virtual_sdcard_update = QtCore.pyqtSignal(
        [str, float], [str, bool], name="virtual_sdcard_update"
    )
    print_stats_update = QtCore.pyqtSignal(
        [str, dict], [str, float], [str, str], name="print_stats_update"
    )
    mmu_update = QtCore.pyqtSignal(
        [str, dict], [str, list], [str, int], [str, str], name="mmu_update"
    )

    flowguard_update = QtCore.pyqtSignal([str, dict], name="flowguard_update")

    display_update = QtCore.pyqtSignal([str, str], [str, float], name="display_update")
    sensor_update = QtCore.pyqtSignal(str, str, float, name="sensor_update")
    temperature_fan_update = QtCore.pyqtSignal(
        str, str, float, name="temperature_fan_update"
    )
    filament_switch_sensor_update = QtCore.pyqtSignal(
        str, str, bool, name="filament_switch_sensor_update"
    )
    filament_motion_sensor_update = QtCore.pyqtSignal(
        str, str, bool, name="filament_motion_sensor_update"
    )
    output_pin_update = QtCore.pyqtSignal(str, str, float, name="output_pin_update")
    gcode_macro_update = QtCore.pyqtSignal(str, dict, name="gcode_macro_update")
    webhooks_update = QtCore.pyqtSignal(str, str, name="webhooks_update")
    # (previous, current) job_state; "" means unknown (Klipper not ready)
    job_state_changed = QtCore.pyqtSignal(str, str, name="job_state_changed")
    heaters_off = QtCore.pyqtSignal(name="heaters_off")
    gcode_idle = QtCore.pyqtSignal(name="gcode_idle")

    load_filament_update = QtCore.pyqtSignal(dict, name="load_filament_update")
    unload_filament_update = QtCore.pyqtSignal(dict, name="unload_filament_update")

    query_printer_object = QtCore.pyqtSignal(dict, name="query_printer_object")
    printer_config: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        dict, name="printer_config"
    )
    config_subscription: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        [dict],
        [list],
        name="config_subscription",
    )
    manual_probe_update: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        dict, name="manual_probe_update"
    )
    available_gcode_cmds: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        dict, name="available_gcode_cmds"
    )
    gcode_response: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        list, name="gcode_response"
    )

    klippy_state_changed: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        str, name="klippy-state-changed"
    )
    object_updated: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        str, str, dict, name="object-updated"
    )

    extruder_number: int = 0
    available_gcode_commands: dict = {}
    available_objects: dict = {}
    _TRUE_ZERO_PROBES: typing.ClassVar[frozenset[str]] = frozenset(
        {"beacon", "cartographer", "btt_eddy_usb"}
    )
    configfile: dict = {}
    _JOB_ACTIVE_STATES: typing.ClassVar[frozenset[str]] = frozenset(
        {"printing", "paused"}
    )
    # Last raw print_stats.state; read job_state, which is "" unless Klipper is ready
    printing_state: str = ""
    print_file_loaded: bool = False
    # idle_timeout "Printing": Klipper holds the gcode mutex, not only during a print
    _gcode_running: bool = False
    current_loaded_file: str = ""
    current_loaded_file_metadata: str = ""

    def __init__(self, parent: QtCore.QObject, ws: MoonWebSocket, /) -> None:
        super().__init__(parent)

        self.ws = ws
        self.active_extruder_name: str = ""
        self.available_filament_sensors: dict = {}
        self.force_true_zero_offset: bool = False

        _heater_attributes: dict = {
            "current_temperature": 0.0,
            "target_temperature": 0.0,
            "can_extrude": False,
        }
        self.heaters_object: dict = {
            "extruder": _heater_attributes.copy(),
            "bed": _heater_attributes.copy(),
        }

        # Moonraker's is_printing() rule: a print state counts only while Klippy is ready
        self._klippy_ready: bool = False
        self._published_job_state: str = ""
        # Heater (name, "target"|"power") -> last value; reset whenever Klipper leaves ready
        self._heater_levels: dict[tuple[str, str], float] = {}
        # Job, gcode or heater active when Klipper last left ready; halts clear it
        self._busy_when_ready_lost: bool = False

        self.ws.klippy_state_signal.connect(self.on_klippy_status)
        self.ws.connection_lost[str].connect(self.on_connection_lost)
        self.request_available_objects_signal.connect(self.ws.api.get_available_objects)
        self.request_object_subscription_signal.connect(self.ws.api.object_subscription)
        self.query_printer_object.connect(self.ws.api.object_query)
        self._klippy_callback: typing.Callable[[str], None] | None = None
        self._callbacks: dict[str, typing.Callable[[dict, str], None]] = {}
        self._webhooks_state: str = ""
        self._webhooks_state_message: str = ""
        self._display_message: str | None = None
        # Last full load/unload_filament status; Moonraker sends only changed fields
        self._routine_status: dict[str, dict] = {}

    @property
    def uses_true_zero_offset(self) -> bool:
        """Return True if the active probe uses a true-zero offset, not a saved one."""
        return self.force_true_zero_offset or bool(
            self._TRUE_ZERO_PROBES & set(self.available_objects)
        )

    @property
    def klippy_ready(self) -> bool:
        """True while Klippy is ready and the websocket is up."""
        return self._klippy_ready

    @property
    def job_state(self) -> str:
        """Return print_stats.state while Klippy is ready, else "" (unknown)."""
        return self.printing_state if self._klippy_ready else ""

    @property
    def job_active(self) -> bool:
        """True while a print is running or paused (runouts included)."""
        return self.job_state in self._JOB_ACTIVE_STATES

    @property
    def job_state_known(self) -> bool:
        """True once a ready Klipper has reported print_stats.state."""
        return bool(self.job_state)

    @property
    def heater_on(self) -> bool:
        """True while a ready Klipper reports any heater target or power above 0."""
        return self._klippy_ready and any(v > 0 for v in self._heater_levels.values())

    def heater_target_above(self, celsius: float) -> bool:
        """Return True if a ready Klipper reports a heater target above *celsius*."""
        if not self._klippy_ready:
            return False
        return any(
            value > celsius
            for (_name, field), value in self._heater_levels.items()
            if field == "target"
        )

    @property
    def printer_busy(self) -> bool:
        """True while Klipper runs any gcode, or a print is running or paused."""
        # Derived on read: a stored flag went stale when the two updates interleaved
        return self._klippy_ready and (self._gcode_running or self.job_active)

    @property
    def busy_when_ready_lost(self) -> bool:
        """True if a job, gcode or heater was active when Klipper last left ready."""
        return self._busy_when_ready_lost

    def _publish_job_state(self) -> None:
        """Emit job_state_changed when the derived job state differs from the last one."""
        current = self.job_state
        if current == self._published_job_state:
            return
        previous, self._published_job_state = self._published_job_state, current
        self.job_state_changed.emit(previous, current)

    def _set_klippy_ready(self, ready: bool) -> None:
        """Track readiness; both edges drop print and heater state Klipper re-reports."""
        if ready == self._klippy_ready:
            return
        self._busy_when_ready_lost = not ready and (self.printer_busy or self.heater_on)
        self._klippy_ready = ready
        # A value stored while not ready may be stale; the ready query re-reads it
        self.printing_state = ""
        self._gcode_running = False
        self._heater_levels.clear()
        self._publish_job_state()
        if ready:
            # Klipper replies in request order: heater state before print_stats.
            self.query_printer_object.emit(
                {
                    "extruder": ["target", "power"],
                    "heater_bed": ["target", "power"],
                    "idle_timeout": None,
                    "print_stats": None,
                    "virtual_sdcard": None,
                }
            )

    @QtCore.pyqtSlot(str, name="on_connection_lost")
    def on_connection_lost(self, _reason: str) -> None:
        """Mark Klippy not ready; Moonraker re-reports its state on reconnect."""
        self._set_klippy_ready(False)

    def _track_heater_level(self, name: str, field: str, value: float) -> None:
        """Store a heater target/power; emit heaters_off when the last one drops to 0."""
        was_on = self.heater_on
        self._heater_levels[(name, field)] = value
        if was_on and not self.heater_on:
            self.heaters_off.emit()

    def clear_printer_objs(self) -> None:
        """Clear all tracking of printer object"""
        self.available_gcode_commands.clear()
        self.available_objects.clear()
        self.configfile.clear()
        self._routine_status.clear()
        self._display_message = None
        self.printing_state = ""
        self.print_file_loaded = False
        self._gcode_running = False
        self._heater_levels.clear()
        self.current_loaded_file = ""
        self.current_loaded_file_metadata = ""
        _heater_attributes: dict = {
            "current_temperature": 0.0,
            "target_temperature": 0.0,
            "can_extrude": False,
        }
        self.heaters_object = {
            "extruder": _heater_attributes.copy(),
            "bed": _heater_attributes.copy(),
        }
        self.active_extruder_name = ""
        self.available_filament_sensors = {}
        self.has_chamber = False

    def __inject_callback(
        self, object_type: str, callback: typing.Callable[[dict, str], None]
    ) -> None:
        """Insert a validated callback into the dispatch table."""
        if not object_type or not callable(callback):
            logger.warning(
                "register_callback: invalid args object_type=%r callable=%s",
                object_type,
                callable(callback),
            )
            return
        self._callbacks[object_type] = callback

    def register_callback(
        self, object_type: str, callback: typing.Callable[[dict, str], None]
    ) -> None:
        """Call ``callback(values, name)`` directly on each update of *object_type*.

        *object_type* is a Moonraker object key, such as ``"mmu"``.
        """
        self.__inject_callback(object_type, callback)

    @QtCore.pyqtSlot(str, name="on_klippy_status")
    def on_klippy_status(self, state: str):
        """Handle a Klippy state: startup, error, ready, shutdown or disconnect."""
        self._set_klippy_ready(state.lower() == "ready")
        if state.lower() in ("shutdown", "error"):
            # A halted MCU has dropped its heaters and the job
            self._busy_when_ready_lost = False
        if state.lower() == "ready":
            self.request_available_objects_signal.emit()
            if self._klippy_callback is not None:
                self._klippy_callback(state)
            self.klippy_state_changed.emit(state)
            return
        if self._klippy_callback is not None:
            self._klippy_callback(state)
        self.klippy_state_changed.emit(state)
        self.clear_printer_objs()  # All other states clear it

    @QtCore.pyqtSlot(list, name="on_object_list")
    def on_object_list(self, object_list: list):
        """Handle the received printer object list."""
        self.available_objects = dict.fromkeys(object_list, None)
        self.request_object_subscription_signal[dict].emit(self.available_objects)

    def has_config_keyword(self, section: str) -> bool:
        """Return whether config *section* exists; prefixes are not accepted."""
        if not section:
            return False
        _printer_config = self.configfile.get("config", None)
        if not _printer_config:
            return False
        return bool(section in _printer_config)

    def fetch_config_by_keyword(self, section: str) -> list:
        """Return the config sections named *section* or prefixed by it."""
        if not self.configfile or not section:
            return []
        _printer_config = self.configfile.get("config")
        if not _printer_config:
            return []
        return [
            {key: _printer_config.get(key)}
            for key in _printer_config
            if key.startswith(str(section + " ")) or key == section
        ]

    def get_config(self, section_name: str) -> dict:
        """Return config section *section_name*; prefixes are not accepted."""
        if not section_name:
            return {}
        if not self.has_config_keyword(section_name):
            return {}
        _config = self.fetch_config_by_keyword(section_name)
        return _config[0].get(section_name, {})

    def search_config_list(
        self, search_list: list[str], _objects: list | None = None
    ) -> list:
        """Return the configs of the objects in *search_list*, searched recursively."""
        if not _objects:
            _objects = []
        if not search_list:
            return _objects
        key = search_list.pop()
        _objects.extend(self.fetch_config_by_keyword(key))
        return self.search_config_list(search_list, _objects)

    @QtCore.pyqtSlot(str, "PyQt_PyObject", name="on_subscribe_config")
    @QtCore.pyqtSlot(list, "PyQt_PyObject", name="on_subscribe_config")
    def on_subscribe_config(self, section: str | list, callback) -> None:
        """Subscribe *callback* to config *section*, a name or a list of names."""
        if not self.configfile.get("config"):
            return
        if not section or not callable(callback):
            return
        if isinstance(section, str):
            self.config_subscription[dict].connect(callback)
            self.config_subscription[dict].emit({section: self.get_config(section)})
        elif isinstance(section, list):
            self.config_subscription[list].connect(callback)
            self.config_subscription[list].emit(self.search_config_list(section))

    def _check_callback(self, name: str, values: dict) -> bool:
        _split: list = name.split(" ", 1)  # Only need the first " " separation
        _object_type, _object_name = tuple(_split + [""] * max(0, 2 - len(_split)))
        if name.startswith("extruder") or name == "heater_bed":
            _object_name = name
        if _object_type in self._callbacks:
            self._callbacks[_object_type](values, _object_name)
        self.object_updated.emit(_object_type, _object_name, values)
        if hasattr(self, f"_{_object_type}_object_updated"):
            _callback = getattr(self, f"_{_object_type}_object_updated")
            if callable(_callback):
                _callback(values, _object_name)
                return True
        return False

    @QtCore.pyqtSlot(list, name="on_object_report_received")
    def on_object_report_received(self, report: list) -> None:
        """Handle generic object updates and run each name's registered callback."""
        if not report or len(report) <= 1:
            return
        if not isinstance(report[0], dict):
            return
        _objects_updated_dict: dict = report[0]
        for name, value in _objects_updated_dict.items():
            self._check_callback(name, value)

    @QtCore.pyqtSlot(list, name="_gcode_response")
    def _gcode_response(self, report: list) -> None:
        self.gcode_response.emit(report)

    def _webhook_printcore_updated(self, value: dict):
        self.on_printcore_update.emit(value)

    def _webhooks_object_updated(self, value: dict, name: str = "webhooks") -> None:
        """Emit the event matching the state reported by the webhooks object."""
        if "state" in value or "state_message" in value:
            self._webhooks_state = value.get("state", self._webhooks_state)
            self._webhooks_state_message = value.get(
                "state_message", self._webhooks_state_message
            )
            _state: str = self._webhooks_state
            # Webhooks reports a shutdown before server.info; print_stats may lag it
            if _state:
                self._set_klippy_ready(_state == "ready")
            if _state in ("shutdown", "error"):
                self._busy_when_ready_lost = False
            self.webhooks_update.emit(
                self._webhooks_state, self._webhooks_state_message
            )
            logger.debug("Webhooks message received")
            if _state == "shutdown":
                return
            _state_upper = _state[0].upper()
            _state_call = f"{_state_upper}{_state[1:]}"
            if hasattr(events, f"Klippy{_state_call}"):
                _event_callback = getattr(events, f"Klippy{_state_call}")
                if callable(_event_callback):
                    try:
                        event = _event_callback(_state, self._webhooks_state_message)
                        instance = QtWidgets.QApplication.instance()
                        if instance is not None and isinstance(event, QtCore.QEvent):
                            instance.postEvent(self.parent(), event)
                        else:
                            raise TypeError("QApplication.instance is None type.")
                    except Exception as e:
                        logger.debug(
                            "Unable to send internal Klippy %s notification : %s",
                            _state_call,
                            e,
                        )

    def _save_variables_object_updated(
        self, value: dict, name: str = "saved_variables"
    ) -> None:
        self.save_variables_update.emit(value)

    def _mmu_object_updated(self, value: dict, name: str = "mmu") -> None:
        if "action" in value:
            self.mmu_update[str, str].emit("action", value["action"])

        if "filament" in value:
            self.mmu_update[str, str].emit(
                "filament", value["filament"]
            )  # Extruder sensor only

        if "gate" in value:
            self.mmu_update[str, int].emit("gate", value["gate"])

        if "active_filament" in value:
            self.mmu_update[str, dict].emit("active_filament", value["active_filament"])

        if "gate_status" in value:
            self.mmu_update[str, list].emit("gate_status", value["gate_status"])

        if "flowguard" in value:
            self.flowguard_update[str, dict].emit("flowguard", value["flowguard"])

    def _gcode_move_object_updated(self, value: dict, name: str = "gcode_move") -> None:
        if "speed_factor" in value:
            self.gcode_move_update[str, float].emit(
                "speed_factor", value["speed_factor"]
            )
        if "speed" in value:
            self.gcode_move_update[str, float].emit("speed", value["speed"])
        if "extrude_factor" in value:
            self.gcode_move_update[str, float].emit(
                "extruder_factor", value["extrude_factor"]
            )
        if "absolute_coordinates" in value:
            self.gcode_move_update[str, bool].emit(
                "absolute_coordinates", value["absolute_coordinates"]
            )
        if "absolute_extrude" in value:
            self.gcode_move_update[str, bool].emit(
                "absolute_extrude", value["absolute_extrude"]
            )
        if "homing_origin" in value:
            self.gcode_move_update[str, list].emit(
                "homing_origin", value["homing_origin"]
            )
        if "position" in value:
            self.gcode_move_update[str, list].emit("position", value["position"])
        if "gcode_position" in value:
            self.gcode_move_update[str, list].emit(
                "gcode_position", value["gcode_position"]
            )

    def _toolhead_object_updated(self, values: dict, name: str = "toolhead") -> None:
        if "homed_axes" in values:
            self.toolhead_update[str, str].emit("homed_axes", values["homed_axes"])
        if "print_time" in values:
            self.toolhead_update[str, float].emit("print_time", values["print_time"])
        if "estimated_print_time" in values:
            self.toolhead_update[str, float].emit(
                "estimated_print_time", values["estimated_print_time"]
            )
        if "extruder" in values:
            self.toolhead_update[str, str].emit("extruder", values["extruder"])
            self.active_extruder_name = values["extruder"]
        if "position" in values:
            self.toolhead_update[str, list].emit("position", values["position"])
        if "max_velocity" in values:
            self.toolhead_update[str, float].emit(
                "max_velocity", values["max_velocity"]
            )
        if "max_accel" in values:
            self.toolhead_update[str, float].emit("max_accel", values["max_accel"])
        if "max_accel_to_decel" in values:
            self.toolhead_update[str, float].emit(
                "max_accel_to_decel", values["max_accel_to_decel"]
            )
        if "square_corner_velocity" in values:
            self.toolhead_update[str, float].emit(
                "square_corner_velocity", values["square_corner_velocity"]
            )

    def _extruder_object_updated(
        self, value: dict, extruder_name: str = "extruder"
    ) -> None:
        """Handle extruder object updates and emit corresponding signals."""
        if extruder_name not in self.heaters_object:
            self.heaters_object[extruder_name] = {}
        if "temperature" in value:
            self.extruder_update.emit(
                extruder_name, "temperature", value["temperature"]
            )
            self.heaters_object[f"{extruder_name}"]["actual_temperature"] = value[
                "temperature"
            ]
        if "target" in value:
            self.extruder_update.emit(extruder_name, "target", value["target"])
            self.heaters_object[f"{extruder_name}"]["target_temperature"] = value[
                "target"
            ]
            self._track_heater_level(extruder_name, "target", value["target"])
        if "can_extrude" in value:
            self.heaters_object[f"{extruder_name}"]["can_extrude"] = value[
                "can_extrude"
            ]
        if "power" in value:
            self.extruder_update.emit(extruder_name, "power", value["power"])
            self._track_heater_level(extruder_name, "power", value["power"])
        if "pressure_advance" in value:
            self.extruder_update.emit(
                extruder_name, "pressure_advance", value["pressure_advance"]
            )
        if "smooth_time" in value:
            self.extruder_update.emit(
                extruder_name, "smooth_time", value["smooth_time"]
            )
        if "can_extrude" in value:
            pass

    def _heater_bed_object_updated(
        self, value: dict, heater_name: str = "heater_bed"
    ) -> None:
        if "temperature" in value:
            self.heater_bed_update.emit(
                heater_name, "temperature", value["temperature"]
            )
            self.heaters_object["bed"]["actual_temperature"] = value["temperature"]
        if "target" in value:
            self.heater_bed_update.emit(heater_name, "target", value["target"])
            self.heaters_object["bed"]["target_temperature"] = value["target"]
            self._track_heater_level(heater_name, "target", value["target"])
        if "power" in value:
            self.heater_bed_update.emit(heater_name, "power", value["power"])
            self._track_heater_level(heater_name, "power", value["power"])

    def _fan_speed(self, section: str, speed: float) -> float:
        """Return the requested speed (0-1); Klipper reports it scaled by max_power."""
        settings = self.configfile.get("settings", {}).get(section.lower(), {})
        max_power = float(settings.get("max_power") or 1.0)
        return min(1.0, float(speed) / max_power)

    def _emit_fan(self, object_name: str, value: dict) -> None:
        """Emit the fan speed (0-1) and, when a tachometer reports it, the rpm."""
        if "speed" in value:
            self.fan_update[str, str, float].emit(
                object_name, "speed", self._fan_speed(object_name, value["speed"])
            )
        if value.get("rpm") is not None:  # float, or None without a tachometer
            self.fan_update[str, str, int].emit(object_name, "rpm", round(value["rpm"]))

    def _fan_object_updated(self, value: dict, fan_name: str = "") -> None:
        self._emit_fan("fan", value)

    def _fan_generic_object_updated(self, value: dict, fan_name: str = "") -> None:
        self._emit_fan(f"fan_generic {fan_name}", value)

    def _controller_fan_object_updated(self, value: dict, fan_name: str = "") -> None:
        self._emit_fan(f"controller_fan {fan_name}", value)

    def _idle_timeout_object_updated(
        self, value: dict, name: str = "idle_timeout"
    ) -> None:
        if "state" in value:
            was_running = self._gcode_running
            # Set before emitting so slots reading printer_busy see the new state
            self._gcode_running = value["state"].lower() == "printing"
            self.idle_timeout_update[str, str].emit("state", value["state"])
            if was_running and not self._gcode_running:
                self.gcode_idle.emit()
        if "printing_time" in value:
            self.idle_timeout_update[str, float].emit(
                "printing_time", value["printing_time"]
            )

    def _virtual_sdcard_object_updated(
        self, values: dict, name: str = "virtual_sdcard"
    ) -> None:
        if "progress" in values:
            self.virtual_sdcard_update[str, float].emit("progress", values["progress"])
        if "is_active" in values:
            self.virtual_sdcard_update[str, bool].emit("is_active", values["is_active"])
        if "file_position" in values:
            self.virtual_sdcard_update[str, float].emit(
                "file_position", float(values["file_position"])
            )

    def _print_stats_object_updated(
        self, values: dict, name: str = "print_stats"
    ) -> None:
        if "filename" in values:
            self.print_stats_update[str, str].emit("filename", values["filename"])
            self.print_file_loaded = True
        if "total_duration" in values:
            self.print_stats_update[str, float].emit(
                "total_duration", values["total_duration"]
            )
        if "print_duration" in values:
            self.print_stats_update[str, float].emit(
                "print_duration", values["print_duration"]
            )
        if "filament_used" in values:
            self.print_stats_update[str, float].emit(
                "filament_used", values["filament_used"]
            )
        if "state" in values:
            self.print_stats_update[str, str].emit("state", values["state"])
            self.printing_state = values.get("state") or ""
            self._publish_job_state()
            if not self.printing_state:
                return
            self.print_file_loaded = values["state"] not in ("standby", "error")
        if "message" in values:
            self.print_stats_update[str, str].emit("message", values["message"])
        if "info" in values:
            self.print_stats_update[str, dict].emit("info", values["info"])

    def _display_status_object_updated(
        self, values: dict, name: str = "display_status"
    ) -> None:
        if "message" in values:
            message = values["message"] or ""  # Klipper sends None until the first M117
            previous, self._display_message = self._display_message, message
            # The subscribe snapshot repeats the last M117 (e.g. RESUME's), not a new one.
            if previous is not None and message != previous:
                self.display_update[str, str].emit("message", message)
        if "progress" in values:
            self.display_update[str, float].emit("progress", values["progress"])

    def _temperature_sensor_object_updated(
        self, values: dict, temperature_sensor_name: str
    ) -> None:
        if "temperature" in values:
            self.sensor_update.emit(
                temperature_sensor_name, "temperature", values["temperature"]
            )
        if "measured_min_temp" in values:
            self.sensor_update.emit(
                temperature_sensor_name,
                "measured_min_temp",
                values["measured_min_temp"],
            )
        if "measured_max_temp" in values:
            self.sensor_update.emit(
                temperature_sensor_name,
                "measured_max_temp",
                values["measured_max_temp"],
            )
        if "humidity" in values:
            self.sensor_update.emit(
                temperature_sensor_name, "humidity", values["humidity"]
            )

    def _aht10_object_updated(
        self,
        values: dict[str, float],
        sensor_name: str,
    ) -> None:
        if "temperature" in values:
            self.sensor_update.emit(sensor_name, "temperature", values["temperature"])
        if "humidity" in values:
            self.sensor_update.emit(sensor_name, "humidity", values["humidity"])

    def _temperature_fan_object_updated(
        self, values: dict, temperature_fan_name: str = ""
    ) -> None:
        _names = ["temperature_fan", temperature_fan_name]
        object_name = " ".join(_names)
        if "speed" in values:
            self.temperature_fan_update.emit(
                object_name,
                "speed",
                values["speed"],
            )
        if "temperature" in values:
            self.temperature_fan_update.emit(
                object_name,
                "temperature",
                values["temperature"],
            )
        if "target" in values:
            self.temperature_fan_update.emit(
                object_name,
                "target",
                values["target"],
            )

    def _filament_switch_sensor_object_updated(
        self, values: dict, filament_switch_name: str
    ) -> None:
        if "filament_detected" in values:
            self.filament_switch_sensor_update.emit(
                filament_switch_name,
                "filament_detected",
                values["filament_detected"],
            )
            self.available_filament_sensors.update({f"{filament_switch_name}": values})
        if "enabled" in values:
            self.filament_switch_sensor_update.emit(
                filament_switch_name, "enabled", values["enabled"]
            )
            self.available_filament_sensors.update({f"{filament_switch_name}": values})

    def _filament_motion_sensor_object_updated(
        self, values: dict, filament_motion_name: str
    ) -> None:
        if "filament_detected" in values:
            self.filament_motion_sensor_update.emit(
                filament_motion_name,
                "filament_detected",
                values["filament_detected"],
            )
            self.available_filament_sensors.update(
                {f"{filament_motion_name}": values["filament_detected"]}
            )

        if "enabled" in values:
            self.filament_motion_sensor_update.emit(
                filament_motion_name, "enabled", values["enabled"]
            )
            self.available_filament_sensors.update({f"{filament_motion_name}": values})

    def _cutter_sensor_object_updated(self, values: dict, cutter_name: str) -> None:
        if "filament_detected" in values:
            self.filament_switch_sensor_update.emit(
                cutter_name, "filament_detected", values["filament_detected"]
            )
        if "enabled" in values:
            self.filament_switch_sensor_update.emit(
                cutter_name, "enabled", values["enabled"]
            )

        self.available_filament_sensors.update({f"{cutter_name}": values})

    def _output_pin_object_updated(self, values: dict, output_pin_name: str) -> None:
        if "value" in values:
            self.output_pin_update.emit(output_pin_name, "value", values["value"])

    def _gcode_macro_object_updated(self, values: dict, gcode_macro_name: str) -> None:
        # This macro's values can have many types; consumers interpret them.

        self.gcode_macro_update.emit(gcode_macro_name, values)

    def _configfile_object_updated(
        self, values: dict, name: str = "configfile"
    ) -> None:
        self.configfile.update(values)
        if "config" in values:
            self.printer_config.emit(values["config"])

    def _gcode_object_updated(self, values: dict, name: str = "gcode_object") -> None:
        if not values.get("commands"):
            return
        self.available_gcode_commands.update(values.get("commands"))  # type: ignore
        self.available_gcode_cmds.emit(values.get("commands"))
        return

    def _manual_probe_object_updated(self, values: dict, name: str) -> None:
        self.manual_probe_update[dict].emit(values)

    def _routine_update(self, key: str, values: dict) -> dict | None:
        """Merge a partial routine status; None when neither state nor step changed."""
        status = self._routine_status.setdefault(key, {"state": False, "step": ""})
        status.update(values)
        if "state" not in values and "step" not in values:
            return None
        if "state" not in values and not status["state"]:
            # Load resets its step seconds after stopping; re-emitting would end it twice
            return None
        step = status["step"]
        return status | {"step": "" if step in (None, "None") else str(step)}

    def _unload_filament_object_updated(self, values: dict, name: str) -> None:
        status = self._routine_update(f"unload_filament {name}", values)
        if status is not None:
            self.unload_filament_update[dict].emit(status)

    def _load_filament_object_updated(self, values: dict, name: str) -> None:
        status = self._routine_update(f"load_filament {name}", values)
        if status is not None:
            self.load_filament_update[dict].emit(status)
