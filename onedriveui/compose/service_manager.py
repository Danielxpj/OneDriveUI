"""The service manager the rc layer is handed."""

from __future__ import annotations

from typing import Any


class SystemdAdapter:
    """`platform/systemd.py`'s functions, presented as a `SystemdLike` object.

    WP-02's `RcdSupervisor` and `MountController` depend on the *shape* of a
    service manager rather than on the module, which is what let the rc layer
    and the platform layer be built independently and what lets a test
    substitute a recorder. This is the one place the two are joined, and it is
    trivially small — which is the point: an adapter with logic in it would be a
    third implementation to keep in step with the other two.
    """

    __slots__ = ()

    @staticmethod
    def write_unit(name: str, text: str) -> Any:
        from onedriveui.platform import systemd

        return systemd.write_unit(name, text)

    @staticmethod
    def daemon_reload() -> Any:
        from onedriveui.platform import systemd

        return systemd.daemon_reload()

    @staticmethod
    def enable(name: str) -> Any:
        from onedriveui.platform import systemd

        return systemd.enable(name)

    @staticmethod
    def start(name: str) -> Any:
        from onedriveui.platform import systemd

        return systemd.start(name)

    @staticmethod
    def stop(name: str) -> Any:
        from onedriveui.platform import systemd

        return systemd.stop(name)

    @staticmethod
    def restart(name: str) -> Any:
        from onedriveui.platform import systemd

        return systemd.restart(name)

    @staticmethod
    def is_active(name: str) -> bool:
        from onedriveui.platform import systemd

        return bool(systemd.is_active(name))

    @staticmethod
    def status_text(name: str) -> str:
        from onedriveui.platform import systemd

        return str(systemd.status_text(name))
