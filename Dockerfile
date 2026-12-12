# syntax=docker/dockerfile:1

# ---- Stage 1: biên dịch llama-cpp-python (PyPI chỉ có sdist) thành wheel ----------------------------------------
# GGML_NATIVE=OFF: không dùng -march=native của máy build (image chạy trên CPU khác: Fargate Graviton, x86...).
# arm64: armv8.2-a+dotprod (Graviton2 trở lên, Apple M đều có). amd64: mặc định của ggml khi NATIVE=OFF (AVX2, FMA, F16C).
# (GGML_CPU_ALL_VARIANTS không dùng được: GCC 12 của bookworm không biết -march=armv9.2-a+sme.)
FROM python:3.12.10-slim AS llama-build
ARG TARGETARCH
ARG LLAMA_CPP_PYTHON_VERSION=0.3.38
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_DEFAULT_TIMEOUT=300
RUN apt-get update && apt-get install -y --no-install-recommends build-essential cmake && \
    rm -rf /var/lib/apt/lists/*
RUN ARCH_ARGS=""; \
    if [ "$TARGETARCH" = "arm64" ]; then ARCH_ARGS="-DGGML_CPU_ARM_ARCH=armv8.2-a+dotprod"; fi; \
    CMAKE_ARGS="-DGGML_NATIVE=OFF $ARCH_ARGS -DLLAMA_CURL=OFF -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF \
      -DLLAMA_BUILD_TOOLS=OFF -DLLAMA_BUILD_SERVER=OFF" \
    pip wheel --no-deps --wheel-dir /wheels "llama-cpp-python==${LLAMA_CPP_PYTHON_VERSION}"

# ---- Stage 2: image chạy (không có torch / transformers, không có trình biên dịch) --------------------------------
FROM python:3.12.10-slim

# Tăng tốc độ và giảm size khi cài gói hệ thống
ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_DEFAULT_TIMEOUT=300 \
    HF_HOME=/code/.cache/huggingface \
    MODEL_ID=conanWinner/vku-schedule-qwen3-0.6b-GGUF

WORKDIR /code

# libgomp1: OpenMP mà ggml (llama.cpp) dùng để chạy nhiều luồng
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 && rm -rf /var/lib/apt/lists/*

# Copy requirements riêng để tối ưu cache layer
COPY --from=llama-build /wheels /tmp/wheels
COPY app/requirements.txt ./app/requirements.txt
RUN pip install --upgrade pip && \
    pip install --retries 3 /tmp/wheels/*.whl -r ./app/requirements.txt && \
    rm -rf /tmp/wheels /root/.cache/pip /tmp/pip-*

# Copy app code
COPY app/ ./app/

ENV PYTHONPATH=/code

EXPOSE 8001

# Model GGUF Q8_0 (~610 MB) được tải từ Hugging Face lần chạy đầu vào HF_HOME (compose nên gắn volume vào /code/.cache/huggingface)

CMD ["python", "-m", "app.main"]
