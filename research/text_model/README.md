# Model câu → JSON v2: transformers hay GGUF (llama.cpp)

Từ 2026-12, Scheduling Service chạy model [conanWinner/vku-schedule-qwen3-0.6b-GGUF](https://huggingface.co/conanWinner/vku-schedule-qwen3-0.6b-GGUF)
(file `vku-schedule-qwen3-0.6b-Q8_0.gguf`, 610 MB) bằng `llama-cpp-python` thay cho bản transformers
[conanWinner/vku-schedule-qwen3-0.6b](https://huggingface.co/conanWinner/vku-schedule-qwen3-0.6b) (fp16, 1,1 GB, cần torch).
Hai bản cùng trọng số R4 (bản GGUF là Q8_0 của bản transformers).

## Kết quả trên 80 câu gold

`compare_backends.py`, MacBook Apple Silicon (arm64, 8 nhân), chỉ CPU (`n_gpu_layers=0`, torch không dùng MPS), 8 luồng,
cùng code `ScheduleParser` của server (prompt, giải mã greedy, `repair()`). Mỗi backend chạy trong một process riêng.

| | transformers (fp16 → fp32 CPU) | llama.cpp (GGUF Q8_0) |
|---|---:|---:|
| ok sau `repair()` | 79/80 | 79/80 |
| khớp gold (set-exact) | 68/80 | 68/80 |
| khớp gold, dev | 27/30 | 27/30 |
| khớp gold, test | 41/50 | 41/50 |
| giây/câu (trung bình) | 16,62 | **4,82** |
| giây/câu (lớn nhất) | 61,00 | **13,27** |
| nạp model, gồm tải từ HF (s) | 224,0 | 99,8 |
| RAM lớn nhất (MB) | 2.625 | 1.800 |

**Raw giống hệt từng ký tự: 80/80.** Độ chính xác không đổi, nhanh hơn ~3,4 lần (câu dài nhất ~4,6 lần), ít RAM hơn,
và image Docker không còn torch. "Khớp gold" ở đây là so khớp nghiêm (không xét thứ tự), chặt hơn `semantic_exact`
của `evaluate_gold.py` nên thấp hơn số trong model card.

## Trong Docker (image của service, Docker Desktop trên Mac, arm64, 8 CPU)

llama.cpp build `GGML_NATIVE=OFF` + `armv8.2-a+dotprod` (`llama_print_system_info`: NEON, ARM_FMA, DOTPROD).

| | image cũ (torch + transformers) | image mới (llama-cpp-python) |
|---|---:|---:|
| Cỡ image | 1,57 GB | 947 MB |
| Model tải về volume `text-model-cache` | ~1,2 GB | ~610 MB |
| `POST /api/scheduling/parse`, 80 câu gold (trung bình / lớn nhất) | — | 5,5 s / 17,0 s (gồm gọi Review `/predict` cho câu có review) |
| Cùng một job xếp lịch (7 môn, 5 ý), bước parser | 56,5 s | 8,3 s |
| RAM container sau 80 câu | — | 1,36 GB |

`doc` của 80 câu trong container so với bản transformers (bỏ `aspect`/`sentiment` do Review Service điền): 79/80 giống hệt,
câu còn lại (`g050`) là câu cả hai backend cùng ra JSON sai schema và pipeline salvage. Job chạy lại ra `parsed_prompt` giống hệt job cũ.

## Chạy lại

```bash
# venv riêng (ngoài requirements-dev): torch + transformers + llama-cpp-python
uv venv --python 3.12 /tmp/bench && uv pip install --python /tmp/bench/bin/python \
  torch==2.6.0 transformers==4.57.1 sentencepiece jsonschema==4.25.1 huggingface-hub llama-cpp-python==0.3.38
# gold_v2.json: kaggle_dataset/gold_v2/ của repo private VKU-Schedule-TRAIN-MODEL (không chép vào repo này)
/tmp/bench/bin/python -m research.text_model.compare_backends --gold PATH/gold_v2.json --threads 8 --save /tmp/compare.json
```
