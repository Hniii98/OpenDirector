"""Application service for the single-video in-place editing slice (§19).

Coordinates Host-local source bindings (stored under workspace/state) with the
project-scoped experimental clip record, ensuring all external file stat/open
calls happen outside project SQLite transaction locks.
"""
from uuid import UUID

from opendirector.domain.creation.linked_draft import (
    LinkedClipSaveInput, LinkedDraftView, LinkedVideoSourceInfo,
)
from opendirector.domain.projects import ProjectError
from opendirector.ports.gateway import gateway


class LinkedVideoDrafts:
    def __init__(self, projects):
        self.projects = projects

    def _sources(self):
        return gateway().linked_sources(self.projects.state_dir)

    def bind_video(self, project_id: UUID, file_path: str) -> LinkedVideoSourceInfo:
        """Bind a user-selected host file to a project via the trusted control pipe."""
        project_uuid = UUID(str(project_id))
        self.projects.snapshot(project_uuid)
        return self._sources().bind_video(project_uuid, file_path)

    def get_draft(self, project_id: UUID, *, source_id: UUID | None = None) -> LinkedDraftView:
        """Return the saved experimental clip (if any) and live source availability."""
        project_uuid = UUID(str(project_id))
        self.projects.snapshot(project_uuid)
        clip = self.projects.linked_clip_draft(project_uuid)
        sources = self._sources()
        if source_id is not None:
            info, availability, code, reason = sources.inspect_availability(
                project_uuid, UUID(str(source_id)),
            )
            return LinkedDraftView(
                projectId=project_uuid,
                source=info,
                availability=availability,
                reasonCode=code,
                reason=reason,
                clip=clip,
            )
        if clip is not None:
            info, availability, code, reason = sources.inspect_availability(project_uuid, clip.sourceId)
            return LinkedDraftView(
                projectId=project_uuid,
                source=info,
                availability=availability,
                reasonCode=code,
                reason=reason,
                clip=clip,
            )
        latest = sources.latest_for_project(project_uuid)
        if latest is None:
            return LinkedDraftView(projectId=project_uuid, source=None, availability='unbound')
        info, availability, code, reason = sources.inspect_availability(project_uuid, latest.sourceId)
        return LinkedDraftView(
            projectId=project_uuid,
            source=info,
            availability=availability,
            reasonCode=code,
            reason=reason,
            clip=None,
        )

    def save_clip(
        self, project_id: UUID, value: LinkedClipSaveInput, *, session: str | None,
    ) -> LinkedDraftView:
        """Verify source availability outside locks, then atomically persist trim points under lease."""
        project_uuid = UUID(str(project_id))
        payload = LinkedClipSaveInput.model_validate(value)
        info, availability, code, reason = self._sources().inspect_availability(project_uuid, payload.sourceId)
        if availability != 'online' or info is None:
            raise ProjectError(
                reason or '源视频当前不可用，无法保存实验剪辑。',
                409,
                code=code or 'linked_source_offline',
            )
        if payload.outPoint > info.durationSeconds:
            raise ProjectError('裁剪出点超出源视频真实时长。', 422, code='invalid_input')
        payload = payload.model_copy(update={'durationSeconds': info.durationSeconds})
        saved = self.projects.linked_clip_draft(project_uuid, payload, session=session)
        return LinkedDraftView(
            projectId=project_uuid,
            source=info,
            availability='online',
            clip=saved,
        )

    def open_media(self, project_id: UUID, source_id: UUID):
        """Open a read-only stream for Range playback after verifying project & source state."""
        project_uuid = UUID(str(project_id))
        source_uuid = UUID(str(source_id))
        self.projects.snapshot(project_uuid)
        return self._sources().open_stream(project_uuid, source_uuid)
