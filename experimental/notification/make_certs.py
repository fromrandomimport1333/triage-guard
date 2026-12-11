"""Cross-platform twin of make_certs.sh (Windows, macOS, Linux): no bash, no openssl CLI.

Generates the same files, with the same names, roles and X.509 extensions, using the
``cryptography`` package (already needed by signing.py):

  ca.crt/.key                TEST certificate authority (EC P-256, 365 days)
  server.crt/.key            broker, CN=localhost, SAN DNS:localhost + IP:127.0.0.1, serverAuth
  vehicle.crt/.key           client CN=triage-vehicle (mutual TLS), clientAuth
  dashboard.crt/.key         client CN=triage-dashboard, clientAuth
  rogue-ca.crt/.key          a CA nobody trusts (wrong-certificate failure demo)
  rogue-server.crt/.key      server cert from the rogue CA
  rogue-client.crt/.key      client cert (CN=triage-vehicle) from the rogue CA
  ca.srl, rogue-ca.srl       last serial issued by each CA (as openssl -CAcreateserial)
  alert_sign.key/.pub        Ed25519 alert signing key pair (vehicle keeps .key, dashboard .pub)
  rogue_alert_sign.key/.pub  Ed25519 key nobody trusts (forged-signature demo)
  pseudonym.key              32 random bytes, per-event pseudonym HMAC key

Output: $TRIAGE_CERT_DIR (default ~/.triage-guard/certs), OUTSIDE the repo.
Keys are mode 600 on POSIX (on Windows the folder's ACL applies: keep it in your profile).
Test material only: never use it on a real vehicle.

    python make_certs.py            # create what is missing
    python make_certs.py --force    # regenerate everything
"""
from __future__ import annotations

import argparse
import datetime
import glob
import ipaddress
import os
import sys

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
ORG = "TRIAGE-GUARD test"
SERVER_SAN = ("localhost", "127.0.0.1")


def cert_dir() -> str:
    return os.path.expanduser(os.environ.get("TRIAGE_CERT_DIR", "~/.triage-guard/certs"))


def _write(path: str, data: bytes, mode: int) -> None:
    """Create the file with its final mode from the start (no window where a key is world-readable)."""
    if os.path.exists(path):
        os.chmod(path, 0o600)                     # Windows: clear read-only so it can be replaced
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), mode)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.chmod(path, mode)


def _pem_key(key) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


def _pem_pub(key) -> bytes:
    return key.public_key().public_bytes(serialization.Encoding.PEM,
                                         serialization.PublicFormat.SubjectPublicKeyInfo)


def _name(cn: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.ORGANIZATION_NAME, ORG),
                      x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def _load(d: str, name: str):
    with open(os.path.join(d, f"{name}.key"), "rb") as f:
        key = serialization.load_pem_private_key(f.read(), password=None)
    with open(os.path.join(d, f"{name}.crt"), "rb") as f:
        return key, x509.load_pem_x509_certificate(f.read())


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)


def make_ca(d: str, name: str, cn: str) -> bool:
    """Self-signed CA, like `openssl req -x509` with CA:TRUE / keyCertSign,cRLSign."""
    if os.path.exists(os.path.join(d, f"{name}.crt")):
        return False
    key = ec.generate_private_key(ec.SECP256R1())
    now = _now()
    ski = x509.SubjectKeyIdentifier.from_public_key(key.public_key())
    cert = (x509.CertificateBuilder()
            .subject_name(_name(cn)).issuer_name(_name(cn))
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now).not_valid_after(now + datetime.timedelta(days=365))
            .add_extension(ski, critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ski), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=False, content_commitment=False,
                                         key_encipherment=False, data_encipherment=False,
                                         key_agreement=False, key_cert_sign=True, crl_sign=True,
                                         encipher_only=False, decipher_only=False), critical=True)
            .sign(key, hashes.SHA256()))
    _write(os.path.join(d, f"{name}.key"), _pem_key(key), 0o600)
    _write(os.path.join(d, f"{name}.crt"), cert.public_bytes(serialization.Encoding.PEM), 0o644)
    return True


