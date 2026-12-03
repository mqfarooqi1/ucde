FROM python:3.14-slim AS build
WORKDIR /src
COPY pyproject.toml LICENSE README.md ./
COPY python/ python/
RUN python -m pip wheel --no-deps --wheel-dir=/wheels .

FROM python:3.14-slim
COPY --from=build /wheels/ /wheels/
RUN python -m pip install --no-index --no-deps /wheels/ucde-*.whl \
    && mkdir /data \
    && chown 10001:10001 /data
USER 10001:10001
WORKDIR /data
ENTRYPOINT ["ucde"]
