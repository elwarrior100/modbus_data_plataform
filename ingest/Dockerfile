FROM python:3.12-slim AS lock
# As dependências saem do uv.lock (as mesmas versões e hashes que os testes da CI usam), nunca do "pip install ."
# sem lock: a 20-12 o asyncua 2.2.0 saiu, o pip instalou-o na imagem e o collector deixou de arrancar
# (ImportError OverflowPolicy) na Oracle, com a CI verde porque os testes correm com o lock (2.1.0).
RUN pip install --no-cache-dir "uv>=0.13.4"
COPY pyproject.toml uv.lock /src/
RUN cd /src && uv export --frozen --no-dev --no-emit-project -o /requirements.txt

FROM python:3.12-slim
RUN useradd --create-home --uid 10001 ingest && mkdir /data && chown ingest /data
COPY --from=lock /requirements.txt /requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /requirements.txt
COPY . /src
RUN pip install --no-cache-dir --no-deps /src

USER ingest
VOLUME /data
ENTRYPOINT ["ingest"]
