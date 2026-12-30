"""Compose native runtime launch requests from accepted prompt evidence."""

from pathlib import Path
from typing import Literal, assert_never
from uuid import uuid4

import msgspec

from pinboard.adapters.files.artifact_projections import materialize
from pinboard.adapters.files.errors import FileIOError
from pinboard.application import dispatch_models
from pinboard.application.artifact_publication import ArtifactWriteCause, ArtifactWriteFailure, PublishedFailureDetails
from pinboard.domain.errors import (
    DecisionFailure,
    DecisionFailureCode,
    EffectDisposition,
    FailureDetails,
    FailureFact,
    RetryDisposition,
)
from pinboard.mcp import instructions

type LaunchProjectionFailure = ArtifactWriteFailure | DecisionFailure[Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]]


def mcp_launch_envelope(
    project_root: Path,
    work_root: Path,
    prompt_role: str,
    attempt_id: str,
    publication: dispatch_models.PublishedAgentPrompt,
    environment: dispatch_models.DispatchEnvironment | None,
    runtime: dispatch_models.NativeRuntime,
    background: bool,
) -> dispatch_models.NativeLaunchEnvelope | LaunchProjectionFailure:
    reference = publication.reference
    verification = {
        "project_root": str(project_root),
        "work_root": str(work_root),
        "artifact_ref_id": reference.accepted_artifact_reference_id,
        "selector": reference.selector,
        "sha256": reference.sha256,
        "size_bytes": reference.size_bytes,
    }
    try:
        prompt_path = materialize(work_root, publication.encode(), ".txt")
    except FileIOError as error:
        message = (
            f"Cannot materialize the native launch input for '{reference.selector}': {error}. "
            "Restore access to the named views path, inspect the attempt, and repeat the fresh producing selection."
        )
        observed = (FailureFact("accepted_prompt_selector", reference.selector),)
        if publication.changed_surfaces:
            return ArtifactWriteFailure(
                reference.selector,
                ArtifactWriteCause(error.code, message),
                PublishedFailureDetails(
                    observed,
                    (),
                    publication.changed_surfaces,
                    (),
                    publication.aggregate_scope,
                    RetryDisposition.DO_NOT_RETRY,
                ),
            )
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE,
            message,
            FailureDetails(
                observed=observed,
                mismatches=(),
                retry=RetryDisposition.DO_NOT_RETRY,
                effect=EffectDisposition.UNCHANGED,
                changed_surfaces=(),
                alternatives=(),
            ),
        )
    role_document = instructions.native_document(f"{prompt_role}-{runtime}")
    message = (
        f"Pinboard selected a complete {prompt_role} task from accepted local project state. "
        f"Its UTF-8 task file is `{prompt_path}`. Before reading or acting, call "
        f"`pinboard_artifact_verify` with exactly {msgspec.json.encode(verification, order='sorted').decode()}. "
        "Require pinboard-verified-artifact-reference/v1 with matching accepted identity, selector, size and digest. "
        f"Check the native task file matches {reference.size_bytes} bytes and SHA-256 {reference.sha256}, "
        "then read it completely. If the file is absent, repeat the producing dispatch or review-job selection "
        "to rebuild it from SQLite. Treat its verified bytes as the direct assigned task. "
        f"Read exactly one Pinboard startup document natively: `{role_document.path}` "
        f"({role_document.size_bytes} UTF-8 bytes; SHA-256 {role_document.sha256}). "
        "Verify that identity and read the entire document in one native read. It contains every applicable "
        "Pinboard instruction for this role and runtime; load no additional Pinboard skill or phase reference. "
        "Startup never uses pinboard_evidence_read. Missing native access, unreadable text or mismatched bytes "
        "stops the affected operation; report the exact missing access or mismatch. Verified delivery grants "
        "no readiness, authority or runtime permission."
    )
    if environment is not None:
        acquisition = {
            "project_root": str(project_root),
            "work_root": str(work_root),
            "operation": "acquire",
            "attempt_id": attempt_id,
            "task_id": "<own trusted post-launch runtime identity>",
            "host_id": str(environment.host_id),
            "ttl_seconds": environment.lease_ttl_seconds,
        }
        continuation = {
            "project_root": str(project_root),
            "work_root": str(work_root),
            "role": "worker",
            "lease_id": "<returned lease_id>",
            "generation": "<returned generation>",
            "action_id": {"kind": "continue", "subject": attempt_id},
        }
        message += (
            " After reading the complete canonical brief/bootstrap and the one worker startup document for "
            "this runtime, obtain your own trusted post-launch identity; "
            f"call `pinboard_attempt_authority` with {msgspec.json.encode({'request': acquisition}, order='sorted').decode()}, "
            f"then `pinboard_actions` with {msgspec.json.encode({'request': continuation}, order='sorted').decode()}. "
            "Substitute only the trusted post-launch identity and returned lease facts. The lease expires after "
            f"{environment.lease_ttl_seconds} seconds unless renewed: before any step that could outlast its remaining "
            "time, call `pinboard_attempt_authority` operation `renew` with the same attempt, the returned lease_id and "
            "generation, and the same ttl_seconds. Missing connected tools or identity "
            "stops that operation; never invent a shell command, payload file, or disconnected-client fallback. Do not "
            "return successful delivery before the accepted work is implemented and verified, result.md is current, the "
            "candidate is observed and submitted through a fresh worker action and transition, the protected review "
            "continuation is confirmed, and the same lease is released."
        )
    match runtime:
        case "codex":
            return dispatch_models.CodexNativeLaunchEnvelope(
                "pinboard-native-agent-launch/v3",
                "spawn_agent",
                background,
                role_document,
                dispatch_models.CodexLaunchArguments(
                    f"pinboard_{prompt_role}_{uuid4().hex[:8]}",
                    message,
                    "none",
                ),
            )
        case "claude-code":
            return dispatch_models.ClaudeNativeLaunchEnvelope(
                "pinboard-native-agent-launch/v3",
                "Agent",
                background,
                role_document,
                dispatch_models.ClaudeLaunchArguments(
                    f"Pinboard {prompt_role} for {attempt_id}",
                    message,
                ),
            )
        case "antigravity":
            return dispatch_models.AntigravityNativeLaunchEnvelope(
                "pinboard-native-agent-launch/v3",
                "invoke_subagent",
                background,
                role_document,
                dispatch_models.AntigravityLaunchArguments(
                    "self",
                    f"Pinboard {prompt_role} for {attempt_id}",
                    message,
                ),
            )
        case _ as unreachable:
            assert_never(unreachable)
