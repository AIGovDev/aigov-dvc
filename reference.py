"""Approval-bound local DVC data/model release fixture; no production deployment."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

import dvc.api
import yaml
from aigov_py.trusted import (
    AgentActor,
    CoreClient,
    Decision,
    ExecutionStore,
    Executor,
    ToolSpec,
)

RESOURCE = "synthetic-dvc-release"
SPEC = ToolSpec(
    "fixture_dvc_release",
    action="artifact:release:promote",
    kind="write",
    resource_key="resource_id",
)
TOOLS = {SPEC.name: SPEC}
TRACKED = ("dataset.csv", "model.json")


def encode(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def git(repo, *args):
    return subprocess.check_output(
        ["git", "-C", str(repo), *args], stderr=subprocess.DEVNULL, timeout=15
    )


def proposal(repo: Path, rev: str):
    """Read both real DVC artifacts at a full Git commit, not mutable HEAD."""
    if not repo.is_absolute() or repo.is_symlink() or repo.resolve(strict=True) != repo:
        raise ValueError("trusted local repository path required")
    if (
        not re.fullmatch(r"[a-f0-9]{40}", rev)
        or git(repo, "cat-file", "-t", rev).strip() != b"commit"
    ):
        raise ValueError("exact commit required")
    result = {"resource_id": RESOURCE, "git_revision": rev}
    for path in TRACKED:
        pointer = git(repo, "show", f"{rev}:{path}.dvc")
        outs = yaml.safe_load(pointer)["outs"]
        if len(outs) != 1 or outs[0]["path"] != path:
            raise ValueError("expected simple DVC-tracked file")
        item = outs[0]
        if item.get("hash") != "md5" or not re.fullmatch(
            r"[a-f0-9]{32}", item.get("md5", "")
        ):
            raise ValueError("expected ordinary DVC MD5 file pointer")
        with dvc.api.open(path, repo=str(repo), rev=rev, mode="rb") as stream:
            raw = stream.read(8193)
        if (
            len(raw) > 8192
            or len(raw) != item["size"]
            or hashlib.md5(raw, usedforsecurity=False).hexdigest() != item["md5"]
        ):
            raise ValueError("DVC file bytes disagree with tracked pointer")
        prefix = path.split(".")[0]
        result[prefix + "_sha256"] = sha(raw)
        result[prefix + "_pointer_sha256"] = sha(pointer)
    return result


def core_endpoint(endpoint: str):
    u = urlsplit(endpoint)
    if (
        (u.scheme, u.hostname) != ("http", "127.0.0.1")
        or not u.port
        or u.username
        or u.password
        or u.path not in ("", "/")
        or u.query
        or u.fragment
    ):
        raise ValueError("only local loopback Core")


def release(repo: Path, rev: str, pointer: Path, cfg: dict):
    """Only trusted local fixture caller; re-read DVC contents during signed execution."""
    try:
        try:
            expected = proposal(repo, rev)
        except Exception:  # noqa: BLE001 - fail closed for untrusted fixture inputs or execution errors
            return {
                "status": "INVALID_OR_MISSING_REVISION",
                "executed": False,
                "receipt": False,
            }
        if not cfg.get("approval_event_id"):
            return {"status": "NO_APPROVAL", "executed": False, "receipt": False}
        core_endpoint(cfg["core_url"])
        if cfg["agent_key"] == cfg["executor_key"]:
            raise ValueError("independent test actors required")
        actor = AgentActor(
            CoreClient(cfg["core_url"], cfg["agent_key"], timeout_sec=2),
            cfg["run_id"],
            TOOLS,
        )
        verdict = actor.submit_write(
            SPEC.name, expected, cfg["call_id"], cfg["approval_event_id"]
        )
        if verdict.decision == Decision.INDETERMINATE or (
            verdict.decision == Decision.ALLOW and not verdict.authorization
        ):
            return {
                "status": "UNKNOWN_AUTHORIZATION",
                "executed": False,
                "receipt": False,
            }
        if verdict.decision != Decision.ALLOW:
            return {"status": "DENIED_BY_CORE", "executed": False, "receipt": False}

        def install(tool, verified, execution_id):
            if tool != SPEC.name or verified.get("resource_id") != RESOURCE:
                return {"success": False, "blocked_reason": "outside_fixture"}
            try:
                current = proposal(repo, rev)
            except Exception:  # noqa: BLE001 - fail closed for untrusted fixture inputs or execution errors
                return {"success": False, "blocked_reason": "identity_mismatch"}
            if current != verified:
                return {"success": False, "blocked_reason": "identity_mismatch"}
            # This updates a local synthetic release pointer; it is not model deployment.
            pointer.write_bytes(encode(verified))
            return {"success": True, "data": verified}

        executor = Executor(
            core=CoreClient(cfg["core_url"], cfg["executor_key"], timeout_sec=2),
            public_key_b64=cfg["public_key"],
            audience=cfg["audience"],
            store=ExecutionStore(Path(cfg["execution_store"])),
            tools=TOOLS,
            performer=install,
        )
        outcome = executor.execute(
            run_id=cfg["run_id"],
            tool=SPEC.name,
            arguments=expected,
            signed=verdict.authorization,
        )
        if outcome.executed:
            return {
                "status": "EXECUTOR_REPORTED_EXECUTION",
                "executed": True,
                "receipt": outcome.receipt_recorded,
            }
        if outcome.reason in {
            "outcome_unknown",
            "outcome_not_recorded",
            "stale_worker",
        }:
            return {
                "status": "UNKNOWN_EXECUTION",
                "executed": None,
                "receipt": outcome.receipt_recorded,
            }
        return {
            "status": "EXECUTOR_REFUSED",
            "executed": False,
            "receipt": outcome.receipt_recorded,
        }
    except Exception:  # noqa: BLE001 - fail closed for untrusted fixture inputs or execution errors
        return {"status": "UNKNOWN", "executed": None, "receipt": None}
