"""Shared Ollama OCR for uploaded images and rendered document pages."""

import base64
import logging
from collections.abc import Callable
from io import BytesIO
from pathlib import Path
from time import perf_counter
from typing import Any

import httpx
from PIL import Image, ImageOps

from app.core.config import settings
from app.core.prompts import OCR_PROMPT
from app.services.ai.model_preferences import ModelRole, get_model_name_sync
from app.services.document_contacts import labeled_phone_fields

logger = logging.getLogger("memory_rag.ocr")
NATIVE_OCR_PROMPT = "Text Recognition:"
_REGION_TOKEN_LIMIT = 8192
_MIN_REGION_HEIGHT = 64
_MAX_OVERLAP_LINES = 8


def recover_license_phone_fields(
    image_path: Path,
    text: str,
    *,
    model_name: str,
    document_id: str,
    page_number: int,
    on_recovery: Callable[[], None],
) -> str:
    """Recover missing contact rows from the Dubai Commercial License layout."""
    layout_text = " ".join(text.casefold().split())
    if page_number != 1 or not all(
        marker in layout_text
        for marker in ("dubai", "commercial license", "license members", "fax")
    ):
        return text
    missing = {"phone", "mobile"} - labeled_phone_fields(text).keys()
    if not missing:
        return text

    # This template puts the labeled Phone, Fax and Mobile rows below the
    # activity table on the left. Keep the original pixels for small digits.
    on_recovery()
    try:
        with Image.open(image_path) as original:
            with ImageOps.exif_transpose(original) as image:
                width, height = image.size
                with image.crop(
                    (
                        round(width * 0.04),
                        round(height * 0.635),
                        round(width * 0.53),
                        round(height * 0.735),
                    )
                ) as crop, BytesIO() as encoded:
                    crop.save(encoded, format="PNG")
                    recovered_text = extract_image_text(
                        encoded.getvalue(),
                        model_name=model_name,
                        document_id=document_id,
                        page_number=page_number,
                    )
    except (OSError, RuntimeError):
        logger.warning(
            "Could not recover contact fields document=%s page=%d",
            document_id,
            page_number,
        )
        return text

    recovered = labeled_phone_fields(recovered_text)
    additions = []
    for kind, label in (("phone", "Phone No"), ("mobile", "Mobile No")):
        values = recovered.get(kind, [])
        if kind in missing and len(values) == 1:
            additions.append(f"{label}: {values[0]}")
    if not additions:
        return text
    logger.info(
        "Recovered %d labeled contact fields document=%s page=%d",
        len(additions),
        document_id,
        page_number,
    )
    return text.rstrip() + "\n\nLicense contact details\n" + "\n".join(additions)


class _OcrAttemptError(RuntimeError):
    """One inference request did not produce a usable transcription."""


class _OcrLimitError(_OcrAttemptError):
    """The image needs a smaller region to fit or finish transcription."""


def _read_ocr_image(source: str | Path | bytes) -> tuple[bytes, tuple[int, int]]:
    try:
        image_bytes = source if isinstance(source, bytes) else Path(source).read_bytes()
        with Image.open(BytesIO(image_bytes)) as image:
            return image_bytes, image.size
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise RuntimeError(f"Could not read OCR image: {exc}") from exc


