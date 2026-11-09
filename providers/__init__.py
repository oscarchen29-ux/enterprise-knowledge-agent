# -*- coding: utf-8 -*-
"""依環境變數建立模型供應者。

為什麼要這層:
agent.py 從命令列拿 --model,量測程式卻是一次跑幾十題、不經過命令列的。
以往每支量測程式各自寫一遍 OllamaProvider(...),位址和模型就會散在各處;
Jetson 透過 SSH 通道接在本機另一個 port 上,一改就要改好幾個檔案。
這裡集中成一個入口,量測程式只呼叫 make_provider()。

環境變數:
    OLLAMA_MODEL   模型名稱,預設 gemma4:12b
    OLLAMA_URL     服務位址,預設 http://localhost:11434
                   (Jetson 走 SSH 通道時設成 http://127.0.0.1:11435)
    OLLAMA_NUM_CTX context 長度,預設沿用 provider 自己的值
    OLLAMA_THINK   on / off / default,預設 off
                   思考型模型預設會先產生一段推理,那段從來不讀卻照花時間,
                   實測單步 29.4 秒對 6.7 秒,因此量測時預設關掉。
"""

import os

from .ollama_provider import DEFAULT_NUM_CTX, OllamaProvider

__all__ = ["OllamaProvider", "make_provider"]

_THINK = {"default": None, "on": True, "off": False}


def make_provider():
    think = _THINK[os.environ.get("OLLAMA_THINK", "off").lower()]
    return OllamaProvider(
        model=os.environ.get("OLLAMA_MODEL", "gemma4:12b"),
        base_url=os.environ.get("OLLAMA_URL", "http://localhost:11434"),
        num_ctx=int(os.environ.get("OLLAMA_NUM_CTX", DEFAULT_NUM_CTX)),
        think=think,
    )
