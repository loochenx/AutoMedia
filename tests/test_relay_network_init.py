"""Exercise bootstrap decisions without granting the test process network privileges.

The isolated image acceptance separately verifies real nftables and Linux capability
behavior. These tests use recording command shims and never touch a host NAT table.
"""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "relay-network-init.sh"
RUNTIME_MARKER = "__automedia_verified_relay_exec__"
GOOD_STATUS = """CapInh:\t0000000000000000
CapPrm:\t0000000000000002
CapEff:\t0000000000000002
CapBnd:\t0000000000000002
CapAmb:\t0000000000000000
NoNewPrivs:\t1
"""


@pytest.fixture
def bootstrap(tmp_path):
    commands = tmp_path / "commands"
    commands.mkdir()
    status = tmp_path / "status"
    status.write_text(GOOD_STATUS)
    iptables_state = tmp_path / "iptables.json"
    exec_record = tmp_path / "exec.json"
    relay_record = tmp_path / "agent.json"

    def executable(name, source):
        path = commands / name
        path.write_text(source)
        path.chmod(0o755)
        return path

    executable(
        "ip",
        "#!/bin/sh\n"
        'case "$*" in\n'
        '  "-4 -o addr show") printf "%s\\n" "$MOCK_IP_ADDRESSES" ;;\n'
        '  "-4 route show default") printf "%s\\n" "$MOCK_IP_ROUTES" ;;\n'
        '  *) exit 9 ;;\nesac\n',
    )
    iptables = executable(
        "iptables-nft",
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        "p = pathlib.Path(os.environ['MOCK_IPTABLES_STATE'])\n"
        "s = json.loads(p.read_text()) if p.exists() else {'chain': False, 'jump': False, 'rules': [], 'calls': []}\n"
        "a = sys.argv[1:]; s['calls'].append(a); p.write_text(json.dumps(s))\n"
        "assert a[:4] == ['-w', '5', '-t', 'nat']\n"
        "op, chain, *rule = a[4:]\n"
        "if os.environ.get('MOCK_IPTABLES_FAIL_ON') == op: sys.exit(4)\n"
        "if op == '-S': sys.exit(0 if s['chain'] else 1)\n"
        "if op == '-N':\n"
        "    if s['chain']: sys.exit(1)\n"
        "    s['chain'] = True\n"
        "elif op == '-F': s['rules'] = []\n"
        "elif op == '-C': sys.exit(0 if s['jump'] else 1)\n"
        "elif op == '-A' and chain == 'OUTPUT':\n"
        "    assert not s['jump'], 'duplicate OUTPUT attachment'; s['jump'] = True\n"
        "elif op == '-A': s['rules'].append(rule)\n"
        "else: raise AssertionError(a)\n"
        "p.write_text(json.dumps(s))\n",
    )
    setpriv = executable(
        "setpriv",
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        "pathlib.Path(os.environ['MOCK_EXEC_RECORD']).write_text(json.dumps(sys.argv[1:]))\n",
    )
    relay = executable(
        "size-relay",
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        "pathlib.Path(os.environ['MOCK_RELAY_RECORD']).write_text(json.dumps(sys.argv[1:]))\n",
    )
    script = tmp_path / "bootstrap.sh"
    # Production paths stay fixed. Only this disposable script copy substitutes
    # the four external tools/status source, so tests cannot modify real networking.
    source = SCRIPT.read_text()
    for old, new in (
        ("IPTABLES=/usr/sbin/iptables-nft", f"IPTABLES={iptables}"),
        ("SETPRIV=/usr/bin/setpriv", f"SETPRIV={setpriv}"),
        ("SELF=/usr/local/sbin/automedia-relay-init.sh", f"SELF={script}"),
        ('PROC_STATUS="/proc/$$/status"', f"PROC_STATUS={status}"),
    ):
        assert old in source
        source = source.replace(old, new)
    script.write_text(source)

    def run(*args, **overrides):
        env = os.environ.copy()
        for key in tuple(env):
            if key.startswith("DRIVEMBY_AGENT_"):
                env.pop(key)
        env.update(
            PATH=str(commands) + os.pathsep + env["PATH"],
            MOCK_IP_ADDRESSES="2: eth0 inet 172.17.0.8/16 scope global eth0",
            MOCK_IP_ROUTES="default via 172.17.0.1 dev eth0",
            MOCK_IPTABLES_STATE=str(iptables_state),
            MOCK_EXEC_RECORD=str(exec_record),
            MOCK_RELAY_RECORD=str(relay_record),
        )
        env.update(overrides)
        return subprocess.run(
            ["/bin/sh", str(script), *(list(args[:1]) + [str(relay)] + list(args[1:]) if args and args[0] == RUNTIME_MARKER else [str(relay), *args])], env=env, text=True, capture_output=True, check=False,
        )

    run.iptables_state = iptables_state
    run.exec_record = exec_record
    run.relay_record = relay_record
    run.status = status
    return run


