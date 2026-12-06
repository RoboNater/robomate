"""Job object calls for mcp and the agent launcher."""

from _robomate_win32 import (
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    AssignProcessToJobObject,
    CreateJobObject,
    JobObjectExtendedLimitInformation,
    QueryInformationJobObject,
    SetInformationJobObject,
    TerminateJobObject,
)

__all__ = [
    "JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE",
    "AssignProcessToJobObject",
    "CreateJobObject",
    "JobObjectExtendedLimitInformation",
    "QueryInformationJobObject",
    "SetInformationJobObject",
    "TerminateJobObject",
]
