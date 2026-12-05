FROM python:3.12-slim

# poppler renders the PDF pages, tesseract reads the ones without a text layer.
# Without these two the image builds fine and refuses every scan with "not installed".
RUN apt-get update \
 && apt-get install -y --no-install-recommends poppler-utils tesseract-ocr tesseract-ocr-bos \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY . .
RUN pip install --no-cache-dir '.[api]'

EXPOSE 8017
# The API is the default; the batch tool is the same image:
#   docker run --rm -v /host/invoices:/in -v /host/out:/out floor-copilot \
#     floorcopilot batch /in --out /out --pdf --store
#
# BIND_LOOPBACK_V1 (2026-12-05): uvicorn listens on 127.0.0.1 inside the container on purpose. The API
# is not safe to publish as-is (the access token travels in the /verify URL, and there is no TLS here),
# and `-p 8017:8017` does not reach a loopback bind, so nothing is exposed by accident.
# To expose it deliberately, put TLS and an authenticating reverse proxy in front and override the
# command, e.g.:
#   docker run ... floor-copilot uvicorn app:app --host 0.0.0.0 --port 8017
# with FLOOR_API_KEY set and a volume for /app/db.
CMD ["uvicorn", "app:app", "--host", "127.0.0.1", "--port", "8017"]
