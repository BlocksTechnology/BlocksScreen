import queue
import threading


class RoutingQueue(queue.LifoQueue):
    def __init__(self):
        queue.LifoQueue.__init__(self)
        self._resend_queue = queue.Queue()

        self._clear_to_move = threading.Event()
        self._clear_to_move.set()

        self._resend = False

        # Count of commands added
        self._read_lines = 0

    @property
    def resend(self):
        """Resend flag."""
        return self._resend

    @resend.setter
    def resend(self, new_resend):
        with self.mutex:
            self._resend = new_resend

    def block(self):
        """Hold add_command and get_command until unblock."""
        self._clear_to_move.clear()

    def unblock(self):
        """Release add_command and get_command."""
        self._clear_to_move.set()

    def add_command(
        self,
        command,
        line_number,
        timestamp=None,
        resend=False,
        block=True,
        timeout=None,
    ):
        """Add a command to both the send and the resend queue."""
        self._clear_to_move.wait()
        try:
            if command is not None:
                self.put(
                    (command, line_number, timestamp), block=block, timeout=timeout
                )
                self._resend_queue.put(
                    (command, line_number, timestamp), block=block, timeout=timeout
                )
                self._read_lines += 1
        except Exception as e:
            raise ValueError(
                "Unexpected error while adding a command to queue, and argument %s"
            ) from e

    def get_command(self, block=True, timeout=None, resend=False):
        """Pop a command from the resend queue if *resend*, else the send queue."""
        self._clear_to_move.wait()
        try:
            _command = _line_number = _timestamp = None
            if not resend:
                _command, _line_number, _timestamp = self.get(
                    block=block, timeout=timeout
                )

            elif resend:
                _command, _line_number, _timestamp = self._resend_queue.get(
                    block=block, timeout=timeout
                )
        except queue.Empty as e:
            if resend:
                raise queue.Empty(
                    f"Unexpected error while retrieving command from resend queue: {e}"
                )
            else:
                raise queue.Empty(
                    f"Unexpected error while retrieving command from queue: {e}"
                )

        finally:
            # TODO: this return swallows the queue.Empty above; return None instead.
            return _command, _line_number, _timestamp

    def clear_queues(self):
        """Clear the send and resend queues."""
        if self.empty():
            return

        try:
            with self.mutex:
                self.queue.clear()
            with self._resend_queue.mutex:
                self._resend_queue.queue.clear()

            return True
        except Exception as e:
            raise Exception(f"Unexpected error while clearing queues, error: {e}")
        finally:
            return False
