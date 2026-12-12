"""Câu tiếng Việt -> JSON v2 bằng model của VKU-Schedule-TRAIN-MODEL (mặc định Qwen3-0.6B).

Hai backend:
- llama_cpp (mặc định): file GGUF (conanWinner/vku-schedule-qwen3-0.6b-GGUF, Q8_0) chạy bằng llama-cpp-python,
  không cần torch. Cùng trọng số R4 với bản transformers; model card: 80/80 câu gold ra giống hệt bản fp16.
- transformers: repo HF thường (Qwen fp16/fp32 hoặc ViT5), cần torch + transformers (không có trong image Docker).
Chọn theo MODEL_BACKEND, để trống thì tự chọn: model_id / model_file có "gguf" -> llama_cpp.

Cách sinh giống lúc train và chấm (VKU-Schedule-TRAIN-MODEL@af658e3):
- causal (Qwen): chat template [system: SYSTEM_PROMPT, user: câu], enable_thinking=False, greedy,
  dừng ở eos + <|im_end|> (scripts/train_compact_models.py: messages, stop_ids, _generate);
  llama_cpp dùng chat_prompt() = đúng chuỗi chat template đó sinh ra;
- seq2seq (ViT5-base): câu gốc, beam 4.
Sau đó postprocess.repair() sửa các dạng tương đương và kiểm schema (scripts/vku_parse.py).
Không có bước sinh lại theo schema (constrained retry): model trả lỗi thì ok=False.
"""
import fnmatch
import os
import threading
import time

from app.text.llm.postprocess import repair

SYSTEM_PROMPT = (
    "Bạn chuyển câu yêu cầu xếp lịch của sinh viên thành JSON v2. "
    "Chỉ trả về một JSON object hợp lệ, không markdown, không giải thích."
)
MAX_CHARS = 2000
LLAMA_CPP = "llama_cpp"
TRANSFORMERS = "transformers"
DEFAULT_GGUF_FILE = "*Q8_0.gguf"
STOP_STRINGS = ["<|im_end|>", "<|endoftext|>"]
GPU_DEVICES = {"cuda", "gpu", "metal", "mps"}


def detect_backend(model_id, model_file=None):
    """Có "gguf" trong tên repo / đường dẫn hoặc tên file -> llama_cpp, còn lại transformers."""
    names = f"{model_id or ''} {model_file or ''}".lower()
    return LLAMA_CPP if "gguf" in names else TRANSFORMERS


def chat_prompt(sentence):
    """Chuỗi chat template Qwen3 sinh ra cho [system, user] với add_generation_prompt=True, enable_thinking=False."""
    return (f"<|im_start|>system\n{SYSTEM_PROMPT}<|im_end|>\n<|im_start|>user\n{sentence}<|im_end|>\n"
            "<|im_start|>assistant\n<think>\n\n</think>\n\n")


class ModelBusy(Exception):
    """Đợi lượt dùng model quá thời gian cho phép (model chỉ chạy một câu một lúc)."""


