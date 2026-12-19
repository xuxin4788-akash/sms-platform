"""Image validation and metadata removal. Loaded only for document uploads."""
import io

from PIL import Image, ImageOps


LIMIT = 4 * 1024 * 1024


def photo(upload):
    raw = upload.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError
    with Image.open(io.BytesIO(raw), formats=['JPEG', 'PNG', 'WEBP']) as image:
        if image.width * image.height > 16_000_000 or getattr(image, 'is_animated', False):
            raise ValueError
        image.draft('RGB', (2000, 2000))
        image.thumbnail((2000, 2000))
        clean = ImageOps.exif_transpose(image).convert('RGB')
        clean.info.clear()
        out = io.BytesIO()
        clean.save(out, format='JPEG', quality=90)
        return out.getvalue()


def normalize(upload):
    try:
        return photo(upload)
    except (ValueError, OSError, SyntaxError, Image.DecompressionBombError, OverflowError) as exc:
        raise ValueError('Invalid staff image') from exc
