FROM python:3.13-slim
RUN pip install --no-cache-dir --disable-pip-version-check --root-user-action=ignore uv==0.13.4
COPY izmirror.py /app/izmirror.py
ENTRYPOINT ["python", "-u", "/app/izmirror.py"]
