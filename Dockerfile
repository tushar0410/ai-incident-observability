FROM python:3.12-slim AS build
WORKDIR /build
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir --prefix=/install .

FROM python:3.12-slim
COPY --from=build /install /usr/local
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
# kopf looks up the user name, so the UID needs a passwd entry.
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin incident-operator
USER 10001:10001
EXPOSE 8080
ENTRYPOINT ["incident-operator"]