class ScheduleParser:
    def __init__(self, model_id, token=None, device=None, max_new_tokens=None, num_beams=None,
                 backend=None, model_file=None, n_threads=None, n_ctx=4096):
        self.model_id = model_id
        self.token = token or None
        self.device = device
        self.max_new_tokens = max_new_tokens
        self.num_beams = num_beams
        self.backend = backend or detect_backend(model_id, model_file)
        if self.backend not in (LLAMA_CPP, TRANSFORMERS):
            raise ValueError(f"MODEL_BACKEND không hợp lệ: {self.backend} (llama_cpp | transformers)")
        self.model_file = model_file
        self.n_threads = n_threads
        self.n_ctx = n_ctx
        self.model = None
        self.tokenizer = None
        self.causal = None
        self._lock = threading.Lock()

    @property
    def loaded(self):
        return self.model is not None

    def load(self):
        return self._load_llama_cpp() if self.backend == LLAMA_CPP else self._load_transformers()

    def _gguf_path(self):
        """model_id là file .gguf trên máy -> dùng luôn; không thì tải file khớp model_file từ repo HF (vào HF_HOME)."""
        if os.path.isfile(self.model_id):
            return self.model_id
        from huggingface_hub import HfApi, hf_hub_download

        pattern = self.model_file or DEFAULT_GGUF_FILE
        files = [f for f in HfApi().list_repo_files(self.model_id, token=self.token) if fnmatch.fnmatch(f, pattern)]
        if len(files) != 1:
            raise ValueError(f"{self.model_id}: cần đúng 1 file khớp {pattern!r}, có {files}")
        return hf_hub_download(self.model_id, files[0], token=self.token)

    def _load_llama_cpp(self):
        from llama_cpp import Llama

        path = self._gguf_path()
        gpu = (self.device or "cpu").lower() in GPU_DEVICES
        threads = self.n_threads or os.cpu_count() or 1
        self.model = Llama(model_path=path, n_ctx=self.n_ctx, n_threads=threads, n_threads_batch=threads,
                           n_gpu_layers=-1 if gpu else 0, verbose=False)
        self.model_file = os.path.basename(path)
        self.n_threads = threads
        self.device = self.device or "cpu"
        self.causal = True
        if self.max_new_tokens is None:
            self.max_new_tokens = 640
        self.num_beams = 1
        return self

    def _load_transformers(self):
        import torch
        from transformers import AutoConfig, AutoModelForCausalLM, AutoModelForSeq2SeqLM, AutoTokenizer

        device = self.device or ("cuda" if torch.cuda.is_available() else "cpu")
        dtype = torch.float16 if device == "cuda" else torch.float32
        config = AutoConfig.from_pretrained(self.model_id, token=self.token)
        self.causal = not getattr(config, "is_encoder_decoder", False)
        cls = AutoModelForCausalLM if self.causal else AutoModelForSeq2SeqLM
        self.tokenizer = AutoTokenizer.from_pretrained(self.model_id, token=self.token)
        if self.tokenizer.pad_token_id is None:
            self.tokenizer.pad_token = self.tokenizer.eos_token
        model = cls.from_pretrained(self.model_id, token=self.token, dtype=dtype)
        self.model = model.to(device).eval()
        self.device = device
        if self.max_new_tokens is None:
            self.max_new_tokens = 640 if self.causal else 800
        if self.num_beams is None:
            self.num_beams = 1 if self.causal else 4
        return self

    def _stop_ids(self):
        configured = self.model.generation_config.eos_token_id
        configured = configured if isinstance(configured, list) else [configured]
        ids = {self.tokenizer.eos_token_id, *configured}
        im_end = self.tokenizer.convert_tokens_to_ids("<|im_end|>")
        if isinstance(im_end, int) and im_end != self.tokenizer.unk_token_id:
            ids.add(im_end)
        return sorted(ids - {None})

    def _acquire(self, wait):
        if not self._lock.acquire(timeout=-1 if wait is None else max(0.0, wait)):
            raise ModelBusy(f"model bận quá {wait:.0f} s")

    def _generate(self, sentence, wait=None):
        if self.backend == LLAMA_CPP:
            return self._generate_llama_cpp(sentence, wait)
        return self._generate_transformers(sentence, wait)

    def _generate_llama_cpp(self, sentence, wait=None):
        self._acquire(wait)
        try:
            # Greedy như lúc chấm: top_k=1, temperature=0; ghi rõ các tham số lấy mẫu khác để không phụ thuộc
            # giá trị mặc định của llama-cpp-python. Đối tượng Llama không thread-safe: luôn chạy trong lock.
            output = self.model(chat_prompt(sentence), max_tokens=self.max_new_tokens, temperature=0.0, top_k=1,
                                top_p=1.0, min_p=0.0, repeat_penalty=1.0, stop=STOP_STRINGS)
        finally:
            self._lock.release()
        choice = output["choices"][0]
        return choice["text"].strip(), choice.get("finish_reason") == "length"

    def _generate_transformers(self, sentence, wait=None):
        import torch

        if self.causal:
            messages = [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": sentence}]
            inputs = self.tokenizer.apply_chat_template(
                messages, add_generation_prompt=True, enable_thinking=False,
                return_tensors="pt", return_dict=True)
        else:
            inputs = self.tokenizer(sentence, return_tensors="pt")
        inputs = {k: v.to(self.device) for k, v in inputs.items()}
        stop = self._stop_ids()
        self._acquire(wait)
        try:
            with torch.inference_mode():
                output = self.model.generate(
                    **inputs, max_new_tokens=self.max_new_tokens, do_sample=False, num_beams=self.num_beams,
                    use_cache=True, pad_token_id=self.tokenizer.pad_token_id, eos_token_id=stop)
        finally:
            self._lock.release()
        ids = output[0, inputs["input_ids"].shape[1]:] if self.causal else output[0]
        ids = ids.tolist()
        text = self.tokenizer.decode(ids, skip_special_tokens=True, clean_up_tokenization_spaces=False).strip()
        return text, not (set(stop) & set(ids))

    def parse(self, sentence, wait=None):
        """-> {ok, doc, steps, raw, seconds}; ValueError khi câu rỗng hoặc quá dài.
        wait: số giây tối đa chờ lượt dùng model (None = chờ mãi); quá thì ModelBusy."""
        if not self.loaded:
            raise RuntimeError("model chưa được nạp")
        started = time.monotonic()
        sentence = " ".join(str(sentence or "").split())
        if not sentence:
            raise ValueError("Câu yêu cầu đang trống")
        if len(sentence) > MAX_CHARS:
            raise ValueError(f"Câu yêu cầu dài quá {MAX_CHARS} ký tự")
        raw, hit_limit = self._generate(sentence, wait)
        doc, notes = repair(raw, sentence)
        steps = ["greedy" if self.num_beams == 1 else f"beam{self.num_beams}"]
        steps += (["hit_token_limit"] if hit_limit else []) + notes
        return {"ok": doc is not None, "doc": doc, "steps": steps, "raw": raw,
                "seconds": round(time.monotonic() - started, 3)}
