import json
import logging
import socket
import threading
import typing
from collections.abc import Callable

import websocket
from events import (
    WebSocketDisconnected,
    WebSocketMessageReceived,
    WebSocketOpen,
)
from lib.moonrest import MoonRest
from lib.utils.RepeatedTimer import RepeatedTimer
from PyQt6 import QtCore, QtWidgets

logger = logging.getLogger(__name__)

# RFC 6455 7.1.5: close frame without a status code
_NO_STATUS_CODE = 1005
# Normal, going away (Moonraker restart) and codeless closes
_EXPECTED_CLOSE_CODES: frozenset[int] = frozenset({1000, 1001, _NO_STATUS_CODE})


class _DemoteGoodbyeFilter(logging.Filter):
    """Demote websocket-client's duplicate '<error> - goodbye' line."""

    def __init__(self) -> None:
        """Map thread id to its expected goodbye line."""
        super().__init__()
        self._expected: dict[int, str] = {}
        self._lock = threading.Lock()

    def expect(self, error: object) -> None:
        """Expect the goodbye line for error on this thread."""
        with self._lock:
            self._expected[threading.get_ident()] = f"{error} - goodbye"

    def forget(self) -> None:
        """Drop this thread's expected goodbye line."""
        with self._lock:
            self._expected.pop(threading.get_ident(), None)

    def filter(self, record: logging.LogRecord) -> bool:
        """Lower the expected goodbye record to DEBUG."""
        with self._lock:
            expected = self._expected.get(record.thread or 0)
            if expected is None or record.getMessage() != expected:
                return True
            del self._expected[record.thread or 0]
        record.levelno = logging.DEBUG
        record.levelname = logging.getLevelName(logging.DEBUG)
        return True


_GOODBYE_FILTER = _DemoteGoodbyeFilter()


def _server_close_args(error: object) -> tuple[int | None, str | None] | None:
    """Return (code, reason) if error is a server close, else None."""
    # websocket-client 1.9.0 passes the raw close frame, 1.9.1+ an exception
    if isinstance(error, websocket.ABNF):
        if error.opcode != websocket.ABNF.OPCODE_CLOSE:
            return None
        data = error.data.encode() if isinstance(error.data, str) else error.data
        if not data:
            return _NO_STATUS_CODE, None
        if len(data) < 2:
            return None, None
        return int.from_bytes(data[:2], "big"), data[2:].decode("utf-8", "replace")
    # 1.9.1+ sets status_code only on close frames, None without a code
    if isinstance(error, websocket.WebSocketConnectionClosedException) and hasattr(
        error, "status_code"
    ):
        status_code = getattr(error, "status_code", None)
        if not isinstance(status_code, int):
            status_code = _NO_STATUS_CODE
        return status_code, getattr(error, "reason", None)
    return None


class OneShotTokenError(Exception):
    """Raised when the websocket oneshot token cannot be fetched."""

    def __init__(self, message="Unable to get oneshot token", errors=None) -> None:
        super().__init__(message)
        self.errors = errors
        self.message = message


