"""Almacenamiento de suscripciones y estado.

En Vercel usa Upstash Redis por su API REST (variables KV_REST_API_URL y
KV_REST_API_TOKEN, que crea la integración de Upstash en Vercel, o
UPSTASH_REDIS_REST_URL / UPSTASH_REDIS_REST_TOKEN). Sin esas variables usa un
archivo JSON local, para probar en la PC.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import requests

CLAVE_SUSCRIPCIONES = "granizo:suscripciones"   # hash: id -> JSON
CLAVE_ESTADO = "granizo:estado"                  # string JSON
CLAVE_RESUMEN = "granizo:ultimo_resumen"
CLAVE_HISTORIAL = "granizo:historial"           # hash: clave de ubicación -> JSON con los últimos avisos


class SinAlmacenamiento(RuntimeError):
    pass


class RedisREST:
    def __init__(self, url: str, token: str):
        self.url, self.headers = url.rstrip("/"), {"Authorization": f"Bearer {token}"}

    def _cmd(self, *partes):
        r = requests.post(self.url, json=[str(p) for p in partes], headers=self.headers, timeout=10)
        r.raise_for_status()
        datos = r.json()
        if "error" in datos:
            raise RuntimeError(datos["error"])
        return datos.get("result")

    def get(self, clave):
        return self._cmd("GET", clave)

    def set(self, clave, valor):
        self._cmd("SET", clave, valor)

    def hset(self, clave, campo, valor):
        self._cmd("HSET", clave, campo, valor)

    def tomar_candado(self, clave, segundos: int) -> bool:
        return self._cmd("SET", clave, "1", "NX", "EX", segundos) == "OK"

    def soltar_candado(self, clave):
        self._cmd("DEL", clave)

    def hdel(self, clave, campo) -> int:
        return int(self._cmd("HDEL", clave, campo) or 0)

    def hget(self, clave, campo):
        return self._cmd("HGET", clave, campo)

    def hlen(self, clave) -> int:
        return int(self._cmd("HLEN", clave) or 0)

    def hgetall(self, clave) -> dict:
        plano = self._cmd("HGETALL", clave) or []
        return dict(zip(plano[0::2], plano[1::2]))

    def hkeys(self, clave) -> list:
        return self._cmd("HKEYS", clave) or []

    def incr(self, clave, segundos: int) -> int:
        """Incrementa un contador; la primera vez le pone vencimiento."""
        n = int(self._cmd("INCR", clave))
        if n == 1:
            self._cmd("EXPIRE", clave, segundos)
        return n


class ArchivoLocal:
    """Mismo contrato que RedisREST, guardado en un JSON (solo para desarrollo)."""

    def __init__(self, ruta: Path):
        self.ruta, self._lock = ruta, threading.Lock()

    def _leer(self) -> dict:
        try:
            return json.loads(self.ruta.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def _escribir(self, datos):
        self.ruta.parent.mkdir(parents=True, exist_ok=True)
        self.ruta.write_text(json.dumps(datos, indent=2), encoding="utf-8")

    def get(self, clave):
        d = self._leer()
        if d.get("_vence", {}).get(clave, float("inf")) < time.time():
            return None
        return d.get(clave)

    def set(self, clave, valor):
        with self._lock:
            d = self._leer()
            d[clave] = valor
            self._escribir(d)

    def hset(self, clave, campo, valor):
        with self._lock:
            d = self._leer()
            d.setdefault(clave, {})[campo] = valor
            self._escribir(d)

    def tomar_candado(self, clave, segundos: int) -> bool:
        return True

    def soltar_candado(self, clave):
        pass

    def hdel(self, clave, campo) -> int:
        with self._lock:
            d = self._leer()
            existia = d.get(clave, {}).pop(campo, None) is not None
            self._escribir(d)
            return int(existia)

    def hget(self, clave, campo):
        return self._leer().get(clave, {}).get(campo)

    def hlen(self, clave) -> int:
        return len(self._leer().get(clave, {}))

    def hgetall(self, clave) -> dict:
        return self._leer().get(clave, {})

    def hkeys(self, clave) -> list:
        return list(self._leer().get(clave, {}))

    def incr(self, clave, segundos: int) -> int:
        with self._lock:
            d = self._leer()
            vence = d.setdefault("_vence", {})
            if vence.get(clave, 0) < time.time():
                d[clave], vence[clave] = 0, time.time() + segundos
            d[clave] += 1
            self._escribir(d)
            return d[clave]

def conectar():
    url = os.environ.get("KV_REST_API_URL") or os.environ.get("UPSTASH_REDIS_REST_URL")
    token = os.environ.get("KV_REST_API_TOKEN") or os.environ.get("UPSTASH_REDIS_REST_TOKEN")
    if url and token:
        return RedisREST(url, token)
    if os.environ.get("VERCEL"):
        # En Vercel el disco no persiste: sin Redis no hay dónde guardar
        raise SinAlmacenamiento("Falta conectar Upstash Redis al proyecto (KV_REST_API_URL / KV_REST_API_TOKEN).")
    return ArchivoLocal(Path(os.environ.get("ARCHIVO_DATOS_LOCAL", "estado/datos_locales.json")))
