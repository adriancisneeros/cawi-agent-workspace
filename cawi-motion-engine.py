#!/usr/bin/env python3
"""CAWI Estudio de Motion — motor de render (Gema 2).

Recibe una configuracion JSON y produce un video vertical 720x1280 MP4.
Escenas: contador con anillo (opcional), titulo+subtitulo, 3 frases, cierre CAWI.
Fotos: cfg["fotos"] = [rutas]; la escena i usa fotos[i % n] como fondo
(recorte cover, zoom Ken Burns suave, veladura oscura para que el texto se lea).
Audio: cama instrumental CAWI, cortada con fade a la duracion del video.
"""
import json, math, os, subprocess, sys, tempfile
from PIL import Image, ImageDraw, ImageFont

W, H, FPS = 720, 1280, 24
ZOOM_MAX = 1.06
SCRIM = 0.42  # fraccion de negro sobre la foto para legibilidad

PALETAS = {
    "negro-dorado":   {"bg": (10, 10, 9),    "texto": (255, 255, 255), "acento": (232, 196, 90),  "anillo": (60, 200, 160)},
    "esmeralda":      {"bg": (6, 26, 20),    "texto": (240, 255, 248), "acento": (90, 220, 175),  "anillo": (232, 196, 90)},
    "blanco":         {"bg": (245, 243, 240),"texto": (20, 18, 18),    "acento": (176, 132, 40),  "anillo": (30, 140, 110)},
}
# Sobre fotos el texto siempre va claro (la veladura oscurece la foto).
PAL_FOTO = {"texto": (245, 242, 234), "acento": (232, 196, 90), "anillo": (90, 220, 175)}

FONT_SERIF = "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf"
FONT_SANS = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
FONT_SANS_R = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"

def fuente(path, size):
    return ImageFont.truetype(path, size)

def centro(draw, y, texto, font, fill):
    bbox = draw.textbbox((0, 0), texto, font=font)
    w = bbox[2] - bbox[0]
    draw.text(((W - w) / 2, y), texto, font=font, fill=fill)

def envuelve(draw, texto, font, max_w):
    palabras, lineas, actual = texto.split(), [], ""
    for p in palabras:
        prueba = (actual + " " + p).strip()
        if draw.textbbox((0, 0), prueba, font=font)[2] <= max_w:
            actual = prueba
        else:
            if actual: lineas.append(actual)
            actual = p
    if actual: lineas.append(actual)
    return lineas

def estrellas(draw, seed_t, pal):
    # campo de estrellas deterministico con parpadeo
    for i in range(60):
        x = (i * 137 + 53) % W
        y = (i * 211 + 97) % H
        brillo = 0.4 + 0.6 * abs(math.sin(seed_t * 0.7 + i))
        c = tuple(int(min(255, ch * brillo + 40)) for ch in pal["texto"])
        r = 1 + (i % 2)
        draw.ellipse([x - r, y - r, x + r, y + r], fill=c)

def prepara_foto(path):
    """Abre la foto y la deja en escala cover*ZOOM_MAX para todos los zooms."""
    im = Image.open(path).convert("RGB")
    w, h = im.size
    s = max(W / w, H / h) * ZOOM_MAX
    return im.resize((int(w * s) + 1, int(h * s) + 1), Image.LANCZOS)

def fondo_foto(im_big, prog):
    """Recorte cover centrado con zoom Ken Burns de 1 a ZOOM_MAX + veladura."""
    z = 1 + (ZOOM_MAX - 1) * prog
    bw, bh = im_big.size
    cw, ch = int(W * ZOOM_MAX / z), int(H * ZOOM_MAX / z)
    x = (bw - cw) // 2
    y = (bh - ch) // 2
    img = im_big.crop((x, y, x + cw, y + ch)).resize((W, H), Image.LANCZOS)
    negro = Image.new("RGB", (W, H), (0, 0, 0))
    return Image.blend(img, negro, SCRIM)

def escena_contador(draw, pal, numero, etiqueta, progreso):
    # progreso 0..1: el numero sube de 0 a numero, el anillo se enciende
    valor = int(round(numero * min(1.0, progreso * 1.15)))
    cx, cy, radio = W / 2, 480, 300
    n_marks = max(1, numero)
    for i in range(n_marks):
        ang = -math.pi / 2 + 2 * math.pi * i / n_marks
        encendida = i < valor
        col = pal["anillo"] if encendida else tuple(int(c * 0.35) for c in pal["anillo"])
        x1 = cx + (radio - 16) * math.cos(ang); y1 = cy + (radio - 16) * math.sin(ang)
        x2 = cx + (radio + 16) * math.cos(ang); y2 = cy + (radio + 16) * math.sin(ang)
        draw.line([x1, y1, x2, y2], fill=col, width=5)
    centro(draw, cy - 110, str(valor), fuente(FONT_SERIF, 220), pal["acento"])
    # etiqueta auto-ajustada al ancho
    tam = 52
    while tam > 28:
        f = fuente(FONT_SANS, tam)
        if draw.textbbox((0, 0), etiqueta, font=f)[2] <= W - 140:
            break
        tam -= 2
    centro(draw, 840, etiqueta, fuente(FONT_SANS, tam), pal["texto"])

