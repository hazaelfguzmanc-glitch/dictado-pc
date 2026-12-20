#!/usr/bin/env python3
"""Servidor de dictado: SOLO voz. El telefono manda audio, la PC escribe.

Es la version recortada de `dictado-remoto` (que ademas tiene bot de Telegram y
la web): aca estan los endpoints que usa la APK (dictado, capturas/escaneo) y el
aviso por UDP que la hace aparecer sola en el selector de servidores del
telefono. Sin escaneo, la captura de pantalla fallaria al elegir esta PC.

    /api/salud        "¿quien dicta aca?" (nombre del equipo + modelo)
    /api/parcial      ultima palabra mientras se graba (detecta "enviar")
    /api/transcribir  transcribe y pega en la ventana enfocada de la PC
    /api/escanear     recibe el PDF del telefono (foto o captura), lo guarda en
                      JPEG y lo pega
    /api/escaneos     los ultimos escaneos recibidos (.jpg; los .pdf viejos)

El motor (faster-whisper large-v3 en la GPU, prompt de estilo, hotwords y guarda
de eco) es el mismo archivo `motor.py` de `dictado-remoto`: no hay dos motores
distintos en la casa. Ver `sincronizar-motor.sh`.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import threading
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import JSONResponse

from escaner import (
    DESTINOS,
    copiar_al_portapapeles,
    destinos as destinos_escaneo,
    guardar as guardar_escaneo,
    notificar as notificar_escaneo,
    pegar_en_pc,
    ultimos as escaneos_ultimos,
)
from motor import AUDIO_DIR, IDIOMA, AudioInvalido, es_orden, motor

VERSION = "1.1"

# 🛡️ EL NOMBRE ES LO QUE MUESTRA EL SELECTOR DEL TELEFONO. Por defecto el
# hostname; se puede fijar con DICTADO_EQUIPO (por ejemplo "LinuxWork").
EQUIPO = os.environ.get("DICTADO_EQUIPO") or socket.gethostname()
PUERTO = int(os.environ.get("DICTADO_PUERTO", "8099"))

app = FastAPI(title="Dictado (PC)")


def _beacon() -> None:
    """Contesta "¿quién dicta por acá?" en UDP :8099.

    🛡️ ES LO QUE HACE QUE LA PC APAREZCA SOLA EN LA APK: el telefono manda
    `DICTADO?` al broadcast de la red y cada servidor contesta su nombre y su
    puerto. Sin esto habría que escribir la IP a mano en el telefono.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("0.0.0.0", 8099))
    except OSError as exc:
        print(f"[beacon] no pude escuchar UDP 8099: {exc}", flush=True)
        return
    respuesta = json.dumps({"equipo": EQUIPO, "puerto": PUERTO}, ensure_ascii=False).encode()
    print(f"[beacon] escuchando en UDP 8099 como {EQUIPO}", flush=True)
    while True:
        try:
            datos, origen = sock.recvfrom(64)
        except OSError:
            continue
        if datos.strip().upper() != b"DICTADO?":
            continue
        try:
            sock.sendto(respuesta, origen)
        except OSError:
            pass


@app.on_event("startup")
def _arranque() -> None:
    motor.cargar_en_hilo()
    # Suelta la VRAM tras N minutos sin dictar (ver motor.py).
    motor.vigilar_inactividad()
    threading.Thread(target=_beacon, daemon=True).start()


@app.get("/api/salud")
def salud() -> dict:
    """Lo que consulta el selector del teléfono: nombre del equipo y modelo."""
    return {
        # ok = el servidor contesta, NO que el modelo esté en VRAM: si el
        # vigilante lo soltó por inactividad, la APK marcaba la PC "No responde"
        # y no dejaba elegirla. El estado real del modelo va en `descargado`.
        "ok": True,
        "equipo": EQUIPO,
        "puerto": PUERTO,
        "version": VERSION,
        "idioma": IDIOMA,
        **motor.estado,
    }


