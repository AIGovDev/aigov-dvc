"""Native DVC + Core signed executor on disposable synthetic fixtures.

The local native Core/PostgreSQL harness is adapted from the public GX reference
(AIGovDev/aigov-great-expectations commit b8f943e22d1cb79aa668af91d9fe8512552695ba).
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import dvc.api
import pytest
import yaml
from aigov_py.trusted import (
    AgentActor,
    ApproverActor,
    CoreClient,
    Decision,
    build_policy_document,
    migrate,
    provision,
)

from reference import RESOURCE, SPEC, TOOLS, encode, git, proposal, release, sha

CORE_PIN = "296fc39571f77113e5ef5fee9c41a51b729d9056"


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def command(*args):
    subprocess.run(
        args,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=90,
    )


@pytest.fixture(scope="module")
def local_core(tmp_path_factory):
    root = tmp_path_factory.mktemp("dvc-core")
    binary = Path(os.environ["AIGOV_TEST_CORE_BINARY"]).resolve(strict=True)
    pg = Path(os.environ["AIGOV_TEST_PG_BIN"]).resolve(strict=True)
    pg_port, core_port = port(), port()
    data = root / "pg"
    command(
        str(pg / "initdb"),
        "-D",
        str(data),
        "-A",
        "trust",
        "-U",
        "postgres",
        "--no-locale",
        "-E",
        "UTF8",
    )
    command(
        str(pg / "pg_ctl"),
        "-D",
        str(data),
        "-l",
        str(root / "postgres.log"),
        "-o",
        f"-h 127.0.0.1 -p {pg_port} -c unix_socket_directories=''",
        "-w",
        "start",
    )
    proc = None
    try:
        now = datetime.now(UTC)
        created, expires = (
            (now - timedelta(minutes=5)).isoformat(),
            (now + timedelta(days=1)).isoformat(),
        )
        identity = "operator@synthetic.example"
        policy = build_policy_document(
            policy_id="dvc-synthetic",
            issuer_id="dvc-fixture",
            issuer_display_name="Synthetic fixture",
            created_at_utc=created,
            read_tools=[],
            write_tools=[SPEC.name],
            approvers=[identity],
            approval_max_age_seconds=300,
        )
        built = provision(
            root,
            tenant="dvc-synthetic",
            approvers={"operator": identity},
            agent_identity="agent:dvc",
            executor_identity="executor:dvc",
            policy_document=policy,
            policy_issuer_id="dvc-fixture",
            policy_signer="fixture-only",
            policy_created_at_utc=created,
            policy_expires_at_utc=expires,
            auth_ttl_seconds=120,
        )
        ledger = root / "ledger"
        ledger.mkdir()
        url = f"http://127.0.0.1:{core_port}"
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(root),
            "RUST_LOG": "warn",
            **built["env"],
            "AIGOV_BIND": f"127.0.0.1:{core_port}",
            "AIGOV_DATABASE_URL": f"postgresql://postgres@127.0.0.1:{pg_port}/postgres",
            "AIGOV_LEDGER_DIR": str(ledger),
        }
        with (root / "core.log").open("w") as stream:
            proc = subprocess.Popen(
                [str(binary)],
                cwd=root,
                env=env,
                stdout=stream,
                stderr=subprocess.STDOUT,
            )
        for _ in range(120):
            if proc.poll() is not None:
                pytest.fail("native Core startup failed")
            try:
                with urllib.request.urlopen(url + "/health", timeout=1) as response:
                    health = json.load(response)
                break
            except OSError:
                time.sleep(0.25)
        else:
            pytest.fail("Core health timeout")
        assert health["build_revision"] == CORE_PIN
        yield url, built["state"], identity
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)
        command(str(pg / "pg_ctl"), "-D", str(data), "-m", "fast", "-w", "stop")


def run(repo, *args):
    result = subprocess.run(args, cwd=repo, check=True, capture_output=True, timeout=60)
    return result.stdout


def dvc_cli(repo, *args):
    return run(repo, sys.executable, "-m", "dvc", *args)


def commit(repo, message):
    run(repo, "git", "add", ".")
    run(repo, "git", "commit", "-qm", message)
    return git(repo, "rev-parse", "HEAD").decode().strip()


@pytest.fixture(scope="module")
def repo_seed(tmp_path_factory):
    repo = tmp_path_factory.mktemp("dvc-seed") / "dvc-repo"
    repo.mkdir()
    run(repo, "git", "init", "-q")
    run(repo, "git", "config", "user.email", "fixture@synthetic.example")
    run(repo, "git", "config", "user.name", "Synthetic fixture")
    dvc_cli(repo, "init", "--quiet")
    dvc_cli(repo, "config", "cache.type", "copy")
    dvc_cli(repo, "config", "core.analytics", "false")
    (repo / "dataset.csv").write_bytes(b"x,y\n0,1\n1,3\n")
    (repo / "model.json").write_bytes(encode({"slope": 2, "intercept": 1}))
    dvc_cli(repo, "add", "--quiet", "dataset.csv", "model.json")
    original = commit(repo, "v1 data and model")
    (repo / "dataset.csv").write_bytes(b"x,y\n0,1\n1,4\n")
    dvc_cli(repo, "add", "--quiet", "dataset.csv")
    revised_data = commit(repo, "v2 data")
    (repo / "model.json").write_bytes(encode({"slope": 3, "intercept": 1}))
    dvc_cli(repo, "add", "--quiet", "model.json")
    revised_model = commit(repo, "v3 model")
    return repo, original, revised_data, revised_model


@pytest.fixture
def repo_fixture(repo_seed, tmp_path):
    source, *revs = repo_seed
    repo = tmp_path / "dvc-repo"
    shutil.copytree(source, repo)
    return (repo, *revs)


def approve(local_core, tmp_path, expected, scenario):
    url, state, identity = local_core
    store = tmp_path / "executor.sqlite"
    migrate(store, backup_dir=None)
    run_id, call = "dvc-run-" + uuid4().hex, "dvc-call-" + uuid4().hex
    actor = AgentActor(CoreClient(url, state["keys"]["agent"]), run_id, TOOLS)
    approver = ApproverActor(
        CoreClient(url, state["keys"]["operator"]), identity, TOOLS
    )
    requested = actor.request_approval(SPEC.name, expected, call)
    assert requested.decision == Decision.ALLOW and requested.event_id
    approved = approver.decide(
        run_id=run_id,
        request=requested,
        tool=SPEC.name,
        args=expected,
        tool_call_id=call,
        approve=True,
    )
    assert approved.decision == Decision.ALLOW and approved.event_id
    cfg = {
        "core_url": f"http://127.0.0.1:{port()}" if scenario == "unavailable" else url,
        "run_id": run_id,
        "call_id": call,
        "approval_event_id": None if scenario == "no_approval" else approved.event_id,
        "agent_key": state["keys"]["agent"],
        "executor_key": state["keys"]["executor"],
        "public_key": state["authorization_public_key"],
        "audience": state["executor_audience"],
        "execution_store": str(store),
    }
    return cfg, actor


def cache_object(repo, rev, path):
    ptr = yaml.safe_load(git(repo, "show", f"{rev}:{path}.dvc"))
    md5 = ptr["outs"][0]["md5"]
    return repo / ".dvc" / "cache" / "files" / "md5" / md5[:2] / md5[2:]


def test_revision_reads_actual_dvc(repo_fixture):
    repo, original, revised_data, revised_model = repo_fixture
    a, b, c = (proposal(repo, rev) for rev in (original, revised_data, revised_model))
    assert a["dataset_sha256"] == sha(b"x,y\n0,1\n1,3\n")
    assert a["model_sha256"] == sha(encode({"slope": 2, "intercept": 1}))
    assert (
        a["dataset_sha256"] != b["dataset_sha256"]
        and a["model_sha256"] == b["model_sha256"]
    )
    assert (
        c["dataset_sha256"] == b["dataset_sha256"]
        and c["model_sha256"] != b["model_sha256"]
    )
    # Official API and CLI, at the exact earlier commit while HEAD is newer.
    assert (
        dvc.api.read("dataset.csv", repo=str(repo), rev=original, mode="rb")
        == b"x,y\n0,1\n1,3\n"
    )
    assert dvc_cli(repo, "version")
    assert (
        a["git_revision"] == original != git(repo, "rev-parse", "HEAD").decode().strip()
    )


@pytest.mark.parametrize(
    "scenario,status",
    [
        ("approved", "EXECUTOR_REPORTED_EXECUTION"),
        ("revised_data", "DENIED_BY_CORE"),
        ("revised_model", "DENIED_BY_CORE"),
        ("wrong_rev", "INVALID_OR_MISSING_REVISION"),
        ("branch_alias", "INVALID_OR_MISSING_REVISION"),
        ("tampered_data", "INVALID_OR_MISSING_REVISION"),
        ("tampered_model", "INVALID_OR_MISSING_REVISION"),
        ("missing_data", "INVALID_OR_MISSING_REVISION"),
        ("missing_model", "INVALID_OR_MISSING_REVISION"),
        ("no_approval", "NO_APPROVAL"),
        ("unavailable", "UNKNOWN_AUTHORIZATION"),
    ],
)
def test_release(repo_fixture, local_core, tmp_path, scenario, status):
    repo, original, revised_data, revised_model = repo_fixture
    rev = original
    # For revised-model test authorize revision 2, then propose revision 3;
    # data bytes stay the same between these two revisions.
    expected = proposal(repo, revised_data if scenario == "revised_model" else original)
    cfg, actor = approve(local_core, tmp_path, expected, scenario)
    pointer = tmp_path / "release.json"
    initial = encode({"resource_id": RESOURCE, "revision": "initial"})
    pointer.write_bytes(initial)
    if scenario == "revised_data":
        rev = revised_data
    elif scenario == "revised_model":
        rev = revised_model
    elif scenario == "wrong_rev":
        rev = "0" * 40
    elif scenario == "branch_alias":
        rev = "HEAD"
    elif scenario.startswith(("tampered_", "missing_")):
        path = "dataset.csv" if scenario.endswith("data") else "model.json"
        cache = cache_object(repo, rev, path)
        assert cache.is_file()
        if scenario.startswith("tampered"):
            cache.chmod(0o600)
            cache.write_bytes(b"tampered-cache")
        else:
            cache.unlink()
    result = release(repo, rev, pointer, cfg)
    assert result["status"] == status, result
    final = pointer.read_bytes()
    if scenario == "approved":
        assert json.loads(final) == expected and final != initial
        assert result["executed"] and result["receipt"]
    else:
        assert final == initial
        assert result["executed"] is False and result["receipt"] is False
    assert actor.core.verify_run(cfg["run_id"])[0]
    print(
        f"{scenario}: {status}; release_changed={final != initial}; receipt={result['receipt']}"
    )
