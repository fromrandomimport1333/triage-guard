"""make_certs.py (cross-platform twin of make_certs.sh) and the Windows paths of broker.py.

No broker is needed except in the last test, which starts a real Mosquitto (docker or
native) with certificates made by make_certs.py and sends one signed alert end to end.
"""
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NOTIF = os.path.join(ROOT, "experimental", "notification")
sys.path.insert(0, NOTIF)
sys.path.insert(0, ROOT)

x509 = pytest.importorskip("cryptography.x509")
from cryptography.x509.oid import ExtendedKeyUsageOID  # noqa: E402

import broker  # noqa: E402
import make_certs  # noqa: E402

FILES = sorted(
    [f"{n}.{e}" for n in ("ca", "server", "vehicle", "dashboard", "rogue-ca", "rogue-server", "rogue-client")
     for e in ("crt", "key")]
    + ["ca.srl", "rogue-ca.srl", "alert_sign.key", "alert_sign.pub", "rogue_alert_sign.key",
       "rogue_alert_sign.pub", "pseudonym.key"])


@pytest.fixture(scope="module")
def certs():
    d = tempfile.mkdtemp(prefix="pycerts-")
    make_certs.generate(d)
    yield d
    shutil.rmtree(d, ignore_errors=True)


def load(d, name):
    with open(os.path.join(d, f"{name}.crt"), "rb") as f:
        return x509.load_pem_x509_certificate(f.read())


def ext(cert, cls):
    return cert.extensions.get_extension_for_class(cls)


def test_same_files_as_make_certs_sh(certs):
    assert sorted(os.listdir(certs)) == FILES
    assert len(open(os.path.join(certs, "pseudonym.key"), "rb").read()) == 32
    if os.name != "nt":
        for f in FILES:
            mode = os.stat(os.path.join(certs, f)).st_mode & 0o777
            assert mode == (0o644 if f.endswith((".crt", ".pub")) else 0o600), (f, oct(mode))


@pytest.mark.skipif(not (shutil.which("bash") and shutil.which("openssl")), reason="needs bash + openssl")
def test_file_set_matches_shell_script(tmp_path):
    d = tmp_path / "sh"
    subprocess.run([os.path.join(NOTIF, "make_certs.sh")], check=True, capture_output=True,
                   env=dict(os.environ, TRIAGE_CERT_DIR=str(d)))
    assert sorted(os.listdir(d)) == FILES


def test_roles_and_extensions(certs):
    ca, rogue_ca = load(certs, "ca"), load(certs, "rogue-ca")
    for c, cn in ((ca, "TRIAGE-GUARD Test CA"), (rogue_ca, "Rogue Test CA")):
        assert c.subject.rfc4514_string() == f"CN={cn},O=TRIAGE-GUARD test" and c.issuer == c.subject
        bc, ku = ext(c, x509.BasicConstraints), ext(c, x509.KeyUsage)
        assert bc.critical and bc.value.ca and ku.critical
        assert ku.value.key_cert_sign and ku.value.crl_sign and not ku.value.digital_signature
    cases = {"server": ("localhost", ca, ExtendedKeyUsageOID.SERVER_AUTH, True),
             "vehicle": ("triage-vehicle", ca, ExtendedKeyUsageOID.CLIENT_AUTH, False),
             "dashboard": ("triage-dashboard", ca, ExtendedKeyUsageOID.CLIENT_AUTH, False),
             "rogue-server": ("localhost", rogue_ca, ExtendedKeyUsageOID.SERVER_AUTH, True),
             "rogue-client": ("triage-vehicle", rogue_ca, ExtendedKeyUsageOID.CLIENT_AUTH, False)}
    for name, (cn, issuer, eku, san) in cases.items():
        c = load(certs, name)
        assert c.subject.rfc4514_string() == f"CN={cn},O=TRIAGE-GUARD test" and c.issuer == issuer.subject
        c.verify_directly_issued_by(issuer)
        bc, ku = ext(c, x509.BasicConstraints), ext(c, x509.KeyUsage)
        assert bc.critical and not bc.value.ca and ku.critical and ku.value.digital_signature
        assert list(ext(c, x509.ExtendedKeyUsage).value) == [eku]
        if san:
            sans = ext(c, x509.SubjectAlternativeName).value
            assert sans.get_values_for_type(x509.DNSName) == ["localhost"]
            assert [str(i) for i in sans.get_values_for_type(x509.IPAddress)] == ["127.0.0.1"]
        assert 89 <= (c.not_valid_after_utc - c.not_valid_before_utc).days <= 90
    with pytest.raises(Exception):
        load(certs, "rogue-client").verify_directly_issued_by(ca)    # rogue material is not trusted


