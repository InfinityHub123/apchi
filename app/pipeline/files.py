"""The files a Section puts in front of the validation probe."""

from app.config import Settings
from app.sections.admin import AdminValues
from app.sections.base import CoordinatorDirectory, Resources, Section


def probe_files(
    section: Section, settings: Settings, desired: Resources, admin: AdminValues
) -> dict[str, str]:
    """What the probe must hold for this Section: its rendered files, plus whatever tells
    Trino to read them. A file Trino will not accept is then a probe that will not start."""
    declared = section.coordinator_files(settings)
    files = {
        path: content
        for path, content in section.render_files(desired, settings, admin).items()
        if content
    }
    if not declared or not files:
        return {}
    for spec in declared:
        if isinstance(spec, CoordinatorDirectory):
            files.update(spec.probe_files)
    return files
