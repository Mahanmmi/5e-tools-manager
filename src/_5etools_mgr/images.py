from __future__ import annotations

import re

# --------------------------------------------------------------------------- #
# Image URL rewriting
# --------------------------------------------------------------------------- #
RAW = "https://raw.githubusercontent.com/"
RX_IMG = re.compile(r"https://raw\.githubusercontent\.com/TheGiddyLimit/homebrew-img/[^/]+/")
RX_MAIN = re.compile(r"https://raw\.githubusercontent\.com/TheGiddyLimit/homebrew/[^/]+/")
RX_RAW = re.compile(r"https://raw\.githubusercontent\.com/")


def rewrite_images(text: str, cfg: dict) -> str:
    mode = cfg["images"]["mode"]
    img, main, gh = (cfg["images"]["serve_img"], cfg["images"]["serve_main"], cfg["images"]["serve_gh"])
    if mode == "mirror":
        text = RX_IMG.sub(img, text)
        text = RX_MAIN.sub(main, text)
        text = RX_RAW.sub(gh, text)  # any leftover raw.gh (e.g. UA repo) -> proxy
    elif mode == "proxy":
        text = RX_RAW.sub(gh, text)
    # lazy mode handled by caller (download subset) then same as mirror
    return text
