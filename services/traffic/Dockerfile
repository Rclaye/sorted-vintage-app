# syntax=docker/dockerfile:1
FROM python:3.12.16-slim-bookworm AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /build
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
COPY requirements.txt .
RUN pip install -r requirements.txt

FROM python:3.12.16-slim-bookworm
ENV PATH="/opt/venv/bin:$PATH" PYTHONPATH=/srv PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin app
COPY --from=build /opt/venv /opt/venv
WORKDIR /srv
COPY app ./app
USER 10001:10001
# Headless, for ever, with DailyCurve setting the number of people; stats only at the end.
CMD ["locust", "-f", "app/locustfile.py", "--headless", "--only-summary", "--host", "https://dev.sortedvtg.lan:8443"]
