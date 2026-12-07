FROM python:3.12.10-slim

# Tăng tốc độ và giảm size khi cài gói hệ thống
ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_DEFAULT_TIMEOUT=300 \
    HF_HOME=/code/.cache/huggingface \
    MODEL_ID=conanWinner/vku-schedule-qwen3-0.6b \
    MODEL_DTYPE=bfloat16 \
    MALLOC_ARENA_MAX=2

WORKDIR /code

# Copy requirements riêng để tối ưu cache layer
COPY app/requirements.txt ./app/requirements.txt

# MODEL_DTYPE=bfloat16: nửa RAM so với float32 trên CPU (đặt float32 để chạy như cũ).
# MALLOC_ARENA_MAX=2: glibc không tạo arena riêng cho mỗi thread (Flask threaded + job worker) -> ít phân mảnh RAM.

# Cài đặt dependencies. torch 2.6.0 CPU (cho transformers / Qwen3-0.6B; có wheel cp312 cho amd64 & arm64,
# tương thích sympy==1.13.1 trong app/requirements.txt); torch 2.1.0 cũ không có wheel cho Python 3.12.
RUN pip install --upgrade pip && \
    pip install --retries 5 --extra-index-url https://download.pytorch.org/whl/cpu "torch==2.6.0" && \
    pip install --retries 3 --extra-index-url https://download.pytorch.org/whl/cpu -r ./app/requirements.txt && \
    rm -rf /root/.cache/pip /tmp/pip-*

# Copy app code
COPY app/ ./app/

ENV PYTHONPATH=/code

EXPOSE 8001

# Model (~1,2 GB) được tải từ Hugging Face lần chạy đầu vào HF_HOME (compose nên gắn volume vào /code/.cache/huggingface)

CMD ["python", "-m", "app.main"]
