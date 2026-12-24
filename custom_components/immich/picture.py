"""Makes a picture one that every screen can show."""
from __future__ import annotations

import io

from PIL import Image, ImageOps

# Longest side in pixels. Smart displays refuse very large pictures: a Nest Hub shows nothing for a 1440 x 3200 one,
# which is what Immich's preview of a tall phone photo is.
_MAX_SIDE = 1920
_QUALITY = 85
CONTENT_TYPE = "image/jpeg"


def compatible_jpeg(data: bytes) -> bytes:
    """The picture as an upright baseline JPEG within the size limit; ValueError when it cannot be read. Blocking."""
    try:
        with Image.open(io.BytesIO(data)) as source:
            profile = source.info.get("icc_profile")
            # Lets the decoder skip detail the smaller picture does not need.
            source.draft("RGB", (_MAX_SIDE, _MAX_SIDE))
            picture = ImageOps.exif_transpose(source)
            if picture.mode != "RGB":
                # Colour profiles describe the original mode, so one for another mode no longer fits.
                profile = profile if picture.mode in ("RGBA", "P") else None
                picture = picture.convert("RGB")
            picture.thumbnail((_MAX_SIDE, _MAX_SIDE), Image.Resampling.LANCZOS)
            result = io.BytesIO()
            picture.save(result, "JPEG", quality=_QUALITY, icc_profile=profile)
    except (OSError, SyntaxError, Image.DecompressionBombError) as error:
        raise ValueError(f"unreadable picture: {error}") from error
    return result.getvalue()
