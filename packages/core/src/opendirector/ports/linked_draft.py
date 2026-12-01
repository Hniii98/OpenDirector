"""Host-local read-only port for single-file linked video bindings (§19)."""
from typing import BinaryIO, Protocol
from uuid import UUID

from opendirector.domain.creation.linked_draft import (
    LinkedSourceAvailability, LinkedVideoSourceInfo,
)


class LinkedSourceStore(Protocol):
    """Host-local persistence and read-only access for bound external videos."""

    def bind_video(self, project_id: UUID, file_path: str) -> LinkedVideoSourceInfo:
        """Probe a user-selected video file outside DB locks and record a host-local binding."""

    def latest_for_project(self, project_id: UUID) -> LinkedVideoSourceInfo | None:
        """Return the most recently bound source for a project on this host, if any."""

    def get_source(self, project_id: UUID, source_id: UUID) -> LinkedVideoSourceInfo | None:
        """Look up a specific bound source record on this host."""

    def inspect_availability(
        self, project_id: UUID, source_id: UUID,
    ) -> tuple[LinkedVideoSourceInfo | None, LinkedSourceAvailability, str | None, str | None]:
        """Check readability and (size, mtime) consistency outside DB locks with a timeout."""

    def open_stream(self, project_id: UUID, source_id: UUID) -> tuple[BinaryIO, LinkedVideoSourceInfo]:
        """Open a read-only binary stream after verifying availability and observed attributes."""
