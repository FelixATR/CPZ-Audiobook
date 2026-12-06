#!/usr/bin/env python3
"""Generate a clean 256x256 PNG launcher icon for CardputerZero APPLaunch."""

from __future__ import annotations

import sys
from pathlib import Path
from PIL import Image, ImageDraw


def generate_icon(out_path: Path) -> None:
    size = 256
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Rounded dark-slate background tile with warm amber border
    draw.rounded_rectangle([(8, 8), (247, 247)], radius=48, fill=(18, 22, 31, 255), outline=(245, 166, 35, 255), width=8)

    # Headphones arc
    draw.arc([(52, 40), (204, 188)], start=195, end=345, fill=(245, 166, 35, 255), width=14)
    # Left & right earcups
    draw.rounded_rectangle([(42, 108), (74, 166)], radius=12, fill=(245, 166, 35, 255))
    draw.rounded_rectangle([(182, 108), (214, 166)], radius=12, fill=(245, 166, 35, 255))
    draw.rounded_rectangle([(50, 118), (66, 156)], radius=6, fill=(34, 41, 56, 255))
    draw.rounded_rectangle([(190, 118), (206, 156)], radius=6, fill=(34, 41, 56, 255))

    # Open book pages in center
    # Left page
    draw.polygon([(128, 128), (82, 118), (82, 194), (128, 206)], fill=(240, 244, 248, 255))
    # Right page
    draw.polygon([(128, 128), (174, 118), (174, 194), (128, 206)], fill=(216, 224, 236, 255))
    # Spine
    draw.line([(128, 128), (128, 206)], fill=(52, 62, 82, 255), width=4)
    # Sound wave / play triangle above book
    draw.polygon([(118, 76), (118, 108), (146, 92)], fill=(88, 166, 255, 255))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path)


if __name__ == "__main__":
    dest = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent / "assets" / "cz-audiobook.png"
    generate_icon(dest)
    print(f"Generated icon: {dest}")
