"""Custom Qt events used by the application."""

from PyQt6.QtCore import QEvent


class WebSocketConnecting(QEvent):
    """Websocket connecting event."""

    WebsocketConnectingEvent = QEvent.Type(QEvent.registerEventType())

    def __init__(self, data, *args, **kwargs):
        super().__init__(WebSocketConnecting.WebsocketConnectingEvent)
        self.data = data
        self.args = args
        self.kwargs = kwargs

    @staticmethod
    def type() -> QEvent.Type:
        """Return event type"""
        return QEvent.Type(WebSocketConnecting.WebsocketConnectingEvent)


class WebSocketMessageReceived(QEvent):
    """Websocket message received event."""

    WebsocketMessageReceivedEvent = QEvent.Type(QEvent.registerEventType())

    def __init__(
        self,
        method: str | None = None,
        data: dict | None = None,
        metadata: dict | None = None,
    ):
        super().__init__(WebSocketMessageReceived.WebsocketMessageReceivedEvent)
        self.method = method
        self.data = data
        self.metadata = metadata

    @staticmethod
    def type() -> QEvent.Type:
        """Return event type"""
        return QEvent.Type(WebSocketMessageReceived.WebsocketMessageReceivedEvent)


class WebSocketOpen(QEvent):
    """Websocket open event."""

    WebsocketOpenEvent = QEvent.Type(QEvent.registerEventType())

    def __init__(self, data, *args, **kwargs):
        super().__init__(WebSocketOpen.WebsocketOpenEvent)
        self.data = data
        self.args = args
        self.kwargs = kwargs

    @staticmethod
    def type() -> QEvent.Type:
        """Return event type"""
        return QEvent.Type(WebSocketOpen.WebsocketOpenEvent)


class WebSocketError(QEvent):
    """Websocket error event."""

    WebsocketErrorEvent = QEvent.Type(QEvent.registerEventType())

    def __init__(self, data, *args, **kwargs):
        super().__init__(WebSocketError.WebsocketErrorEvent)
        self.data = data
        self.args = args
        self.kwargs = kwargs

    @staticmethod
    def type() -> QEvent.Type:
        """Return event type"""
        return QEvent.Type(WebSocketError.WebsocketErrorEvent)


class WebSocketDisconnected(QEvent):
    """Websocket disconnected event."""

    WebsocketDisconnectedEvent = QEvent.Type(QEvent.registerEventType())

    def __init__(self, data, *args, **kwargs):
        super().__init__(WebSocketDisconnected.WebsocketDisconnectedEvent)
        self.data = data
        self.args = args
        self.kwargs = kwargs

    @staticmethod
    def type() -> QEvent.Type:
        """Return event type"""
        return QEvent.Type(WebSocketDisconnected.WebsocketDisconnectedEvent)


class WebSocketClose(QEvent):
    """Websocket close event."""

    WebsocketCloseEvent = QEvent.Type(QEvent.registerEventType())

    def __init__(self, data, *args, **kwargs):
        super().__init__(WebSocketClose.WebsocketCloseEvent)
        self.data = data
        self.args = args
        self.kwargs = kwargs

    @staticmethod
    def type() -> QEvent.Type:
        """Return event type"""
        return QEvent.Type(WebSocketClose.WebsocketCloseEvent)


class KlippyShutdown(QEvent):
    """Klipper shutdown event."""

    KlippyShutdownEvent = QEvent.Type(QEvent.registerEventType())

    def __init__(self, data, *args, **kwargs):
        QEvent.__instancecheck__(self)
        super().__init__(KlippyShutdown.KlippyShutdownEvent)
        self.data = data
        self.args = args
        self.kwargs = kwargs

    @staticmethod
    def type() -> QEvent.Type:
        """Return event type"""
        return KlippyShutdown.KlippyShutdownEvent


class KlippyReady(QEvent):
    """Klipper ready event."""

    KlippyReadyEvent = QEvent.Type(QEvent.registerEventType())

    def __init__(self, data, *args, **kwargs):
        super().__init__(KlippyReady.KlippyReadyEvent)
        self.data = data
        self.args = args
        self.kwargs = kwargs

    @staticmethod
    def type() -> QEvent.Type:
        """Return event type"""
        return QEvent.Type(KlippyReady.KlippyReadyEvent)


class KlippyDisconnected(QEvent):
    """Klipper disconnected event."""

    KlippyDisconnectedEvent = QEvent.Type(QEvent.registerEventType())

    def __init__(self, data, *args, **kwargs):
        super().__init__(KlippyDisconnected.KlippyDisconnectedEvent)
        self.data = data
        self.args = args
        self.kwargs = kwargs

    @staticmethod
    def type() -> QEvent.Type:
        """Return event type"""
        return QEvent.Type(KlippyDisconnected.KlippyDisconnectedEvent)


class KlippyError(QEvent):
    """Klipper error event."""

    KlippyErrorEvent = QEvent.Type(QEvent.registerEventType())

    def __init__(self, data, message, *args, **kwargs):
        super().__init__(KlippyError.KlippyErrorEvent)
        self.data = data
        self.message = message

    @staticmethod
    def type() -> QEvent.Type:
        """Return event type"""
        return QEvent.Type(KlippyError.KlippyErrorEvent)


