"""Which yt-dlp extractor handles each URL, and the video ID it reads from the
URL itself, without any network access.

Runs under a toolchain's Python (where yt_dlp is installed), not the app's:
    <toolchain>/bin/python -I identify.py URL...
Prints a JSON list of {"extractor": str, "id": str | null}, one per URL.
"id" is null when the URL doesn't contain one (e.g. SoundCloud slugs) or only
the generic extractor matched; then only a real extraction can tell.
"""

import json
import sys

from yt_dlp.extractor import gen_extractor_classes


def main() -> None:
    ies = list(gen_extractor_classes())  # the generic extractor is last
    out = []
    for url in sys.argv[1:]:
        ie = next((ie for ie in ies if ie.suitable(url)), None)
        if ie is None:
            out.append({"extractor": None, "id": None})
            continue
        key = ie.ie_key()
        vid = None if key == "Generic" else ie.get_temp_id(url)
        out.append({"extractor": key, "id": str(vid) if vid else None})
    print(json.dumps(out))


if __name__ == "__main__":
    main()
