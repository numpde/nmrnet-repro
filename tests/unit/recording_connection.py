"""Small framed-stream peer shared by the geometry and SMILES worker tests."""

from io import BytesIO


class RecordingConnection:
    def __init__(self, incoming, failure=None):
        self.incoming = BytesIO(incoming)
        self.sent = []
        self.failure = failure

    def settimeout(self, seconds):
        pass

    def recv(self, size):
        return self.incoming.read(min(size, 3))

    def sendall(self, raw):
        self.sent.append(raw)
        if self.failure is not None and len(self.sent) == 2:
            raise self.failure
