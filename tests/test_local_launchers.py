from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
PWSH = shutil.which("pwsh")
pytestmark = pytest.mark.skipif(sys.platform != "win32" or not PWSH, reason="Windows PowerShell launchers")


def _ps(value):
    return "'" + str(value).replace("'", "''") + "'"


def _run(script):
    return subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-Command", script],
                          capture_output=True, text=True, timeout=60)


def _connection(ports, host="127.0.0.1"):
    return ("AccountName=devstoreaccount1;AccountKey=c3ludGhldGlj;"
            + ";".join(f"{service}Endpoint=http://{host}:{port}/devstoreaccount1"
                       for service, port in zip(("Blob", "Queue", "Table"), ports)))


@pytest.fixture
def workspace(tmp_path):
    path = tmp_path / "workspace with spaces"
    path.mkdir()
    for name in ("start-local.ps1", "start-azurite.ps1"):
        shutil.copyfile(ROOT / name, path / name)
    activation = path / ".venv" / "Scripts" / "Activate.ps1"
    activation.parent.mkdir(parents=True)
    activation.write_text("", encoding="utf-8")
    return path


@pytest.mark.parametrize("fail", [False, True])
def test_profile_forwards_context_before_replacing_active_settings(workspace, fail):
    profile = {"IsEncrypted": False, "Values": {
        "AZ_CAPACITY_START_STANDALONE_AZURITE": "true", "AZ_CAPACITY_AZURITE_CONTEXT": "synthetic",
        "AZ_CAPACITY_LOCAL_DEVELOPMENT": "true",
        "AzureWebJobsStorage": _connection((31000, 31001, 31002)),
        "AzureDurableFunctionStorage": _connection((32000, 32001, 32002)),
        "LOCAL_AUTH_TYPE": "AzureCliCredential",
    }}
    (workspace / "local.settings.synthetic.json").write_text(json.dumps(profile), encoding="utf-8")
    active = workspace / "local.settings.json"
    active.write_text('{"previous":"unchanged"}', encoding="utf-8")
    (workspace / "start-azurite.ps1").write_text(
        "param($Context,$AppConnectionString,$DurableConnectionString)\n"
        "@{context=$Context;app=$AppConnectionString;durable=$DurableConnectionString} | "
        "ConvertTo-Json | Set-Content (Join-Path $PSScriptRoot 'forwarded.json')\n"
        + ("throw 'Synthetic context conflict'\n" if fail else ""), encoding="utf-8")
    called = workspace / "func.json"
    script = ("$ErrorActionPreference='Stop'; function global:func { "
              f"@($args) | ConvertTo-Json | Set-Content {_ps(called)}; $global:LASTEXITCODE=0 }}; "
              f"& {_ps(workspace / 'start-local.ps1')} synthetic --port 7099")
    result = _run(script)
    forwarded = json.loads((workspace / "forwarded.json").read_text(encoding="utf-8-sig"))
    assert forwarded == {"context": "synthetic", "app": profile["Values"]["AzureWebJobsStorage"],
                         "durable": profile["Values"]["AzureDurableFunctionStorage"]}
    if fail:
        assert result.returncode != 0
        assert "Synthetic context conflict" in result.stderr
        assert json.loads(active.read_text(encoding="utf-8-sig")) == {"previous": "unchanged"}
        assert not called.exists()
    else:
        assert result.returncode == 0, result.stderr
        assert json.loads(active.read_text(encoding="utf-8-sig")) == profile
        assert json.loads(called.read_text(encoding="utf-8-sig")) == ["start", "--port", "7099"]


def test_standalone_profile_requires_local_application_mode(workspace):
    profile = {"Values": {"AZ_CAPACITY_START_STANDALONE_AZURITE": "true"}}
    (workspace / "local.settings.synthetic.json").write_text(json.dumps(profile), encoding="utf-8")
    active = workspace / "local.settings.json"
    active.write_text('{"previous":"unchanged"}', encoding="utf-8")
    result = _run(f"& {_ps(workspace / 'start-local.ps1')} synthetic")
    assert result.returncode != 0
    assert "AZ_CAPACITY_LOCAL_DEVELOPMENT=true" in result.stderr
    assert json.loads(active.read_text(encoding="utf-8")) == {"previous": "unchanged"}