def test_default_bootstrap_only_adapts_agent_port_and_drops_initialization_capabilities(bootstrap):
    result = bootstrap("--literal", "argument with spaces", "$(do not execute)")
    assert result.returncode == 0, result.stderr
    state = json.loads(bootstrap.iptables_state.read_text())
    assert state["rules"] == [[
        "-p", "tcp", "-d", "192.168.0.4/32", "--dport", "8097", "-j", "DNAT",
        "--to-destination", "172.17.0.1:8097",
    ]]
    assert state["jump"]
    argv = json.loads(bootstrap.exec_record.read_text())
    assert argv[:5] == [
        "--bounding-set=-all,+dac_override", "--inh-caps=-all", "--ambient-caps=-all",
        "--no-new-privs", "--",
    ]
    assert argv[-5] == RUNTIME_MARKER
    assert argv[-3:] == ["--literal", "argument with spaces", "$(do not execute)"]
    assert not bootstrap.relay_record.exists()


def test_restart_is_idempotent_and_only_flushes_its_private_chain(bootstrap):
    assert bootstrap().returncode == 0
    assert bootstrap().returncode == 0
    state = json.loads(bootstrap.iptables_state.read_text())
    assert len(state["rules"]) == 1
    assert sum(c[4:] == ["-A", "OUTPUT", "-j", "MA_AGENT_HAIRPIN"] for c in state["calls"]) == 1
    assert all(c[5] == "MA_AGENT_HAIRPIN" for c in state["calls"] if c[4] == "-F")


def test_redirect_adaptation_requires_explicit_evidence_and_can_be_removed_on_restart(bootstrap):
    result = bootstrap(DRIVEMBY_AGENT_HAIRPIN_REDIRECT_PORT="11580")
    assert result.returncode != 0 and "evidence" in result.stderr
    assert not bootstrap.iptables_state.exists()
    result = bootstrap(
        DRIVEMBY_AGENT_HAIRPIN_REDIRECT_PORT="11580",
        DRIVEMBY_AGENT_HAIRPIN_REDIRECT_EVIDENCE="acceptance/agent-probe-trace.json",
    )
    assert result.returncode == 0, result.stderr
    assert len(json.loads(bootstrap.iptables_state.read_text())["rules"]) == 2
    assert bootstrap().returncode == 0
    assert len(json.loads(bootstrap.iptables_state.read_text())["rules"]) == 1


@pytest.mark.parametrize("value", ["1.2.3.4", "127.0.0.1", "192.168.0.999", "192.168.0.04", "192.168.0.4/24", "192.168.0.4\n10.0.0.1", "$(touch /tmp/unsafe)"])
def test_invalid_addresses_fail_before_network_changes(bootstrap, value):
    result = bootstrap(DRIVEMBY_AGENT_LAN_IP=value)
    assert result.returncode != 0
    assert not bootstrap.iptables_state.exists()
    assert not bootstrap.exec_record.exists()


@pytest.mark.parametrize("address", ["192.168.0.4", "172.17.0.1"])
def test_local_nas_or_bridge_address_rejects_host_network(bootstrap, address):
    result = bootstrap(MOCK_IP_ADDRESSES=f"2: eno1 inet {address}/24 scope global eno1")
    assert result.returncode != 0 and "host namespace" in result.stderr
    assert not bootstrap.iptables_state.exists()


@pytest.mark.parametrize("routes", ["", "default via 192.168.0.1 dev eno1", "default via 172.17.0.1 dev eth0\ndefault via 10.0.0.1 dev eth1"])
def test_only_one_expected_bridge_default_route_is_accepted(bootstrap, routes):
    assert bootstrap(MOCK_IP_ROUTES=routes).returncode != 0
    assert not bootstrap.iptables_state.exists()


@pytest.mark.parametrize("operation", ["-N", "-F", "-A"])
def test_netfilter_failure_never_starts_relay_or_drops_into_partial_service(bootstrap, operation):
    assert bootstrap(MOCK_IPTABLES_FAIL_ON=operation).returncode != 0
    assert not bootstrap.exec_record.exists()
    assert not bootstrap.relay_record.exists()


def test_runtime_guard_executes_relay_with_arguments_after_expected_capability_check(bootstrap):
    result = bootstrap(RUNTIME_MARKER, "--help", "literal argument")
    assert result.returncode == 0, result.stderr
    assert json.loads(bootstrap.relay_record.read_text()) == ["--help", "literal argument"]
    assert not bootstrap.iptables_state.exists()


@pytest.mark.parametrize("old,new", [
    ("CapEff:\t0000000000000002", "CapEff:\t0000000000001104"),
    ("CapPrm:\t0000000000000002", "CapPrm:\t0000000000000004"),
    ("CapBnd:\t0000000000000002", "CapBnd:\t0000000000000000"),
    ("CapInh:\t0000000000000000", "CapInh:\t0000000000001000"),
    ("CapAmb:\t0000000000000000", "CapAmb:\t0000000000000002"),
    ("NoNewPrivs:\t1", "NoNewPrivs:\t0"),
    ("CapBnd:\t0000000000000002\n", ""),
])
def test_runtime_guard_refuses_excess_missing_or_inheritable_capabilities(bootstrap, old, new):
    bootstrap.status.write_text(GOOD_STATUS.replace(old, new))
    result = bootstrap(RUNTIME_MARKER)
    assert result.returncode != 0 and "runtime capabilities" in result.stderr
    assert not bootstrap.relay_record.exists()
