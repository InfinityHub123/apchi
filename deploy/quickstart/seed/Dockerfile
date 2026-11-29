FROM python:3.12-slim

RUN pip install --no-cache-dir "pyiceberg[pyarrow,s3fs,sql-postgres]==0.9.1"

COPY seed_iceberg.py /seed_iceberg.py

ENTRYPOINT ["python", "/seed_iceberg.py"]
