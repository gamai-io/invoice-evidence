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
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8017"]