def make_leaf(d: str, name: str, cn: str, ca: str, usage: str, san: tuple[str, ...] = ()) -> bool:
    """Leaf signed by ``ca``, like make_certs.sh: CA:FALSE, digitalSignature, one EKU, optional SAN."""
    if os.path.exists(os.path.join(d, f"{name}.crt")):
        return False
    ca_key, ca_cert = _load(d, ca)
    key = ec.generate_private_key(ec.SECP256R1())
    now = _now()
    serial = x509.random_serial_number()
    eku = {"serverAuth": ExtendedKeyUsageOID.SERVER_AUTH, "clientAuth": ExtendedKeyUsageOID.CLIENT_AUTH}[usage]
    b = (x509.CertificateBuilder()
         .subject_name(_name(cn)).issuer_name(ca_cert.subject)
         .public_key(key.public_key()).serial_number(serial)
         .not_valid_before(now).not_valid_after(now + datetime.timedelta(days=90))
         .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
         .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False,
                                      key_encipherment=False, data_encipherment=False,
                                      key_agreement=False, key_cert_sign=False, crl_sign=False,
                                      encipher_only=False, decipher_only=False), critical=True)
         .add_extension(x509.ExtendedKeyUsage([eku]), critical=False))
    if san:
        names = []
        for s in san:
            try:
                names.append(x509.IPAddress(ipaddress.ip_address(s)))
            except ValueError:
                names.append(x509.DNSName(s))
        b = b.add_extension(x509.SubjectAlternativeName(names), critical=False)
    b = (b.add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
          .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
                         critical=False))
    cert = b.sign(ca_key, hashes.SHA256())
    _write(os.path.join(d, f"{name}.key"), _pem_key(key), 0o600)
    _write(os.path.join(d, f"{name}.crt"), cert.public_bytes(serialization.Encoding.PEM), 0o644)
    _write(os.path.join(d, f"{ca}.srl"), (format(serial, "X") + "\n").encode(), 0o600)
    return True


def make_signing_key(d: str, name: str) -> bool:
    if os.path.exists(os.path.join(d, f"{name}.key")):
        return False
    key = ed25519.Ed25519PrivateKey.generate()
    _write(os.path.join(d, f"{name}.key"), _pem_key(key), 0o600)
    _write(os.path.join(d, f"{name}.pub"), _pem_pub(key), 0o644)
    return True


def verify(d: str, leaf: str, ca: str) -> None:
    """Chain check (the `openssl verify -CAfile ca.crt` step of make_certs.sh)."""
    _, ca_cert = _load(d, ca)
    with open(os.path.join(d, f"{leaf}.crt"), "rb") as f:
        cert = x509.load_pem_x509_certificate(f.read())
    check = getattr(cert, "verify_directly_issued_by", None)   # cryptography >= 40
    if check is not None:
        check(ca_cert)
    elif cert.issuer != ca_cert.subject:
        raise ValueError(f"{leaf}.crt is not issued by {ca}.crt")


def inside_repo(path: str) -> bool:
    p, r = os.path.realpath(path), os.path.realpath(REPO)
    return os.path.normcase(p) == os.path.normcase(r) or \
        os.path.normcase(p).startswith(os.path.normcase(r) + os.sep)


def generate(d: str, force: bool = False) -> str:
    os.makedirs(d, exist_ok=True)
    d = os.path.realpath(d)
    if inside_repo(d):
        raise SystemExit(f"refusing: {d} is inside the repo ({REPO})")
    if force:
        for ext in ("crt", "key", "pub", "csr", "srl", "ext"):
            for f in glob.glob(os.path.join(d, f"*.{ext}")):
                os.chmod(f, 0o600)
                os.remove(f)
    if os.name != "nt":
        os.chmod(d, 0o700)

    make_ca(d, "ca", "TRIAGE-GUARD Test CA")
    make_leaf(d, "server", "localhost", "ca", "serverAuth", SERVER_SAN)
    make_leaf(d, "vehicle", "triage-vehicle", "ca", "clientAuth")
    make_leaf(d, "dashboard", "triage-dashboard", "ca", "clientAuth")
    # Wrong-certificate demo material: a CA the broker and clients do NOT trust.
    make_ca(d, "rogue-ca", "Rogue Test CA")
    make_leaf(d, "rogue-server", "localhost", "rogue-ca", "serverAuth", SERVER_SAN)
    make_leaf(d, "rogue-client", "triage-vehicle", "rogue-ca", "clientAuth")
    # Alert-level keys (signing.py): Ed25519 signature key pair and the per-event pseudonym key.
    make_signing_key(d, "alert_sign")
    make_signing_key(d, "rogue_alert_sign")      # a second key nobody trusts (forged-signature demo)
    if not os.path.exists(os.path.join(d, "pseudonym.key")):
        _write(os.path.join(d, "pseudonym.key"), os.urandom(32), 0o600)

    for c in ("server", "vehicle", "dashboard"):
        verify(d, c, "ca")
    return d


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--force", action="store_true", help="regenerate everything")
    a = ap.parse_args(argv)
    d = generate(cert_dir(), a.force)
    print(f"certificates in {d}:")
    for f in sorted(os.listdir(d)):
        print(f"  {f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