def escena_texto(draw, pal, texto, tam_inicial=64, serif=True, linea_chica=None):
    # envuelve y renderiza con la MISMA fuente; reduce hasta que quepa
    path = FONT_SERIF if serif else FONT_SANS
    tam = tam_inicial
    while True:
        f = fuente(path, tam)
        lineas = envuelve(draw, texto, f, W - 140)
        ancho_max = max((draw.textbbox((0, 0), ln, font=f)[2] for ln in lineas), default=0)
        if ancho_max <= W - 140 or tam <= 30:
            break
        tam -= 2
    alto = len(lineas) * int(tam * 1.35)
    y = max(200, 520 - alto // 2)
    for ln in lineas:
        centro(draw, y, ln, f, pal["acento"])
        y += int(tam * 1.35)
    if linea_chica:
        y += 30
        f2 = fuente(FONT_SANS_R, 40)
        for ln in envuelve(draw, linea_chica, f2, W - 160):
            centro(draw, y, ln, f2, pal["texto"])
            y += 54

def render(config_path, out_path, audio_path=None):
    with open(config_path) as f:
        cfg = json.load(f)
    pal = PALETAS[cfg.get("paleta", "negro-dorado")]
    ritmo = max(2, min(6, float(cfg.get("ritmo", 3.5))))
    usa_contador = bool(cfg.get("contador", {}).get("activo", False))
    numero = max(1, min(99, int(cfg.get("contador", {}).get("numero", 77))))
    etiqueta = cfg.get("contador", {}).get("etiqueta", "semanas probando IA")
    titulo = cfg.get("titulo", "Sin titulo")
    subtitulo = cfg.get("subtitulo", "")
    frases = [f for f in cfg.get("frases", []) if f.strip()][:3] or ["(frase pendiente)"]
    fotos = [p for p in cfg.get("fotos", []) if isinstance(p, str) and os.path.exists(p)]
    fondos = [prepara_foto(p) for p in fotos]

    escenas = []
    if usa_contador:
        escenas.append(("contador", ritmo * 1.6))
    escenas.append(("titulo", ritmo))
    for fr in frases:
        escenas.append(("frase", ritmo, fr))
    escenas.append(("cierre", ritmo))

    total_frames = int(sum(e[1] for e in escenas) * FPS)
    with tempfile.TemporaryDirectory() as td:
        n = 0
        for si, esc in enumerate(escenas):
            kind, dur = esc[0], esc[1]
            frames = int(dur * FPS)
            for i in range(frames):
                prog = i / max(1, frames - 1)
                if fondos:
                    img = fondo_foto(fondos[si % len(fondos)], prog)
                    d = ImageDraw.Draw(img)
                    pal_esc = {"acento": PAL_FOTO["acento"], "anillo": PAL_FOTO["anillo"], "texto": PAL_FOTO["texto"]}
                else:
                    img = Image.new("RGB", (W, H), pal["bg"])
                    d = ImageDraw.Draw(img)
                    estrellas(d, n / FPS, pal)
                    pal_esc = pal
                if kind == "contador":
                    escena_contador(d, pal_esc, numero, etiqueta, prog)
                elif kind == "titulo":
                    escena_texto(d, pal_esc, titulo, 64, True, subtitulo or None)
                elif kind == "frase":
                    escena_texto(d, pal_esc, esc[2], 48, False)
                elif kind == "cierre":
                    escena_texto(d, pal_esc, "Intención primero, herramientas después.", 56, True, "#CAWI #CAWI369 #CreatingAllWithIntention")
                img.save(os.path.join(td, f"f{n:05d}.png"))
                n += 1
        dur_total = total_frames / FPS
        cmd = ["ffmpeg", "-loglevel", "error", "-y", "-framerate", str(FPS), "-i", os.path.join(td, "f%05d.png")]
        if audio_path and os.path.exists(audio_path):
            cmd += ["-stream_loop", "-1", "-i", audio_path,
                    "-af", f"afade=t=out:st={max(0, dur_total - 1.2):.2f}:d=1.2",
                    "-t", f"{dur_total:.3f}", "-c:a", "aac", "-b:a", "128k", "-shortest"]
        cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", str(FPS), out_path]
        subprocess.run(cmd, check=True)
    return dur_total

if __name__ == "__main__":
    cfg, out = sys.argv[1], sys.argv[2]
    audio = sys.argv[3] if len(sys.argv) > 3 else None
    d = render(cfg, out, audio)
    print(f"OK {out} {d:.2f}s")