def _horizontal_split(image: Image.Image) -> tuple[int, int]:
    """Choose a quiet horizontal seam, or overlap a cut through content."""
    width, height = image.size
    midpoint = height // 2
    with image.convert("L") as grayscale:
        with grayscale.point(
            [255 if value < 245 else 0 for value in range(256)]
        ) as ink:
            first = max(_MIN_REGION_HEIGHT, height // 3)
            last = min(height - _MIN_REGION_HEIGHT, 2 * height // 3)
            for row in sorted(range(first, last + 1), key=lambda y: abs(y - midpoint)):
                with ink.crop((0, row - 2, width, row + 2)) as band:
                    if band.getbbox() is None:
                        return row, 0
    return midpoint, min(64, max(1, height // 32))


def _join_regions(top: str, bottom: str, *, overlapped: bool) -> str:
    if overlapped and top and bottom:
        top_lines = top.splitlines()
        bottom_lines = bottom.splitlines()
        max_match = min(len(top_lines), len(bottom_lines), _MAX_OVERLAP_LINES)
        for length in range(max_match, 0, -1):
            tail = [line.strip() for line in top_lines[-length:]]
            if any(tail) and tail == [line.strip() for line in bottom_lines[:length]]:
                bottom = "\n".join(bottom_lines[length:]).lstrip("\n")
                break
    return "\n".join(text for text in (top, bottom) if text)


def _transcribe_regions(
    image: Image.Image,
    recognize: Callable[[Image.Image, str], str],
    *,
    prefix: str = "",
) -> str:
    if image.height < 2 * _MIN_REGION_HEIGHT:
        raise _OcrAttemptError(
            f"OCR region {prefix or 'page'} is too short to split ({image.height}px)"
        )
    width, height = image.size
    seam, overlap = _horizontal_split(image)
    results = []
    for label, start, end in (
        ("top", 0, seam + overlap),
        ("bottom", seam - overlap, height),
    ):
        region = f"{prefix}/{label}" if prefix else label
        with image.crop((0, start, width, end)) as crop:
            # An empty OCR response on a nonuniform crop could be missing text.
            if all(low == high for low, high in crop.getextrema()):
                results.append("")
                continue
            try:
                results.append(recognize(crop, region).strip("\r\n"))
            except _OcrAttemptError as exc:
                if (
                    isinstance(exc, _OcrLimitError)
                    and not prefix
                    and crop.height >= 2 * _MIN_REGION_HEIGHT
                ):
                    results.append(_transcribe_regions(crop, recognize, prefix=region))
                else:
                    raise _OcrAttemptError(
                        f"OCR region {region} failed: {exc}"
                    ) from exc
    top, bottom = results
    return _join_regions(top, bottom, overlapped=overlap > 0)


def _request_ocr(
    client: httpx.Client,
    *,
    model: str,
    native: bool,
    image: str,
    num_ctx: int,
    num_predict: int,
) -> dict[str, Any]:
    request: dict[str, Any] = {
        "model": model,
        "stream": False,
        "options": {
            "num_ctx": num_ctx,
            "num_predict": num_predict,
            "temperature": 0,
        },
    }
    if native:
        endpoint = "/api/generate"
        request.update(prompt=NATIVE_OCR_PROMPT, images=[image])
    else:
        endpoint = "/api/chat"
        request.update(
            messages=[{"role": "user", "content": OCR_PROMPT, "images": [image]}],
            think=False,
        )

    response = client.post(endpoint, json=request)
    try:
        result = response.json()
    except ValueError:
        result = None
    if response.is_error:
        detail = result.get("error") if isinstance(result, dict) else None
        raise RuntimeError(
            f"Ollama generation failed (HTTP {response.status_code}): "
            f"{detail or response.reason_phrase}"
        )
    if not isinstance(result, dict):
        raise RuntimeError("Ollama returned an invalid OCR response")
    if result.get("error"):
        raise RuntimeError(f"Ollama generation failed: {result['error']}")
    return result


def extract_image_text(
    image_path: str | Path | bytes,
    *,
    model_name: str | None = None,
    document_id: str | None = None,
    page_number: int | None = None,
    on_retry: Callable[[], None] | None = None,
    on_region: Callable[[str], None] | None = None,
) -> str:
    """Return a complete transcription or raise with the final failure reason."""
    model = model_name or get_model_name_sync(ModelRole.OCR)
    family = model.rsplit("/", 1)[-1].split(":", 1)[0].casefold()
    native = family == "glm-ocr"
    num_ctx = settings.OLLAMA_OCR_NUM_CTX
    num_predict = settings.OLLAMA_OCR_NUM_PREDICT
    image_bytes, image_size = _read_ocr_image(image_path)
    context = f"document={document_id} page={page_number} model={model}"
    subject = (
        f" for page {page_number} of document {document_id}"
        if page_number is not None and document_id is not None
        else ""
    )

    # Use the complete URL to preserve a configured reverse proxy path prefix.
    with httpx.Client(
        base_url=settings.inference_url, timeout=settings.inference_timeout
    ) as client:

        def transcribe(
            data: bytes, dimensions: tuple[int, int], target: str, output_limit: int
        ) -> str:
            started = perf_counter()
            logger.info(
                "OCR request %s %s dimensions=%dx%d mode=%s "
                "num_ctx=%d num_predict=%d",
                context,
                target,
                *dimensions,
                "native" if native else "chat",
                num_ctx,
                output_limit,
            )
            try:
                result = _request_ocr(
                    client,
                    model=model,
                    native=native,
                    image=base64.b64encode(data).decode("ascii"),
                    num_ctx=num_ctx,
                    num_predict=output_limit,
                )
            except httpx.TimeoutException as exc:
                raise _OcrAttemptError(
                    "Ollama OCR request timed out after "
                    f"{settings.inference_timeout} seconds"
                ) from exc
            except (httpx.HTTPError, RuntimeError) as exc:
                if "token repeat limit reached" in str(exc).casefold():
                    raise _OcrLimitError(str(exc)) from exc
                raise _OcrAttemptError(str(exc)) from exc

            content = result.get("response")
            if not native:
                message = result.get("message")
                content = message.get("content") if isinstance(message, dict) else None
            text = content if isinstance(content, str) else ""
            done_reason = result.get("done_reason")
            input_tokens = result.get("prompt_eval_count")
            output_tokens = result.get("eval_count")
            logger.info(
                "OCR response %s %s elapsed_seconds=%.3f "
                "done=%s done_reason=%s input_tokens=%s output_tokens=%s "
                "chars=%d blank=%s",
                context,
                target,
                perf_counter() - started,
                result.get("done"),
                done_reason,
                input_tokens,
                output_tokens,
                len(text),
                not text.strip(),
            )
            if done_reason == "length":
                raise _OcrLimitError(
                    f"Ollama reached the OCR length limit (num_ctx={num_ctx}, "
                    f"num_predict={output_limit}, input_tokens={input_tokens}, "
                    f"output_tokens={output_tokens})"
                )
            if result.get("done") is not True or done_reason != "stop":
                raise _OcrAttemptError(
                    f"Ollama OCR response did not finish normally (done_reason={done_reason})"
                )
            if not text.strip():
                raise _OcrAttemptError("OCR returned empty or whitespace-only text")
            logger.debug("OCR text %s %s preview=%r", context, target, text[:500])
            return text

        def recognize_crop(crop: Image.Image, region: str) -> str:
            if on_region is not None:
                on_region(region)
            with BytesIO() as output:
                crop.save(output, format="PNG")
                return transcribe(
                    output.getvalue(),
                    crop.size,
                    f"region={region}",
                    min(num_predict, _REGION_TOKEN_LIMIT),
                )

        for attempt in (1, 2):
            try:
                return transcribe(
                    image_bytes, image_size, f"attempt={attempt}", num_predict
                )
            except _OcrLimitError as exc:
                logger.warning("Switching to OCR regions %s: %s", context, exc)
                try:
                    with Image.open(BytesIO(image_bytes)) as original:
                        with ImageOps.exif_transpose(original) as oriented:
                            with oriented.convert("RGB") as image:
                                text = _transcribe_regions(image, recognize_crop)
                    if not text:
                        raise _OcrAttemptError("All OCR regions were blank")
                    return text
                except (_OcrAttemptError, OSError) as region_error:
                    raise RuntimeError(
                        f"OCR failed{subject} during region fallback: {region_error}"
                    ) from region_error
            except _OcrAttemptError as exc:
                logger.warning(
                    "OCR attempt failed %s attempt=%d reason=%s", context, attempt, exc
                )
                if attempt == 2:
                    raise RuntimeError(
                        f"OCR failed{subject} after 2 attempts: {exc}"
                    ) from exc
                if on_retry is not None:
                    on_retry()

    raise RuntimeError(f"OCR failed{subject}: no transcription")