def test_tls_contexts_and_alert_keys_load(certs):
    from signing import Verifier, load_pseudonym_key, load_signer
    for client in ("vehicle", "dashboard"):
        ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=os.path.join(certs, "ca.crt"))
        ctx.load_cert_chain(os.path.join(certs, f"{client}.crt"), os.path.join(certs, f"{client}.key"))
    srv = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH, cafile=os.path.join(certs, "ca.crt"))
    srv.load_cert_chain(os.path.join(certs, "server.crt"), os.path.join(certs, "server.key"))
    signed = load_signer(certs)({"event_id": "e1", "x": 1})
    assert Verifier.from_dir(certs).verify(signed) == signed["sig"]["kid"]
    assert len(load_pseudonym_key(certs)) == 32


@pytest.mark.skipif(not shutil.which("openssl"), reason="needs openssl")
def test_openssl_accepts_python_certs(certs):
    for c in ("server", "vehicle", "dashboard"):
        subprocess.run(["openssl", "verify", "-CAfile", os.path.join(certs, "ca.crt"),
                        os.path.join(certs, f"{c}.crt")], check=True, capture_output=True)
    r = subprocess.run(["openssl", "verify", "-CAfile", os.path.join(certs, "ca.crt"),
                        os.path.join(certs, "rogue-client.crt")], capture_output=True)
    assert r.returncode != 0


def test_keeps_existing_files_and_force_regenerates(tmp_path):
    d = str(tmp_path / "c")
    make_certs.generate(d)
    before = {f: open(os.path.join(d, f), "rb").read() for f in FILES}
    make_certs.generate(d)
    assert {f: open(os.path.join(d, f), "rb").read() for f in FILES} == before
    make_certs.generate(d, force=True)
    after = {f: open(os.path.join(d, f), "rb").read() for f in FILES}
    assert all(after[f] != before[f] for f in FILES if not f.endswith(".srl")) and sorted(after) == FILES


def test_cli_uses_triage_cert_dir_and_refuses_the_repo(tmp_path):
    env = dict(os.environ, TRIAGE_CERT_DIR=str(tmp_path / "cli"))
    r = subprocess.run([sys.executable, os.path.join(NOTIF, "make_certs.py")], env=env,
                       capture_output=True, text=True)
    assert r.returncode == 0 and "alert_sign.pub" in r.stdout
    assert sorted(os.listdir(tmp_path / "cli")) == FILES
    inside = os.path.join(ROOT, "results", "certs-must-not-be-here")
    env = dict(os.environ, TRIAGE_CERT_DIR=inside)
    r = subprocess.run([sys.executable, os.path.join(NOTIF, "make_certs.py")], env=env,
                       capture_output=True, text=True)
    try:
        assert r.returncode != 0 and "refusing" in r.stderr
        assert not os.path.exists(inside) or os.listdir(inside) == []
    finally:
        shutil.rmtree(inside, ignore_errors=True)


# --------------------------------------------------------------------------- broker.py on Windows
def test_windows_config_uses_forward_slashes(tmp_path, monkeypatch):
    monkeypatch.setattr(broker, "WINDOWS", True)
    assert broker.conf_path(r"C:\Users\Driver One\.triage-guard\certs") == "C:/Users/Driver One/.triage-guard/certs"
    out = tmp_path / "state"
    path = broker.render_config(18884, str(tmp_path / "certs"), str(out))   # still WINDOWS=True
    text = open(path).read()
    fwd = lambda p: str(p).replace("\\", "/")
    assert "@PORT@" not in text and "@CERT_DIR@" not in text and "@ACL_FILE@" not in text
    assert f"cafile {fwd(tmp_path)}/certs/ca.crt" in text and "\\" not in text
    assert f"acl_file {fwd(out)}/acl-18884.conf" in text and (out / "acl-18884.conf").exists()
    monkeypatch.setattr(broker, "WINDOWS", False)
    assert broker.conf_path("/home/a/b") == "/home/a/b"


