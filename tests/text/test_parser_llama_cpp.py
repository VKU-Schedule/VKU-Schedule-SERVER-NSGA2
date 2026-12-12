"""Backend llama_cpp của ScheduleParser với Llama / huggingface_hub giả (requirements-dev không có llama-cpp-python)."""
import sys
import threading
import types

import pytest

from app.text.llm import parser as parser_module
from app.text.llm.parser import ModelBusy, ScheduleParser, chat_prompt, detect_backend

DOC = '{"version": "2.0", "constraints": [{"prefer": {"session": "sáng"}}]}'


class FakeLlama:
    instances = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.calls = []
        self.finish_reason = "stop"
        self.text = " " + DOC + "\n"
        FakeLlama.instances.append(self)

    def __call__(self, prompt, **kwargs):
        self.calls.append((prompt, kwargs))
        return {"choices": [{"text": self.text, "finish_reason": self.finish_reason}]}


@pytest.fixture
def fake_llama(monkeypatch):
    FakeLlama.instances = []
    monkeypatch.setitem(sys.modules, "llama_cpp", types.SimpleNamespace(Llama=FakeLlama))
    return FakeLlama


@pytest.fixture
def gguf_file(tmp_path):
    path = tmp_path / "vku-schedule-qwen3-0.6b-Q8_0.gguf"
    path.write_bytes(b"GGUF")
    return str(path)


def test_detect_backend():
    assert detect_backend("conanWinner/vku-schedule-qwen3-0.6b-GGUF") == "llama_cpp"
    assert detect_backend("/models/x.gguf") == "llama_cpp"
    assert detect_backend("org/repo", "*Q4_K_M.gguf") == "llama_cpp"
    assert detect_backend("conanWinner/vku-schedule-qwen3-0.6b") == "transformers"
    assert ScheduleParser("org/repo-GGUF", backend="transformers").backend == "transformers"
    with pytest.raises(ValueError):
        ScheduleParser("org/repo", backend="onnx")


def test_chat_prompt_matches_qwen3_template_without_thinking():
    assert chat_prompt("Em muốn học buổi sáng") == (
        "<|im_start|>system\n" + parser_module.SYSTEM_PROMPT + "<|im_end|>\n"
        "<|im_start|>user\nEm muốn học buổi sáng<|im_end|>\n"
        "<|im_start|>assistant\n<think>\n\n</think>\n\n")


def test_load_local_file_on_cpu(fake_llama, gguf_file):
    parser = ScheduleParser(gguf_file, n_threads=3, n_ctx=2048).load()
    assert parser.loaded and parser.causal and parser.backend == "llama_cpp"
    assert parser.model_file == "vku-schedule-qwen3-0.6b-Q8_0.gguf"
    assert parser.device == "cpu" and parser.max_new_tokens == 640 and parser.num_beams == 1
    assert fake_llama.instances[0].kwargs == {"model_path": gguf_file, "n_ctx": 2048, "n_threads": 3,
                                              "n_threads_batch": 3, "n_gpu_layers": 0, "verbose": False}


def test_load_gpu_offloads_all_layers(fake_llama, gguf_file):
    ScheduleParser(gguf_file, device="cuda").load()
    assert fake_llama.instances[0].kwargs["n_gpu_layers"] == -1


def test_load_downloads_matching_file_from_hub(fake_llama, monkeypatch):
    downloads = []

    class FakeApi:
        def list_repo_files(self, repo, token=None):
            return [".gitattributes", "README.md", "m-Q8_0.gguf", "m-Q4_K_M.gguf"]

    def hf_hub_download(repo, filename, token=None):
        downloads.append((repo, filename, token))
        return f"/cache/{filename}"

    monkeypatch.setitem(sys.modules, "huggingface_hub",
                        types.SimpleNamespace(HfApi=FakeApi, hf_hub_download=hf_hub_download))
    parser = ScheduleParser("org/m-GGUF", token="t").load()
    assert downloads == [("org/m-GGUF", "m-Q8_0.gguf", "t")]
    assert fake_llama.instances[0].kwargs["model_path"] == "/cache/m-Q8_0.gguf"
    assert parser.model_file == "m-Q8_0.gguf"
    with pytest.raises(ValueError, match="đúng 1 file"):
        ScheduleParser("org/m-GGUF", model_file="*.gguf").load()


def test_parse_uses_greedy_and_stops(fake_llama, gguf_file):
    parser = ScheduleParser(gguf_file).load()
    result = parser.parse("  Em muốn   học buổi sáng ")
    prompt, kwargs = fake_llama.instances[0].calls[0]
    assert prompt == chat_prompt("Em muốn học buổi sáng")
    assert kwargs == {"max_tokens": 640, "temperature": 0.0, "top_k": 1, "top_p": 1.0, "min_p": 0.0,
                      "repeat_penalty": 1.0, "stop": ["<|im_end|>", "<|endoftext|>"]}
    assert result["ok"] and result["raw"] == DOC
    assert result["doc"]["constraints"] == [{"prefer": {"session": "sáng"}}]
    assert result["steps"][0] == "greedy" and "hit_token_limit" not in result["steps"]


def test_parse_reports_token_limit(fake_llama, gguf_file):
    parser = ScheduleParser(gguf_file).load()
    fake_llama.instances[0].finish_reason = "length"
    fake_llama.instances[0].text = '{"version": "2.0", "constraints": [{"prefer": '
    result = parser.parse("Em muốn học buổi sáng")
    assert "hit_token_limit" in result["steps"] and not result["ok"]


def test_parse_model_busy_when_lock_held(fake_llama, gguf_file):
    parser = ScheduleParser(gguf_file).load()
    held = threading.Event()
    release = threading.Event()

    def hold():
        with parser._lock:
            held.set()
            release.wait(5)

    worker = threading.Thread(target=hold)
    worker.start()
    held.wait(5)
    try:
        with pytest.raises(ModelBusy):
            parser.parse("Em muốn học buổi sáng", wait=0.05)
    finally:
        release.set()
        worker.join()
    assert parser.parse("Em muốn học buổi sáng", wait=1)["ok"]