class MoonWebSocket(QtCore.QObject, threading.Thread):
    """Websocket connection to Moonraker."""

    QUERY_KLIPPY_TIMEOUT: int = 2
    timeout = 3
    # A silently dead socket never reaches on_close without client pings
    PING_INTERVAL: int = 20
    PING_TIMEOUT: int = 10  # Moonraker's own pong timeout (tornado 6.5 default)

    connecting_signal = QtCore.pyqtSignal([int], [str], name="websocket_connecting")
    connected_signal = QtCore.pyqtSignal(name="websocket-connected")
    connection_lost = QtCore.pyqtSignal([str], name="websocket-connection-lost")
    klippy_connected_signal = QtCore.pyqtSignal(bool, name="klippy_connection_status")
    klippy_state_signal = QtCore.pyqtSignal(str, name="klippy_state")
    query_server_info_signal = QtCore.pyqtSignal(name="query_server_information")
    server_components_signal = QtCore.pyqtSignal(list, name="server_components")
    request_reply_signal = QtCore.pyqtSignal(object, object, name="request_reply")

    _KLIPPY_NOTIFY_METHODS: typing.ClassVar[frozenset[str]] = frozenset(
        {
            "notify_klippy_disconnected",
            "notify_klippy_shutdown",
        }
    )

    def __init__(self, parent: QtCore.QObject) -> None:
        """Initialize the websocket thread, timers, and Moonraker API helper."""
        super().__init__(parent)
        self.daemon = True

        self.connected = False
        # Set on shutdown: callbacks must not touch Qt widgets being destroyed.
        self._closing = False
        self._reconnect_count = 0
        self._klippy_state: str | None = None
        self.callback_table: dict = {}

        self._state_lock = threading.RLock()
        self._request_lock = threading.Lock()
        self._connect_lock = threading.Lock()

        self._host = parent.config.get("host", parser=str, default="localhost")
        self._port = parent.config.get("port", parser=int, default=7125)

        self.ws: websocket.WebSocketApp | None = None
        self._callback = None
        self._wst = None
        self._close_args: tuple[int | None, str | None] | None = None
        self._request_id = 0
        self.request_table: dict = {}
        self._moonRest = MoonRest(host=self._host, port=self._port)
        self.api: MoonAPI = MoonAPI(self)
        self._retry_timer: RepeatedTimer | None = None
        websocket.setdefaulttimeout(self.timeout)
        # addFilter skips duplicates
        logging.getLogger("websocket").addFilter(_GOODBYE_FILTER)

        self.query_server_info_signal.connect(self.api.api_query_server_info)
        self.query_klippy_status_timer = RepeatedTimer(
            self.QUERY_KLIPPY_TIMEOUT, self.query_server_info_signal.emit
        )

        self.request_reply_signal.connect(self._run_callback)
        logger.info("Websocket object initialized")

    @property
    def moonRest(self) -> MoonRest:
        """The MoonRest HTTP client."""
        return self._moonRest

    @QtCore.pyqtSlot(name="retry_wb_conn")
    def retry_wb_conn(self) -> None:
        """Retry websocket connection"""
        self.try_connection()

    @QtCore.pyqtSlot(name="try_connection")
    def try_connection(self) -> None:
        """Arm the reconnect watchdog and connect now, off the GUI thread."""
        if self._retry_timer is None:
            self._retry_timer = RepeatedTimer(self.timeout, self.reconnect)
        else:
            self._retry_timer.startTimer()
        # connect() blocks on the oneshot-token GET (3 s timeout); callers are Qt slots
        threading.Thread(
            target=self.reconnect, name="moonraker.connect", daemon=True
        ).start()

    def reconnect(self) -> bool:
        """Watchdog tick, retries forever per Moonraker's client startup sequence"""
        # Non-blocking: a tick and a Qt-thread call must not open two sockets
        if self._closing or not self._connect_lock.acquire(blocking=False):
            return False
        try:
            with self._state_lock:
                if self.connected:
                    return True
            if self._wst is not None and self._wst.is_alive():
                return False  # Previous attempt still in flight
            return self.connect()
        finally:
            self._connect_lock.release()

    def connect(self) -> bool:
        """Connect to websocket"""
        with self._state_lock:
            if self.connected:
                logger.info("Connection established")
                return True
            self._reconnect_count += 1
            _count_snapshot = self._reconnect_count
        self.connecting_signal[int].emit(int(_count_snapshot))
        logger.debug(
            "Establishing connection to Moonraker...\n Try number %d",
            _count_snapshot,
        )
        try:
            _oneshot_token = self.moonRest.get_oneshot_token()
            if _oneshot_token is None:
                raise OneShotTokenError("Unable to retrieve oneshot token")
        except Exception as e:
            logger.info(
                f"Unexpected error occurred when trying to acquire oneshot token: {e}"
            )
            return False

        # The token GET may outlast wb_disconnect; a new socket would outlive its owner
        if self._closing:
            return False
        _url = f"ws://{self._host}:{self._port}/websocket?token={_oneshot_token}"
        self._close_args = None
        self.ws = websocket.WebSocketApp(
            _url,
            on_open=self.on_open,
            on_close=self.on_close,
            on_error=self.on_error,
            on_message=self.on_message,
        )
        self._wst = threading.Thread(
            name="websocket.run_forever",
            target=self.ws.run_forever,
            kwargs={
                "ping_interval": self.PING_INTERVAL,
                "ping_timeout": self.PING_TIMEOUT,
            },
            daemon=True,
        )
        try:
            logger.info("Websocket Start...")
            logger.debug(self.ws.url)
            self._wst.start()
        except Exception as e:
            logger.info("Unexpected while starting websocket %s: %s", self._wst.name, e)
            return False
        return True

    def wb_disconnect(self) -> None:
        """Stop the timers and websocket thread before the widget tree is destroyed."""
        self._closing = True
        self.query_klippy_status_timer.stopTimer()
        if self._retry_timer is not None:
            self._retry_timer.stopTimer()
        # Let an in-flight connect thread finish so the _wst read below sees its socket
        if self._connect_lock.acquire(timeout=self.timeout + 1):
            self._connect_lock.release()
        if self._wst is not None and self.ws is not None:
            self.ws.keep_running = False
            # close() frees the fd under the dispatcher's epoll sleep; SHUT_RD wakes it
            _raw = getattr(self.ws.sock, "sock", None)
            try:
                if _raw is not None:
                    _raw.shutdown(socket.SHUT_RD)
            except OSError:
                self.ws.close()
            if self._wst.is_alive():
                self._wst.join(timeout=self.timeout + 1)
            if self._wst.is_alive():
                logger.warning("Websocket thread still alive after shutdown join")
            logger.info("Websocket closed")

    def on_error(self, *args) -> None:
        """Log a websocket error."""
        # First argument is ws second is error message
        _error = args[1] if len(args) == 2 else args[0]
        _close_args = _server_close_args(_error)
        if _close_args is not None:
            # 1.9.0 tears down without the frame; on_close reads the code from here
            self._close_args = _close_args
            level = (
                logging.INFO
                if _close_args[0] in _EXPECTED_CLOSE_CODES
                else logging.ERROR
            )
            logger.log(
                level,
                "Websocket closed by server, code: %s, reason: %s",
                *_close_args,
            )
        else:
            # Raising callbacks land here with the socket open; real drops end in on_close.
            logger.error("Websocket error: %s", _error)
        # The library logs it again as '<error> - goodbye' on disconnect
        _GOODBYE_FILTER.expect(_error)

    def on_close(self, *args) -> None:
        """Handle a websocket close; raise TypeError without a QApplication."""
        # First argument is ws, second is close status code, third is close message
        _GOODBYE_FILTER.forget()
        if self.ws is None:
            return
        if self._closing:
            with self._state_lock:
                self.connected = False
            return
        _close_status_code = args[1] if len(args) == 3 else None
        _close_message = args[2] if len(args) == 3 else None
        if _close_status_code is None and self._close_args is not None:
            _close_status_code, _close_message = self._close_args
        with self._state_lock:
            self.connected = False
        with self._request_lock:
            callbacks = [e[2] for e in self.request_table.values() if e[2] is not None]
            self.request_table.clear()
        for callback in callbacks:
            # Same shape as a Moonraker JSON-RPC error; -1 marks it client-side.
            error = {"code": -1, "message": "disconnected"}
            self.request_reply_signal.emit(callback, {"error": error})
        self.ws.keep_running = False
        self.connection_lost[str].emit(
            f"code: {_close_status_code} | message {_close_message}"
        )
        close_event = WebSocketDisconnected(
            data="Disconnected", args=[_close_status_code, _close_message]
        )
        try:
            instance = QtWidgets.QApplication.instance()
            if instance is not None:
                instance.postEvent(self.parent(), close_event)
            else:
                raise TypeError("QApplication.instance expected non None value")
        except Exception as e:
            logger.info(
                f"Unexpected error when sending websocket close_event on disconnection: {e}"
            )

        logger.info(
            f"Websocket closed, code: {_close_status_code}, message: {_close_message}"
        )

    @QtCore.pyqtSlot(name="evaluate_klippy_status")
    def evaluate_klippy_status(self) -> None:
        """Query server information for klippy status"""
        self.query_klippy_status_timer.startTimer()
        self.query_server_info_signal.emit()

    def on_open(self, *args) -> None:
        """Handle a websocket open; raise TypeError without a QApplication."""
        _ws = args[0] if len(args) == 1 else None
        if self._closing:
            return
        with self._state_lock:
            self.connected = True
            self._reconnect_count = 0
            self._klippy_state = None  # Re-emit the state after every reconnect
        self.evaluate_klippy_status()
        open_event = WebSocketOpen(data="Connected")
        try:
            instance = QtWidgets.QApplication.instance()
            if instance is not None:
                instance.postEvent(self.parent(), open_event)
            else:
                raise TypeError("QApplication.instance expected non None value")
        except Exception as e:
            logger.info("Unexpected error opening websocket: %s", e)

        self.connected_signal.emit()
        logger.info("Connection to websocket achieved on %s", _ws)

    def on_message(self, *args) -> None:
        """Handle a websocket message; raise TypeError without a QApplication."""
        if self._closing:
            return
        _message = (
            args[1] if len(args) == 2 else args[0]
        )  # First argument is ws second is message

        try:
            response: dict = json.loads(_message)
        except json.JSONDecodeError as e:
            logger.error("Failed to decode websocket message: %s", e)
            return
        message_event = None
        if "id" in response:
            with self._request_lock:
                _entry = self.request_table.pop(response["id"], None)
        else:
            _entry = None

        if _entry is not None:
            if "server.info" in _entry[0]:
                if "error" in response:
                    return
                _result = response.get("result", {})
                self.server_components_signal.emit(_result.get("components", []))
                _klippy_state = _result.get("klippy_state")
                if not _klippy_state:
                    return
                if _klippy_state == "ready":
                    self.query_klippy_status_timer.stopTimer()
                else:
                    self.query_klippy_status_timer.startTimer()
                if _klippy_state != self._klippy_state:
                    # Poll repeats the state; consumers act on transitions only
                    self._klippy_state = _klippy_state
                    if _klippy_state == "ready":
                        self.api.update_status()
                    self.klippy_state_signal.emit(_klippy_state)
                # After klippy_state_signal so listeners already hold the new state
                self.klippy_connected_signal.emit(
                    _result.get("klippy_connected", False)
                )
                return
            else:
                _callback = _entry[2] if len(_entry) > 2 else None
                if _callback is not None:
                    if "error" in response:
                        logger.error(
                            "WS request %s error: %s", _entry[0], response["error"]
                        )
                        _reply = {"error": response["error"]}
                    else:
                        _reply = response.get("result")
                    self.request_reply_signal.emit(_callback, _reply)
                    return
                if "error" in response:
                    message_event = WebSocketMessageReceived(
                        method="error",
                        data=response["error"],
                        metadata=_entry,
                    )
                else:
                    message_event = WebSocketMessageReceived(
                        method=str(_entry[0]),
                        data=response.get("result", {}),
                        metadata=_entry,
                    )
        elif "method" in response:
            method = response["method"]
            # Ready mid-poll: query now, as KlipperScreen's _klippy_ready does
            ready_mid_poll = (
                method == "notify_klippy_ready"
                and self.query_klippy_status_timer.running
            )
            if method in self._KLIPPY_NOTIFY_METHODS:
                if method == "notify_klippy_disconnected":
                    self._klippy_state = None  # Restart may end in the same state
                self.evaluate_klippy_status()
            elif ready_mid_poll:
                self.query_server_info_signal.emit()
            message_event = (
                WebSocketMessageReceived(  # mainly used to pass websocket notifications
                    method=response["method"],
                    data=response,
                    metadata=None,
                )
            )
        else:
            return

        if message_event is None:
            return
        try:
            instance = QtWidgets.QApplication.instance()
            if instance:
                instance.postEvent(self.parent(), message_event)
            else:
                raise TypeError("QApplication.instance expected non None value")
        except Exception as e:
            logger.error(
                "Unexpected error while creating websocket message event: %s", e
            )

    @QtCore.pyqtSlot(object, object, name="run_callback")
    def _run_callback(self, callback, reply) -> None:
        """Run a request callback on the GUI thread; a raise must not kill the app."""
        try:
            callback(reply)
        except Exception:
            logger.exception("WS request callback %r failed", callback)

    def send_request(
        self, method: str, params: dict | None = None, callback=None
    ) -> bool:
        """Send a request; on False it was not sent and *callback* never runs.

        *callback* runs once on the GUI thread with ``response["result"]``, or with
        ``{"error": {"code": int, "message": str}}`` on an RPC error or a disconnect
        (code -1). With no callback the reply is posted as WebSocketMessageReceived.
        """
        if params is None:
            params = {}
        with self._state_lock:
            _connected = self.connected
            _ws = self.ws
        if not _connected or _ws is None:
            return False

        with self._request_lock:
            self._request_id += 1
            _rid = self._request_id
            self.request_table[_rid] = [method, params, callback]

        packet = {
            "jsonrpc": "2.0",
            "method": method,
            "params": params,
            "id": _rid,
        }
        try:
            _ws.send(json.dumps(packet))
        except (websocket.WebSocketException, OSError) as e:
            logger.warning("WS request %s not sent: %s", method, e)
            with self._request_lock:
                queued = self.request_table.pop(_rid, None) is not None
            if queued or callback is None:
                return False
            # on_close already failed it; False would make the caller answer it twice.
            return True
        return True


