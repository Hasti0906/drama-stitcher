"""Generate a crisp multi-resolution Windows icon (assets/app.ico) for Drama Stitcher."""

from pathlib import Path
from PIL import Image, ImageDraw

OUT_ICO = Path(__file__).resolve().parent.parent / "assets" / "app.ico"
OUT_PNG = Path(__file__).resolve().parent.parent / "assets" / "app.png"


def create_icon() -> None:
    size = 512
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Rounded dark-indigo gradient-like badge
    pad = 24
    radius = 110
    draw.rounded_rectangle(
        [pad, pad, size - pad, size - pad],
        radius=radius,
        fill=(18, 22, 42, 255),
        outline=(99, 102, 241, 255),
        width=12,
    )

    # Inner glowing accent ring
    draw.rounded_rectangle(
        [pad + 22, pad + 22, size - pad - 22, size - pad - 22],
        radius=radius - 16,
        outline=(56, 189, 248, 120),
        width=6,
    )

    # Filmstrip sprocket holes on left & right edges (symbolizing stitched episodes)
    hole_w, hole_h = 28, 38
    for y in range(110, 410, 72):
        draw.rounded_rectangle([68, y, 68 + hole_w, y + hole_h], radius=8, fill=(56, 189, 248, 230))
        draw.rounded_rectangle(
            [size - 68 - hole_w, y, size - 68, y + hole_h], radius=8, fill=(244, 114, 182, 230)
        )

    # Stylized "stitch" bars connecting clips behind the play button
    draw.rounded_rectangle([130, 145, 382, 165], radius=10, fill=(99, 102, 241, 170))
    draw.rounded_rectangle([130, 347, 382, 367], radius=10, fill=(244, 114, 182, 170))

    # Crisp central Play triangle
    play_poly = [(205, 182), (205, 330), (342, 256)]
    draw.polygon(play_poly, fill=(255, 255, 255, 255))

    OUT_ICO.parent.mkdir(parents=True, exist_ok=True)
    img.save(OUT_PNG, format="PNG")
    img.save(
        OUT_ICO,
        format="ICO",
        sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )
    print(f"Created icon: {OUT_ICO}")


if __name__ == "__main__":
    create_icon()
