"""FastAPI app for the ARTHIX invoice extraction service (port 8001).

Run from repo root:
    python -m uvicorn extraction.main:app --host 0.0.0.0 --port 8001
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.datastructures import UploadFile

from .extractor import (
    CACHE_DIR,
    MAX_IMAGE_BYTES,
    ExtractionConfig,
    ExtractionConfigError,
    ExtractionUpstreamError,
    InvalidInputError,
    UnreadableInvoiceError,
    extract_invoice,
    load_config,
    validate_image_upload,
    validate_text_input,
)


def create_app(
    *,
    client_factory: Callable[[ExtractionConfig], Any] | None = None,
    config_loader: Callable[[], ExtractionConfig] = load_config,
    cache_dir: Path = CACHE_DIR,
) -> FastAPI:
    """Create the extraction FastAPI application with injectable dependencies."""
    application = FastAPI(title="ARTHIX Extraction Service", version="1.0.0")
    application.state.client_factory = client_factory
    application.state.config_loader = config_loader
    application.state.cache_dir = cache_dir

    @application.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @application.post("/extract")
    async def extract(request: Request) -> JSONResponse:
        content_type = (
            request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        )
        try:
            text_value: str | None = None
            image_bytes: bytes | None = None
            image_mime: str | None = None

            if content_type == "multipart/form-data":
                form = await request.form()
                upload = form.get("image")
                if not isinstance(upload, UploadFile):
                    raise InvalidInputError(
                        "Multipart request must contain an 'image' file field",
                        status_code=400,
                    )
                raw = await upload.read(MAX_IMAGE_BYTES + 1)
                image_mime = validate_image_upload(raw, upload.content_type)
                image_bytes = raw
            elif content_type == "application/json":
                try:
                    body = await request.json()
                except ValueError:
                    raise InvalidInputError("Invalid JSON request body", status_code=400) from None
                if not isinstance(body, dict):
                    raise InvalidInputError("JSON body must be an object", status_code=400)
                if "text" not in body or set(body.keys()) != {"text"}:
                    raise InvalidInputError(
                        "JSON body must contain only the 'text' field",
                        status_code=422,
                    )
                text_value = validate_text_input(body["text"])
            else:
                raise InvalidInputError(
                    "Unsupported Content-Type. Use multipart/form-data with 'image' or application/json with 'text'.",
                    status_code=415,
                )

            config = application.state.config_loader()
            result = extract_invoice(
                text=text_value,
                image_bytes=image_bytes,
                mime_type=image_mime,
                client_factory=application.state.client_factory,
                config=config,
                cache_dir=application.state.cache_dir,
            )
            return JSONResponse(status_code=200, content=result)
        except InvalidInputError as exc:
            return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})
        except ExtractionConfigError as exc:
            return JSONResponse(status_code=503, content={"detail": str(exc)})
        except ExtractionUpstreamError as exc:
            return JSONResponse(status_code=503, content={"detail": str(exc)})
        except UnreadableInvoiceError:
            return JSONResponse(status_code=422, content={"detail": "UNREADABLE"})

    return application


app = create_app()