@app.post("/api/parcial")
async def parcial(audio: UploadFile = File(...), idioma: str = Form(IDIOMA)) -> dict:
    """Transcripción rápida SIN efectos (la app la manda cada 1,4 s al grabar)."""
    marca = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    crudo = AUDIO_DIR / f"{marca}-parcial.aac"
    with crudo.open("wb") as fh:
        shutil.copyfileobj(audio.file, fh)
    if crudo.stat().st_size == 0:
        crudo.unlink(missing_ok=True)
        raise HTTPException(400, "audio vacio")
    try:
        texto = motor.texto_rapido(crudo, idioma=idioma)
    except AudioInvalido:
        texto = ""
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc
    finally:
        crudo.unlink(missing_ok=True)
        crudo.with_suffix(".wav").unlink(missing_ok=True)
    return {"texto": texto, "orden": es_orden(texto)}


@app.get("/api/destinos")
def destinos() -> dict:
    """Carpetas locales que la app muestra antes de escanear."""
    return {"items": destinos_escaneo()}


@app.post("/api/escanear")
async def escanear(
    pdf: UploadFile = File(...),
    pegar: bool = Form(True),
    origen: str = Form("movil"),
    destino: str = Form("escaneos"),
) -> JSONResponse:
    """Guarda el archivo que manda el teléfono, lo copia y lo pega en la PC.

    🛡️ ES EL MISMO ENDPOINT QUE USA LA PESTAÑA ESCANEAR Y EL AVISO DE CAPTURAS
    DEL APK: si la PC elegida en el selector no lo tiene, "Enviar a la PC" de una
    captura falla con 404. Por eso este servidor, aunque sea "solo dictado",
    también recibe imágenes: se guardan en `~/Escaneos` **en JPEG** (el PDF que
    llega se rasteriza con poppler, ver `escaner.py`), quedan en el portapapeles
    como archivo y se pegan con Ctrl+V en la ventana enfocada.

    🛡️ [2026-12-16] Con `destino=facturas` (o `gastos`) el PDF se guarda tal
    cual en la carpeta local de `~/Scans and Captures` y NO se toca el
    portapapeles ni la ventana enfocada: es archivar, no pegar.
    """
    clave = (destino or "escaneos").strip().lower()
    if clave not in DESTINOS:
        raise HTTPException(400, f"destino desconocido: {destino}")
    try:
        archivo = guardar_escaneo(pdf.file, origen=origen, destino=clave)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    info = DESTINOS[clave]
    pegar_aqui = bool(info["pegar"])
    copiado = False
    pegado = False
    if pegar_aqui:
        copiado = copiar_al_portapapeles(archivo)
        pegado = bool(copiado and pegar and pegar_en_pc())
        notificar_escaneo(archivo, pegado)
    else:
        notificar_escaneo(archivo, False, f"guardado en {info['nombre']}")
    return JSONResponse(
        {
            "ok": True,
            "archivo": str(archivo),
            "nombre": archivo.name,
            "carpeta": str(archivo.parent),
            "bytes": archivo.stat().st_size,
            "copiado": copiado,
            "pegado": pegado,
            "destino": clave,
            "destino_nombre": info["nombre"],
        }
    )


@app.get("/api/escaneos")
def escaneos(n: int = 20) -> dict:
    """Los últimos escaneos recibidos (los lee el agente y el propio teléfono)."""
    return {"items": escaneos_ultimos(n)}


@app.post("/api/transcribir")
async def transcribir(
    audio: UploadFile = File(...),
    escribir: bool = Form(False),
    idioma: str = Form(IDIOMA),
    origen: str = Form("telefono"),
    # Aviso de escritorio apagado por defecto: el dictado del teléfono no suena en la PC.
    notificar: bool = Form(False),
    principal: bool = Form(True),
) -> JSONResponse:
    """Transcribe y, si `escribir=true`, lo pega en la ventana enfocada."""
    marca = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    sufijo = Path(audio.filename or "audio").suffix or ".bin"
    crudo = AUDIO_DIR / f"{marca}-crudo{sufijo}"
    with crudo.open("wb") as fh:
        shutil.copyfileobj(audio.file, fh)
    if crudo.stat().st_size == 0:
        crudo.unlink(missing_ok=True)
        raise HTTPException(400, "audio vacio")

    try:
        resultado = motor.transcribir(crudo, idioma=idioma, origen_etiqueta=origen,
                                      notificar=notificar, principal=principal)
    except AudioInvalido as exc:
        raise HTTPException(400, f"audio no reconocido: {exc}") from exc
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc

    resultado["escrito_en_pc"] = (
        motor.escribir_en_pc(resultado["texto"])
        if escribir and resultado.get("hay_voz")
        else False
    )
    return JSONResponse(resultado)
