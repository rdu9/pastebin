import uuid
from io import BytesIO

import redis
import structlog
from botocore.exceptions import ConnectTimeoutError, EndpointConnectionError, ReadTimeoutError
from PIL import Image as PILImage
from PIL import ImageOps, UnidentifiedImageError
from sqlmodel import select, update

from src.celery_app import celery_app
from src.config import Config
from src.db.models import Image, ImageStatus, Paste
from src.storage import s3_internal
from src.sync import get_sync_session

logger = structlog.get_logger()


# import redis for the views function
sync_redis = redis.Redis.from_url(Config.REDIS_URL, decode_responses=True)


PILImage.MAX_IMAGE_PIXELS = 40_000_000
PIL_FORMATS = {
    "PNG": "image/png",
    "JPEG": "image/jpeg",
    "WEBP": "image/webp",
    "GIF": "image/gif",
}

## test tasks


@celery_app.task
def ping() -> str:
    return "pong"


## real app tasks


@celery_app.task(
    autoretry_for=(ConnectTimeoutError, EndpointConnectionError, ReadTimeoutError),
    retry_backoff=True,
    max_retries=5,
)
def process_image(image_uid: str) -> None:

    # set up the sync session
    with get_sync_session() as session:
        # fetch the image from the database and the original from garage

        statement = select(Image).where(Image.uid == image_uid)
        result = session.exec(statement)
        found_image = result.one_or_none()
        if not found_image:
            logger.warning("process_image.not_found", image_uid=image_uid)
            return

        if found_image.thumb_key is not None:
            logger.info("process_image.already_done", image_uid=image_uid)
            return

        if found_image.status == ImageStatus.failed:
            logger.info("process_image.already_failed", image_uid=image_uid)
            return

        original_image = s3_internal.get_object(
            Bucket=Config.S3_BUCKET, Key=found_image.object_key
        )["Body"].read()

        # the actual processing

        try:
            img = PILImage.open(BytesIO(original_image))
            pil_format = img.format

            # check if the real image format matches what the user provided
            if PIL_FORMATS.get(pil_format) != found_image.content_type:
                raise UnidentifiedImageError("Wrong image format provided.")

            img = ImageOps.exif_transpose(img)

            if pil_format == "GIF":
                cleaned = original_image
            else:
                out = BytesIO()
                img.save(out, format=pil_format)
                cleaned = out.getvalue()

            thumbnail = img.copy()
            thumbnail.thumbnail((400, 400))
            thumbnail_out = BytesIO()
            thumbnail.convert("RGBA").save(thumbnail_out, format="WEBP", quality=80)

        except (UnidentifiedImageError, PILImage.DecompressionBombError, OSError) as e:
            logger.error("process_image.failed", image_uid=image_uid, error=repr(e))
            found_image.status = ImageStatus.failed
            session.commit()
            return

        # upload the original / thumbnail

        s3_internal.put_object(
            Bucket=Config.S3_BUCKET,
            Key=found_image.object_key,
            Body=cleaned,
            ContentType=found_image.content_type,
        )

        thumb_key = f"{found_image.object_key}_thumb.webp"

        s3_internal.put_object(
            Bucket=Config.S3_BUCKET,
            Key=thumb_key,
            Body=thumbnail_out.getvalue(),
            ContentType="image/webp",
        )

        # update and commit

        found_image.thumb_key = thumb_key
        found_image.size_bytes = len(cleaned)
        found_image.status = ImageStatus.ready
        session.commit()


@celery_app.task
def update_view_counter() -> None:
    flushed = 0
    with get_sync_session() as session:
        for key in sync_redis.scan_iter("views:*"):
            count = sync_redis.getdel(key)
            if count is None:
                continue
            try:
                paste_uid = uuid.UUID(key.removeprefix("views:"))
            except ValueError:
                logger.warning("views.bad_key", key=key)
                continue
            session.execute(
                update(Paste).where(Paste.uid == paste_uid).values(views=Paste.views + int(count))
            )
            flushed += 1
        session.commit()
    if flushed > 0:
        logger.info("views.flushed", pastes=flushed)
    else:
        logger.debug("views.not_flushed")