class MoonAPI(QtCore.QObject):
    def __init__(self, ws: MoonWebSocket):
        super().__init__(ws)
        self._ws: MoonWebSocket = ws

    @QtCore.pyqtSlot(name="api_query_server_info")
    def api_query_server_info(self):
        """Query server information"""
        return self._ws.send_request(method="server.info")

    def identify_connection(
        self, client_name, version, type, url, access_token, api_key
    ):
        """Request moonraker to identify connection"""
        return self._ws.send_request(
            method="server.connection.identify",
            params={
                "client_name": client_name,
                "version": version,
                "type": type,
                "url": url,
                "access_token": access_token,
                "api_key": api_key,
            },
        )

    def request_temperature_cached_data(self, include_monitors: bool = False):
        """Request stored temperature monitors"""
        return self._ws.send_request(
            method="server.temperature_store",
            params={"include_monitors": include_monitors},
        )

    @QtCore.pyqtSlot(name="get_available_objects")
    def get_available_objects(self):
        """Request available printer objects"""
        return self._ws.send_request(method="printer.objects.list")

    @QtCore.pyqtSlot(dict, name="query_object")
    def object_query(self, objects: dict):
        """Query printer object"""
        return self._ws.send_request(
            method="printer.objects.query", params={"objects": objects}
        )

    @QtCore.pyqtSlot(dict, name="object_subscription")
    def object_subscription(self, objects: dict):
        """Subscribe to printer object"""
        return self._ws.send_request(
            method="printer.objects.subscribe", params={"objects": objects}
        )

    @QtCore.pyqtSlot(name="ws_query_endstops")
    def query_endstops(self):
        """Query printer endstops"""
        return self._ws.send_request(method="printer.query_endstops.status")

    @QtCore.pyqtSlot(str, name="run_gcode")
    @QtCore.pyqtSlot(str, "PyQt_PyObject", name="run_gcode")
    def run_gcode(self, gcode: str, callback: Callable[[object], None] | None = None):
        """Run Gcode; ``callback`` gets the reply once the script has finished"""
        if isinstance(gcode, str) is False or gcode is None:
            return False
        return self._ws.send_request(
            method="printer.gcode.script", params={"script": gcode}, callback=callback
        )

    def gcode_help(self):
        """Request Gcode information"""
        return self._ws.send_request(method="printer.gcode.help")

    @QtCore.pyqtSlot(str, name="start_print")
    def start_print(self, filename):
        """Start print job"""
        return self._ws.send_request(
            method="printer.print.start", params={"filename": filename}
        )

    @QtCore.pyqtSlot(name="pause_print")
    def pause_print(self):
        """Pause print job"""
        return self._ws.send_request(method="printer.print.pause")

    @QtCore.pyqtSlot(name="resume_print")
    def resume_print(self):
        """Resume print job"""
        return self._ws.send_request(method="printer.print.resume")

    @QtCore.pyqtSlot(name="stop_print")
    def cancel_print(self, callback=None):
        """Cancel the print; the reply comes once CANCEL_PRINT has returned."""
        return self._ws.send_request(method="printer.print.cancel", callback=callback)

    def machine_shutdown(self):
        """Request machine shutdown"""
        return self._ws.send_request(method="machine.shutdown")

    def machine_reboot(self):
        """Request machine reboot"""
        return self._ws.send_request(method="machine.reboot")

    def restart_server(self):
        """Request server restart"""
        return self._ws.send_request(method="server.restart")

    def restart_service(self, service):
        """Request service restart"""
        if service is None or isinstance(service, str) is False:
            return False
        return self._ws.send_request(
            method="machine.services.restart", params={"service": service}
        )

    @QtCore.pyqtSlot(name="firmware_restart")
    def firmware_restart(self):
        """Restart the Klipper firmware (printer.firmware_restart)."""
        return self._ws.send_request(method="printer.firmware_restart")

    def stop_service(self, service):
        """Request service stop"""
        if service is None or isinstance(service, str) is False:
            return False
        return self._ws.send_request(
            method="machine.services.stop", params={"service": service}
        )

    def start_service(self, service):
        """Request service start"""
        if service is None or isinstance(service, str) is False:
            return False
        return self._ws.send_request(
            method="machine.services.start", params={"service": service}
        )

    def get_sudo_info(self, permission: bool = False):
        """Request sudo privileges information"""
        if isinstance(permission, bool) is False:
            return False
        return self._ws.send_request(
            method="machine.sudo.info", params={"check_access": permission}
        )

    def get_usb_devices(self):
        """Request available usb devices"""
        return self._ws.send_request(method="machine.peripherals.usb")

    def get_serial_devices(self):
        """Request available serial devices"""
        return self._ws.send_request(method="machine.peripherals.serial")

    def get_video_devices(self):
        """Request available video devices"""
        return self._ws.send_request(method="machine.peripherals.video")

    def get_cabus_devices(self, interface: str = "can0"):
        """Request available CAN devices"""
        return self._ws.send_request(
            method="machine.peripherals.canbus",
            params={"interface": interface},
        )

    @QtCore.pyqtSlot(name="api-request-file-list")
    @QtCore.pyqtSlot(str, name="api-request-file-list")
    def get_file_list(self, root_folder: str = "gcodes"):
        """Get available files"""
        return self._ws.send_request(
            method="server.files.list", params={"root": root_folder}
        )

    @QtCore.pyqtSlot(name="api-list-roots")
    def list_registered_roots(self):
        """Get available root directories"""
        return self._ws.send_request(method="server.files.roots")

    @QtCore.pyqtSlot(str, name="api_request_file_list")
    def get_gcode_metadata(self, filename_dir: str):
        """Request gcode metadata"""
        if not isinstance(filename_dir, str) or not filename_dir:
            return False
        return self._ws.send_request(
            method="server.files.metadata", params={"filename": filename_dir}
        )

    @QtCore.pyqtSlot(str, name="api-scan-gcode-metadata")
    def scan_gcode_metadata(self, filename_dir: str):
        """Scan gcode metadata"""
        if isinstance(filename_dir, str) is False or filename_dir is None:
            return False
        return self._ws.send_request(
            method="server.files.metascan", params={"filename": filename_dir}
        )

    @QtCore.pyqtSlot(name="api_get_gcode_thumbnail")
    def get_gcode_thumbnail(self, filename_dir: str):
        """Request gcode thumbnail"""
        if isinstance(filename_dir, str) is False or filename_dir is None:
            return False
        return self._ws.send_request(
            method="server.files.thumbnails", params={"filename": filename_dir}
        )

    @QtCore.pyqtSlot(str, str, name="api-delete-file")
    @QtCore.pyqtSlot(str, name="api-delete-file")
    def delete_file(self, filename: str, root_dir: str = "gcodes"):
        """Request file deletion"""
        filepath = f"{root_dir}/{filename}"
        filepath = f"gcodes/{root_dir}/{filename}" if root_dir != "gcodes" else filepath
        return self._ws.send_request(
            method="server.files.delete_file",
            params={"path": filepath},
        )

    @QtCore.pyqtSlot(str, str, name="api-file_download")
    def download_file(self, root: str, filename: str):
        """Download *filename* from *root*; *filename* includes any subdirectory."""
        if not isinstance(filename, str) or not isinstance(root, str):
            return False

        return self._ws._moonRest.get_request(f"/server/files/{root}/{filename}")

    @QtCore.pyqtSlot(name="api-get-dir-info")
    @QtCore.pyqtSlot(str, name="api-get-dir-info")
    @QtCore.pyqtSlot(str, bool, name="api-get-dir-info")
    def get_dir_information(self, directory: str = "", extended: bool = True):
        """Request directory information"""
        if not isinstance(directory, str):
            return False
        return self._ws.send_request(
            method="server.files.get_directory",
            params={"path": f"gcodes/{directory}", "extended": extended},
        )

    def create_directory(self, directory: str):
        """Create directory"""
        if isinstance(directory, str) is False or directory is None:
            return False
        return self._ws.send_request(
            method="server.files.post_directory",
            params={
                "path": f"gcodes/{directory}",
            },
        )

    def delete_directory(self, directory: str):
        """Delete directory"""
        if isinstance(directory, str) is False or directory is None:
            return False
        return self._ws.send_request(
            method="server.files.delete_directory",
            params={
                "path": f"gcodes/{directory}",
            },
        )

    def move_file(self, source_dir: str, dest_dir: str):
        """Move file"""
        if (
            isinstance(source_dir, str) is False
            or isinstance(dest_dir, str) is False
            or source_dir is None
            or dest_dir is None
        ):
            return False
        return self._ws.send_request(
            method="server.files.move",
            params={"source": source_dir, "dest": dest_dir},
        )

    def copy_file(self, source_dir: str, dest_dir: str):
        """Copy file"""
        if (
            isinstance(source_dir, str) is False
            or isinstance(dest_dir, str) is False
            or source_dir is None
            or dest_dir is None
        ):
            return False
        return self._ws.send_request(
            method="server.files.copy",
            params={"source": source_dir, "dest": dest_dir},
        )

    def list_announcements(self, include_dismissed: bool = False):
        """Request available announcements"""
        return self._ws.send_request(
            method="server.announcements.list",
            params={"include_dismissed": include_dismissed},
        )

    def update_announcements(self):
        """Request announcements update to moonraker"""
        return self._ws.send_request(method="server.announcements.update")

    def dismiss_announcements(self, entry_id: str, wake_time: int = 600):
        """Dismiss announcements"""
        if (
            isinstance(entry_id, str) is False
            or entry_id is None
            or isinstance(wake_time, int) is False
        ):
            return False
        return self._ws.send_request(
            method="server.announcements.dismiss",
            params={"entry_id": entry_id, "wake_time": wake_time},
        )

    def list_announcements_feeds(self):
        """List announcement feeds"""
        return self._ws.send_request(method="server.announcements.feeds")

    def post_announcement_feed(self, announcement_name: str):
        """Post announcement feeds"""
        if isinstance(announcement_name, str) is False or announcement_name is None:
            return False
        return self._ws.send_request(
            method="server.announcements.post_feed",
            params={"name": announcement_name},
        )

    def delete_announcement_feed(self, announcement_name: str):
        """Delete announcement feeds"""
        if isinstance(announcement_name, str) is False or announcement_name is None:
            return False
        return self._ws.send_request(
            method="server.announcements.delete_feed",
            params={"name": announcement_name},
        )

    def list_webcams(self):
        """List available webcams"""
        return self._ws.send_request(method="server.webcams.list")

    def get_webcam_info(self, uid: str):
        """Get webcam information"""
        if isinstance(uid, str) is False or uid is None:
            return False
        return self._ws.send_request(
            method="server.webcams.get_info", params={"uid": uid}
        )

    def add_update_webcam(self, cam_name: str, snapshot_url: str, stream_url: str):
        """Add or update a webcam"""
        if (
            isinstance(cam_name, str) is False
            or isinstance(snapshot_url, str) is False
            or isinstance(stream_url, str) is False
            or cam_name is None
            or snapshot_url is None
            or stream_url is None
        ):
            return False
        return self._ws.send_request(
            method="server.webcams.post_item",
            params={
                "name": cam_name,
                "snapshot_url": snapshot_url,
                "stream_url": stream_url,
            },
        )

    def delete_webcam(self, uid: str):
        """Delete a webcam"""
        if isinstance(uid, str) is False or uid is None:
            return False
        return self._ws.send_request(
            method="server.webcams.delete_item", params={"uid": uid}
        )

    def test_webcam(self, uid: str):
        """Test a webcam connection"""
        if isinstance(uid, str) is False or uid is None:
            return False
        return self._ws.send_request(method="server.webcams.test", params={"uid": uid})

    def list_notifiers(self):
        """List configured notifiers"""
        return self._ws.send_request(method="server.notifiers.list")

    @QtCore.pyqtSlot(bool, name="update-status")
    def update_status(self, refresh: bool = False) -> bool:
        """Get packages state"""
        return self._ws.send_request(
            method="machine.update.status", params={"refresh": refresh}
        )

    @QtCore.pyqtSlot(name="update-refresh")
    @QtCore.pyqtSlot(str, name="update-refresh")
    def refresh_update_status(self, name: str | None = None) -> bool:
        """Refresh packages state"""
        if isinstance(name, str):
            return self._ws.send_request(
                method="machine.update.refresh", params={"name": name}
            )
        else:
            return self._ws.send_request(
                method="machine.update.refresh",
            )

    @QtCore.pyqtSlot(name="update-full")
    def full_update(self) -> bool:
        """Issue full upgrade to all packages"""
        return self._ws.send_request(method="machine.update.full")

    @QtCore.pyqtSlot(name="update-moonraker")
    def update_moonraker(self) -> bool:
        """Issue moonraker update"""
        return self._ws.send_request(method="machine.update.moonraker")

    @QtCore.pyqtSlot(name="update-klipper")
    def update_klipper(self) -> bool:
        """Issue klipper update"""
        return self._ws.send_request(method="machine.update.klipper")

    @QtCore.pyqtSlot(str, name="update-client")
    def update_client(self, client_name: str = "") -> bool:
        """Issue client update"""
        if not isinstance(client_name, str) or not client_name:
            return False
        return self._ws.send_request(
            method="machine.update.client", params={"name": client_name}
        )

    @QtCore.pyqtSlot(name="update-system")
    def update_system(self):
        """Issue system update"""
        return self._ws.send_request(method="machine.update.system")

    @QtCore.pyqtSlot(str, name="recover-repo")
    @QtCore.pyqtSlot(str, bool, name="recover-repo")
    def recover_corrupt_repo(self, name: str, hard: bool = False):
        """Issue package recovery"""
        if isinstance(name, str) is False or name is None:
            return False
        return self._ws.send_request(
            method="machine.update.recover",
            params={"name": name, "hard": hard},
        )

    @QtCore.pyqtSlot(str, name="rollback-update")
    def rollback_update(self, name: str):
        """Issue rollback update"""
        if not isinstance(name, str) or not name:
            return False
        return self._ws.send_request(
            method="machine.update.rollback", params={"name": name}
        )

    def history_list(self, limit, start, since, before, order):
        """Request Job history list"""
        raise NotImplementedError

    def history_job_totals(self):
        """Request total job history"""
        raise NotImplementedError

    def history_reset_totals(self):
        """Request history reset"""
        raise NotImplementedError

    def history_get_job(self, uid: str, callback=None) -> bool:
        """Request a history job; callback gets {"job": {...}}."""
        return self._ws.send_request(
            method="server.history.get_job", params={"uid": uid}, callback=callback
        )

    def history_delete_job(self, uid: str):
        """Request delete job history"""
        raise NotImplementedError

    def spoolman_proxy(
        self,
        request_method: str,
        path: str,
        query: str | None = None,
        body: dict | None = None,
        use_v2_response: bool = True,
        callback=None,
    ) -> bool:
        """Proxy a request to the Spoolman API via Moonraker (server.spoolman.proxy)."""
        params = {
            "use_v2_response": use_v2_response,
            "request_method": request_method,
            "path": path,
        }
        if query is not None:
            params["query"] = query
        if body is not None:
            params["body"] = body
        return self._ws.send_request(
            method="server.spoolman.proxy",
            params=params,
            callback=callback,
        )

    def get_filaments(self, callback) -> bool:
        return self.spoolman_proxy(
            request_method="GET",
            path="/v1/filament",
            callback=callback,
        )

    def get_spool_id(self, callback=None) -> bool:
        """Get the currently active spool ID (server.spoolman.get_spool_id)."""
        return self._ws.send_request(
            method="server.spoolman.get_spool_id",
            callback=callback,
        )

    def set_spool_id(self, spool_id: int | None, callback=None) -> bool:
        """Set the active spool ID (server.spoolman.post_spool_id); None unsets it."""
        return self._ws.send_request(
            method="server.spoolman.post_spool_id",
            params={"spool_id": spool_id},
            callback=callback,
        )

    def get_spool(self, spool_id: int, callback) -> bool:
        """Request one spool through the Spoolman proxy; there is no get_spool RPC."""
        return self.spoolman_proxy(
            request_method="GET",
            path=f"/v1/spool/{spool_id}",
            use_v2_response=False,
            callback=callback,
        )

    def add_spool(
        self, filament_id: int, body: dict | None = None, callback=None
    ) -> bool:
        """Create a new spool (POST /v1/spool)."""
        payload: dict = {"filament_id": filament_id}
        if body is not None:
            payload.update(body)
        return self.spoolman_proxy("POST", "/v1/spool", body=payload, callback=callback)

    def delete_spool(self, spool_id: int, callback=None) -> bool:
        """Delete a spool (DELETE /v1/spool/{id})."""
        return self.spoolman_proxy("DELETE", f"/v1/spool/{spool_id}", callback=callback)

    def add_filament(self, body: dict, callback=None) -> bool:
        """Create a new filament (POST /v1/filament)."""
        return self.spoolman_proxy("POST", "/v1/filament", body=body, callback=callback)

    def add_manufacturer(self, body: dict, callback=None) -> bool:
        """Create a new manufacturer (POST /v1/vendor)."""
        return self.spoolman_proxy("POST", "/v1/vendor", body=body, callback=callback)

    def update_spool(self, spool_id: int, body: dict, callback=None) -> bool:
        """Update spool attributes (PATCH /v1/spool/{id})."""
        return self.spoolman_proxy(
            "PATCH", f"/v1/spool/{spool_id}", body=body, callback=callback
        )
