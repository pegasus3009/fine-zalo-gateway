FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-pil tesseract-ocr tesseract-ocr-vie tesseract-ocr-eng poppler-utils libreoffice-writer libreoffice-calc libreoffice-impress fonts-dejavu-core && rm -rf /var/lib/apt/lists/*
COPY fine-zalo-files/processor.py /app/processor.py
COPY fine-zalo-files/service.py /app/service.py
ENV FINE_FILE_SANDBOX=1 HOME=/tmp
USER 65534:65534
ENTRYPOINT ["python3", "/app/service.py"]