class ReceivedFileData(QEvent):
    """File message received event; method names the API callback that produced it."""

    ReceivedFileDataEvent = QEvent.Type(QEvent.registerEventType())

    def __init__(self, data, method, params, /, *args, **kwargs):
        super(ReceivedFileData, self).__init__(ReceivedFileData.ReceivedFileDataEvent)
        self.data = data
        self.method = method
        self.params = params
        self.args = args
        self.kwargs = kwargs

    @staticmethod
    def type() -> QEvent.Type:
        """Return event type"""
        return QEvent.Type(ReceivedFileData.ReceivedFileDataEvent)


class PrintStart(QEvent):
    """Print job start event; keyword arguments carry the file metadata."""

    PrintStartEvent = QEvent.Type(QEvent.registerEventType())

    def __init__(self, filename, *args, **kwargs):
        super().__init__(PrintStart.PrintStartEvent)
        self.file = filename
        self.file_metadata = kwargs
        self.kwargs = kwargs

    @staticmethod
    def type() -> QEvent.Type:
        """Return event type"""
        return QEvent.Type(PrintStart.PrintStartEvent)


class PrintComplete(QEvent):
    """Print complete event."""

    PrintCompleteEvent = QEvent.Type(QEvent.registerEventType())

    def __init__(self, data, *args, **kwargs):
        super().__init__(PrintComplete.PrintCompleteEvent)
        self.data = data
        self.args = args
        self.kwargs = kwargs

    @staticmethod
    def type() -> QEvent.Type:
        """Return event type"""
        return QEvent.Type(PrintComplete.PrintCompleteEvent)


class PrintPause(QEvent):
    """Print pause event."""

    PrintPauseEvent = QEvent.Type(QEvent.registerEventType())

    def __init__(self, data, *args, **kwargs):
        super().__init__(PrintPause.PrintPauseEvent)

        self.data = data
        self.args = args
        self.kwargs = kwargs

    @staticmethod
    def type() -> QEvent.Type:
        """Return event type"""
        return QEvent.Type(PrintPause.PrintPauseEvent)


class PrintResume(QEvent):
    """Print resume event."""

    PrintResumeEvent = QEvent.Type(QEvent.registerEventType())

    def __init__(self, data, *args, **kwargs):
        super().__init__(PrintResume.PrintResumeEvent)

        self.data = data
        self.args = args
        self.kwargs = kwargs

    @staticmethod
    def type() -> QEvent.Type:
        """Return event type"""
        return QEvent.Type(PrintResume.PrintResumeEvent)


class PrintCancelled(QEvent):
    """Print cancelled event."""

    PrintCancelledEvent = QEvent.Type(QEvent.registerEventType())

    def __init__(self, data, *args, **kwargs):
        super().__init__(PrintCancelled.PrintCancelledEvent)

        self.data = data
        self.args = args
        self.kwargs = kwargs

    @staticmethod
    def type() -> QEvent.Type:
        """Return event type"""
        return QEvent.Type(PrintCancelled.PrintCancelledEvent)


class PrintError(QEvent):
    """Print error event."""

    PrintErrorEvent = QEvent.Type(QEvent.registerEventType())

    def __init__(self, data, *args, **kwargs):
        super().__init__(PrintError.PrintErrorEvent)
        self.data = data
        self.args = args
        self.kwargs = kwargs

    @staticmethod
    def type() -> QEvent.Type:
        """Return event type"""
        return QEvent.Type(PrintError.PrintErrorEvent)


class NetworkAdded(QEvent):
    """Network added event."""

    NetworkAddedEvent = QEvent.Type(QEvent.registerEventType())

    def __init__(self, data, *args, **kwargs):
        super().__init__(NetworkAdded.NetworkAddedEvent)
        self.data = data
        self.args = args
        self.kwargs = kwargs

    @staticmethod
    def type() -> QEvent.Type:
        """Return event type"""
        return QEvent.Type(NetworkAdded.NetworkAddedEvent)


class NetworkDeleted(QEvent):
    """Network deleted event."""

    NetworkDeletedEvent = QEvent.Type(QEvent.registerEventType())

    def __init__(self, data, *args, **kwargs):
        super().__init__(NetworkDeleted.NetworkDeletedEvent)
        self.data = data
        self.args = args
        self.kwargs = kwargs

    @staticmethod
    def type() -> QEvent.Type:
        """Return event type"""
        return QEvent.Type(NetworkDeleted)


class NetworkScan(QEvent):
    """Network scan event."""

    NetworkScanEvent = QEvent.Type(QEvent.registerEventType())

    def __init__(self, data, *args, **kwargs):
        super().__init__(NetworkScan.NetworkScanEvent)
        self.data = data
        self.args = args
        self.kwargs = kwargs

    @staticmethod
    def type() -> QEvent.Type:
        """Return event type"""
        return QEvent.Type(NetworkScan.NetworkScanEvent)
