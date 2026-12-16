FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-pil python3-docx tesseract-ocr tesseract-ocr-vie tesseract-ocr-eng poppler-utils libreoffice-writer libreoffice-calc libreoffice-impress fonts-dejavu-core libarchive13 && rm -rf /var/lib/apt/lists/*
COPY fine-zalo-files/processor.py /app/processor.py
COPY fine-zalo-files/service.py /app/service.py
COPY fine-zalo-files/file_jobs.py /app/file_jobs.py
COPY fine-zalo-files/native_processor.py /app/native_processor.py
COPY fine-zalo-files/ingest_service.py /app/ingest_service.py
COPY fine-zalo-files/ingest.py /app/ingest.py
COPY fine-zalo-files/originals.py /app/originals.py
COPY fine-zalo-files/unpack.py /app/unpack.py
COPY fine-zalo-files/package_source.py /app/package_source.py
RUN mkdir -p /jobs /originals && chown 65534:65534 /jobs && chmod 700 /jobs
ENV FINE_FILE_JOB_DIR=/jobs
ENV FINE_FILE_SANDBOX=1 HOME=/tmp
USER 65534:65534
ENTRYPOINT ["python3", "/app/service.py"]
# Dịch vụ ingest (v1.16.0): docker-compose đặt entrypoint ["python3", "/app/ingest_service.py"], cổng 8092.
# v1.16.1: libarchive13 để giải RAR (RAR4, RAR5), 7z, TAR, TAR.GZ (unpack.py gọi thẳng qua ctypes).
