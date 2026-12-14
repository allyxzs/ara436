#!/usr/bin/env python3
"""Gera assets/print.png e assets/demo.gif (820×460, Pillow).

Desenha a casa de máquinas do ARA 436 com os valores reais da demo:
placa de latão, tubulações com flanges, manômetros e gotas de vazamento.
"""
import math
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from PIL import Image, ImageDraw, ImageFont

from ara436 import relatorio_demo

RAIZ = Path(__file__).resolve().parent.parent
LARG, ALT = 820, 460
FERRO = (32, 38, 42)
LATAO = (201, 162, 39)
LATAO_CLARO = (240, 217, 140)
COBRE = (184, 115, 51)
AGUA = (79, 163, 196)
VERMELHO = (193, 85, 59)
PAPEL = (232, 226, 210)
FRACO = (169, 178, 181)


def fonte(tamanho, negrito=False, serif=False):
    if serif:
        nome = "DejaVuSerif-Bold.ttf" if negrito else "DejaVuSerif.ttf"
    else:
        nome = "DejaVuSansMono-Bold.ttf" if negrito else "DejaVuSansMono.ttf"
    return ImageFont.truetype(f"/usr/share/fonts/truetype/dejavu/{nome}", tamanho)


def manometro(d, cx, cy, raio, valor):
    d.ellipse([cx - raio, cy - raio, cx + raio, cy + raio],
              fill=(20, 24, 27), outline=LATAO, width=4)
    r2 = raio - 7
    d.ellipse([cx - r2, cy - r2, cx + r2, cy + r2], fill=(239, 230, 204))
    for v in range(0, 101, 20):
        a = math.radians(-120 + 240 * v / 100)
        d.line([cx + (r2 - 8) * math.sin(a), cy - (r2 - 8) * math.cos(a),
                cx + r2 * math.sin(a), cy - r2 * math.cos(a)],
               fill=(138, 109, 59), width=2)
    a = math.radians(-120 + 240 * valor / 100)
    d.line([cx, cy, cx + (r2 - 6) * math.sin(a), cy - (r2 - 6) * math.cos(a)],
           fill=VERMELHO, width=4)
    d.ellipse([cx - 5, cy - 5, cx + 5, cy + 5], fill=(107, 86, 54))
    texto = str(valor)
    f = fonte(15, negrito=True)
    d.text((cx - d.textlength(texto, font=f) / 2, cy + raio - 24), texto,
           font=f, fill=(51, 39, 15))


def volante(d, cx, cy, raio, giro):
    d.ellipse([cx - raio, cy - raio, cx + raio, cy + raio],
              outline=VERMELHO, width=6)
    for i in range(6):
        a = giro + i * math.pi / 3
        d.line([cx, cy, cx + raio * math.cos(a), cy + raio * math.sin(a)],
               fill=VERMELHO, width=4)
    d.ellipse([cx - 6, cy - 6, cx + 6, cy + 6], fill=(107, 86, 54))