def test_find_mosquitto_on_windows(tmp_path, monkeypatch):
    monkeypatch.setattr(broker, "WINDOWS", True)
    monkeypatch.delenv("TRIAGE_MOSQUITTO", raising=False)
    monkeypatch.delenv("TRIAGE_BROKER", raising=False)
    monkeypatch.setattr(broker.shutil, "which", lambda exe: None)
    for v in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
        monkeypatch.delenv(v, raising=False)
    assert broker.find_mosquitto() is None and not broker.backend_available("native")
    exe = tmp_path / "mosquitto" / "mosquitto.exe"           # default mosquitto.org installer path
    exe.parent.mkdir()
    exe.write_bytes(b"")
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    assert broker.find_mosquitto() == str(exe)
    assert broker.default_backend() == "native"              # preferred on Windows, even with docker
    monkeypatch.setenv("TRIAGE_MOSQUITTO", str(exe))
    assert broker.find_mosquitto() == str(exe)
    monkeypatch.setenv("TRIAGE_BROKER", "docker")
    assert broker.default_backend() == "docker"              # explicit choice still wins


def test_port_free_sees_a_listener():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        assert not broker.port_free(s.getsockname()[1])
    assert broker.port_free(broker.free_port())


# --------------------------------------------------------------------------- real broker
@pytest.mark.skipif(not broker.backend_available(), reason="needs docker eclipse-mosquitto:2 or mosquitto")
def test_real_broker_with_python_certs():
    pytest.importorskip("paho.mqtt.client")
    from config import TLSFiles
    from dashboard import Dashboard
    from notifier import Notifier
    from signing import vehicle_alert_keys
    from src.triage_guard_cr01 import all_cases, decide

    base = os.path.expanduser("~/.triage-guard/test-runs")  # docker must be able to mount it
    os.makedirs(base, exist_ok=True)
    d = tempfile.mkdtemp(prefix="pycerts-", dir=base)
    certs, state = os.path.join(d, "certs"), os.path.join(d, "state")
    os.makedirs(state)
    subprocess.run([sys.executable, os.path.join(NOTIF, "make_certs.py")], check=True, capture_output=True,
                   env=dict(os.environ, TRIAGE_CERT_DIR=certs))
    b = broker.Broker(port=broker.free_port(), certs=certs, out_dir=state).start()
    dash = n = rogue = None
    try:
        dash = Dashboard(TLSFiles.for_client("dashboard", certs), "localhost", b.port).start()
        end = time.monotonic() + 10
        while not dash.connected and time.monotonic() < end:
            time.sleep(0.05)
        assert dash.connected, dash.last_error
        n = Notifier("ego-01", os.path.join(state, "a.sqlite"), TLSFiles.for_client("vehicle", certs),
                     "localhost", b.port, log_path=os.path.join(state, "a.jsonl"),
                     **vehicle_alert_keys(certs), ack_timeout_s=0.5, reconnect_min_s=0.2,
                     reconnect_max_s=0.5).start()
        eid = n.notify(decide({o.case_id: o for o in all_cases()}["C1"]), (36.8, 10.18), 1234)
        assert n.wait_acked(eid, 15), n.status(eid)
        row = [r for r in dash.book.rows() if r["event_id"] == eid][0]
        assert row["alert"]["sig"]["verified"]
        bad = TLSFiles(os.path.join(certs, "ca.crt"), os.path.join(certs, "rogue-client.crt"),
                       os.path.join(certs, "rogue-client.key"))
        rogue = Notifier("ego-01", os.path.join(state, "r.sqlite"), bad, "localhost", b.port,
                         log_path=os.path.join(state, "r.jsonl"), **vehicle_alert_keys(certs),
                         ack_timeout_s=0.5, reconnect_min_s=0.2, reconnect_max_s=0.5).start()
        rid = rogue.notify(decide({o.case_id: o for o in all_cases()}["C1"]), None, 1)
        assert not rogue.wait_acked(rid, 2) and rogue.status(rid)["state"] != "acked"
    finally:
        for x in (rogue, n, dash):
            if x is not None:
                x.stop()
        b.stop()
        shutil.rmtree(d, ignore_errors=True)
