"""Image validation and metadata removal. Loaded only for document uploads."""
import io

from PIL import Image, ImageOps


LIMIT = 4 * 1024 * 1024


def photo(upload, edge=2000, quality=90):
    raw = upload.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError
    with Image.open(io.BytesIO(raw), formats=['JPEG', 'PNG', 'WEBP']) as image:
        if image.width * image.height > 16_000_000 or getattr(image, 'is_animated', False):
            raise ValueError
        image.draft('RGB', (edge, edge))
        image.thumbnail((edge, edge))
        clean = ImageOps.exif_transpose(image).convert('RGB')
        clean.info.clear()
        out = io.BytesIO()
        clean.save(out, format='JPEG', quality=quality)
        return out.getvalue()


def thumbnail(raw, edge=640, quality=72):
    if len(raw) <= 80 * 1024:
        return raw
    with Image.open(io.BytesIO(raw), formats=['JPEG']) as image:
        image.draft('RGB', (edge, edge))
        image.thumbnail((edge, edge))
        clean = ImageOps.exif_transpose(image).convert('RGB')
        clean.info.clear()
        out = io.BytesIO()
        clean.save(out, format='JPEG', quality=quality, progressive=True)
        return out.getvalue()


def normalize(upload, **options):
    try:
        return photo(upload, **options)
    except (ValueError, OSError, SyntaxError, Image.DecompressionBombError, OverflowError) as exc:
        raise ValueError('Invalid staff image') from exc