def quadro(rel, progresso=1.0, giro=0.0, queda=0):
    img = Image.new("RGB", (LARG, ALT), FERRO)
    d = ImageDraw.Draw(img)
    for x in range(30, LARG, 120):  # rebites da parede de ferro
        for y in range(24, ALT, 120):
            d.ellipse([x - 3, y - 3, x + 3, y + 3], fill=(69, 79, 86))
    # Placa de latão
    d.rounded_rectangle([170, 16, 650, 84], 8, fill=(58, 47, 28),
                        outline=LATAO, width=3)
    for x in (192, 628):
        d.ellipse([x - 6, 26, x + 6, 38], fill=(138, 109, 59))
    titulo = "ARA 436 · ENCANAMENTO"
    f = fonte(27, negrito=True, serif=True)
    d.text(((LARG - d.textlength(titulo, font=f)) / 2, 26), titulo,
           font=f, fill=LATAO_CLARO)
    slogan = "“O pipeline, sem vazamento”"
    f = fonte(15, serif=True)
    d.text(((LARG - d.textlength(slogan, font=f)) / 2, 58), slogan,
           font=f, fill=(216, 198, 144))
    manometro(d, 96, 150, 62, round(rel["pressao"] * progresso))
    d.text((34, 220), f"pressão {rel['pressao']}/100", font=fonte(14, True),
           fill=PAPEL)
    d.text((34, 242), f"conceito {rel['conceito']}",
           font=fonte(13), fill=FRACO)
    d.text((34, 264), f"{rel['resumo']['vazamentos']} vazamentos",
           font=fonte(13), fill=FRACO)
    d.text((34, 286), f"{rel['resumo']['erros']} erros · "
           f"{rel['resumo']['avisos']} avisos", font=fonte(13), fill=FRACO)
    volante(d, 96, 348, 40, giro)
    d.text((52, 400), "válvula geral", font=fonte(12), fill=FRACO)
    # Tubulações por workflow
    for i, w in enumerate(rel["workflows"]):
        y = 118 + i * 112
        d.text((196, y - 24), f"{w['arquivo']} — {w['nome']} · {w['situacao']}",
               font=fonte(15, True), fill=PAPEL)
        d.rounded_rectangle([196, y, 716, y + 30], 15, fill=(20, 24, 27),
                            outline=(107, 86, 54), width=2)
        cheio = 196 + round(520 * w["pressao"] / 100 * progresso)
        cor = (63, 174, 138) if w["pressao"] >= 90 else \
            (227, 193, 92) if w["pressao"] >= 60 else (224, 120, 86)
        if cheio > 210:
            d.rounded_rectangle([196, y, cheio, y + 30], 15, fill=cor)
        brilho = Image.new("RGBA", (LARG, ALT), (0, 0, 0, 0))
        ImageDraw.Draw(brilho).rounded_rectangle(
            [196, y, 716, y + 10], 5, fill=(255, 255, 255, 46))
        img.paste(Image.alpha_composite(img.convert("RGBA"), brilho)
                  .convert("RGB"), (0, 0))
        d = ImageDraw.Draw(img)
        for fx in (320, 470, 620):  # flanges com parafusos
            d.rounded_rectangle([fx, y - 5, fx + 14, y + 35], 3,
                                fill=(168, 132, 63))
            for fy in (y + 2, y + 24):
                d.ellipse([fx + 4, fy, fx + 10, fy + 6], fill=PAPEL)
        d.text((728, y + 5), f"{w['pressao']}", font=fonte(17, True), fill=PAPEL)
        gotas = w["erros"] + w["avisos"] + w["observacoes"]
        for g in range(min(gotas, 10)):
            gx = 226 + 44 * g
            gy = y + 40 + ((queda + g * 3) % 14)
            d.polygon([(gx, gy), (gx + 6, gy + 11), (gx - 6, gy + 11)],
                      fill=AGUA)
            d.ellipse([gx - 7, gy + 8, gx + 7, gy + 18], fill=AGUA)
            d.ellipse([gx - 15, y + 62, gx + 15, y + 68], fill=(38, 74, 92))
    return img


def main():
    rel = relatorio_demo()
    destino = RAIZ / "assets"
    destino.mkdir(exist_ok=True)
    quadro(rel).save(destino / "print.png")
    quadros = [quadro(rel, progresso=(i + 1) / 10, giro=i * 0.35, queda=i * 2)
               for i in range(10)]
    quadros += [quadro(rel, giro=3.5 + i * 0.35, queda=20 + i * 2)
                for i in range(5)]
    quadros[0].save(destino / "demo.gif", save_all=True,
                    append_images=quadros[1:], duration=140, loop=0)
    print(f"print.png e demo.gif gerados em {destino} ({LARG}×{ALT})")


if __name__ == "__main__":
    main()
