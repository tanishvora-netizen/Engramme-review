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
# The kit provides memkit.core.embed, the one model function the service computes locally.
COPY starter-kit ./starter-kit
RUN pip install ./starter-kit

COPY app ./app
# The working directory holds takehome.json, where load_config looks for the redelete policy.
COPY takehome.json ./

EXPOSE 8080
CMD ["python", "-m", "app"]
