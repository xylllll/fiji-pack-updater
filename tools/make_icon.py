"""Generate the original FijiPack Updater icon (no official Fiji artwork used)."""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

SIZE = 1024
ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"


def gradient(size: int, top: tuple[int, int, int], bottom: tuple[int, int, int]) -> Image.Image:
    image = Image.new("RGB", (size, size))
    draw = ImageDraw.Draw(image)
    for y in range(size):
        t = y / (size - 1)
        color = tuple(round(top[i] * (1 - t) + bottom[i] * t) for i in range(3))
        draw.line([(0, y), (size, y)], fill=color)
    return image


def rounded_mask(size: int, radius: int) -> Image.Image:
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, size - 1, size - 1], radius=radius, fill=255)
    return mask


def build_icon() -> Image.Image:
    image = gradient(SIZE, (11, 95, 165), (10, 160, 150)).convert("RGBA")
    overlay = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    ImageDraw.Draw(overlay).polygon([(0, 0), (SIZE, 0), (0, SIZE)], fill=(255, 255, 255, 18))
    image = Image.alpha_composite(image, overlay)
    image.putalpha(rounded_mask(SIZE, 220))

    draw = ImageDraw.Draw(image)
    white = (255, 255, 255, 255)

    # Downward arrow: download the official complete package.
    draw.rounded_rectangle([472, 220, 552, 560], radius=40, fill=white)
    draw.polygon([(380, 520), (644, 520), (512, 700)], fill=white)

    # Tray: write to a staging area before touching the installation.
    draw.rounded_rectangle([290, 740, 734, 822], radius=30, fill=white)

    # Verification badge: SHA-512 checked.
    draw.ellipse([704, 636, 928, 860], fill=white)
    draw.ellipse([728, 660, 904, 836], fill=(66, 148, 102, 255))
    draw.line([(770, 750), (808, 788), (870, 706)], fill=white, width=34, joint="curve")
    return image


def main() -> None:
    ASSETS.mkdir(parents=True, exist_ok=True)
    master = build_icon()
    master.save(ASSETS / "icon-1024.png")
    master.resize((256, 256), Image.LANCZOS).save(ASSETS / "icon.png")
    master.save(ASSETS / "fijipack.ico",
                sizes=[(16, 16), (24, 24), (32, 32), (48, 48),
                       (64, 64), (128, 128), (256, 256)])
    print(f"wrote {ASSETS / 'fijipack.ico'} and {ASSETS / 'icon.png'}")


if __name__ == "__main__":
    main()
