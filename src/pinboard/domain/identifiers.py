from typing import Annotated, NewType

import msgspec

ActionId = NewType("ActionId", str)
ArtifactRefId = NewType("ArtifactRefId", int)
AttemptId = NewType("AttemptId", str)
CandidateId = NewType("CandidateId", str)
CheckpointId = NewType("CheckpointId", str)
DecisionId = NewType("DecisionId", str)
HostId = NewType("HostId", str)
HistoryId = NewType("HistoryId", int)
HistorySubjectId = NewType("HistorySubjectId", str)
InitiativeId = NewType("InitiativeId", str)
WorkItemId = NewType("WorkItemId", str)
LeaseId = NewType("LeaseId", str)
LedgerId = NewType("LedgerId", str)
ProposalId = NewType("ProposalId", str)
ReviewId = NewType("ReviewId", str)
TaskId = NewType("TaskId", str)

type SubjectId = WorkItemId | AttemptId | ProposalId | LedgerId

RUNTIME_IDENTITY_PATTERN = r"\A(?!\s)(?!\.{1,2}\z)[^/\r\n\x00]*[^\s/\r\n\x00]\z"
RUNTIME_IDENTITY = msgspec.Meta(min_length=1, pattern=RUNTIME_IDENTITY_PATTERN)
"""A runtime-issued task or host identity: one line, no slash, no edge whitespace, and never `.` or `..`."""
type RuntimeIdentity = Annotated[str, RUNTIME_IDENTITY]
