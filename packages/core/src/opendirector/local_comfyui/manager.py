"""Common operations for one independently managed ComfyUI server."""
from __future__ import annotations

from pathlib import Path

from opendirector.local_comfyui.client import ComfyUIClient
from opendirector.local_comfyui.installer import ComfyUIInstaller, InstallStatus, Layout
from opendirector.local_comfyui.supervisor import Supervisor


class ComfyUIManager:
    def __init__(self, installer: ComfyUIInstaller, supervisor: Supervisor):
        self.installer = installer
        self.supervisor = supervisor

    @property
    def root(self) -> Path:
        return self.layout.root

    @property
    def layout(self) -> Layout:
        return self.installer.layout

    def stop(self) -> bool:
        return self.supervisor.stop()

    def shutdown(self, *, deadline: float | None = None) -> int:
        """Stop processes owned by this deployment, called when OpenDirector exits."""
        return self.supervisor.shutdown(deadline=deadline)

    def uninstall(self, capabilities=None, *, models: bool = False,
                  framework: bool = False) -> InstallStatus:
        """Stop the runtime before deleting files it may have open."""
        self.supervisor.stop()
        self.supervisor.require_stopped()
        return self.installer.uninstall(capabilities=capabilities, models=models,
                                        framework=framework)

    def client(self) -> ComfyUIClient:
        running = self.supervisor.running()
        if running is None:
            raise LookupError('local ComfyUI runtime is not running')
        return ComfyUIClient(f'http://127.0.0.1:{running.port}', token=running.token)
