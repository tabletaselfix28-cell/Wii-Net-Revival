#!/usr/bin/env python3
# Genera las imágenes del estilo "tienda Wii" (fondos, botones redondeados) en ../estatico.
# Opera 9 no soporta border-radius ni sombras, por eso los bordes redondos van en imágenes.
# Requiere Pillow:  pip install pillow
import os
from PIL import Image, ImageDraw, ImageFilter

SALIDA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "estatico")
AZUL = (52, 190, 237)
AZUL_OSC = (25, 150, 205)
GRIS = (201, 211, 216)
X = 4  # supermuestreo para bordes suaves


def degradado(w, h, arriba, abajo):
    im = Image.new("RGB", (w, h))
    d = ImageDraw.Draw(im)
    for y in range(h):
        t = y / max(1, h - 1)
        d.line([(0, y), (w, y)], fill=tuple(int(arriba[i] + (abajo[i] - arriba[i]) * t) for i in range(3)))
    return im


def pastilla(w, h, borde, arriba, abajo, grosor=2, radio=None, sombra=True):
    """Rectángulo redondeado con degradado, fondo transparente."""
    radio = radio if radio is not None else h // 2
    W, H = w * X, h * X
    lienzo = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    if sombra:
        s = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        ImageDraw.Draw(s).rounded_rectangle([X, 3 * X, W - X - 1, H - 1], radius=radio * X, fill=(0, 40, 60, 45))
        lienzo = Image.alpha_composite(lienzo, s.filter(ImageFilter.GaussianBlur(2 * X)))
    mascara = Image.new("L", (W, H), 0)
    ImageDraw.Draw(mascara).rounded_rectangle([X, X, W - X - 1, H - 3 * X], radius=radio * X, fill=255)
    relleno = degradado(W, H, arriba, abajo).convert("RGBA")
    lienzo.paste(relleno, (0, 0), mascara)
    ImageDraw.Draw(lienzo).rounded_rectangle([X, X, W - X - 1, H - 3 * X], radius=radio * X,
                                             outline=borde + (255,), width=grosor * X)
    # brillo superior
    brillo = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(brillo).rounded_rectangle([3 * X, 3 * X, W - 3 * X, (H - 3 * X) // 2], radius=radio * X,
                                             fill=(255, 255, 255, 70))
    lienzo = Image.alpha_composite(lienzo, brillo)
    return lienzo.resize((w, h), Image.LANCZOS)


def sprite(nombre, w, h, normal, encima):
    """Imagen con el estado normal arriba y el estado 'hover' abajo."""
    im = Image.new("RGBA", (w, h * 2), (0, 0, 0, 0))
    im.paste(normal, (0, 0))
    im.paste(encima, (0, h))
    im.save(os.path.join(SALIDA, nombre))


def main():
    os.makedirs(SALIDA, exist_ok=True)
    blanco, celeste = (255, 255, 255), (233, 246, 252)

    # Fondo con rayas horizontales suaves
    f = Image.new("RGB", (8, 6), (255, 255, 255))
    ImageDraw.Draw(f).rectangle([0, 3, 7, 5], fill=(241, 248, 251))
    f.save(os.path.join(SALIDA, "fondo.png"))

    # Barra superior y barra inferior
    cab = degradado(640, 64, (255, 255, 255), (226, 242, 249))
    ImageDraw.Draw(cab).rectangle([0, 60, 639, 63], fill=AZUL)
    cab.save(os.path.join(SALIDA, "cabecera.png"))
    pie = degradado(640, 58, (226, 242, 249), (255, 255, 255))
    ImageDraw.Draw(pie).rectangle([0, 0, 639, 3], fill=AZUL)
    pie.save(os.path.join(SALIDA, "pie.png"))

    # Botones
    sprite("boton-grande.png", 300, 60,
           pastilla(300, 60, GRIS, blanco, celeste), pastilla(300, 60, AZUL, (240, 251, 255), (200, 236, 250), 3))
    sprite("boton.png", 140, 44,
           pastilla(140, 44, GRIS, blanco, celeste), pastilla(140, 44, AZUL, (240, 251, 255), (200, 236, 250), 3))
    sprite("boton-chico.png", 100, 40,
           pastilla(100, 40, GRIS, blanco, celeste), pastilla(100, 40, AZUL, (240, 251, 255), (200, 236, 250), 3))
    sprite("boton-jugar.png", 260, 64,
           pastilla(260, 64, AZUL_OSC, (110, 215, 248), AZUL), pastilla(260, 64, (10, 120, 175), (150, 228, 252), (60, 200, 245), 3))

    # Fichas de juego (tarjetas)
    sprite("ficha.png", 300, 96,
           pastilla(300, 96, GRIS, blanco, (246, 250, 252), radio=14),
           pastilla(300, 96, AZUL, (245, 252, 255), (222, 243, 251), 3, radio=14))
    # Marco del detalle
    pastilla(620, 250, GRIS, blanco, (246, 250, 252), radio=18).save(os.path.join(SALIDA, "panel.png"))
    # Imagen para juegos sin miniatura
    sin = degradado(200, 150, (233, 246, 252), (205, 234, 247)).convert("RGBA")
    marca = pastilla(120, 56, AZUL_OSC, (110, 215, 248), AZUL, sombra=False)
    sin.alpha_composite(marca, (40, 47))
    d = ImageDraw.Draw(sin)
    try:
        from PIL import ImageFont
        fuente = ImageFont.load_default(size=26)
    except Exception:
        fuente = None
    d.text((100, 73), "SWF", fill=(255, 255, 255), anchor="mm", font=fuente)
    sin.convert("RGB").save(os.path.join(SALIDA, "sin-imagen.png"))
    print("Imágenes generadas en", os.path.abspath(SALIDA))


if __name__ == "__main__":
    main()
