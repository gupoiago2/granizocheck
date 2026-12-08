"""Web Push mínimo (RFC 8030, 8291 y 8292) con `cryptography`.

Se implementa acá en vez de usar pywebpush porque su dependencia http-ece no
siempre compila. Cifra con aes128gcm y firma con VAPID (ES256).

Variables de entorno:
  VAPID_PRIVATE_KEY  clave privada P-256 (32 bytes en base64url)
  VAPID_PUBLIC_KEY   clave pública sin comprimir (65 bytes en base64url)
  VAPID_SUBJECT      contacto del remitente: https://... o mailto:...
"""
from __future__ import annotations

import base64
import json
import os
import struct
import time
from urllib.parse import urlparse

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

# Solo se envía a los servicios de push de los navegadores (evita usar el servidor
# para pegarle a direcciones arbitrarias).
HOSTS_PERMITIDOS = ("fcm.googleapis.com", "android.googleapis.com", "updates.push.services.mozilla.com",
                    "web.push.apple.com", "notify.windows.com", "push.apple.com")


def b64u(datos: bytes) -> str:
    return base64.urlsafe_b64encode(datos).rstrip(b"=").decode()


def desde_b64u(texto: str) -> bytes:
    return base64.urlsafe_b64decode(texto + "=" * (-len(texto) % 4))


def _publica_cruda(clave: ec.EllipticCurvePublicKey) -> bytes:
    return clave.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def generar_claves() -> tuple[str, str]:
    privada = ec.generate_private_key(ec.SECP256R1())
    d = privada.private_numbers().private_value.to_bytes(32, "big")
    return b64u(d), b64u(_publica_cruda(privada.public_key()))


def _hkdf(salt: bytes, ikm: bytes, info: bytes, largo: int) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=largo, salt=salt, info=info).derive(ikm)


def cifrar(mensaje: bytes, p256dh: str, auth: str, salt: bytes | None = None,
           efimera: ec.EllipticCurvePrivateKey | None = None) -> bytes:
    """Cuerpo aes128gcm de RFC 8291 (un solo registro)."""
    ua_pub_bytes = desde_b64u(p256dh)
    ua_pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_pub_bytes)
    secreto_auth = desde_b64u(auth)
    efimera = efimera or ec.generate_private_key(ec.SECP256R1())
    as_pub_bytes = _publica_cruda(efimera.public_key())
    ecdh = efimera.exchange(ec.ECDH(), ua_pub)
    ikm = _hkdf(secreto_auth, ecdh, b"WebPush: info\x00" + ua_pub_bytes + as_pub_bytes, 32)
    salt = salt or os.urandom(16)
    cek = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    cifrado = AESGCM(cek).encrypt(nonce, mensaje + b"\x02", None)
    return salt + struct.pack("!IB", 4096, len(as_pub_bytes)) + as_pub_bytes + cifrado


def _vapid(endpoint: str, privada_b64: str, sujeto: str) -> str:
    u = urlparse(endpoint)
    cab = b64u(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
    cuerpo = b64u(json.dumps({"aud": f"{u.scheme}://{u.netloc}", "exp": int(time.time()) + 12 * 3600,
                              "sub": sujeto}, separators=(",", ":")).encode())
    d = int.from_bytes(desde_b64u(privada_b64), "big")
    privada = ec.derive_private_key(d, ec.SECP256R1())
    r, s = decode_dss_signature(privada.sign(f"{cab}.{cuerpo}".encode(), ec.ECDSA(hashes.SHA256())))
    return f"{cab}.{cuerpo}.{b64u(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"


def suscripcion_valida(sub) -> bool:
    try:
        u = urlparse(sub["endpoint"])
        host_ok = any(u.hostname == h or u.hostname.endswith("." + h) for h in HOSTS_PERMITIDOS)
        return (u.scheme == "https" and host_ok and len(sub["endpoint"]) < 1000
                and len(desde_b64u(sub["keys"]["p256dh"])) == 65 and len(desde_b64u(sub["keys"]["auth"])) == 16)
    except Exception:
        return False


def configurado() -> bool:
    return bool(os.environ.get("VAPID_PRIVATE_KEY") and os.environ.get("VAPID_PUBLIC_KEY"))


class SuscripcionVencida(Exception):
    """El navegador revocó la suscripción (404/410): hay que borrarla."""


def enviar(sub: dict, datos: dict, urgente: bool = False, ttl: int = 1800) -> bool:
    if not configurado() or not suscripcion_valida(sub):
        return False
    cuerpo = cifrar(json.dumps(datos, ensure_ascii=False).encode()[:3000],
                    sub["keys"]["p256dh"], sub["keys"]["auth"])
    jwt = _vapid(sub["endpoint"], os.environ["VAPID_PRIVATE_KEY"],
                 os.environ.get("VAPID_SUBJECT", "https://granizocheck.vercel.app"))
    r = requests.post(sub["endpoint"], data=cuerpo, timeout=15, headers={
        "Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream", "TTL": str(ttl),
        "Urgency": "high" if urgente else "normal",
        "Authorization": f"vapid t={jwt}, k={os.environ['VAPID_PUBLIC_KEY']}"})
    if r.status_code in (404, 410):
        raise SuscripcionVencida()
    return 200 <= r.status_code < 300
