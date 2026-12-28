"""`moshpit serve --phone` and `moshpit phone`, run for real in a network of their own (tests/own_network.py)."""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from moshpit import phone_serve
from moshpit.cli import main
from tests.own_network import ADDRESS

START = "moshpit serve --phone"


def run_there(tmp_path, address):
    if sys.platform != "linux" or not shutil.which("bwrap"):
        pytest.skip("needs bwrap for a network of its own")
    home = tmp_path / "home"
    home.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("MOSHPIT_")} | {"HOME": str(home)}
    script = Path(__file__).with_name("own_network.py")
    r = subprocess.run([sys.executable, str(script), str(tmp_path), address], env=env, capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-3000:]
    return json.loads(r.stdout.splitlines()[-1])


@pytest.fixture(scope="module")
def seen(tmp_path_factory):
    return run_there(tmp_path_factory.mktemp("own-network"), ADDRESS)


def test_the_computer_needs_no_login_and_the_phone_side_a_sign_in(seen):
    assert seen["computer"] == 200
    assert seen["phone side"] == seen["phone side, forged"] == 401
    assert seen["sign-in"] == 201 and seen["signed in"] == 200


def test_it_listens_on_the_two_addresses_only(seen):
    assert seen["another address"] == 0
    assert seen["address"] == f"http://{ADDRESS}:{seen['port']}"
    assert f"Phones connect to http://{ADDRESS}:{seen['port']}" in seen["output"]


def test_a_forward_to_the_computers_side_is_refused_and_says_what_to_do(seen):
    status, body, _ = seen["computer, network host"]
    assert status == 403 and START in body


def test_a_caller_cannot_change_the_scheme_or_its_address(seen):
    # uvicorn believes X-Forwarded-* from 127.0.0.1 unless told not to; the Origin would then not fit
    assert seen["computer, forwarded headers"] == seen["plain, forwarded headers"] == 200


def test_the_terminal_command_prints_a_link_that_works(seen):
    code, said = seen["phone command"]
    assert code == 0 and f"http://{ADDRESS}:{seen['port']}/#/phone/" in said
    assert "\u2584" in said or "\u2588" in said  # the QR code
    assert re.search(r"Works once, until \d\d:\d\d", said) and "not encrypted" in said


@pytest.mark.parametrize("when", ["phone command before", "phone command after", "phone command after a crash", "plain, phone command"])
def test_the_terminal_command_says_how_to_start_when_phones_cannot_connect(seen, when):
    code, said = seen[when]
    assert code == 1 and START in said and "#/phone/" not in said


def test_the_terminal_command_does_not_trust_another_program_on_the_port(seen):
    line = f"error: another program answers at http://127.0.0.1:{seen['port']}. Start moshpit with `moshpit serve --phone`\r\n"
    assert len(seen["another program"]) == 15
    assert {name: got for name, got in seen["another program"].items() if got != [1, line]} == {}
    code, said = seen["another status"]
    assert code == 1 and "HTTP 500" in said and "Traceback" not in said


def test_no_link_is_shown_for_an_address_that_another_device_can_have_now(seen):
    code, said = seen["phone command, address gone"]
    assert code == 1 and f"no longer has the address {ADDRESS}" in said and "#/phone/" not in said


def test_a_database_that_cannot_be_read_is_an_error_without_its_text(seen):
    code, said = seen["no database"]
    assert code == 1 and "database cannot be read" in said and "Traceback" not in said


def test_without_a_saved_address_no_port_is_asked(seen):
    assert seen["phone command before"] == [1, "error: phones cannot connect: start moshpit with `moshpit serve --phone`\r\n"]


def test_a_restart_keeps_the_phone_signed_in(seen):
    assert seen["signed in after a restart"] == 200


def test_without_the_option_no_phone_can_connect(seen):
    assert seen["plain, phone side"] == 0 and seen["plain, address"] is None


def test_a_port_or_address_that_cannot_be_used_is_an_error(seen):
    code, said = seen["port in use"]
    assert code == 1 and f"127.0.0.1 port {seen['port']}" in said and "Traceback" not in said
    code, said = seen["not ours"]
    assert code == 1 and f"10.1.2.3 port {seen['port']}" in said and "Traceback" not in said


@pytest.mark.parametrize(("address", "says"), [("none", "no network"), ("203.0.113.5", "203.0.113.5 is not an address of a home")])
def test_without_a_home_network_it_does_not_start(tmp_path, address, says):
    code, said = run_there(tmp_path, address)["refused"]
    assert code == 1 and says in said and "Traceback" not in said


@pytest.mark.parametrize("address", ["0.0.0.0", "127.0.0.1", "8.8.8.8", "169.254.1.1", "100.64.0.1", "172.32.0.1", "::", "fd00::1",
                                     "::ffff:192.168.1.20", "my-computer", "192.168.1.20:80", "192.168.1", " "])
def test_only_an_address_of_a_home_network_is_taken(address, tmp_path, capsys):
    path = tmp_path / "data" / "m.db"
    assert main(["serve", "--phone", address, "--db", str(path)]) == 1
    assert "is not an address of a home network" in capsys.readouterr().err
    assert not path.exists()


@pytest.mark.parametrize("address", ["10.0.0.7", "172.16.0.1", "172.31.255.1", "192.168.1.20"])
def test_an_address_of_a_home_network_is_taken(address):
    assert phone_serve.choose(address) == address


def test_the_terminal_command_needs_a_terminal(tmp_path, capsys):
    assert main(["phone", "--db", str(tmp_path / "m.db")]) == 1
    assert "terminal" in capsys.readouterr().err
