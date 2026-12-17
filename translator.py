"""Local English-to-Czech Argos inference using only CPU and bundled files."""

from functools import lru_cache
import os
from pathlib import Path
import re
import sys


MODEL_ROOT = Path(os.environ.get(
    'PLEX_CSFD_TRANSLATOR_MODEL_DIR', Path(__file__).resolve().with_name('model-en-cs')
)).resolve()
MAX_INPUT_CHARS = 10000
MAX_BLOCK_TOKENS = 240
ABBREVIATION = re.compile(r'(?i)\b(?:mr|mrs|ms|dr|prof|mt|st|sr|jr|no|vs|etc|e\.g|i\.e|a\.m|p\.m)\.$')
INITIAL = re.compile(r'\b[A-Z]\.$')
SENTENCE_END = re.compile(r'''[.!?]+["'”’)]*(?=\s+|$)''')
UNKNOWN = re.compile(r'<unk>|\ufffd')


def split_sentences(paragraph):
    start = 0
    for mark in SENTENCE_END.finditer(paragraph):
        candidate = paragraph[start:mark.end()].strip()
        if ABBREVIATION.search(candidate) or INITIAL.search(candidate):
            continue
        following = paragraph[mark.end():].lstrip()
        if following and following[0].islower():
            continue
        if candidate:
            yield candidate
        start = mark.end()
    tail = paragraph[start:].strip()
    if tail:
        yield tail


@lru_cache(maxsize=1)
def engine():
    import ctranslate2
    from sacremoses import MosesDetokenizer, MosesPunctNormalizer, MosesTokenizer
    from subword_nmt.apply_bpe import BPE

    with (MODEL_ROOT / 'bpe.model').open(encoding='utf-8') as model:
        bpe = BPE(model)
    model = ctranslate2.Translator(
        str(MODEL_ROOT / 'model'), device='cpu', compute_type='int8',
        inter_threads=1, intra_threads=2,
    )
    return model, bpe, MosesPunctNormalizer('en'), MosesTokenizer('en'), MosesDetokenizer('cs')


def translate_english(text):
    """Return a Czech translation or raise ValueError for unsupported input/output."""
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_INPUT_CHARS:
        raise ValueError('Neplatná délka anglické synopse.')
    paragraphs = [' '.join(item.split()) for item in re.split(r'\r?\n[\t ]*\r?\n', text.strip()) if item.strip()]
    if not paragraphs:
        raise ValueError('Prázdná anglická synopse.')
    model, bpe, normalize, tokenize, detokenize = engine()
    translated_paragraphs = []
    for paragraph in paragraphs:
        batches = [bpe.segment_tokens(tokenize.tokenize(normalize.normalize(sentence)))
                   for sentence in split_sentences(paragraph)]
        if not batches or any(not tokens or len(tokens) > MAX_BLOCK_TOKENS for tokens in batches):
            raise ValueError('Synopse obsahuje větu mimo podporovanou délku.')
        results = model.translate_batch(
            batches, replace_unknowns=True, max_batch_size=256, batch_type='tokens',
            beam_size=4, max_input_length=MAX_BLOCK_TOKENS, max_decoding_length=480,
            length_penalty=0.2,
        )
        if len(results) != len(batches):
            raise ValueError('Překladač vrátil neúplný výsledek.')
        sentences = []
        for original, result in zip(batches, results):
            tokens = result.hypotheses[0]
            joined = ' '.join(tokens)
            if not tokens or len(tokens) >= 480 or joined.endswith('@@') or UNKNOWN.search(joined):
                raise ValueError('Překladač vrátil neúplnou větu.')
            decoded = detokenize.detokenize(joined.replace('@@ ', '').split()).strip()
            if not decoded or len(tokens) > max(45, len(original) * 4):
                raise ValueError('Překladač vrátil větu neobvyklé délky.')
            sentences.append(decoded)
        translated_paragraphs.append(' '.join(sentences))
    translated = '\n\n'.join(translated_paragraphs)
    if translated.casefold() == text.strip().casefold():
        raise ValueError('Překladač nezměnil původní text.')
    return translated


def self_test():
    english = ('Two friends return to the village where they grew up. They must find a way home before dark.\n\n'
               'Their grandmother is waiting for them.')
    output = translate_english(english)
    folded = output.casefold()
    checks = ('přátel', 'vesnic', 'domů', 'babičk')
    if output.count('\n\n') != 1 or sum(word in folded for word in checks) < 3:
        raise RuntimeError(f'Model neprošel zkouškou anglicko-českého překladu: {output!r}')
    print('Místní anglicko-český překladač prošel zkouškou.')


def main():
    if sys.argv[1:] == ['--self-test']:
        self_test()
    elif not sys.argv[1:]:
        print(translate_english(sys.stdin.read(MAX_INPUT_CHARS + 1)))
    else:
        raise SystemExit('Použití: translator.py [--self-test]')


if __name__ == '__main__':
    main()
