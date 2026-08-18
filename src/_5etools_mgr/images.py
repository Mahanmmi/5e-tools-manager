from __future__ import annotations

import re

# --------------------------------------------------------------------------- #
# Image URL rewriting
# --------------------------------------------------------------------------- #
RAW = "https://raw.githubusercontent.com/"
# GitHub raw URLs normally put the branch straight after the repo
# (.../homebrew-img/main/img/...), but the copy-friendly form GitHub now emits spells the
# ref out (.../homebrew-img/refs/heads/main/img/...). Consume the explicit ref prefix when
# present — otherwise "[^/]+" eats "refs/" as the branch and the rewrite leaves a bogus
# "heads/<branch>/" prefix in the local path (404s).
_REF = r"(?:refs/heads/)?"
RX_IMG = re.compile(rf"https://raw\.githubusercontent\.com/TheGiddyLimit/homebrew-img/{_REF}[^/]+/")
RX_MAIN = re.compile(rf"https://raw\.githubusercontent\.com/TheGiddyLimit/homebrew/{_REF}[^/]+/")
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
