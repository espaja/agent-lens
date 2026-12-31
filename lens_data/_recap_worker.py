"""Isolated MLX child. Receives bounded, scrubbed exchanges over stdin only."""

import errno
import json
import os
import socket
import sys


def main():
    # Do not touch prompts or weights if the OS isolation policy is unavailable.
    try:
        with socket.socket() as sock:
            sock.connect(("127.0.0.1", 9))
    except OSError as exc:
        if exc.errno != errno.EPERM:
            raise SystemExit(1) from exc
    else:
        raise SystemExit(1)

    os.nice(8)
    import mlx.core as mx
    from mlx_lm import load, stream_generate
    from mlx_lm.sample_utils import make_sampler

    mx.set_cache_limit(192 * 1024 * 1024)
    model, tokenizer = load(sys.argv[1], tokenizer_config={
        "local_files_only": True, "trust_remote_code": False,
    }, trust_remote_code=False)
    for request in sys.stdin.buffer:
        messages = json.loads(request)
        tokens = tokenizer.apply_chat_template(
            messages, add_generation_prompt=True, enable_thinking=False, tokenize=True, return_dict=False,
        )
        text = ""
        if len(tokens) <= 6500:
            for chunk in stream_generate(model, tokenizer, prompt=tokens, max_tokens=160,
                                         sampler=make_sampler(temp=0), prefill_step_size=512):
                text += chunk.text
                if chunk.finish_reason == "length":
                    # Never present a token-limited prefix as a finished sentence.
                    text = ""
        print(json.dumps(text), flush=True)
        del messages, tokens, request, text


if __name__ == "__main__":
    main()
