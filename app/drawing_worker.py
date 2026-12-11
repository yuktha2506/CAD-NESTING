from multiprocessing import get_context

from app.config import DRAWING_TIMEOUT_SECONDS
from app.extraction import extract_drawing


def _extract_requests(connection):
    with connection:
        while True:
            try:
                source = connection.recv()
            except EOFError:
                return
            try:
                result = extract_drawing(*source)
            except Exception as exc:
                connection.send((False, str(exc) or type(exc).__name__))
            else:
                connection.send((True, result))


class DrawingWorker:
    def __init__(self, timeout=DRAWING_TIMEOUT_SECONDS):
        self.timeout = timeout
        self.process = None
        self.connection = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def _start(self):
        context = get_context("spawn")
        connection, child = context.Pipe()
        process = context.Process(target=_extract_requests, args=(child,), daemon=True)
        try:
            process.start()
        except BaseException:
            connection.close()
            raise
        finally:
            child.close()
        self.connection = connection
        self.process = process

    def close(self, terminate=False):
        if self.process is None:
            return
        self.connection.close()
        if not terminate:
            self.process.join(timeout=1)
        if self.process.is_alive():
            self.process.kill()
        self.process.join()
        self.process.close()
        self.process = None
        self.connection = None

    def extract(self, path, source_name, extension):
        if self.process is None:
            self._start()
        try:
            self.connection.send((str(path), source_name, extension))
            if self.connection.poll(self.timeout):
                success, result = self.connection.recv()
            else:
                success, result = False, None
        except (EOFError, OSError) as exc:
            self.close(terminate=True)
            raise RuntimeError("Drawing extraction stopped unexpectedly.") from exc
        if result is None:
            self.close(terminate=True)
            raise TimeoutError(f"Drawing extraction exceeded {self.timeout} seconds.")
        if not success:
            raise ValueError(result)
        return result
