FROM python:3.13-alpine AS build
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip wheel --no-cache-dir --no-deps --wheel-dir /wheels .

FROM python:3.13-alpine
COPY --from=build /wheels /wheels
RUN pip install --no-cache-dir --no-index /wheels/*.whl \
    && rm -rf /wheels \
    && install -d -m 700 /data
ENV LOGKEEP_DATA=/data \
    LOGKEEP_HOST=0.0.0.0 \
    PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8377
# Runs as root because the Docker socket belongs to root; compose.yml drops all capabilities.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
    CMD wget -q -O /dev/null "http://127.0.0.1:${LOGKEEP_PORT:-8377}/api/health" || exit 1
ENTRYPOINT ["logkeep"]
CMD ["serve"]
