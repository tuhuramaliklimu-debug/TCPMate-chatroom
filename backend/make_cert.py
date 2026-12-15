"""Make a self-signed TLS certificate for HTTPS/WSS:  python make_cert.py

Writes cert.pem (public, sent to every browser) and key.pem (PRIVATE: never share it)
next to this file. server.py uses them automatically when both exist.
Run it again if this PC gets a new IP address on the Wi-Fi.
"""
import datetime
import ipaddress
import socket
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

HERE = Path(__file__).resolve().parent


def lan_ips():
    """This PC's IPv4 addresses (the ones phones type in the address bar)."""
    ips = {"127.0.0.1"}
    try:
        ips.update(socket.gethostbyname_ex(socket.gethostname())[2])
    except OSError:
        pass
    try:   # the address used to reach the network (UDP connect sends no packet)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            ips.add(s.getsockname()[0])
    except OSError:
        pass
    return sorted(ips)


def make_cert(folder, ips):
    key = ec.generate_private_key(ec.SECP256R1())          # small, fast, modern key
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "TCPMate")])
    now = datetime.datetime.now(datetime.timezone.utc)
    # browsers check the address against this list (Subject Alternative Name), not the common name
    san = [x509.DNSName("localhost")] + [x509.IPAddress(ipaddress.ip_address(ip)) for ip in ips]
    cert = (x509.CertificateBuilder()
            .subject_name(name).issuer_name(name)           # self-signed: issuer = subject
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=365))
            .add_extension(x509.SubjectAlternativeName(san), critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(key, hashes.SHA256()))
    folder = Path(folder)
    (folder / "cert.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (folder / "key.pem").write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                                       serialization.PrivateFormat.PKCS8,
                                                       serialization.NoEncryption()))


if __name__ == "__main__":
    ips = lan_ips()
    make_cert(HERE, ips)
    print("Made cert.pem and key.pem for:", ", ".join(["localhost"] + ips))
    print("Restart the server, then open https://<this-PC-IP>:8765")
