# The memory service: `python -m app` on port 8080.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /srv

# Dependencies first, so a code change does not reinstall them.
COPY requirements.txt ./
RUN pip install -r requirements.txt
# From the starter kit, the service needs only memkit.core.embed, the one model function it
# computes locally. The memkit package uses only the standard library, so a copy in the working
# directory is enough: `python -m app` imports from there.
COPY starter-kit/memkit ./memkit

COPY app ./app
# takehome.json is not in the image. docker-compose.yml mounts it into the working directory.

EXPOSE 8080
CMD ["python", "-m", "app"]
