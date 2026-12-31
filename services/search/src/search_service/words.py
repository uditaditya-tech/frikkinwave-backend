"""Splits text into words, the same way for what is stored and what is searched.

Japanese and Chinese have no spaces. There, every two neighbouring characters count as a
word, which needs no dictionary and cannot guess wrong:

    東京でドラム --> 東京 京で でド ドラ ラム, and each character alone
    search ドラム -->                ドラ ラム
"""

import re
import unicodedata

# Kana, the characters Japanese and Chinese share, Thai, Lao, Khmer and Burmese.
WITHOUT_SPACES = re.compile(
    "[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3005\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff]+"
)
ACCENTS = re.compile("[\u0300-\u036f]")


def split(text: str, *, searching: bool = False) -> str:
    """The words with one space between them."""
    # Wide and narrow letters become the same, and so do é and e.
    plain = unicodedata.normalize("NFD", unicodedata.normalize("NFKC", text).casefold())
    plain = unicodedata.normalize("NFC", ACCENTS.sub("", plain))
    # L, M and N: letters, marks and numbers. Hindi vowels are marks.
    plain = "".join(c if unicodedata.category(c)[0] in "LMN" else " " for c in plain)

    def pairs(run: re.Match[str]) -> str:
        letters = run[0]
        found = [letters[i : i + 2] for i in range(len(letters) - 1)]
        if not searching or not found:
            found += letters
        return f" {' '.join(found)} "

    return " ".join(WITHOUT_SPACES.sub(pairs, plain).split())
