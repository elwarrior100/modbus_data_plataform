# Imagem "ot-edge": par série virtual (socat) + simulador Modbus + gateway OPC UA.
# O par pty só existe dentro do contentor que o cria; por isso os três correm juntos,
# como uma caixa de campo com linha série e gateway lado a lado.
#
# Dependências saem do uv.lock (as mesmas versões e hashes que os testes da CI usam),
# nunca de "pip install ." sem lock — o mesmo incidente do asyncua no ingest (20-12).
FROM python:3.12-slim AS lock
RUN pip install --no-cache-dir "uv>=0.13.4"
COPY simulator/pyproject.toml simulator/uv.lock /src/simulator/
COPY gateway/pyproject.toml gateway/uv.lock /src/gateway/
RUN cd /src/simulator && uv export --frozen --no-dev --no-emit-project -o /req-simulator.txt \
    && cd /src/gateway && uv export --frozen --no-dev --no-emit-project -o /req-gateway.txt

FROM python:3.12-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends socat \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 ot

COPY --from=lock /req-simulator.txt /req-gateway.txt /tmp/
RUN pip install --no-cache-dir --require-hashes -r /tmp/req-simulator.txt -r /tmp/req-gateway.txt

COPY simulator /src/simulator
COPY gateway /src/gateway
RUN pip install --no-cache-dir --no-deps /src/simulator /src/gateway

COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

USER ot
EXPOSE 5020 8080 4840
ENTRYPOINT ["/entrypoint.sh"]
