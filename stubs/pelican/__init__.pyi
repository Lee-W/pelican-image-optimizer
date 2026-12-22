from collections.abc import Callable, Mapping

class Pelican:
    def __init__(self, settings: Mapping[str, object]) -> None: ...
    def run(self) -> None: ...

class _Signal:
    def connect(self, receiver: Callable[..., None]) -> object: ...

class _Signals:
    finalized: _Signal

signals: _Signals
