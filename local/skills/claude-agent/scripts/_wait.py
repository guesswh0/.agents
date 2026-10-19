import json
import os
from pathlib import Path
import selectors
import socket
import tempfile
import threading
import time


REQUESTS = {"approval_required", "question_required"}


def run_directory(config_dir, run_id):
    return Path(config_dir) / "claude-agent" / "runs" / run_id


def save(path, data):
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as target:
            target.write(data)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


class RunEvents:
    def __init__(self, config_dir, run_id):
        self.directory = run_directory(config_dir, run_id)
        self.directory.parent.mkdir(parents=True, exist_ok=True)
        self.directory.mkdir(mode=0o700)
        # unix socket paths must fit even when the config directory is long
        self.sockets = tempfile.TemporaryDirectory(prefix="claude-wait-", dir="/tmp")
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.reader, self.writer = socket.socketpair()
        self.lock = threading.Lock()
        self.payload = None
        self.closed = False
        self.error = None
        try:
            endpoint = str(Path(self.sockets.name) / "events.sock")
            self.listener.bind(endpoint)
            self.listener.listen()
            for connection in (self.listener, self.reader, self.writer):
                connection.setblocking(False)
            save(self.directory / "endpoint", endpoint.encode())
            self.thread = threading.Thread(target=self.serve, daemon=True)
            self.thread.start()
        except Exception:
            for connection in (self.listener, self.reader, self.writer):
                connection.close()
            self.sockets.cleanup()
            raise

    def notify(self):
        try:
            self.writer.send(b"\0")
        except BlockingIOError:
            pass

    def publish(self, event):
        kind = event.get("type")
        if kind not in REQUESTS | {"result"}:
            return event
        data = (json.dumps(event, ensure_ascii=False) + "\n").encode()
        if kind == "result":
            try:
                save(self.directory / "result.json", data)
            except OSError as exc:
                event = {
                    **event,
                    "presentation_warnings": [
                        *event.get("presentation_warnings", []),
                        f"Wait result could not be retained: {exc}",
                    ],
                }
                data = (json.dumps(event, ensure_ascii=False) + "\n").encode()
        with self.lock:
            self.payload = data
        self.notify()
        return event

    def clear_request(self):
        with self.lock:
            self.payload = None
        self.notify()

    def check(self):
        if self.error is not None:
            raise self.error

    def serve(self):
        clients = {}
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(self.listener, selectors.EVENT_READ)
                selector.register(self.reader, selectors.EVENT_READ)

                def drop(connection):
                    selector.unregister(connection)
                    clients.pop(connection)
                    connection.close()

                def deliver(connection, payload):
                    clients[connection] = memoryview(payload)
                    selector.modify(
                        connection, selectors.EVENT_READ | selectors.EVENT_WRITE
                    )

                while True:
                    for key, ready in selector.select():
                        connection = key.fileobj
                        if connection is self.reader:
                            self.reader.recv(65536)
                        with self.lock:
                            if self.closed:
                                return
                            payload = self.payload
                        if connection is self.reader:
                            if payload is not None:
                                for client, data in clients.items():
                                    if data is None:
                                        deliver(client, payload)
                        elif connection is self.listener:
                            client, _ = self.listener.accept()
                            client.setblocking(False)
                            clients[client] = None
                            selector.register(client, selectors.EVENT_READ)
                            if payload is not None:
                                deliver(client, payload)
                        # kqueue can report read and write separately for one socket
                        elif connection in clients:
                            try:
                                if ready & selectors.EVENT_READ:
                                    # wait clients send no input; eof cancels only their wait
                                    connection.recv(1)
                                    drop(connection)
                                elif ready & selectors.EVENT_WRITE:
                                    data = clients[connection]
                                    sent = connection.send(data)
                                    clients[connection] = data[sent:]
                                    if not sent or not clients[connection]:
                                        drop(connection)
                            except BlockingIOError:
                                pass
                            except OSError:
                                drop(connection)
        except Exception as exc:
            self.error = OSError(f"Wait listener failed: {exc}")
        finally:
            for connection in clients:
                connection.close()

    def close(self):
        with self.lock:
            if self.closed:
                return
            self.closed = True
        self.notify()
        self.thread.join()
        for connection in (self.listener, self.reader, self.writer):
            connection.close()
        self.sockets.cleanup()


class WaitableOutput:
    def __init__(self, job, output):
        self.events = RunEvents(job.config_dir, job.run_id)
        self.output = output

    def send(self, event):
        self.output.send(self.events.publish(event))

    def clear_request(self):
        self.events.clear_request()

    def check(self):
        self.events.check()
        self.output.check()

    def close(self):
        try:
            self.events.close()
        finally:
            self.output.close()


def read_result(directory, run_id):
    try:
        event = json.loads((directory / "result.json").read_bytes())
    except FileNotFoundError:
        return None
    if (
        not isinstance(event, dict)
        or event.get("type") != "result"
        or event.get("run_id") != run_id
    ):
        raise ValueError("Invalid saved result")
    return event


def wait_for_event(config_dir, run_id, timeout):
    deadline = time.monotonic() + timeout
    directory = run_directory(config_dir, run_id)
    result = read_result(directory, run_id)
    if result is not None:
        return result
    try:
        endpoint = (directory / "endpoint").read_text()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(timeout)
            connection.connect(endpoint)
            data = bytearray()
            while not data.endswith(b"\n"):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Wait expired")
                connection.settimeout(remaining)
                chunk = connection.recv(65536)
                if not chunk:
                    break
                data.extend(chunk)
        if not data.endswith(b"\n"):
            raise OSError("Event channel closed before a complete event")
        event = json.loads(data)
        if not isinstance(event, dict) or event.get("type") not in REQUESTS | {
            "result"
        }:
            raise ValueError("Unexpected wait event")
        if event.get("run_id") != run_id:
            raise ValueError("Wait event belongs to a different run")
        return event
    except (OSError, ValueError):
        # the owner may exit after saving its result but before a waiter connects
        result = read_result(directory, run_id)
        if result is not None:
            return result
        raise
