"""Single-entry Qwen3-ASR prefix cache for remote mic text, under server._gpu_lock.

Only the fixed system prefix before the first audio placeholder is retained.
The audio features and decoding state live for one request. mlx-audio 0.6.4
splits off the last embedding, then performs greedy log-probability decoding.
"""
from types import SimpleNamespace

import numpy as np


class ContextPrefix:
    def __init__(self):
        self.model = self.ids = self.states = None

    def warmup(self, model, context):
        """Build the text-only state before the first press, without a recording."""
        model = getattr(model, "_model", model)
        self._prepare(model, 1, context)

    def _prepare(self, model, n, context):
        import mlx.core as mx

        ids = model._build_prompt(n, None, context)
        pads = np.flatnonzero(np.asarray(ids[0]) == model.config.audio_token_id)
        if not len(pads) or len(pads) != n or pads[-1] - pads[0] + 1 != n:
            raise ValueError("unsupported Qwen audio token layout")
        start = int(pads[0])
        key = tuple(ids[0, :start].tolist())
        if model is not self.model or key != self.ids:
            prefill = model.make_cache()
            model.model(inputs_embeds=model.model.embed_tokens(ids[:, :start]), cache=prefill)
            states = [entry.state for entry in prefill]
            mx.eval(states)
            self.model, self.ids, self.states = model, key, states
        return ids[:, start:]

    def transcribe(self, model, waveform, context, max_tokens):
        import mlx.core as mx
        from mlx_audio.lm.generate import generation_stream

        model = getattr(model, "_model", model)
        features, mask, n = model._preprocess_audio(waveform)
        suffix = self._prepare(model, n, context)

        # Each state is sliced to the exact prefix length. MLX appends to a
        # new array on the first update, leaving the saved prefix untouched.
        cache = model.make_cache()
        for entry, state in zip(cache, self.states, strict=True):
            entry.state = state
            if entry.offset != len(self.ids):
                raise ValueError("unexpected Qwen prefix length")
        audio = model.get_audio_features(features, mask)
        # _prepare established that all n placeholders are contiguous at
        # the start. Avoid a Python loop, a CPU round trip for the mask and
        # fetching embeddings which would all be overwritten.
        if audio.ndim != 2 or audio.shape[0] != n or not n or suffix.shape[1] <= n:
            raise ValueError("unexpected audio feature layout")
        rest = model.model.embed_tokens(suffix[:, n:])
        embeds = mx.concatenate([audio[None].astype(rest.dtype), rest], axis=1)
        mx.eval(embeds)
        tokens = []
        end = model._eos_token_ids()

        # Match mlx-audio's stream, prefill split, normalization, lookahead
        # and EOS. Its generic generator clears the process-wide Metal cache
        # twice per short utterance. Keep it within the server's existing
        # cache budget instead. No KV or generated tokens survive the call.

        # Match mlx-audio's stream, prefill split, normalization, lookahead
        # and EOS. Its generic generator clears the process-wide Metal cache
        # twice per short utterance. Keep it within the server's existing
        # cache budget instead. No KV or generated tokens survive the call.
        def step(ids, x=None):
            logits = model(ids, cache=cache, input_embeddings=x)[:, -1, :]
            return mx.argmax(logits - mx.logsumexp(logits, keepdims=True), axis=-1)


        with mx.stream(generation_stream):
            model(suffix[:, :-1], cache=cache, input_embeddings=embeds[:, :-1])
            mx.eval([c.state for c in cache])
            tok = step(suffix[:, -1:], embeds[:, -1:])
            mx.async_eval(tok)
            for _ in range(max_tokens):
                nxt = step(tok[None])
                mx.async_eval(nxt)
                cur = tok.item()
                if cur in end:
                    break
                tokens.append(cur)
                tok = nxt
        text = model._tokenizer.decode(tokens, skip_special_tokens=True)
        language, text = model.extract_language(text)
        return SimpleNamespace(text=text, language=language, segments=[])


remote_prefix = ContextPrefix()
