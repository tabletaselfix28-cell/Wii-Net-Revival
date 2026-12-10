#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Convierte un MP3 en un SWF que reproduce la música en bucle (para la Wii).

El Opera de la Wii no tiene <audio>, pero su Flash Lite sí reproduce MP3
guardado dentro de un SWF. Este script arma ese SWF a mano (Flash 8, sin
ActionScript complicado): DefineSound + StartSound con repetición infinita.

Uso:
    python mp3_a_swf.py mi_cancion.mp3            -> crea ../estatico/musica.swf
    python mp3_a_swf.py mi_cancion.mp3 salida.swf

Requisitos del MP3: frecuencia de 11025, 22050 o 44100 Hz.
Recomendado para la Wii: mono, 22050 Hz, 64 kbps, menos de 1 MB. Con ffmpeg:
    ffmpeg -i original.mp3 -ac 1 -ar 22050 -b:a 64k mi_cancion.mp3
"""
import os
import struct
import sys

BITRATES_V1 = [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320]
BITRATES_V2 = [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160]
FRECUENCIAS = {3: [44100, 48000, 32000], 2: [22050, 24000, 16000], 0: [11025, 12000, 8000]}
CODIGO_FREC = {11025: 1, 22050: 2, 44100: 3}


def leer_mp3(datos):
    """Devuelve (frames_mp3, frecuencia, estereo, muestras_totales)."""
    i = 0
    if datos[:3] == b"ID3":  # saltar etiqueta ID3v2
        tam = (datos[6] << 21) | (datos[7] << 14) | (datos[8] << 7) | datos[9]
        i = 10 + tam
    frames, frec, estereo, muestras = bytearray(), None, False, 0
    primero = True
    while i + 4 <= len(datos):
        if datos[i:i + 3] == b"TAG":
            break
        h = struct.unpack(">I", datos[i:i + 4])[0]
        if (h >> 21) & 0x7FF != 0x7FF:
            i += 1
            continue
        version = (h >> 19) & 3        # 3=MPEG1, 2=MPEG2, 0=MPEG2.5
        capa = (h >> 17) & 3           # 1=Layer III
        ibr = (h >> 12) & 0xF
        ifr = (h >> 10) & 3
        relleno = (h >> 9) & 1
        modo = (h >> 6) & 3
        if version == 1 or capa != 1 or ibr in (0, 15) or ifr == 3:
            i += 1
            continue
        br = (BITRATES_V1 if version == 3 else BITRATES_V2)[ibr] * 1000
        sr = FRECUENCIAS[version][ifr]
        por_frame = 1152 if version == 3 else 576
        largo = (144 if version == 3 else 72) * br // sr + relleno
        frame = datos[i:i + largo]
        if len(frame) < largo:
            break
        if primero and (b"Xing" in frame[:64] or b"Info" in frame[:64]):
            primero = False          # frame de información (silencio): se omite
            i += largo
            continue
        primero = False
        if frec is None:
            frec, estereo = sr, modo != 3
        elif sr != frec:
            raise ValueError("El MP3 cambia de frecuencia a mitad del archivo.")
        frames += frame
        muestras += por_frame
        i += largo
    if not frames:
        raise ValueError("No se encontraron frames MP3 válidos.")
    if frec not in CODIGO_FREC:
        raise ValueError("Frecuencia %d Hz no soportada por Flash. Usa 11025, 22050 o 44100 Hz." % frec)
    return bytes(frames), frec, estereo, muestras


def etiqueta(codigo, cuerpo):
    if len(cuerpo) < 63:
        return struct.pack("<H", (codigo << 6) | len(cuerpo)) + cuerpo
    return struct.pack("<HI", (codigo << 6) | 0x3F, len(cuerpo)) + cuerpo


def crear_swf(mp3, frec, estereo, muestras):
    # RECT de 1x1 px (20 twips): nbits=6 -> 5 + 4*6 = 29 bits -> 4 bytes
    bits = "00110" + format(0, "06b") + format(20, "06b") + format(0, "06b") + format(20, "06b")
    bits += "0" * (32 - len(bits))
    rect = int(bits, 2).to_bytes(4, "big")
    cuerpo = rect + struct.pack("<HH", 12 << 8, 1)              # 12 fps, 1 frame

    cuerpo += etiqueta(9, b"\x00\x00\x00")                       # SetBackgroundColor negro
    banderas = (2 << 4) | (CODIGO_FREC[frec] << 2) | (1 << 1) | (1 if estereo else 0)
    cuerpo += etiqueta(14, struct.pack("<HBI", 1, banderas, muestras) + struct.pack("<h", 0) + mp3)
    # StartSound: id 1, SyncNoMultiple (0x10) + HasLoops (0x04), 65535 repeticiones
    cuerpo += etiqueta(15, struct.pack("<HBH", 1, 0x14, 65535))
    cuerpo += etiqueta(12, b"\x07\x00")                          # DoAction: stop()
    cuerpo += etiqueta(1, b"")                                   # ShowFrame
    cuerpo += etiqueta(0, b"")                                   # End
    return b"FWS" + bytes([8]) + struct.pack("<I", 8 + len(cuerpo)) + cuerpo


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    entrada = sys.argv[1]
    salida = sys.argv[2] if len(sys.argv) > 2 else os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "estatico", "musica.swf")
    with open(entrada, "rb") as f:
        mp3, frec, estereo, muestras = leer_mp3(f.read())
    swf = crear_swf(mp3, frec, estereo, muestras)
    with open(salida, "wb") as f:
        f.write(swf)
    print("Listo: %s  (%d Hz, %s, %.1f s, %d KB)" % (
        os.path.abspath(salida), frec, "estéreo" if estereo else "mono", muestras / float(frec), len(swf) // 1024))
    if len(swf) > 1024 * 1024:
        print("Aviso: pesa más de 1 MB; en la Wii conviene algo más ligero (mono, 22050 Hz, 64 kbps).")


if __name__ == "__main__":
    main()