@pytest.mark.parametrize("context,app,durable,message", [
    ("", _connection((31000, 31001, 31002)), _connection((32000, 32001, 32002)), "Context"),
    ("../escape", _connection((31000, 31001, 31002)), _connection((32000, 32001, 32002)), "Context"),
    ("synthetic", "UseDevelopmentStorage=true", _connection((32000, 32001, 32002)), "explicit devstoreaccount1"),
    ("synthetic", _connection((31000, 31001, 31002), "example.invalid"),
     _connection((32000, 32001, 32002)), "HTTP loopback"),
    ("synthetic", _connection((31000, 31001, 31002)), _connection((31000, 32001, 32002)), "six distinct ports"),
    ("synthetic", _connection((31000, 31001, 31002)), "", "Both app and Durable"),
])
def test_invalid_context_configuration_fails_before_starting_any_process(workspace, context, app, durable, message):
    result = _run("function global:Start-Process { throw 'Unexpected node startup' }; "
                  f"& {_ps(workspace / 'start-azurite.ps1')} -Context {_ps(context)} "
                  f"-AppConnectionString {_ps(app)} -DurableConnectionString {_ps(durable)}")
    assert result.returncode != 0
    assert message in result.stderr, result.stderr
    assert not (workspace / ".azurite-standalone").exists()


@pytest.mark.parametrize("listener_count", [1, 6])
def test_unrelated_or_partial_port_owner_is_not_reused(workspace, listener_count):
    with ExitStack() as stack:
        sockets = [stack.enter_context(socket.socket()) for _ in range(6)]
        for index, listener in enumerate(sockets):
            listener.bind(("127.0.0.1", 0))
            if index < listener_count:
                listener.listen(32)
        ports = [listener.getsockname()[1] for listener in sockets]
        result = _run("function global:Start-Process { throw 'Unexpected node startup' }; "
                      f"& {_ps(workspace / 'start-azurite.ps1')} -Context synthetic "
                      f"-AppConnectionString {_ps(_connection(ports[:3]))} "
                      f"-DurableConnectionString {_ps(_connection(ports[3:]))}")
    assert result.returncode != 0
    expected = "another process or context" if listener_count == 6 else "only some expected ports"
    assert expected in result.stderr, result.stderr
    assert not (workspace / ".azurite-standalone").exists()


def test_running_other_context_is_not_reused_and_matching_context_is_reused(workspace):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for the local process ownership test.")
    server = workspace / "azurite.js"
    server.write_text(
        "const net=require('net');const args=process.argv;"
        "for(const name of ['--blobPort','--queuePort','--tablePort'])"
        "{net.createServer(s=>s.end()).listen(+args[args.indexOf(name)+1],'127.0.0.1');}",
        encoding="utf-8")
    with ExitStack() as stack:
        reservations = [socket.socket() for _ in range(6)]
        try:
            for reservation in reservations:
                reservation.bind(("127.0.0.1", 0))
            ports = [reservation.getsockname()[1] for reservation in reservations]
        finally:
            for reservation in reservations:
                reservation.close()
        processes = []
        for index, name in enumerate(("app", "durable")):
            location = workspace / ".azurite-standalone" / "synthetic" / name
            location.mkdir(parents=True)
            args = [node, str(server), "--location", str(location)]
            for service, port in zip(("blob", "queue", "table"), ports[index * 3:index * 3 + 3]):
                args += [f"--{service}Port", str(port)]
            child = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            processes.append(child)
            stack.callback(child.wait, timeout=10)
            stack.callback(child.terminate)
        deadline = time.monotonic() + 10
        for port in ports:
            while True:
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                        break
                except OSError:
                    if time.monotonic() >= deadline:
                        pytest.fail("Synthetic local server did not start.")
                    time.sleep(0.05)
        arguments = (f"-AppConnectionString {_ps(_connection(ports[:3]))} "
                     f"-DurableConnectionString {_ps(_connection(ports[3:]))}")
        for context, success in (("other", False), ("synthetic", True)):
            result = _run("function global:Start-Process { throw 'Unexpected node startup' }; "
                          f"& {_ps(workspace / 'start-azurite.ps1')} -Context {_ps(context)} {arguments}")
            assert (result.returncode == 0) == success, result.stderr
            if not success:
                assert "another process or context" in result.stderr
            assert all(child.poll() is None for child in processes)
        assert not (workspace / ".azurite-standalone" / "other").exists()
